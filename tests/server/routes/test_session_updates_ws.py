"""Tests for the ``WS /v1/sessions/updates`` push stream.

The endpoint replaces the web app's HTTP poll of ``GET /v1/sessions``:
a client sends the session ids it's watching and the server pushes a
``snapshot`` followed by ``changed`` / ``removed`` deltas as those
sessions change. These tests drive the real route (no mocks of the
store or auth) against file-backed SQLite stores, mutating persisted
conversation state to trigger deltas, and assert cross-user isolation.

The per-connection rescan interval is monkeypatched down so the
interval-driven ``changed`` / ``removed`` frames arrive promptly
instead of after the production 4 s cadence.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import omnigent.server.routes.sessions as sessions_routes
from omnigent.runtime import pending_elicitations
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.child_keep_warm import ChildKeepWarmSweeper
from omnigent.server.routes.sessions import SessionLiveness, create_sessions_router
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.websocket import receive_json_before

ALICE = "alice@example.com"
BOB = "bob@example.com"


class _NoIdentityAuthProvider:
    """Auth provider whose handshake yields no identity.

    Exercises the updates-stream's reject-when-unauthenticated gate
    deterministically — unlike header mode, which falls back to the
    reserved ``"local"`` user and would never return ``None``.
    """

    def get_user_id(self, request: object) -> None:
        """Always return ``None`` (no authenticated identity)."""
        del request
        return


@pytest.fixture
def fast_rescan(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Shrink the per-connection rescan interval so interval-driven
    deltas (``changed`` / ``removed``) land in well under a second.

    Patches the module-level constants the ticker reads at sleep time;
    these are plain config values, not ``asyncio`` singletons, so the
    patch is local and safe. The heartbeat interval is also shrunk so
    idle-only tests receive heartbeats promptly instead of waiting the
    production 30 s.
    """
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 0.05)
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_HEARTBEAT_INTERVAL_S", 0.1)


@pytest.fixture
def stores(
    db_uri: str,
) -> tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore]:
    """Real file-backed stores so writes from the test thread are visible
    to the WS handler thread."""
    return (
        SqlAlchemyConversationStore(db_uri),
        SqlAlchemyAgentStore(db_uri),
        SqlAlchemyPermissionStore(db_uri),
    )


@pytest.fixture
def liveness_state() -> dict[str, SessionLiveness]:
    """Mutable liveness map the test can flip mid-connection to drive a
    ``runner_online`` / ``host_online`` change through the stream. Ids
    absent from the map default to ``runner_online=True``,
    ``host_online=None`` (matching the server's missing-row terminal)."""
    return {}


@pytest.fixture
def comment_store(db_uri: str) -> SqlAlchemyCommentStore:
    """Real file-backed comment store so comment writes from the test
    thread are visible to the WS handler thread, mirroring ``stores``."""
    return SqlAlchemyCommentStore(db_uri)


@pytest.fixture
def app(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    liveness_state: dict[str, SessionLiveness],
    comment_store: SqlAlchemyCommentStore,
    tmp_path: Path,
) -> FastAPI:
    """Minimal app mounting only the sessions router, with header-based
    auth and a real permission store — the surface the updates stream
    actually exercises. ``liveness_lookup`` reads the mutable
    ``liveness_state`` (default runner online, no host) so tests control
    liveness."""
    conversation_store, agent_store, permission_store = stores

    def _liveness_lookup(ids: list[str]) -> dict[str, SessionLiveness]:
        return {
            sid: liveness_state.get(sid, SessionLiveness(runner_online=True, host_online=None))
            for sid in ids
        }

    app = FastAPI()
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            agent_cache=AgentCache(
                artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
                cache_dir=tmp_path / "cache",
            ),
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=permission_store,
            liveness_lookup=_liveness_lookup,
            comment_store=comment_store,
        ),
        prefix="/v1",
    )
    return app


def _seed_session(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    *,
    owner: str,
    title: str,
) -> str:
    """Create a session-shaped conversation (non-null ``agent_id``) owned
    by ``owner`` and return its id."""
    conversation_store, agent_store, permission_store = stores
    # The conversations.agent_id FK requires a real agent row; create one
    # idempotently (the same agent backs every seeded session).
    if agent_store.get("087b7cb7ac30abf4debfaa578d052ec6") is None:
        agent_store.create(
            agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            name="test-agent",
            bundle_location="087b7cb7ac30abf4debfaa578d052ec6/bundle",
        )
    conv = conversation_store.create_conversation(
        title=title, agent_id="087b7cb7ac30abf4debfaa578d052ec6"
    )
    permission_store.ensure_user(owner)
    permission_store.grant(owner, conv.id, LEVEL_OWNER)
    return conv.id


def _seed_child_with_pending(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    parent_id: str,
    *,
    pending: int,
) -> str:
    """Create a runner-bound direct child row with ``pending`` persisted
    pending elicitations and return its id."""
    conversation_store = stores[0]
    child = conversation_store.create_conversation(
        kind="sub_agent",
        title="coder:auth",
        parent_conversation_id=parent_id,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
    )
    assert conversation_store.set_runner_id(child.id, "rnr_child")
    conversation_store.set_pending_elicitation_count(child.id, pending)
    return child.id


def _list_row(app: FastAPI, session_id: str, *, owner: str = ALICE) -> dict:
    """Return one row of ``GET /v1/sessions`` keyed by id."""
    resp = TestClient(app).get("/v1/sessions", headers={"X-Forwarded-Email": owner})
    assert resp.status_code == 200
    return {item["id"]: item for item in resp.json()["data"]}[session_id]


def test_tiered_list_and_recent_strip_permission_labels_for_old_clients(
    app, stores, db_uri, monkeypatch
):
    import omnigent.cli as cli_module
    from omnigent.stores.conversation_store import touched_label_key
    from omnigent.stores.host_store import HostStore

    session_id = _seed_session(stores, owner=ALICE, title="Tiered")
    stores[0].set_labels(
        session_id,
        {
            "omnigent.pi.permission_tier": "auto",
            touched_label_key(ALICE): str(int(time.time())),
        },
    )
    host = HostStore(db_uri).upsert_on_connect(
        "6b9c07bfb42f687d53af44f018adebec", "test-host", ALICE
    )
    stores[0].set_host_id(
        session_id, host_id=host.host_id, workspace="/opt/work/omnigent/fork/test"
    )
    with TestClient(app) as client:
        for url in ("/v1/sessions", "/v1/me/recent-sessions"):
            headers = {"X-Forwarded-Email": ALICE}
            response = client.get(url, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["data"][0]["id"] == session_id
            assert "omnigent.pi.permission_tier" not in response.json()["data"][0]["labels"]
            headers["X-Omnigent-Permission-Tiers"] = "1"
            response = client.get(url, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["data"][0]["labels"]["omnigent.pi.permission_tier"] == "auto"

        def asgi_host_request(**kwargs):
            response = client.request(
                kwargs["method"],
                kwargs["path"],
                params=kwargs["params"],
                headers={"X-Forwarded-Email": ALICE},
            )
            return cli_module._HostHttpResult(
                status_code=response.status_code, body=response.json()
            )

        monkeypatch.setattr(cli_module, "_host_http_json", asgi_host_request)
        pages = cli_module._fetch_session_pages(
            base_url="http://testserver", connected_only=True, host_id=host.host_id
        )
        assert pages.error is None
        assert [row["id"] for row in pages.sessions] == [session_id]
        assert pages.sessions[0]["host_id"] == host.host_id
        assert "omnigent.pi.permission_tier" not in pages.sessions[0]["labels"]


@pytest.mark.parametrize("include_archived", [False, True])
def test_host_status_lists_live_children_without_archived_history(
    app, stores, db_uri, monkeypatch, include_archived
):
    from click.testing import CliRunner

    import omnigent.cli as cli_module
    from omnigent.stores.host_store import HostStore

    host = HostStore(db_uri).upsert_on_connect("a" * 32, "test-host", ALICE)
    parent = _seed_session(stores, owner=ALICE, title="Parent")
    for index in range(47):
        old = _seed_session(stores, owner=ALICE, title=f"Archived {index}")
        stores[0].set_host_id(old, host_id=host.host_id, workspace="/opt/work/omnigent/fork/test")
        stores[0].update_conversation(old, archived=True)
    live_ids = []
    for index in range(4):
        child = stores[0].create_conversation(
            title=f"Child {index}",
            kind="sub_agent",
            parent_conversation_id=parent,
            agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            runner_id=f"runner_{index}",
            host_id=host.host_id,
            workspace="/opt/work/omnigent/fork/test",
        )
        stores[2].grant(ALICE, child.id, LEVEL_OWNER)
        stores[0].set_session_live_status(
            child.id, "waiting" if index == 1 else "running" if index == 0 else "idle"
        )
        if index >= 2:
            stores[0].touch_runner_liveness([f"runner_{index}"], int(time.time()))
        live_ids.append(child.id)
    stopped = _seed_session(stores, owner=ALICE, title="Stopped")
    stores[0].set_host_id(stopped, host_id=host.host_id, workspace="/opt/work/omnigent/fork/test")
    side_chat = _seed_session(stores, owner=ALICE, title="Side chat")
    stores[0].set_host_id(
        side_chat, host_id=host.host_id, workspace="/opt/work/omnigent/fork/test"
    )
    stores[0].set_labels(side_chat, {"omnigent.side_chat": "true"})
    stores[0].set_session_live_status(side_chat, "running")
    live_ids.append(side_chat)
    record = cli_module._HostDaemonRecord(
        pid=42,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
        log_path=None,
        started_at=1,
        host_id=host.host_id,
    )
    monkeypatch.setattr(cli_module, "_selected_daemon_records", lambda **_: [record])
    monkeypatch.setattr(cli_module, "_add_daemon_host_status", lambda _: None)
    monkeypatch.setattr(cli_module, "_pid_is_recorded_daemon", lambda _: True)
    with TestClient(app) as client:
        sidebar = client.get("/v1/sessions", headers={"X-Forwarded-Email": ALICE})
        assert side_chat not in {row["id"] for row in sidebar.json()["data"]}

        def asgi_request(**kwargs):
            if kwargs["path"].startswith("/v1/runners/"):
                return cli_module._HostHttpResult(status_code=200, body={"online": True})
            response = client.request(
                kwargs["method"],
                kwargs["path"],
                params=kwargs.get("params"),
                headers={"X-Forwarded-Email": ALICE},
            )
            return cli_module._HostHttpResult(
                status_code=response.status_code, body=response.json()
            )

        monkeypatch.setattr(cli_module, "_host_http_json", asgi_request)
        args = ["host", "status", "--sessions", "--json"]
        if include_archived:
            args += ["--include-archived", "--archived-limit", "2"]
        result = CliRunner().invoke(cli_module.cli, args)
        assert result.exit_code == 0, result.output
        rows = json.loads(result.output)["daemons"][0]["sessions"]
        assert {row["id"] for row in rows[:5]} == set(live_ids)
        assert len(rows) == (7 if include_archived else 5)
        assert (
            json.loads(result.output)["daemons"][0]["archived_sessions_has_more"]
            == include_archived
        )
        assert all(row["title"].startswith("Archived") for row in rows[5:])


@pytest.mark.usefixtures("fast_rescan")
def test_tiered_updates_close_old_watch_before_snapshot(app, stores):
    session_id = _seed_session(stores, owner=ALICE, title="Tiered")
    stores[0].set_labels(session_id, {"omnigent.pi.permission_tier": "auto"})
    with TestClient(app) as client:
        with client.websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as ws:
            ws.send_json({"type": "watch", "session_ids": [session_id]})
            snapshot = _recv_until(ws, {"snapshot"})
            assert any(item["id"] == session_id for item in snapshot["items"])


def _recv_until(
    ws: Any, wanted: set[str], *, max_frames: int = 50, deadline: float | None = None
) -> dict[str, Any]:
    """
    Read frames until one whose ``type`` is in ``wanted`` arrives.

    Heartbeats and snapshots that aren't being awaited are skipped so a
    test can target a specific delta frame without depending on cadence.

    :param ws: The connected test WebSocket.
    :param wanted: Frame ``type`` values to stop on, e.g. ``{"changed"}``.
    :param max_frames: Maximum number of frames to inspect, including skipped frames.
    :param deadline: Optional absolute monotonic deadline, including skipped frames.
    :returns: The first matching frame as a parsed dict.
    """
    for _ in range(max_frames):
        frame = (
            receive_json_before(ws, deadline)
            if deadline is not None
            else json.loads(ws.receive_text())
        )
        if frame.get("type") in wanted:
            return frame
    raise AssertionError(f"no frame in {wanted} after {max_frames} frames")


def test_timed_receive_cancels_an_idle_read_without_losing_the_socket(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 60)
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as socket:
        with pytest.raises(TimeoutError):
            receive_json_before(socket, time.monotonic() + 0.05)
        socket.send_json({"type": "watch", "session_ids": []})
        assert _recv_until(socket, {"snapshot"}, deadline=time.monotonic() + 5) == {
            "type": "snapshot",
            "items": [],
        }


def test_watch_returns_snapshot_of_accessible_sessions(
    app: FastAPI, stores, debug_log_rows: list[dict[str, Any]]
) -> None:
    """A ``watch`` for owned ids returns a snapshot containing exactly
    those sessions, with their persisted titles."""
    s1 = _seed_session(stores, owner=ALICE, title="first")
    s2 = _seed_session(stores, owner=ALICE, title="second")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1, s2]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}  # type: ignore[index]
        # Both watched, owned sessions are present — proves the snapshot
        # reads real conversation rows for exactly the watched ids.
        assert set(items) == {s1, s2}
        assert items[s1]["title"] == "first"
        assert items[s2]["title"] == "second"
        # No relay has reported, so the relay-fed status cache misses and
        # the list status presents as idle.
        assert items[s1]["status"] == "idle"
        # Both liveness fields are folded into the payload (defaults:
        # runner online, no host) so the client can drop its /health poll
        # for these sessions. A regression that stopped applying host_online
        # would drop the key (stream dumps full rows, so it must be present).
        assert items[s1]["runner_online"] is True
        assert items[s1]["host_online"] is None
    # WebSockets skip the HTTP middleware that attributes debug-log rows, so
    # the handler binds the caller itself.
    connected = [
        row
        for row in debug_log_rows
        if row["event_name"] == "session_updates" and row["attributes"].get("phase") == "connected"
    ]
    assert [row["user_id"] for row in connected] == [ALICE]


def test_watched_session_cold_after_zero_reads_warm(
    app: FastAPI,
    stores,
    db_uri: str,
) -> None:
    """A watched session whose agent never goes cold reads a warm pill."""
    conversation_store, _agent_store, permission_store = stores
    session_id = _seed_session(stores, owner=ALICE, title="never cold")
    now = int(time.time())
    conversation_store.set_labels(
        session_id,
        {
            "omnigent.keep_warm": json.dumps(
                {"s": "w", "y": "claude", "t": now - 7200, "u": now - 7200, "w": now - 3600}
            )
        },
    )
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    preferences.patch_namespace(
        ALICE,
        "keep_warm",
        {"agents": {"087b7cb7ac30abf4debfaa578d052ec6": {"coldAfterSeconds": 0}}},
    )
    app.state.user_preferences_store = preferences

    async def _noop_forward(_session_id: str, _body: dict) -> bool:
        return True

    app.state.child_keep_warm = ChildKeepWarmSweeper(
        conversation_store=conversation_store,
        permission_store=permission_store,
        liveness_lookup=None,
        forward_control=_noop_forward,
        host_ok=lambda _conv: True,
    )

    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [session_id]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}  # type: ignore[index]
        assert items[session_id]["warm_state"] == "warm"


def test_child_busy_rollup_flows_through_updates_stream(
    app: FastAPI,
    stores,
    fast_rescan: None,
) -> None:
    """
    A watched parent row reflects direct child sub-agent busy status.

    The sidebar relies on this WebSocket stream after the initial list
    fetch, so the stream's shared list-item builder must pass the same
    direct child ids as ``GET /v1/sessions``. This seeds a real child
    conversation and the relay-fed status cache, then proves both the
    initial snapshot and a later diff frame carry the rolled-up parent
    status.
    """
    conversation_store = stores[0]
    parent_id = _seed_session(stores, owner=ALICE, title="parent")
    child = conversation_store.create_conversation(
        kind="sub_agent",
        title="coder:auth",
        parent_conversation_id=parent_id,
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
    )
    sessions_routes._session_status_cache.pop(parent_id, None)
    sessions_routes._session_status_cache[child.id] = "waiting"
    try:
        with TestClient(app).websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as ws:
            ws.send_text(json.dumps({"type": "watch", "session_ids": [parent_id]}))
            snapshot = _recv_until(ws, {"snapshot"})
            snapshot_items = {item["id"]: item for item in snapshot["items"]}  # type: ignore[index]
            assert snapshot_items[parent_id]["status"] == "running"
            assert snapshot_items[parent_id]["foreground_status"] == "idle"
            assert snapshot_items[parent_id]["background_activity_count"] == 1

            sessions_routes._session_status_cache[child.id] = "idle"
            changed = _recv_until(ws, {"changed"})
            changed_items = {item["id"]: item for item in changed["items"]}  # type: ignore[index]
            assert changed_items[parent_id]["status"] == "idle"
            assert changed_items[parent_id]["foreground_status"] == "idle"
            assert changed_items[parent_id]["background_activity_count"] == 0
    finally:
        sessions_routes._session_status_cache.pop(parent_id, None)
        sessions_routes._session_status_cache.pop(child.id, None)


def test_child_pending_elicitations_counts_on_list_and_stream(app: FastAPI, stores) -> None:
    """A parked prompt on a live direct child badges the parent row.

    Children have no sidebar row of their own, so the parent item carries
    the child's pending count for the "needs response" pill. Both read
    paths the sidebar uses — the GET page builder and the WS snapshot —
    must agree.
    """
    parent_id = _seed_session(stores, owner=ALICE, title="parent")
    _seed_child_with_pending(stores, parent_id, pending=1)

    resp = TestClient(app).get("/v1/sessions", headers={"X-Forwarded-Email": ALICE})
    assert resp.status_code == 200
    row = {item["id"]: item for item in resp.json()["data"]}[parent_id]
    assert row["child_pending_elicitations_count"] == 1

    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [parent_id]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}  # type: ignore[index]
        assert items[parent_id]["child_pending_elicitations_count"] == 1


def test_child_pending_elicitations_drop_when_child_runner_offline(
    app: FastAPI, stores, liveness_state: dict[str, SessionLiveness]
) -> None:
    """An offline child runner's parked prompt stops badging the parent.

    The prompt died with the runner (the same rule that zeroes a
    session's own count), so both read paths must read 0.
    """
    parent_id = _seed_session(stores, owner=ALICE, title="parent")
    child_id = _seed_child_with_pending(stores, parent_id, pending=1)
    pending_elicitations.record_publish(
        parent_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "mirror",
            "params": {"target_session_id": child_id, "message": "Run the checks?"},
        },
    )
    liveness_state[child_id] = SessionLiveness(runner_online=False, host_online=None)

    resp = TestClient(app).get("/v1/sessions", headers={"X-Forwarded-Email": ALICE})
    assert resp.status_code == 200
    row = {item["id"]: item for item in resp.json()["data"]}[parent_id]
    assert row["child_pending_elicitations_count"] == 0
    assert row["pending_approval_ids"] == []

    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [parent_id]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}  # type: ignore[index]
        assert items[parent_id]["child_pending_elicitations_count"] == 0
        assert items[parent_id]["pending_approval_ids"] == []


def test_child_pending_elicitations_survive_parent_runner_offline(
    app: FastAPI, stores, liveness_state: dict[str, SessionLiveness]
) -> None:
    """A parent whose runner is offline keeps its live child's pending count.

    ``_apply_liveness_to_items`` zeroes the parent's own count once its
    runner is gone, but the child's runner is a different tunnel — the
    child count must survive so a live sub-agent's parked prompt still
    lights the parent's pill.
    """
    conversation_store = stores[0]
    parent_id = _seed_session(stores, owner=ALICE, title="parent")
    assert conversation_store.set_runner_id(parent_id, "rnr_parent")
    conversation_store.set_pending_elicitation_count(parent_id, 2)
    _seed_child_with_pending(stores, parent_id, pending=1)
    liveness_state[parent_id] = SessionLiveness(runner_online=False, host_online=None)

    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [parent_id]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}  # type: ignore[index]
        assert items[parent_id]["pending_elicitations_count"] == 0
        assert items[parent_id]["child_pending_elicitations_count"] == 1


def test_child_pending_elicitations_clear_after_resolve(
    app: FastAPI, stores, fast_rescan: None
) -> None:
    """Clearing the child's pending count pushes a changed frame with 0.

    The resolve path decrements the persisted count; the next rescan must
    diff the parent row's child count so the pill clears without a poll.
    """
    conversation_store = stores[0]
    parent_id = _seed_session(stores, owner=ALICE, title="parent")
    child_id = _seed_child_with_pending(stores, parent_id, pending=1)

    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [parent_id]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}  # type: ignore[index]
        assert items[parent_id]["child_pending_elicitations_count"] == 1

        conversation_store.set_pending_elicitation_count(child_id, 0)
        changed = _recv_until(ws, {"changed"})
        changed_items = {item["id"]: item for item in changed["items"]}  # type: ignore[index]
        assert changed_items[parent_id]["child_pending_elicitations_count"] == 0


@pytest.mark.parametrize("state", ["passed", "unanswered"])
def test_offered_child_handoff_pushes_counts_without_a_raw_count_change(
    app, stores, fast_rescan, state
):
    parent_id = _seed_session(stores, owner=ALICE, title="parent")
    child_id = _seed_child_with_pending(stores, parent_id, pending=1)
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": "child-offer",
        "params": {
            "triage": {
                "offer_id": "offer",
                "root_session_id": parent_id,
                "mode": "answer",
                "state": "offered",
            }
        },
    }
    pending_elicitations.record_publish(child_id, event)
    pending_elicitations.record_publish(
        parent_id,
        {
            **event,
            "params": {**event["params"], "target_session_id": child_id},
        },
    )
    assert _list_row(app, parent_id)["pending_elicitations_count"] == 0
    assert _list_row(app, parent_id)["child_pending_elicitations_count"] == 0
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [parent_id]}))
        snapshot = _recv_until(ws, {"snapshot"})
        (item,) = snapshot["items"]
        assert item["pending_elicitations_count"] == item["child_pending_elicitations_count"] == 0
        changed_event = {
            **event,
            "params": {"triage": {**event["params"]["triage"], "state": state}},
        }
        pending_elicitations.record_publish(child_id, changed_event)
        pending_elicitations.record_publish(
            parent_id,
            {
                **changed_event,
                "params": {**changed_event["params"], "target_session_id": child_id},
            },
        )
        assert pending_elicitations.count_for(child_id) == 1
        assert pending_elicitations.count_for(parent_id) == 1
        changed = _recv_until(ws, {"changed"})
        (item,) = changed["items"]
        assert item["pending_elicitations_count"] == item["child_pending_elicitations_count"] == 1


def test_pending_elicitation_key_absent_with_nothing_pending(app: FastAPI, stores) -> None:
    """A row with no outstanding prompts carries no prompt key."""
    session_id = _seed_session(stores, owner=ALICE, title="quiet")

    assert _list_row(app, session_id).get("pending_elicitation_key") is None


def test_pending_elicitation_key_set_after_own_prompt(app: FastAPI, stores) -> None:
    """Recording an own prompt sets the key to a hash of its id."""
    session_id = _seed_session(stores, owner=ALICE, title="prompted")
    pending_elicitations.record_publish(
        session_id,
        {"type": "response.elicitation_request", "elicitation_id": "elic_1"},
    )

    assert _list_row(app, session_id)["pending_elicitation_key"] == "40deb586a95d9d1a"


def test_pending_elicitation_key_stable_across_unrelated_change(app: FastAPI, stores) -> None:
    """An unrelated title change leaves a still-pending prompt's key alone."""
    conversation_store = stores[0]
    session_id = _seed_session(stores, owner=ALICE, title="prompted")
    pending_elicitations.record_publish(
        session_id,
        {"type": "response.elicitation_request", "elicitation_id": "elic_1"},
    )
    before = _list_row(app, session_id)["pending_elicitation_key"]

    conversation_store.update_conversation_with_changes(session_id, title="renamed")

    assert _list_row(app, session_id)["pending_elicitation_key"] == before


def test_pending_elicitation_key_changes_across_prompt_cycles(app: FastAPI, stores) -> None:
    """Resolve then a fresh prompt yields a different key at the same count."""
    session_id = _seed_session(stores, owner=ALICE, title="cycles")
    pending_elicitations.record_publish(
        session_id,
        {"type": "response.elicitation_request", "elicitation_id": "elic_1"},
    )
    first = _list_row(app, session_id)["pending_elicitation_key"]

    pending_elicitations.resolve(session_id, "elic_1")
    pending_elicitations.record_publish(
        session_id,
        {"type": "response.elicitation_request", "elicitation_id": "elic_2"},
    )
    second = _list_row(app, session_id)["pending_elicitation_key"]

    assert first == "40deb586a95d9d1a"
    assert second == "00d5a66639eb7857"


def test_pending_approval_key_changes_when_a_request_reuses_an_id(app: FastAPI, stores):
    session_id = _seed_session(stores, owner=ALICE, title="cycles")
    keys = []
    for message in ("Approve the check?", "Approve the second check?"):
        pending_elicitations.record_publish(
            session_id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "same-id",
                "params": {"message": message},
            },
        )
        row = _list_row(app, session_id)
        assert row["pending_approval_ids"] == ["same-id"]
        keys.append(row["pending_elicitation_key"])
    assert keys[0] != keys[1]


def test_pending_elicitation_key_includes_live_child_prompt(app: FastAPI, stores) -> None:
    """A parked prompt on a live child sets the parent row's key."""
    parent_id = _seed_session(stores, owner=ALICE, title="parent")
    child_id = _seed_child_with_pending(stores, parent_id, pending=0)
    pending_elicitations.record_publish(
        child_id,
        {"type": "response.elicitation_request", "elicitation_id": "elic_child"},
    )

    row = _list_row(app, parent_id)
    assert row["pending_elicitation_key"] == "4f03a3a1b74e0f0d"
    assert row["pending_approval_ids"] == ["elic_child"]


def test_pending_attention_filters_private_and_parent_owned_child_cards(app: FastAPI, stores):
    parent_id = _seed_session(stores, owner=ALICE, title="parent")
    child_id = _seed_child_with_pending(stores, parent_id, pending=0)
    store = stores[0]
    store.set_pending_elicitation_count(parent_id, 1)
    store.set_pending_elicitation_count(child_id, 1)
    unknown = _list_row(app, parent_id)
    assert not unknown.get("pending_elicitation_key")
    assert unknown["pending_approval_ids"] == []

    def publish(eid: str, **params):
        pending_elicitations.record_publish(
            child_id,
            {"type": "response.elicitation_request", "elicitation_id": eid, "params": params},
        )

    publish("private", async_kind="question")
    publish("offered", triage={"state": "offered"})
    quiet = _list_row(app, parent_id)
    assert not quiet.get("pending_elicitation_key")
    assert quiet["pending_approval_ids"] == []

    publish("first")
    first = _list_row(app, parent_id)
    assert first["pending_approval_ids"] == ["first"]
    assert first["pending_elicitation_key"]
    pending_elicitations.resolve(child_id, "first")
    publish("offered", triage={"state": "passed"})
    second = _list_row(app, parent_id)
    assert second["pending_approval_ids"] == ["offered"]
    assert second["pending_elicitation_key"] != first["pending_elicitation_key"]


def test_background_shell_count_flows_through_updates_stream(
    app: FastAPI,
    stores,
    fast_rescan: None,
) -> None:
    """A B-only row updates even while its foreground status stays idle."""
    session_id = _seed_session(stores, owner=ALICE, title="background shell")
    sessions_routes._session_status_cache[session_id] = "idle"
    sessions_routes._session_background_task_count_cache[session_id] = 1
    try:
        with TestClient(app).websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as ws:
            ws.send_text(json.dumps({"type": "watch", "session_ids": [session_id]}))
            snapshot = _recv_until(ws, {"snapshot"})
            item = next(item for item in snapshot["items"] if item["id"] == session_id)  # type: ignore[index]
            assert item["status"] == "idle"
            assert item["foreground_status"] == "idle"
            assert item["background_activity_count"] == 1

            # The status-file poller emits this authoritative zero when Claude's
            # raw state changes from ``shell`` to ``idle``.
            sessions_routes._publish_status(session_id, "idle", background_task_count=0)
            changed = _recv_until(ws, {"changed"})
            item = next(item for item in changed["items"] if item["id"] == session_id)  # type: ignore[index]
            assert item["status"] == "idle"
            assert item["background_activity_count"] == 0
    finally:
        sessions_routes._session_status_cache.pop(session_id, None)
        sessions_routes._session_background_task_count_cache.pop(session_id, None)


def test_runner_offline_pushes_changed_frame(
    app: FastAPI, stores, liveness_state: dict[str, SessionLiveness], fast_rescan: None
) -> None:
    """Flipping a watched session's runner to offline (host still up) pushes
    a ``changed`` frame carrying ``runner_online: false`` and
    ``host_online: true`` — this is the runner-down-but-host-alive state the
    open view uses, and it lets the client retire its /health poll."""
    s1 = _seed_session(stores, owner=ALICE, title="live")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        snapshot = _recv_until(ws, {"snapshot"})
        assert snapshot["items"][0]["runner_online"] is True  # type: ignore[index]
        # Runner goes offline but the host stays alive; the next rescan must
        # diff both fields and push them. A broken fold (a field missing or
        # not diffed) would yield only heartbeats and hang this wait.
        liveness_state[s1] = SessionLiveness(runner_online=False, host_online=True)
        changed = _recv_until(ws, {"changed"})
        items = {item["id"]: item for item in changed["items"]}  # type: ignore[index]
        # Strict runner_online flipped to False while host_online reports the
        # host is still reachable — exactly the pair that distinguishes "wake
        # the runner with a message" from "host offline, must reconnect".
        assert items[s1]["runner_online"] is False
        assert items[s1]["host_online"] is True


def test_list_sessions_omits_liveness_fields(
    app: FastAPI, stores, liveness_state: dict[str, SessionLiveness]
) -> None:
    """``GET /v1/sessions`` does NOT compute per-item liveness.

    The list deliberately skips ``runner_online`` / ``host_online``: no
    list consumer reads them (the sidebar no longer surfaces connection
    state), and the open-session view sources liveness from the
    single-session snapshot, the WS updates stream, and the ``/health``
    poll. Skipping it here drops the session-connectivity and hosts-table
    queries from every list call. The updates stream still carries the
    fields (see the changed-frame tests). Even with a liveness state set
    for the session, the list must not surface it."""
    s1 = _seed_session(stores, owner=ALICE, title="live")
    liveness_state[s1] = SessionLiveness(runner_online=False, host_online=True)

    resp = TestClient(app).get("/v1/sessions", headers={"X-Forwarded-Email": ALICE})

    assert resp.status_code == 200
    items = {item["id"]: item for item in resp.json()["data"]}
    # The list uses exclude_none; both keys are absent because the list
    # never computes liveness. Re-adding the lookup here would reintroduce
    # the per-list connectivity + hosts queries this change removed.
    assert "runner_online" not in items[s1]
    assert "host_online" not in items[s1]


def test_title_change_pushes_changed_frame(app: FastAPI, stores, fast_rescan: None) -> None:
    """Mutating a watched session's persisted title makes the server push
    a ``changed`` frame carrying the new value."""
    conversation_store = stores[0]
    s1 = _seed_session(stores, owner=ALICE, title="before")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        # Mutate persisted state from the test thread; the handler's next
        # rescan must observe it and diff it against the snapshot baseline.
        conversation_store.update_conversation(s1, title="after")
        changed = _recv_until(ws, {"changed"})
        items = {item["id"]: item for item in changed["items"]}  # type: ignore[index]
        # The changed frame carries the new title — proves the diff fired
        # on the real field change, not a spurious or stale value.
        assert items[s1]["title"] == "after"


def test_share_change_pushes_owner_shared_flag(app: FastAPI, stores, fast_rescan: None) -> None:
    """Granting and revoking another user reaches the owner's watched row on rescan,
    with no other change to the session."""
    permission_store = stores[2]
    s1 = _seed_session(stores, owner=ALICE, title="mine")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        snapshot = _recv_until(ws, {"snapshot"})
        assert snapshot["items"][0]["shared_with_others"] is False  # type: ignore[index]
        permission_store.ensure_user(BOB)
        permission_store.grant(BOB, s1, LEVEL_READ)
        changed = _recv_until(ws, {"changed"})
        assert changed["items"][0]["shared_with_others"] is True  # type: ignore[index]
        permission_store.revoke(BOB, s1)
        changed = _recv_until(ws, {"changed"})
        assert changed["items"][0]["shared_with_others"] is False  # type: ignore[index]


def test_cleared_field_pushes_explicit_null(app: FastAPI, stores, fast_rescan: None) -> None:
    """Clearing a previously-set nullable field (a runner unbind nulling
    ``runner_id``) pushes a ``changed`` frame that carries the key as an
    explicit ``null``.

    The stream dumps full rows (NOT ``exclude_none``) precisely so a
    non-null → null transition arrives as an explicit ``null`` the client can
    overlay-clear, rather than a dropped key that would leave the stale value.
    If the stream regressed to ``exclude_none``, ``runner_id`` would be absent
    from the frame and this test's ``in`` assertion fails.
    """
    conversation_store = stores[0]
    s1 = _seed_session(stores, owner=ALICE, title="bound")
    # Bind a runner first so the snapshot baseline carries runner_id; the
    # clear below is then a genuine non-null → null transition.
    assert conversation_store.set_runner_id(s1, "rnr_test") is True
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        snapshot = _recv_until(ws, {"snapshot"})
        # Baseline carries the bound runner — the value the clear must reverse.
        assert snapshot["items"][0]["runner_id"] == "rnr_test"  # type: ignore[index]
        conversation_store.clear_runner_id(s1)
        changed = _recv_until(ws, {"changed"})
        item = {i["id"]: i for i in changed["items"]}[s1]  # type: ignore[index]
        # The key is present AND explicitly null. Presence proves the stream
        # dumps full rows (exclude_none would omit it); the None value proves
        # the client can overlay-clear the stale runner_id.
        assert "runner_id" in item
        assert item["runner_id"] is None


def test_harness_override_is_streamed_and_cleared(app: FastAPI, stores, fast_rescan: None) -> None:
    """Harness grouping follows streamed overrides and clears an unknown harness."""
    conversation_store = stores[0]
    session_id = _seed_session(stores, owner=ALICE, title="custom agent")
    conversation_store.update_conversation(session_id, harness_override="pi")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates",
        headers={"X-Forwarded-Email": ALICE, "X-Omnigent-Permission-Tiers": "1"},
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [session_id]}))
        snapshot = _recv_until(ws, {"snapshot"})
        assert snapshot["items"][0]["harness"] == "pi"
        conversation_store.update_conversation(session_id, _unset_harness_override=True)
        changed = _recv_until(ws, {"changed"})
        item = {item["id"]: item for item in changed["items"]}[session_id]
        # The seeded agent has no bundle, so its default harness is unknown.
        assert "harness" in item
        assert item["harness"] is None


def test_no_change_emits_no_changed_frame(app: FastAPI, stores, fast_rescan: None) -> None:
    """An idle watched session produces no ``changed`` frames — only
    heartbeats — so a static list generates no diff traffic."""
    s1 = _seed_session(stores, owner=ALICE, title="static")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        # Several rescans elapse (interval 0.05 s); none should diff since
        # nothing changed. Any "changed"/"removed" here means the differ
        # is emitting on unchanged state.
        for _ in range(5):
            frame = json.loads(ws.receive_text())
            assert frame["type"] == "heartbeat", (
                f"expected only heartbeats for an unchanged session, got {frame['type']}"
            )


def test_delete_pushes_removed_frame(app: FastAPI, stores, fast_rescan: None) -> None:
    """Deleting a watched session makes the server push a ``removed``
    frame for its id (the row no longer resolves)."""
    permission_store = stores[2]
    s1 = _seed_session(stores, owner=ALICE, title="doomed")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        # Drop access so the next rescan can no longer resolve the id for
        # this user — the list-stream's definition of "removed".
        permission_store.revoke(ALICE, s1)
        removed = _recv_until(ws, {"removed"})
        # The removed frame names exactly the now-inaccessible id.
        assert removed["ids"] == [s1]


def test_other_users_session_is_not_visible(app: FastAPI, stores, fast_rescan: None) -> None:
    """Bob watching Alice's session never receives it — neither in the
    snapshot nor in any later frame (cross-user isolation, W-series)."""
    s_alice = _seed_session(stores, owner=ALICE, title="alice-only")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": BOB}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s_alice]}))
        snapshot = _recv_until(ws, {"snapshot"})
        # Bob has no grant on Alice's session → the snapshot omits it.
        assert snapshot["items"] == []
        # And it must not leak via a later changed frame when Alice mutates
        # her own session.
        stores[0].update_conversation(s_alice, title="changed-by-alice")
        for _ in range(5):
            frame = json.loads(ws.receive_text())
            assert frame["type"] == "heartbeat", (
                f"Bob received a {frame['type']} frame for a session he "
                f"cannot access — cross-user leak"
            )


def test_unauthenticated_connection_is_rejected(stores) -> None:
    """With permissions enabled, a socket whose handshake yields no
    identity is closed at the handshake (policy violation) before any
    session data is read."""
    conversation_store, agent_store, permission_store = stores
    app = FastAPI()
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            auth_provider=_NoIdentityAuthProvider(),  # type: ignore[arg-type]
            permission_store=permission_store,
        ),
        prefix="/v1",
    )
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with TestClient(app).websocket_connect("/v1/sessions/updates"):
            pass
    # 1008 = WS_1008_POLICY_VIOLATION — the auth gate fired before accept.
    assert exc_info.value.code == 1008


def test_watch_set_truncated_at_cap(
    app: FastAPI,
    stores,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A watch-set larger than the cap is truncated to the cap, and the
    drop is logged. Ids past the cap never appear in the snapshot — they
    fall back to the client's list poll, so the server must surface the
    truncation rather than silently shrinking the set."""
    # Shrink the cap to 2 so three seeded sessions exceed it without
    # seeding the production 500.
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_MAX_WATCHED", 2)
    s1 = _seed_session(stores, owner=ALICE, title="one")
    s2 = _seed_session(stores, owner=ALICE, title="two")
    s3 = _seed_session(stores, owner=ALICE, title="three")
    with caplog.at_level(logging.WARNING, logger="omnigent.server.routes.sessions"):
        with TestClient(app).websocket_connect(
            "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
        ) as ws:
            # Send all three in order; the reader keeps the first two
            # (preserving order) and drops the third.
            ws.send_text(json.dumps({"type": "watch", "session_ids": [s1, s2, s3]}))
            snapshot = _recv_until(ws, {"snapshot"})
            ids = {item["id"] for item in snapshot["items"]}  # type: ignore[index]
            # Exactly the first two watched ids resolve; the third was
            # truncated before the snapshot fetch ever saw it. A regression
            # that dropped the cap would let all three through here.
            assert ids == {s1, s2}
            assert len(snapshot["items"]) == 2  # type: ignore[arg-type]
    # The truncation is logged with the distinct-id count so an oversized
    # watch-set is diagnosable. Absence here means the drop went silent.
    assert any("watch-set truncated" in record.getMessage() for record in caplog.records), (
        "expected a watch-set-truncation warning, got none"
    )


def test_transient_store_error_does_not_kill_stream(
    app: FastAPI,
    stores,
    fast_rescan: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store read that raises during one rescan tick is logged and
    skipped — the stream stays open and a later real change still pushes a
    ``changed`` frame. Without the ticker's guard, the raised exception
    would tear the connection down and force a reconnect + re-snapshot."""
    conversation_store = stores[0]
    s1 = _seed_session(stores, owner=ALICE, title="before")
    real_get = conversation_store.get_conversations
    calls = {"n": 0}

    def flaky_get(ids: list[str]) -> dict[str, object]:
        """Succeed on the connect snapshot, fail the first rescan tick,
        then recover — a transient blip, not a permanent outage."""
        calls["n"] += 1
        # Call 1 is the snapshot (must succeed so the client gets a
        # baseline). Call 2 is the first ticker rescan — fail it.
        if calls["n"] == 2:
            raise RuntimeError("transient store blip")
        return real_get(ids)

    monkeypatch.setattr(conversation_store, "get_conversations", flaky_get)
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        # Mutate after the failing tick is guaranteed to occur (call 2);
        # a later successful tick must observe it. If the failed tick had
        # killed the ticker, the connection would close and _recv_until
        # would raise WebSocketDisconnect instead of returning a frame.
        conversation_store.update_conversation(s1, title="after")
        changed = _recv_until(ws, {"changed"})
        items = {item["id"]: item for item in changed["items"]}  # type: ignore[index]
        assert items[s1]["title"] == "after"
    # >= 3 proves at least one rescan ran after the injected failure
    # (call 1 = snapshot, call 2 = failed tick, call 3+ = recovered ticks).
    assert calls["n"] >= 3, (
        f"expected the ticker to keep rescanning after a failed tick, "
        f"but get_conversations was called only {calls['n']} time(s)"
    )


def test_session_added_event_pushes_unwatched_session(
    app: FastAPI, stores, fast_rescan: None
) -> None:
    """A ``session_added`` discovery event pushes a session the client isn't
    watching — the path that lets a session created elsewhere (another tab /
    CLI) enter the sidebar without a list poll.

    The client can never put an unknown session in its watch-set, so the
    interval diff can't surface it; the server reacts to the create/grant
    event instead. The pushed frame carries the real persisted row (fetched,
    not echoed from the event), which is what the client reconciles into the
    list. ``fast_rescan`` shrinks the heartbeat cadence so that if the push
    regressed, ``_recv_until`` exhausts its frame budget on heartbeats and
    fails fast instead of blocking on the 30 s production heartbeat.
    """
    s1 = _seed_session(stores, owner=ALICE, title="watched")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        # A brand-new session is created for Alice elsewhere and announced on
        # her discovery channel — it is NOT in the watch-set above.
        s2 = _seed_session(stores, owner=ALICE, title="brand new")
        sessions_routes.user_session_stream.publish(
            ALICE, {"type": "session_added", "session_id": s2}
        )
        changed = _recv_until(ws, {"changed"})
        items = {item["id"]: item for item in changed["items"]}  # type: ignore[index]
        # The unwatched new session is pushed, carrying its persisted title —
        # proving the server fetched the real row, not echoed the event.
        assert s2 in items
        assert items[s2]["title"] == "brand new"


def test_session_added_for_inaccessible_session_is_not_pushed(
    app: FastAPI, stores, fast_rescan: None
) -> None:
    """A discovery announcement for a session the user can't access is dropped.

    The per-id access check in the push path is the cross-user safety net: even
    if a ``session_added`` for Bob's session landed on Alice's channel (e.g. a
    future mis-keyed publish), Alice must never be pushed a session she has no
    grant on. A regression that skipped the access check would leak Bob's row
    into Alice's stream as a ``changed`` frame.
    """
    s1 = _seed_session(stores, owner=ALICE, title="alice")
    bob_session = _seed_session(stores, owner=BOB, title="bob only")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        # Announce Bob's session on Alice's channel; the access check must drop it.
        sessions_routes.user_session_stream.publish(
            ALICE, {"type": "session_added", "session_id": bob_session}
        )
        # Alice's watched session is static, so every frame must be a heartbeat;
        # a ``changed`` here (carrying bob_session) would be a cross-user leak.
        for _ in range(5):
            frame = json.loads(ws.receive_text())
            assert frame["type"] == "heartbeat", (
                f"expected only heartbeats, got {frame['type']} "
                f"(a changed frame would mean Bob's session leaked to Alice)"
            )


def test_session_added_for_watched_session_pushes_access_changed(
    app: FastAPI, stores, fast_rescan: None
) -> None:
    """A share of a session the client already watches pushes ``access_changed``.

    Bob has Alice's session open (so it is watched) through read access, and
    Alice then shares it with him directly at the same level. His row is
    unchanged, so the interval diff emits nothing; without ``access_changed``
    his Shared list would not learn the session now belongs there.
    """
    shared = _seed_session(stores, owner=ALICE, title="alice")
    permission_store = stores[2]
    permission_store.ensure_user(BOB)
    permission_store.grant(BOB, shared, LEVEL_READ)
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": BOB}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [shared]}))
        _recv_until(ws, {"snapshot"})
        sessions_routes.user_session_stream.publish(
            BOB, {"type": "session_added", "session_id": shared}
        )
        frame = _recv_until(ws, {"access_changed", "changed"})
        assert frame == {"type": "access_changed", "ids": [shared]}


def test_pin_label_collapses_to_canonical_key_on_the_wire(
    app: FastAPI, stores, fast_rescan: None
) -> None:
    """Pins are stored per-user (``omnigent.pinned.<user>``), but the watch
    stream collapses the caller's own pin key to the canonical
    ``omnigent.pinned`` and never emits another user's per-user key. Exercised
    via the normal rescan-diff path: pinning a watched session out of band
    surfaces on the next ``changed`` frame (``fast_rescan`` shrinks the tick).
    """
    from omnigent.stores.conversation_store import pinned_label_key

    conversation_store, _agent_store, _permission_store = stores
    s1 = _seed_session(stores, owner=ALICE, title="watched")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        # Pin s1 under Alice's per-user key (as PATCH does), plus a foreign pin
        # under Bob's key that must NOT leak to Alice.
        conversation_store.set_labels(
            s1,
            {
                pinned_label_key(ALICE): "1721760000000",
                pinned_label_key(BOB): "1700000000000",
            },
        )
        changed = _recv_until(ws, {"changed"})
        items = {item["id"]: item for item in changed["items"]}  # type: ignore[index]
        assert s1 in items
        labels = items[s1]["labels"]
        # Alice's pin surfaces as the canonical bare key…
        assert labels.get("omnigent.pinned") == "1721760000000"
        # …and neither per-user key (hers or Bob's) leaks onto the wire.
        assert pinned_label_key(ALICE) not in labels
        assert pinned_label_key(BOB) not in labels


# ── comments fingerprint ──────────────────────────────────────────────


# One second in microseconds — comments_updated_at is epoch-µs.
_US = 1_000_000


@pytest.fixture
def comment_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Deterministic write clock for comment rows.

    Patches the ``now_epoch_us`` reference the comment store uses for
    all comment timestamps (``created_at`` derives from the same read)
    so consecutive comment writes get distinct, controlled values.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: Mutable ``{"now": <epoch seconds>}`` dict; assign
        ``clock["now"]`` to move time forward.
    """
    state = {"now": 1_000}
    monkeypatch.setattr(
        "omnigent.stores.comment_store.sqlalchemy_store.now_epoch_us",
        lambda: state["now"] * _US,
    )
    return state


def test_comment_add_pushes_changed_frame(
    app: FastAPI,
    stores,
    comment_store: SqlAlchemyCommentStore,
    comment_clock: dict[str, int],
    fast_rescan: None,
) -> None:
    """Adding a comment to a watched session pushes a ``changed`` frame.

    This is the freshness path the CommentsPanel relies on: another
    user's POST /comments must surface on this stream so the web app
    can invalidate its cached comment list without polling.
    """
    s1 = _seed_session(stores, owner=ALICE, title="commented")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}
        # Baseline: no comments yet. The stream dumps full rows, so the
        # fingerprint fields must be present (count 0 / explicit null).
        assert items[s1]["comments_count"] == 0
        assert items[s1]["comments_updated_at"] is None

        comment_store.add(
            conversation_id=s1,
            path="src/app.py",
            body="needs a null check",
            start_index=0,
            end_index=10,
        )
        changed = _recv_until(ws, {"changed"})
        changed_items = {item["id"]: item for item in changed["items"]}
        # The add must move both fingerprint fields; a frame without them
        # means the WS builder isn't reading the comment store.
        assert changed_items[s1]["comments_count"] == 1
        assert changed_items[s1]["comments_updated_at"] == 1_000 * _US


def test_reported_pull_request_reaches_the_session_list_and_stream(
    app: FastAPI, stores, db_uri: str, fast_rescan: None
) -> None:
    """A PR the host reports reaches the sidebar through the list and the stream's diff.

    The sidebar tooltip and canvas cards read the session's first PR from
    its list item instead of asking the runner, so they keep showing it
    while the host is offline.
    """
    from omnigent.stores.session_pull_request_store import (
        FetchedState,
        PullRequestReport,
        SessionPullRequestStore,
    )

    url = "https://github.com/example/one/pull/42"
    s1 = _seed_session(stores, owner=ALICE, title="opened a PR")
    pull_requests = SessionPullRequestStore(db_uri)
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        snapshot = _recv_until(ws, {"snapshot"})
        assert snapshot["items"][0]["pull_request"] is None

        report = PullRequestReport(
            url=url,
            provider="github",
            host="github.com",
            repository="example/one",
            number=42,
            relationship="created",
            first_seen_at=1.0,
            last_seen_at=1.0,
        )
        pull_requests.apply_report(s1, [report])
        pull_requests.apply_report(
            s1,
            [report],
            fetched=FetchedState(
                url=url, number=42, state="MERGED", is_draft=False, title="Ship it"
            ),
            requested_at=2.0,
            complete=True,
        )
        # A rescan may land between the two writes; wait for the fetched state.
        for _ in range(5):
            changed = _recv_until(ws, {"changed"})
            if changed["items"][0]["pull_request"]["state"] is not None:
                break
        assert changed["items"][0]["pull_request"] == {
            "url": url,
            "provider": "github",
            "provider_display": {
                "id": "github",
                "display_name": "GitHub",
                "request_name": "pull request",
                "number_prefix": "#",
            },
            "repository": "example/one",
            "number": 42,
            "title": "Ship it",
            "state": "MERGED",
            "is_draft": False,
            "state_checked_at": 2.0,
        }
        assert changed["items"][0]["pull_requests_synced"] is True
    listed = TestClient(app).get("/v1/sessions", headers={"X-Forwarded-Email": ALICE})
    [item] = [item for item in listed.json()["data"] if item["id"] == s1]
    assert item["pull_request"] == changed["items"][0]["pull_request"]


def test_runner_reported_pull_requests_are_stored_without_a_read(
    app: FastAPI, stores, db_uri: str
) -> None:
    """A PR the runner reports during a turn is listed even if nobody opened the session."""
    url = "https://github.com/example/one/pull/42"
    sid = _seed_session(stores, owner=ALICE, title="opened a PR")
    client = TestClient(app)
    headers = {"X-Forwarded-Email": ALICE}
    event = {
        "type": "external_pull_requests",
        "data": {
            "prs": [
                {
                    "url": url,
                    "provider": "github",
                    "host": "github.com",
                    "repository": "example/one",
                    "number": 42,
                    "relationship": "created",
                    "first_seen_at": 1.0,
                    "last_seen_at": 1.0,
                    "title": "Ship it",
                }
            ]
        },
    }
    # A replay after a lost acknowledgement changes nothing.
    for _ in range(2):
        response = client.post(f"/v1/sessions/{sid}/events", json=event, headers=headers)
        assert response.status_code == 202, response.text
    stored = client.get(f"/v1/sessions/{sid}/pull-requests", headers=headers).json()
    assert [(pr["url"], pr["title"]) for pr in stored["data"]] == [(url, "Ship it")]
    [item] = [
        item
        for item in client.get("/v1/sessions", headers=headers).json()["data"]
        if item["id"] == sid
    ]
    # Reports are not the host's whole list, so the session isn't synced yet.
    assert (item["pull_request"]["url"], item["pull_requests_synced"]) == (url, False)

    unlinked = client.delete(
        f"/v1/sessions/{sid}/pull-requests", params={"url": url}, headers=headers
    )
    assert unlinked.status_code == 200, unlinked.text
    client.post(f"/v1/sessions/{sid}/events", json=event, headers=headers)
    assert client.get(f"/v1/sessions/{sid}/pull-requests", headers=headers).json()["data"] == []


def test_pull_requests_a_side_chat_reports_are_linked_to_its_editable_sources(
    app: FastAPI, stores, db_uri: str
) -> None:
    """A nested side chat's PR reaches each source it forked from, not one it only views."""
    from omnigent.stores.conversation_store import (
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    conversation_store, _, permission_store = stores
    root = _seed_session(stores, owner=ALICE, title="main chat")
    permission_store.grant(BOB, root, LEVEL_READ)

    def side_chat(source_id: str, owner: str) -> str:
        child = conversation_store.create_conversation(
            title="side chat",
            agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source_id},
        )
        permission_store.ensure_user(owner)
        permission_store.grant(owner, child.id, LEVEL_OWNER)
        return child.id

    side = side_chat(root, ALICE)
    nested = side_chat(side, ALICE)
    viewer_side = side_chat(root, BOB)

    def report(session_id: str, user: str, number: int) -> str:
        url = f"https://github.com/example/one/pull/{number}"
        entry = {
            "url": url,
            "provider": "github",
            "host": "github.com",
            "repository": "example/one",
            "number": number,
            "relationship": "created",
            "first_seen_at": 1.0,
            "last_seen_at": 1.0,
        }
        response = TestClient(app).post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_pull_requests", "data": {"prs": [entry]}},
            headers={"X-Forwarded-Email": user},
        )
        assert response.status_code == 202, response.text
        return url

    def linked(session_id: str, user: str) -> list[str]:
        response = TestClient(app).get(
            f"/v1/sessions/{session_id}/pull-requests", headers={"X-Forwarded-Email": user}
        )
        return [pr["url"] for pr in response.json()["data"]]

    opened = report(nested, ALICE, 7)
    viewer_opened = report(viewer_side, BOB, 8)

    assert linked(nested, ALICE) == [opened]
    assert linked(side, ALICE) == [opened]
    assert linked(root, ALICE) == [opened]
    assert linked(viewer_side, BOB) == [viewer_opened]


def test_listed_sessions_that_need_it_are_refreshed_in_the_background(
    stores, liveness_state, comment_store, db_uri: str
) -> None:
    """Never-imported sessions and stale open PRs are refreshed; fresh ones are not."""
    import time

    from omnigent.server.session_pull_requests import PullRequestRefresher
    from omnigent.stores.session_pull_request_store import (
        FetchedState,
        PullRequestReport,
        SessionPullRequestStore,
    )

    class _Spy(PullRequestRefresher):
        def __init__(self) -> None:
            super().__init__()
            self.requested: list[str] = []

        def request(self, session_id: str) -> None:
            self.requested.append(session_id)

    conversation_store, agent_store, permission_store = stores
    spy = _Spy()
    app = FastAPI()
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=permission_store,
            comment_store=comment_store,
            pull_request_refresher=spy,
        ),
        prefix="/v1",
    )
    never_imported, fresh, stale = (
        _seed_session(stores, owner=ALICE, title=title) for title in ("new", "fresh", "stale")
    )
    url = "https://github.com/example/one/pull/42"
    report = PullRequestReport(
        url=url,
        provider="github",
        host="github.com",
        repository="example/one",
        number=42,
        relationship="created",
        first_seen_at=1.0,
        last_seen_at=1.0,
    )
    pull_requests = SessionPullRequestStore(db_uri)
    for sid, checked_at in ((fresh, time.time()), (stale, time.time() - 600)):
        pull_requests.apply_report(
            sid,
            [report],
            fetched=FetchedState(url=url, number=42, state="OPEN", is_draft=False),
            requested_at=checked_at,
            complete=True,
        )

    listed = TestClient(app).get("/v1/sessions", headers={"X-Forwarded-Email": ALICE})
    items = {item["id"]: item for item in listed.json()["data"]}
    assert items[never_imported]["pull_requests_synced"] is False
    assert items[fresh]["pull_requests_synced"] is True
    assert sorted(spy.requested) == sorted([never_imported, stale])


def test_comment_status_change_pushes_changed_frame(
    app: FastAPI,
    stores,
    comment_store: SqlAlchemyCommentStore,
    comment_clock: dict[str, int],
    fast_rescan: None,
) -> None:
    """Marking a comment addressed pushes a ``changed`` frame.

    This is the agent flow: ``update_comment`` (status draft →
    addressed) changes no row count, so the ``updated_at`` bump is the
    only signal — if it didn't move, other viewers would keep showing
    the comment as open.
    """
    s1 = _seed_session(stores, owner=ALICE, title="addressed")
    comment = comment_store.add(
        conversation_id=s1,
        path="src/app.py",
        body="fix me",
        start_index=0,
        end_index=6,
    )
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}
        assert items[s1]["comments_count"] == 1
        assert items[s1]["comments_updated_at"] == 1_000 * _US

        comment_clock["now"] = 2_000
        comment_store.update_comment(comment.id, s1, status="addressed")
        changed = _recv_until(ws, {"changed"})
        changed_items = {item["id"]: item for item in changed["items"]}
        # Count is unchanged — the moved timestamp alone must trigger the
        # frame. A stale creation-time value here means update_comment didn't bump
        # updated_at and in-place edits are invisible to clients.
        assert changed_items[s1]["comments_count"] == 1
        assert changed_items[s1]["comments_updated_at"] == 2_000 * _US


def test_comment_delete_of_older_comment_pushes_changed_frame(
    app: FastAPI,
    stores,
    comment_store: SqlAlchemyCommentStore,
    comment_clock: dict[str, int],
    fast_rescan: None,
) -> None:
    """Deleting a non-newest comment pushes a ``changed`` frame.

    The deleted row is not the most recently updated one, so
    ``max(updated_at)`` is unchanged — the count drop is the only
    signal. This is the case that justifies ``comments_count``.
    """
    s1 = _seed_session(stores, owner=ALICE, title="deleted")
    older = comment_store.add(
        conversation_id=s1, path="a.py", body="old", start_index=0, end_index=3
    )
    comment_clock["now"] = 2_000
    comment_store.add(conversation_id=s1, path="a.py", body="new", start_index=4, end_index=7)
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        snapshot = _recv_until(ws, {"snapshot"})
        items = {item["id"]: item for item in snapshot["items"]}
        assert items[s1]["comments_count"] == 2
        assert items[s1]["comments_updated_at"] == 2_000 * _US

        comment_store.delete(older.id, s1)
        changed = _recv_until(ws, {"changed"})
        changed_items = {item["id"]: item for item in changed["items"]}
        # The timestamp must NOT move (the surviving comment is the
        # newest) — count 2 → 1 is what fires the frame. If this hangs
        # at _recv_until, deletes of older comments are invisible.
        assert changed_items[s1]["comments_count"] == 1
        assert changed_items[s1]["comments_updated_at"] == 2_000 * _US


def test_daily_cost_recorded_for_owned_session_without_a_policy(app: FastAPI, stores) -> None:
    """Per-user daily cost is recorded even when the session has no policy.

    The policy gate that previously suppressed the ``user_daily_cost`` write on
    no-policy sessions has been removed, so the daily rollup accrues for any
    owned session that records spend. Here the owned session has no guardrails/policy,
    yet posting cumulative spend must still land in the owner's daily rollup. A
    regression that re-added the gate would leave ``get_daily_cost`` at 0.0.
    """
    conversation_store = stores[0]
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    sid = _seed_session(stores, owner=ALICE, title="no-policy session")
    resp = TestClient(app).post(
        f"/v1/sessions/{sid}/events",
        json={"type": "external_session_usage", "data": {"cumulative_cost_usd": 0.5}},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert resp.status_code == 202, resp.text
    # Recorded under the owner despite no policy on the session — proves the
    # write is no longer policy-gated.
    assert conversation_store.get_daily_cost(ALICE, today) == pytest.approx(0.5)


def test_daily_cost_tracks_display_cost_not_policy_cost(app: FastAPI, stores) -> None:
    """The daily rollup follows ``total_cost_usd`` (S), not ``policy_cost_usd``.

    claude-native posts the statusLine total ``S`` as ``cumulative_cost_usd``
    (display) and a higher ``max(S, C)`` as ``policy_cost_usd`` (the real-time
    gate value, inflated mid-turn by in-flight sub-agent spend). The per-user
    daily report must reflect real spend, so its delta comes from
    ``total_cost_usd`` = ``S``. A regression that fed ``policy_cost_usd`` into
    the rollup would over-report the daily total by the gate's mid-turn lead.
    """
    conversation_store = stores[0]
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    sid = _seed_session(stores, owner=ALICE, title="cost split session")
    resp = TestClient(app).post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "external_session_usage",
            # Display S = 0.20; enforcement value 0.90 leads it (sub-agent mid-run).
            "data": {"cumulative_cost_usd": 0.20, "policy_cost_usd": 0.90},
        },
        headers={"X-Forwarded-Email": ALICE},
    )
    assert resp.status_code == 202, resp.text
    # Daily = S (0.20), NOT the 0.90 enforcement figure. A value of 0.90 would
    # mean the rollup tracked policy_cost_usd and inherited the gate's
    # mid-turn inflation — the daily over-report this split prevents.
    assert conversation_store.get_daily_cost(ALICE, today) == pytest.approx(0.20)


def test_daily_cost_attributed_via_root_for_sub_agent_without_owner_grant(
    app: FastAPI, stores
) -> None:
    """Sub-agent spend is attributed to the root session's owner.

    Relay / SDK sub-agents are spawned by the internal runner (no user
    context in the POST), so their conversations never receive an owner
    permission grant.  Previously ``_record_daily_cost`` called
    ``get_session_owner(child.id)``, got ``None``, and silently dropped the
    cost from the daily rollup — the per-user daily budget never saw it.

    The fix: fall back to ``get_session_owner(root_conversation_id)`` when
    the direct lookup misses.  This test creates a parent (owned) + a child
    conversation (no grant, but ``root_conversation_id`` → parent), posts
    cumulative spend on the child, and asserts the owner's daily total rises.
    """
    conversation_store, _agent_store, _permission_store = stores
    today = datetime.now(UTC).strftime("%Y-%m-%d")

    # Parent session — owned by Alice.
    parent_id = _seed_session(stores, owner=ALICE, title="parent session")

    # Child conversation — simulates a relay sub-agent: no permission grant.
    # Passing parent_conversation_id causes create_conversation to inherit
    # root_conversation_id from the parent automatically.
    child = conversation_store.create_conversation(
        title="sub-agent",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        parent_conversation_id=parent_id,
    )
    # Sanity: child has no owner grant (the gap being fixed).
    assert conversation_store.get_session_owner(child.id) is None

    # Post cumulative cost on the child — no auth header (internal runner path).
    resp = TestClient(app).post(
        f"/v1/sessions/{child.id}/events",
        json={"type": "external_session_usage", "data": {"cumulative_cost_usd": 0.75}},
    )
    assert resp.status_code == 202, resp.text

    # Sub-agent spend must appear in Alice's daily rollup via the root fallback.
    assert conversation_store.get_daily_cost(ALICE, today) == pytest.approx(0.75)


def test_projects_changed_event_forwards_to_client(
    app: FastAPI, stores, fast_rescan: None
) -> None:
    """A ``projects_changed`` discovery event reaches the connected client.

    Project rows aren't sessions, so the watch-set diff can never surface a
    project create/rename/delete made in another client; the stream must
    forward the discovery event as its own frame for the client to refresh its
    projects cache. A regression here leaves other open clients (another tab,
    the mobile app) showing a stale folder name until a full reload.
    ``fast_rescan`` shrinks the heartbeat cadence so a dropped forward fails
    fast on exhausted heartbeats instead of blocking.
    """
    s1 = _seed_session(stores, owner=ALICE, title="watched")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        # A project mutation elsewhere announces on Alice's discovery channel.
        sessions_routes.user_session_stream.publish(ALICE, {"type": "projects_changed"})
        frame = _recv_until(ws, {"projects_changed"})
        assert frame["type"] == "projects_changed"


def test_system_status_changed_event_forwards_to_client(
    app: FastAPI, stores, fast_rescan: None
) -> None:
    """A ``system_status_changed`` nudge reaches the connected client.

    The hub announces workspace-wide (``publish_all``) when findings
    change; the stream must forward the payload-free event so every open
    client refetches its summary and the sidebar dot stays current.
    ``fast_rescan`` makes a dropped forward fail fast on exhausted
    heartbeats instead of blocking.
    """
    from omnigent.server.routes._sessions.helpers import announce_system_status_changed

    s1 = _seed_session(stores, owner=ALICE, title="watched")
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": ALICE}
    ) as ws:
        ws.send_text(json.dumps({"type": "watch", "session_ids": [s1]}))
        _recv_until(ws, {"snapshot"})
        announce_system_status_changed()
        frame = _recv_until(ws, {"system_status_changed"})
        assert frame["type"] == "system_status_changed"
