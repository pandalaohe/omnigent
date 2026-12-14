"""Route tests for ``/v1/system/{status,history,settings}``."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.db.db_models import workspace_scope
from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    CAP_LOAD_LEVEL_V1,
    CAP_RESOURCE_SNAPSHOT,
    HostHelloFrame,
    HostResourceSnapshotFrame,
    ResourceMachine,
    ResourceProcessRow,
)
from omnigent.server.auth import AdminViewMiddleware
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.system_status import create_system_status_router
from omnigent.server.system_status import DEFAULT_HEALTH_CHECK_PROMPT, SystemStatusHub
from omnigent.stores.host_store import Host
from omnigent.stores.permission_store import PermissionStore

_ALICE = "alice@example.com"
_BOB = "bob@example.com"


class _AuthProvider:
    """Reads the test user from a header; no real auth."""

    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("X-Test-User")


class _PermissionStore:
    def __init__(self, *admins: str) -> None:
        self._admins = set(admins)

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._admins


class _HostStore:
    def __init__(self, hosts: list[Host]) -> None:
        self._hosts = hosts

    def list_hosts(self, user_id: str) -> list[Host]:
        return [host for host in self._hosts if host.user_id == user_id]


def _host(host_id: str, name: str, user_id: str, status: str = "online") -> Host:
    return Host(
        host_id=host_id,
        name=name,
        user_id=user_id,
        status=status,
        created_at=0,
        updated_at=0,
    )


def _build(
    tmp_path: Path,
    *,
    admins: tuple[str, ...] | None = ("admin@example.com",),
    hosts: list[Host] | None = None,
    host_versions: Callable[[list[str]], dict[str, str]] | None = None,
    host_registry: HostRegistry | None = None,
    permission_store: PermissionStore | None = None,
) -> tuple[TestClient, SystemStatusHub]:
    hub = SystemStatusHub(tmp_path, None)
    app = FastAPI()
    app.add_middleware(AdminViewMiddleware)

    @app.middleware("http")
    async def _workspace(request: Request, call_next):
        with workspace_scope(int(request.headers.get("X-Test-Workspace", "0"))):
            return await call_next(request)

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"error": str(exc)})

    app.state.system_status = hub
    app.include_router(
        create_system_status_router(
            _HostStore(hosts or []),
            auth_provider=_AuthProvider(),
            permission_store=permission_store
            or (_PermissionStore(*admins) if admins is not None else None),
            host_versions=host_versions,
            host_registry=host_registry,
        ),
        prefix="/v1",
    )
    return TestClient(app), hub


def _seed(hub: SystemStatusHub) -> None:
    hub.host_changed(
        host_id="host_a",
        workspace_id=0,
        owner=_ALICE,
        name="alice-laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=0.0,
    )
    hub.host_changed(
        host_id="host_b",
        workspace_id=0,
        owner=_BOB,
        name="bob-laptop",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT],
        now=0.0,
    )


def test_status_admin_sees_server_and_every_host(tmp_path: Path) -> None:
    """An admin gets the server card and all workspace hosts."""
    client, hub = _build(tmp_path, hosts=[_host("host_b", "bob-laptop", _BOB, "offline")])
    _seed(hub)

    resp = client.get("/v1/system/status", headers={"X-Test-User": "admin@example.com"})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["server"] is not None
    assert {host["host_id"] for host in payload["hosts"]} == {"host_a", "host_b"}
    assert "monitor_overhead" in payload


def test_status_member_sees_only_own_hosts_and_no_server(tmp_path: Path) -> None:
    """A member gets their own hub hosts plus store-only offline hosts."""
    client, hub = _build(
        tmp_path,
        hosts=[
            _host("host_b", "bob-laptop", _BOB),
            _host("host_c", "old-bob-host", _BOB, "offline"),
        ],
    )
    _seed(hub)

    resp = client.get("/v1/system/status", headers={"X-Test-User": _BOB})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["server"] is None
    by_id = {host["host_id"]: host for host in payload["hosts"]}
    assert set(by_id) == {"host_b", "host_c"}
    assert by_id["host_c"]["state"] == "offline"
    assert by_id["host_c"]["last_snapshot"] is None


def test_status_exposes_process_start_time(tmp_path: Path) -> None:
    """A stored snapshot keeps each row's ``started_at`` for the uptime column."""
    client, hub = _build(tmp_path)
    _seed(hub)
    hub.ingest(
        host_id="host_a",
        workspace_id=0,
        frame=HostResourceSnapshotFrame(
            sampled_at="2026-09-29T09:25:00+00:00",
            interval_s=60,
            machine=ResourceMachine(
                cpu_pct=1.0,
                mem_used=1,
                mem_total=2,
                disk_used=3,
                disk_total=4,
                load1=0.5,
            ),
            processes=[
                ResourceProcessRow(
                    pid=100,
                    ppid=1,
                    name="python",
                    role="runner",
                    session_id=None,
                    cpu_pct=0.0,
                    rss=10,
                    started_at=1_700_000_000.0,
                )
            ],
            runner_count=1,
            sampler_cpu_ms=0.5,
            monitor_rss_delta=0,
        ),
        now=1.0,
    )

    resp = client.get("/v1/system/status", headers={"X-Test-User": "admin@example.com"})

    assert resp.status_code == 200
    by_id = {host["host_id"]: host for host in resp.json()["hosts"]}
    row = by_id["host_a"]["last_snapshot"]["processes"][0]
    assert row["started_at"] == 1_700_000_000.0


def test_status_live_records_a_viewer_lease(tmp_path: Path) -> None:
    """``live=1`` leases the returned hosts; a plain read does not."""
    client, hub = _build(tmp_path)
    _seed(hub)

    client.get("/v1/system/status", headers={"X-Test-User": _BOB})
    assert hub.fast_hosts(1_000_000.0) == []

    client.get("/v1/system/status?live=1", headers={"X-Test-User": _BOB})
    leased = hub.fast_hosts(1_000_000.0)
    assert [host_id for _ws, host_id in leased] == ["host_b"]


def test_status_summary_shape(tmp_path: Path) -> None:
    """``summary=1`` returns only revision / level / findings."""
    client, hub = _build(tmp_path)
    _seed(hub)

    resp = client.get("/v1/system/status?summary=1", headers={"X-Test-User": _BOB})
    assert resp.status_code == 200
    assert set(resp.json()) == {"revision", "level", "findings"}


def test_history_visibility_and_404(tmp_path: Path) -> None:
    """History is visible per caller and 404s otherwise."""
    client, hub = _build(tmp_path)
    _seed(hub)

    admin = client.get(
        "/v1/system/history?target=server",
        headers={"X-Test-User": "admin@example.com"},
    )
    assert admin.status_code == 200
    assert admin.json() == {"target": "server", "points": []}

    own = client.get("/v1/system/history?target=host_b", headers={"X-Test-User": _BOB})
    assert own.status_code == 200

    foreign = client.get("/v1/system/history?target=host_a", headers={"X-Test-User": _BOB})
    assert foreign.status_code == 404

    unknown = client.get("/v1/system/history?target=host_x", headers={"X-Test-User": _BOB})
    assert unknown.status_code == 404

    member_server = client.get("/v1/system/history?target=server", headers={"X-Test-User": _BOB})
    assert member_server.status_code == 404


def test_anonymous_requests_get_401(tmp_path: Path) -> None:
    """Multi-user mode: an anonymous caller is rejected on every route."""
    client, _hub = _build(tmp_path)

    assert client.get("/v1/system/status").status_code == 401
    assert client.get("/v1/system/status?summary=1").status_code == 401
    assert client.get("/v1/system/history?target=server").status_code == 401
    assert client.get("/v1/system/brief").status_code == 401
    assert client.get("/v1/system/settings").status_code == 401
    assert client.put("/v1/system/settings", json={"cpu_pct": 70}).status_code == 401


def test_anonymous_gets_401_without_permission_store(tmp_path: Path) -> None:
    """Auth configured without a permission store still rejects anonymous callers."""
    client, _hub = _build(tmp_path, admins=None)

    assert client.get("/v1/system/status").status_code == 401
    assert client.get("/v1/system/settings").status_code == 401
    assert client.put("/v1/system/settings", json={"cpu_pct": 70}).status_code == 401

    admin = client.get("/v1/system/settings", headers={"X-Test-User": "admin@example.com"})
    assert admin.status_code == 200


def test_settings_admin_only_with_validation(tmp_path: Path) -> None:
    """Thresholds are admin-only; PUT validates and returns the stored set."""
    client, _hub = _build(tmp_path)

    forbidden = client.get("/v1/system/settings", headers={"X-Test-User": _BOB})
    assert forbidden.status_code == 403
    forbidden_put = client.put(
        "/v1/system/settings",
        headers={"X-Test-User": _BOB},
        json={"cpu_pct": 70},
    )
    assert forbidden_put.status_code == 403

    admin_off = {
        "X-Test-User": "admin@example.com",
        "Cookie": "omnigent_admin_view=off",
    }
    assert client.get("/v1/system/settings", headers=admin_off).status_code == 403
    assert (
        client.put("/v1/system/settings", headers=admin_off, json={"cpu_pct": 70}).status_code
        == 403
    )

    admin = client.get("/v1/system/settings", headers={"X-Test-User": "admin@example.com"})
    assert admin.status_code == 200
    assert admin.json()["cpu_pct"] == 85.0

    updated = client.put(
        "/v1/system/settings",
        headers={"X-Test-User": "admin@example.com"},
        json={"cpu_pct": 70, "cpu_sustain_min": 3},
    )
    assert updated.status_code == 200
    assert updated.json()["cpu_pct"] == 70.0
    assert updated.json()["cpu_sustain_min"] == 3
    assert updated.json()["mem_pct"] == 90.0
    written = json.loads((tmp_path / "system-status" / "settings.json").read_text())
    assert written["cpu_pct"] == 70.0
    assert written["cpu_sustain_min"] == 3

    for payload in (
        {"cpu_pct": 150},
        {"cpu_sustain_min": 0},
        {"cpu_sustain_min": 1441},
        {"cpu_sustain_min": 2.5},
    ):
        bad = client.put(
            "/v1/system/settings",
            headers={"X-Test-User": "admin@example.com"},
            json=payload,
        )
        assert bad.status_code == 400, payload


def test_brief_admin_only_and_settings_payload(tmp_path: Path) -> None:
    """Members get 403; the admin brief and settings carry the new fields."""
    client, hub = _build(
        tmp_path,
        host_versions=lambda host_ids: dict.fromkeys(host_ids, "1.2.3"),
    )
    _seed(hub)

    member_brief = client.get("/v1/system/brief", headers={"X-Test-User": _BOB})
    assert member_brief.status_code == 403
    member_put = client.put(
        "/v1/system/settings",
        headers={"X-Test-User": _BOB},
        json={"health_check": {"project_id": "p1"}},
    )
    assert member_put.status_code == 403

    admin_brief = client.get("/v1/system/brief", headers={"X-Test-User": "admin@example.com"})
    assert admin_brief.status_code == 200
    payload = admin_brief.json()
    assert "Monitor snapshot, generated" in payload["text"]
    assert "version 1.2.3" in payload["text"]
    assert datetime.fromisoformat(payload["generated_at"]).tzinfo is not None

    settings = client.get("/v1/system/settings", headers={"X-Test-User": "admin@example.com"})
    assert settings.status_code == 200
    assert settings.json()["health_check"] == {
        "project_id": None,
        "host_id": None,
        "prompt": None,
    }
    assert settings.json()["default_health_check_prompt"] == DEFAULT_HEALTH_CHECK_PROMPT

    updated = client.put(
        "/v1/system/settings",
        headers={"X-Test-User": "admin@example.com"},
        json={"health_check": {"project_id": "p1", "host_id": "h1", "prompt": None}},
    )
    assert updated.status_code == 200
    assert updated.json()["health_check"] == {
        "project_id": "p1",
        "host_id": "h1",
        "prompt": None,
    }
    assert updated.json()["default_health_check_prompt"] == DEFAULT_HEALTH_CHECK_PROMPT

    bad = client.put(
        "/v1/system/settings",
        headers={"X-Test-User": "admin@example.com"},
        json={"health_check": {"project_id": 5}},
    )
    assert bad.status_code == 400
    after = client.get("/v1/system/settings", headers={"X-Test-User": "admin@example.com"})
    assert after.json()["health_check"] == {"project_id": "p1", "host_id": "h1", "prompt": None}


def test_single_user_mode_without_permission_store(tmp_path: Path) -> None:
    """No permission store means every caller is an admin (local server)."""
    hub = SystemStatusHub(tmp_path, None)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"error": str(exc)})

    app.state.system_status = hub
    app.include_router(
        create_system_status_router(_HostStore([])),
        prefix="/v1",
    )
    client = TestClient(app)

    assert client.get("/v1/system/status").status_code == 200
    assert client.get("/v1/system/settings").status_code == 200


def test_load_lines_patch_sends_only_changed_capable_connections(tmp_path: Path) -> None:
    registry = HostRegistry()
    client, hub = _build(tmp_path, host_registry=registry)
    host_a, host_b, old_host = "1" * 32, "2" * 32, "3" * 32
    connections = {}
    for workspace_id, host_id, capabilities in (
        (1, host_a, [CAP_RESOURCE_SNAPSHOT, CAP_LOAD_LEVEL_V1]),
        (1, host_b, [CAP_RESOURCE_SNAPSHOT, CAP_LOAD_LEVEL_V1]),
        (1, old_host, [CAP_RESOURCE_SNAPSHOT]),
        (2, host_a, [CAP_RESOURCE_SNAPSHOT, CAP_LOAD_LEVEL_V1]),
    ):
        hello = HostHelloFrame(
            version="test",
            frame_protocol_version=1,
            name="laptop",
            runners=[],
            capabilities=capabilities,
        )
        connections[(workspace_id, host_id)] = registry.register(
            host_id, SimpleNamespace(), hello, "admin@example.com", workspace_id=workspace_id
        )
        hub.host_changed(
            host_id=host_id,
            workspace_id=workspace_id,
            owner="admin@example.com",
            name="laptop",
            conn_capabilities=capabilities,
            now=time.time(),
        )
    a = connections[(1, host_a)]
    b = connections[(1, host_b)]
    old = connections[(1, old_host)]
    other_workspace = connections[(2, host_a)]
    headers = {"X-Test-User": "admin@example.com", "X-Test-Workspace": "1"}
    patch = {"load_lines": {"hosts": {host_a: {"heavy": 6, "new_session": 7}}}}
    response = client.put("/v1/system/settings", headers=headers, json=patch)
    assert response.status_code == 200
    assert response.json()["load_lines"]["hosts"] == {host_a: {"heavy": 6, "new_session": 7}}
    first = json.loads(a.outbound_queue.get_nowait().data)
    assert {key: first[key] for key in ("kind", "heavy", "new_session", "mem_pct")} == {
        "kind": "host.load_lines",
        "heavy": 6,
        "new_session": 7,
        "mem_pct": 90,
    }
    assert b.outbound_queue.empty() and old.outbound_queue.empty()
    assert other_workspace.outbound_queue.empty()

    # Repeating a patch and toggling only the server's queue switch sends no lines.
    assert client.put("/v1/system/settings", headers=headers, json=patch).status_code == 200
    assert (
        client.put(
            "/v1/system/settings", headers=headers, json={"load_lines": {"queue_enabled": False}}
        ).status_code
        == 200
    )
    assert all(conn.outbound_queue.empty() for conn in connections.values())
    before = hub.get_settings()
    invalid = client.put(
        "/v1/system/settings",
        headers=headers,
        json={
            "mem_pct": 77,
            "load_lines": {"default": {"heavy": 5, "new_session": 4}},
        },
    )
    assert invalid.status_code == 400
    assert hub.get_settings() == before
    assert all(conn.outbound_queue.empty() for conn in connections.values())

    assert (
        client.put(
            "/v1/system/settings",
            headers=headers,
            json={
                "load_lines": {"default": {"heavy": 2, "new_session": 3}},
            },
        ).status_code
        == 200
    )
    assert json.loads(b.outbound_queue.get_nowait().data)["heavy"] == 2
    assert a.outbound_queue.empty() and other_workspace.outbound_queue.empty()
    assert (
        client.put(
            "/v1/system/settings",
            headers=headers,
            json={
                "load_lines": {"hosts": {host_a: None}},
            },
        ).status_code
        == 200
    )
    assert json.loads(a.outbound_queue.get_nowait().data)["heavy"] == 2
    assert b.outbound_queue.empty() and other_workspace.outbound_queue.empty()
    assert hub.effective_load_lines(2, host_a).heavy == 4

    assert (
        client.put("/v1/system/settings", headers=headers, json={"mem_pct": 75}).status_code == 200
    )
    for conn in (a, b, other_workspace):
        frame = json.loads(conn.outbound_queue.get_nowait().data)
        assert frame["mem_pct"] == 75
        assert frame["revision"] > first["revision"]
    assert old.outbound_queue.empty()
    # The persisted document retains the workspace namespace, unlike the API projection.
    stored = json.loads(hub.settings_path.read_text())
    assert set(stored["load_lines"]) == {"1"}
    hub.close()


def test_load_lines_admin_authority_uses_current_workspace(tmp_path: Path, db_uri: str) -> None:
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    permissions = SqlAlchemyPermissionStore(db_uri)
    with workspace_scope(1):
        permissions.ensure_user(_ALICE, is_admin=True)
    with workspace_scope(2):
        permissions.ensure_user(_ALICE)
    client, hub = _build(tmp_path, permission_store=permissions)
    patch = {"load_lines": {"default": {"heavy": 1, "new_session": 64}}}
    admin = {"X-Test-User": _ALICE, "X-Test-Workspace": "1"}
    member = {"X-Test-User": _ALICE, "X-Test-Workspace": "2"}
    assert client.put("/v1/system/settings", headers=admin, json=patch).status_code == 200
    assert client.get("/v1/system/settings", headers=member).status_code == 403
    assert client.put("/v1/system/settings", headers=member, json=patch).status_code == 403
    assert hub.effective_load_lines(1, "host_a").heavy == 1
    assert hub.effective_load_lines(2, "host_a").heavy == 4
    # A client cannot submit an outer workspace-id map as its current-workspace patch.
    assert (
        client.put(
            "/v1/system/settings", headers=admin, json={"load_lines": {"2": patch["load_lines"]}}
        ).status_code
        == 400
    )
    hub.close()


def test_put_cpu_load_lines_pushes_updated_frame(tmp_path: Path) -> None:
    """Editing cpu_load_lines via PUT /v1/system/settings pushes HostLoadLinesFrame."""
    registry = HostRegistry()
    host_win = "w" * 32
    hello = HostHelloFrame(
        version="test",
        frame_protocol_version=1,
        name="win-box",
        runners=[],
        capabilities=[CAP_RESOURCE_SNAPSHOT, CAP_LOAD_LEVEL_V1],
    )
    conn = registry.register(host_win, SimpleNamespace(), hello, _ALICE, workspace_id=1)
    client, hub = _build(tmp_path, admins=(_ALICE,), host_registry=registry)
    hub.host_changed(
        host_id=host_win,
        workspace_id=1,
        owner=_ALICE,
        name="win-box",
        conn_capabilities=[CAP_RESOURCE_SNAPSHOT, CAP_LOAD_LEVEL_V1],
        now=0.0,
    )
    headers = {"X-Test-User": _ALICE, "X-Test-Workspace": "1"}
    resp = client.put(
        "/v1/system/settings",
        headers=headers,
        json={"cpu_load_lines": {"hosts": {host_win: {"heavy": 78, "new_session": 90}}}},
    )
    assert resp.status_code == 200
    assert resp.json()["cpu_load_lines"]["hosts"][host_win] == {"heavy": 78.0, "new_session": 90.0}
    pushed = json.loads(conn.outbound_queue.get_nowait().data)
    assert pushed["cpu_heavy"] == 78.0
    assert pushed["cpu_new_session"] == 90.0
    assert (
        client.put(
            "/v1/system/settings",
            headers=headers,
            json={"cpu_load_lines": {"hosts": {host_win: {"heavy": 90, "new_session": 80}}}},
        ).status_code
        == 400
    )
    hub.close()


def test_status_admin_sees_server_machine_and_status_entries_while_member_sees_none(
    tmp_path: Path, monkeypatch
) -> None:
    """Admin status includes server machine and server-status.d; members see server=None."""
    from datetime import UTC

    from omnigent.server.performance_metrics import (
        ServerMachineSnapshot,
        ServerPerformanceMetrics,
        SystemLoadAverage,
    )

    now = time.time()
    machine = ServerMachineSnapshot(
        cpu_pct=48.0,
        mem_available=8 * 1024**3,
        mem_total=32 * 1024**3,
        swap_used=1024**3,
        swap_total=4 * 1024**3,
        swapout_per_s=0.0,
        memory_pressure={"grade": "none", "source": "linux_psi"},
        sampled_at=datetime.fromtimestamp(now, UTC).isoformat(),
    )
    metrics = ServerPerformanceMetrics(
        clock=lambda: now,
        process_time_fn=lambda: 0.0,
        rss_bytes_fn=lambda: 256 * 1024 * 1024,
        load_avg_fn=lambda: SystemLoadAverage(4.0, 3.0, 2.0),
        machine_sampler=lambda _mono: machine,
    )
    metrics.last_snapshot = metrics.snapshot()

    status_dir = tmp_path / "run" / "server-status.d"
    status_dir.mkdir(parents=True)
    (status_dir / "door.json").write_text(
        json.dumps(
            {
                "label": "queue",
                "value": "1/4 run",
                "expires_at": datetime.fromtimestamp(now + 120, UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    client, hub = _build(tmp_path)
    hub._metrics = metrics
    orig_view = hub.view
    observed_prefetched: list[int] = []

    def spy_view(*args, **kwargs):
        observed_prefetched.append(len(kwargs["server_status_entries"]))
        return orig_view(*args, **kwargs)

    monkeypatch.setattr(hub, "view", spy_view)
    try:
        admin = client.get("/v1/system/status", headers={"X-Test-User": "admin@example.com"})
        assert admin.status_code == 200
        server = admin.json()["server"]
        assert server["machine"]["cpu_pct"] == 48.0
        assert server["status_entries"][0]["writer"] == "door"
        assert observed_prefetched[-1] == 1

        member = client.get("/v1/system/status", headers={"X-Test-User": _BOB})
        assert member.status_code == 200
        assert member.json()["server"] is None
        assert observed_prefetched[-1] == 0

        brief = client.get("/v1/system/brief", headers={"X-Test-User": "admin@example.com"})
        assert brief.status_code == 200
        assert observed_prefetched[-1] == 1
    finally:
        hub.close()
