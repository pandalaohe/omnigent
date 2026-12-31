"""Regression tests for local-routed Codex qualified model guarding and catalog isolation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
import uuid
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import tomlkit

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.codex_native import app_server as codex_app
from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.models import model_catalog_store
from omnigent.runner import create_runner_app
from omnigent.runner.native import orchestration as runner_native
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL
from tests.runner.conftest import (
    REAL_CODEX_LAUNCH_CATALOG,
    REAL_CODEX_REPROBED_LAUNCH_CATALOG,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
)
from tests.runner.helpers import NullServerClient

_CODEX_PATH = "/missing-test-bin/codex"


@pytest.fixture(autouse=True)
def _disable_kit_cx_cli_for_allowlist_fallback_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep legacy allowlist-guard tests isolated from any host-installed router CLI."""
    from omnigent.harnesses.codex_native import kit_cx_catalog

    # This suite exercises immediate updates without a Kit thread lookup.
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.kit_session_home.legacy_picker_config", lambda _: None
    )

    monkeypatch.setattr(
        kit_cx_catalog,
        "kit_cx_capabilities",
        lambda **_kwargs: kit_cx_catalog.KitCxCapabilities(catalog=False, resolve=False),
    )


_SESSION_ID = "d41a9d508b344ad59c65628ed80b5241"
_HOST_RUNTIME_FIELDS = frozenset({"port", "bypass", "wired_homes", "export_python"})
_FIVE_ROWS = [
    {"id": "cxrouter/demo", "model": "cxrouter/demo", "isDefault": True},
    {"id": "official/demo", "model": "official/demo"},
    {"id": "krill/demo", "model": "krill/demo"},
    {"id": "fourth/demo", "model": "fourth/demo"},
    {"id": "alias1/demo", "model": "alias1/demo"},
]
_FOUR_ROWS = [row for row in _FIVE_ROWS if row["id"] != "fourth/demo"]


def _policy_revision(
    route_home: Path,
    record: dict[str, Any],
    host_fields: dict[str, Any],
) -> str:
    data = json.dumps(
        [str(route_home.absolute()), record, host_fields, None],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _base_policy(
    *,
    routes: dict[str, dict[str, Any]] | None = None,
    chain: list[str] | None = None,
    reviewer_chain: list[str] | None = None,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "mode": "return",
        "chain": ["official", "krill", "fourth"] if chain is None else chain,
        "reviewer_chain": [] if reviewer_chain is None else reviewer_chain,
        "aliases": {"alias1": "fourth"} if aliases is None else aliases,
        "routes": (
            {
                "official": {
                    "kind": "official",
                    "enabled": True,
                    "upstream": "https://api.openai.example/backend-api/codex",
                },
                "krill": {
                    "kind": "backend",
                    "enabled": True,
                    "upstream": "https://krill.example/v1",
                },
                "fourth": {
                    "kind": "backend",
                    "enabled": True,
                    "upstream": "https://fourth.example/v1",
                },
            }
            if routes is None
            else routes
        ),
    }


def _write_local_router(
    home: Path,
    *,
    route_dir_name: str = ".cxrouter",
    port: int = 15731,
    bypass: bool = False,
    generation: int = 1,
    policy: dict[str, Any] | None = None,
    running_revision: str | None = "match",
    write_routes: bool = True,
    write_policy: bool = True,
    write_db: bool = True,
) -> tuple[Path, str | None]:
    route_home = home / route_dir_name
    route_home.mkdir(parents=True, exist_ok=True)
    host_fields: dict[str, Any] = {}
    if write_routes:
        routes_data = {"port": port, "bypass": bypass}
        (route_home / "routes.toml").write_text(tomlkit.dumps(routes_data), encoding="utf-8")
        host_fields = {k: v for k, v in routes_data.items() if k in _HOST_RUNTIME_FIELDS}
    disk_rev: str | None = None
    if write_policy:
        record: dict[str, Any] = {
            "schema": 1,
            "generation": generation,
            "policy": _base_policy() if policy is None else policy,
            "previous": {"source": "unconfigured", "legacy_digest": "0" * 64},
            "bindings": {},
            "alias_bindings": {},
        }
        (route_home / "local-policy.toml").write_text(tomlkit.dumps(record), encoding="utf-8")
        disk_rev = _policy_revision(route_home, record, host_fields)
    if write_db:
        db_path = route_home / "relay.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS runtime (key TEXT PRIMARY KEY, value TEXT)")
            effective = disk_rev if running_revision == "match" else running_revision
            if effective is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO runtime (key, value) VALUES (?, ?)",
                    ("local_policy_revision", json.dumps(effective)),
                )
            else:
                conn.execute("DELETE FROM runtime WHERE key = 'local_policy_revision'")
            conn.commit()
        finally:
            conn.close()
    return route_home, disk_rev


def _write_codex_source(
    source_home: Path,
    *,
    base_url: str = "http://127.0.0.1:15731/codex/omnigent",
    model: str = "cxrouter/demo",
) -> None:
    source_home.mkdir(parents=True, exist_ok=True)
    (source_home / "config.toml").write_text(
        'model_provider = "openai"\n'
        f"openai_base_url = {json.dumps(base_url)}\n"
        f"model = {json.dumps(model)}\n",
        encoding="utf-8",
    )


class _FakeCodexClient:
    def __init__(self, transport: str, client_name: str) -> None:
        self.transport = transport
        self.client_name = client_name
        self.connected = False
        self.closed = False
        self.model_list_responses: list[dict[str, Any]] = []

    async def connect(self) -> None:
        self.connected = True

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        del params
        if method == "model/list" and self.model_list_responses:
            return self.model_list_responses.pop(0)
        return {"result": {}}

    async def close(self) -> None:
        self.closed = True


@dataclass
class _LocalRouterLaunchHarness:
    home: Path
    source_home: Path
    agent_spec: AgentSpec
    snapshot: dict[str, Any]
    server_client: httpx.AsyncClient
    registry: SessionResourceRegistry
    builds: list[dict[str, Any]]
    resets: list[dict[str, Any]]
    notices: list[dict[str, Any]]
    probe: AsyncMock
    unlisted_bindings: list[str | None]

    async def launch(self) -> SessionResourceView:
        return await runner_native._auto_create_codex_terminal(
            _SESSION_ID,
            self.registry,
            lambda _sid, _event: None,
            agent_spec=self.agent_spec,
            server_client=self.server_client,
        )

    def shape(self) -> codex_app.NativeCodexLaunch:
        return codex_app.resolve_native_codex_launch(model=None, spec=self.agent_spec)

    def seed_catalog(self, rows: list[dict[str, Any]]) -> str:
        fingerprint = codex_app.codex_catalog_fingerprint(self.shape(), codex_path=_CODEX_PATH)
        model_catalog_store.write_catalog("codex-native", fingerprint, rows)
        return fingerprint


@pytest.fixture
async def local_router_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_LocalRouterLaunchHarness]:
    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    (tmp_path / "workspace").mkdir()
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://runner.test")
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr("omnigent.inner.codex_executor._find_codex_cli", lambda: _CODEX_PATH)
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: _CODEX_PATH)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.process_registry.reap_codex_native_processes_for_state_dir",
        lambda _path: None,
    )
    monkeypatch.setattr(codex_app, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)
    monkeypatch.setattr(
        codex_app, "codex_reprobed_launch_catalog", REAL_CODEX_REPROBED_LAUNCH_CATALOG
    )
    probe = AsyncMock(return_value=[])
    monkeypatch.setattr(codex_app, "probe_codex_model_options", probe)

    builds: list[dict[str, Any]] = []
    resets: list[dict[str, Any]] = []
    notices: list[dict[str, Any]] = []
    snapshot: dict[str, Any] = {"model_override": "fourth/demo"}
    unlisted_bindings: list[str | None] = []
    forwarder_release = asyncio.Event()

    def request(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            assert req.url.path == f"/v1/sessions/{_SESSION_ID}"
            return httpx.Response(200, json=snapshot)
        if req.method == "PATCH":
            body = json.loads(req.content)
            if (
                set(body) == {"labels"}
                and body["labels"]
                and set(body["labels"]) <= {"omnigent.launched_model", LAUNCHED_ENDPOINT_LABEL}
            ):
                snapshot.setdefault("labels", {}).update(body["labels"])
                return httpx.Response(200, json={})
        assert req.method == "POST"
        if req.url.path == f"/v1/sessions/{_SESSION_ID}/events":
            notices.append(json.loads(req.content)["data"]["item_data"])
            return httpx.Response(200, json={})
        assert req.url.path == f"/v1/sessions/{_SESSION_ID}/model-override/reset"
        reset = json.loads(req.content)
        resets.append(reset)
        applied = snapshot["model_override"] == reset["expected_model_override"]
        if applied:
            snapshot["model_override"] = None
        return httpx.Response(200, json={"reset": applied})

    def build_server(**kwargs: Any) -> Any:
        builds.append(kwargs)
        return type(
            "_AppServer",
            (),
            {
                "workspace_profile": None,
                "resident_incarnation_id": "test-incarnation",
                "exit_confirmed": False,
                "process_exit_confirmed": False,
                "session_id": _SESSION_ID,
                "codex_path": _CODEX_PATH,
                "codex_cli_version": (0, 145, 0),
                "codex_home": kwargs["codex_home"],
                "env": {"OPENAI_API_KEY": "test-key"},
                "config_overrides": list(kwargs["extra_config_overrides"]),
                "listen_url": None,
                "agent_pid": None,
                "start": AsyncMock(),
                "close": AsyncMock(),
            },
        )()

    async def launch_terminal(**kwargs: Any) -> SessionResourceView:
        return SessionResourceView(
            id="terminal_codex_main",
            type="terminal",
            session_id=kwargs["session_id"],
            name="Codex",
        )

    def forwarder(
        *, unlisted_model: str | None = None, **_kwargs: Any
    ) -> Coroutine[Any, Any, bool]:
        unlisted_bindings.append(unlisted_model)
        return forwarder_release.wait()

    event_client = type("_EventClient", (), {"connect": AsyncMock(), "close": AsyncMock()})()
    monkeypatch.setattr(codex_app, "build_codex_native_server", build_server)
    monkeypatch.setattr(codex_app, "CodexAppServerClient", lambda **_kwargs: event_client)
    monkeypatch.setattr(runner_native, "_codex_discover_thread_and_forward", forwarder)
    registry = SessionResourceRegistry()
    registry.set_client_surface(_SESSION_ID, "desktop")
    monkeypatch.setattr(
        registry, "launch_auxiliary_terminal", AsyncMock(side_effect=launch_terminal)
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(request), base_url="http://runner.test"
    ) as server_client:
        yield _LocalRouterLaunchHarness(
            home=home,
            source_home=source_home,
            agent_spec=AgentSpec(
                spec_version=1,
                name="codex",
                executor=ExecutorSpec(config={"harness": "codex-native"}),
            ),
            snapshot=snapshot,
            server_client=server_client,
            registry=registry,
            builds=builds,
            resets=resets,
            notices=notices,
            probe=probe,
            unlisted_bindings=unlisted_bindings,
        )
    await runner_native._cancel_auto_forwarder_task(_SESSION_ID)
    runner_native._AUTO_CODEX_APP_SERVERS.pop(_SESSION_ID, None)
    runner_native._AUTO_CODEX_BRIDGE_DIRS.pop(_SESSION_ID, None)
    pending = set(model_catalog_store._inflight.values())
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_temporary_missing_routed_model_preserves_pick_without_reset(
    local_router_harness: _LocalRouterLaunchHarness,
) -> None:
    """RED-1: a fresh 4-row catalog omitting a valid routed primary must not reset it."""
    harness = local_router_harness
    _write_local_router(harness.home)
    harness.seed_catalog(_FOUR_ROWS)

    await harness.launch()

    assert harness.builds[0]["model"] == "fourth/demo"
    assert harness.snapshot["model_override"] == "fourth/demo"
    assert harness.resets == []
    assert harness.notices == []
    assert harness.unlisted_bindings == [None]
    harness.probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_session_model_options_cannot_clobber_local_router_launch_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-2: an older session returning 4 rows must not overwrite the 5-row launch catalog."""
    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_local_router(home)
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_app, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")

    launch = codex_app.resolve_native_codex_launch(model=None)
    fingerprint = codex_app.codex_catalog_fingerprint(launch, codex_path=sys.executable)
    model_catalog_store.write_catalog("codex-native", fingerprint, _FIVE_ROWS)

    session_home = tmp_path / "session-codex-home"
    _write_codex_source(session_home)
    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    fake_client = _FakeCodexClient("ws://127.0.0.1:43210", "omnigent-codex-native-runner")
    fake_client.model_list_responses = [{"result": {"data": _FOUR_ROWS}}]
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *args, **kwargs: fake_client)

    async def fake_launch(session_id: str, *args: Any, **kwargs: Any) -> SessionResourceView:
        del args, kwargs
        return SessionResourceView(
            id="terminal_codex_main",
            type="terminal",
            session_id=session_id,
            name="codex:main",
            metadata={"running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal", fake_launch
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = uuid.uuid4().hex
    async with _runner_client(app) as client:
        codex_native_bridge.write_bridge_state(
            codex_native_bridge.bridge_dir_for_bridge_id(session_id),
            codex_native_bridge.CodexNativeBridgeState(
                session_id=session_id,
                socket_path="ws://127.0.0.1:43210",
                thread_id="thread_old",
                codex_home=str(session_home),
            ),
        )
        init = RunnerSessionInitEnvelope(
            protocol_version=2,
            server_version="0.14.0",
            session_id=session_id,
            agent_id="test-agent",
            suppress_recovery_turn=True,
            snapshot=RunnerSessionInitSnapshot(
                created_at=0,
                updated_at=0,
                harness_override="codex-native",
            ),
        )
        created = await client.post(
            "/v1/sessions",
            json={
                "session_id": session_id,
                "agent_id": "test-agent",
                "session_init": init.model_dump(mode="json"),
            },
        )
        assert created.status_code == 201, created.text
        resp = await client.get(f"/v1/sessions/{session_id}/codex-model-options")
        assert resp.status_code == 200, resp.text
        assert [row["id"] for row in resp.json()["models"]] == [row["id"] for row in _FOUR_ROWS]
        await asyncio.gather(
            *[
                task
                for task in asyncio.all_tasks()
                if getattr(task.get_coro(), "__name__", "") == "_write_back_codex_catalog"
            ]
        )

    assert model_catalog_store.read_catalog("codex-native", fingerprint) == _FIVE_ROWS
    assert (
        codex_app.fresh_codex_launch_catalog(codex_path=sys.executable, launch=launch)
        == _FIVE_ROWS
    )


@pytest.mark.asyncio
async def test_verified_local_policy_revision_separates_fingerprints_probe_homes_and_paused_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-3: G1 -> G2 must separate fingerprints and probe homes and drop mid-probe drift."""
    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_app, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)

    policy_g1 = _base_policy()
    policy_g1["routes"].pop("fourth")
    policy_g1["chain"] = ["official", "krill"]
    policy_g1["aliases"] = {}
    _write_local_router(home, generation=1, policy=policy_g1)
    launch = codex_app.resolve_native_codex_launch(model=None)
    fp_g1 = codex_app.codex_catalog_fingerprint(launch, codex_path=sys.executable)
    probe_home_g1 = codex_app._probe_codex_home(launch.config_overrides)

    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def delayed_probe(**_kwargs: Any) -> list[dict[str, Any]]:
        probe_started.set()
        await release_probe.wait()
        return _FOUR_ROWS

    monkeypatch.setattr(codex_app, "probe_codex_model_options", delayed_probe)
    pending = asyncio.create_task(
        codex_app.codex_launch_catalog(codex_path=sys.executable, launch=launch)
    )
    await asyncio.wait_for(probe_started.wait(), timeout=2.0)

    _write_local_router(home, generation=2, policy=_base_policy())
    fp_g2 = codex_app.codex_catalog_fingerprint(launch, codex_path=sys.executable)
    probe_home_g2 = codex_app._probe_codex_home(launch.config_overrides)
    release_probe.set()
    result = await pending

    assert fp_g1 != fp_g2
    assert probe_home_g1 != probe_home_g2
    assert result is None
    assert model_catalog_store.read_catalog("codex-native", fp_g1) is None
    assert model_catalog_store.read_catalog("codex-native", fp_g2) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_status", "expected_reason", "expected_substring"),
    [
        ("legacy_no_policy", "unverified", "legacy_policy", None),
        ("missing_db", "unverified", "policy_unavailable", None),
        ("running_mismatch", "unverified", "revision_mismatch", None),
        ("generation_bump_mismatch", "unverified", "revision_mismatch", None),
        ("auto_route_hidden", "hidden", "auto_route", None),
        ("valid_alias_hidden", "hidden", "valid_alias", None),
        ("disabled_route", "unavailable", "disabled", "unavailable (not deleted)"),
        ("reviewer_only_route", "unavailable", "reviewer_only", "unavailable (not deleted)"),
        ("disabled_alias_target", "unavailable", "disabled", "unavailable (not deleted)"),
        (
            "reviewer_only_alias_target",
            "unavailable",
            "reviewer_only",
            "unavailable (not deleted)",
        ),
        ("deleted_namespace", "deleted", "namespace_deleted", "removed"),
        ("deleted_alias_target", "deleted", "alias_target_deleted", "removed"),
        ("bypass_enabled", "invalid_routing", "bypassed", "bypassed"),
        ("port_mismatch", "invalid_routing", "port_mismatch", "port"),
        ("zone_mismatch", "invalid_routing", "zone_mismatch", "zone"),
        ("malformed_router_url", "invalid_routing", "invalid_router_url", "invalid"),
    ],
)
async def test_routed_model_guard_decision_matrix(
    case: str,
    expected_status: str,
    expected_reason: str,
    expected_substring: str | None,
    local_router_harness: _LocalRouterLaunchHarness,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Classify posted, hidden, unverified, unavailable, deleted, and invalid routing states."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        CodexRoutedModelUnavailableError,
        assess_codex_routed_model_pick,
    )

    harness = local_router_harness
    secret_marker = "sk-never-leak-sentinel"
    upstream_marker = "https://private-upstream.example/v1"
    policy = _base_policy()
    policy["routes"]["fourth"]["key"] = secret_marker
    policy["routes"]["fourth"]["upstream"] = upstream_marker
    pick = "fourth/demo"
    if case == "legacy_no_policy":
        _write_local_router(harness.home, write_policy=False)
    elif case == "missing_db":
        _write_local_router(harness.home, policy=policy, write_db=False)
    elif case == "running_mismatch":
        _write_local_router(harness.home, policy=policy, running_revision="a" * 64)
    elif case == "generation_bump_mismatch":
        _, rev_g1 = _write_local_router(harness.home, generation=1, policy=policy)
        _write_local_router(harness.home, generation=2, policy=policy, running_revision=rev_g1)
    elif case == "auto_route_hidden":
        _write_local_router(harness.home, policy=policy)
        pick = "cxrouter/demo"
    elif case == "valid_alias_hidden":
        _write_local_router(harness.home, policy=policy)
        pick = "alias1/demo"
    elif case == "disabled_route":
        policy["routes"]["fourth"]["enabled"] = False
        policy["chain"] = ["official", "krill"]
        _write_local_router(harness.home, policy=policy)
    elif case == "reviewer_only_route":
        policy["chain"] = ["official", "krill"]
        policy["reviewer_chain"] = ["fourth"]
        _write_local_router(harness.home, policy=policy)
    elif case == "disabled_alias_target":
        policy["routes"]["fourth"]["enabled"] = False
        policy["chain"] = ["official", "krill"]
        _write_local_router(harness.home, policy=policy)
        pick = "alias1/demo"
    elif case == "reviewer_only_alias_target":
        policy["chain"] = ["official", "krill"]
        policy["reviewer_chain"] = ["fourth"]
        _write_local_router(harness.home, policy=policy)
        pick = "alias1/demo"
    elif case == "deleted_namespace":
        policy["routes"].pop("fourth")
        policy["chain"] = ["official", "krill"]
        policy["aliases"] = {}
        _write_local_router(harness.home, policy=policy)
    elif case == "deleted_alias_target":
        policy["routes"].pop("fourth")
        policy["chain"] = ["official", "krill"]
        _write_local_router(harness.home, policy=policy)
        pick = "alias1/demo"
    elif case == "bypass_enabled":
        _write_local_router(harness.home, policy=policy, bypass=True)
    elif case == "port_mismatch":
        _write_local_router(harness.home, policy=policy, port=15732)
    elif case == "zone_mismatch":
        _write_local_router(harness.home, policy=policy)
        _write_codex_source(harness.source_home, base_url="http://127.0.0.1:15731/codex/other")
    elif case == "malformed_router_url":
        _write_local_router(harness.home, policy=policy)
        _write_codex_source(harness.source_home, base_url="http://127.0.0.1:15731/codex?bad=1")

    harness.snapshot["model_override"] = pick
    # Even a stale catalog that still lists fourth/demo cannot override a confirmed block.
    rows = (
        [row for row in _FIVE_ROWS if row["id"] != pick]
        if expected_status in {"hidden", "unverified"}
        else _FIVE_ROWS
    )
    harness.seed_catalog(rows)

    assessment = assess_codex_routed_model_pick(
        pick,
        launch=harness.shape(),
        source_home=harness.source_home,
        posted_rows=rows,
    )
    assert assessment.status == expected_status
    assert assessment.reason == expected_reason
    assert secret_marker not in repr(assessment)
    assert upstream_marker not in repr(assessment)

    if expected_substring is not None:
        with pytest.raises(CodexRoutedModelUnavailableError) as exc_info:
            await harness.launch()
        message = str(exc_info.value)
        assert expected_substring in message
        assert secret_marker not in message
        assert upstream_marker not in message
        assert harness.builds == []
        assert harness.resets == []
        assert harness.snapshot["model_override"] == pick
    else:
        await harness.launch()
        assert harness.builds[0]["model"] == pick
        assert harness.snapshot["model_override"] == pick
        assert harness.resets == []
        assert harness.notices == []
        assert harness.unlisted_bindings == [None]
    assert secret_marker not in caplog.text
    assert upstream_marker not in caplog.text


@pytest.mark.asyncio
async def test_reopen_preserves_valid_alias_blocks_retarget_and_clears_on_user_reset(
    local_router_harness: _LocalRouterLaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reopen keeps alias1/demo, refuses retarget without migration, and allows explicit reset."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        CodexRoutedModelUnavailableError,
        read_routed_namespace_binding,
    )

    harness = local_router_harness
    _write_local_router(harness.home, generation=1)
    harness.snapshot["model_override"] = "alias1/demo"
    harness.seed_catalog(_FOUR_ROWS)

    await harness.launch()
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(_SESSION_ID)
    binding = read_routed_namespace_binding(bridge_dir)
    assert binding is not None
    assert binding.kind == "alias"
    assert binding.target == "fourth"
    assert harness.builds[0]["model"] == "alias1/demo"

    # Reopen with same alias target still preserves alias1/demo without rewriting to fourth/demo.
    harness.snapshot["external_session_id"] = "019e96aa-0be2-7343-8d3b-6f914d60936c"
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout", AsyncMock()
    )
    monkeypatch.setattr(codex_app, "preload_codex_thread_for_resume", AsyncMock())
    monkeypatch.setattr(runner_native, "_codex_forward_known_thread", AsyncMock())
    await harness.launch()
    assert harness.builds[1]["model"] == "alias1/demo"

    # Retarget alias1 -> krill under verified revision: reopen must refuse and require reselection.
    retargeted = _base_policy(aliases={"alias1": "krill"})
    _write_local_router(harness.home, generation=2, policy=retargeted)
    harness.seed_catalog(_FIVE_ROWS)
    with pytest.raises(CodexRoutedModelUnavailableError, match="explicit reselection"):
        await harness.launch()
    assert len(harness.builds) == 2
    assert harness.snapshot["model_override"] == "alias1/demo"
    assert harness.resets == []

    # Explicit user reset clears the stale namespace binding and launches normally.
    harness.snapshot["model_override"] = None
    await harness.launch()
    assert read_routed_namespace_binding(bridge_dir) is None
    assert len(harness.builds) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "resume",
        "provider-refused",
        "model",
        "modelProvider",
        "thread",
        "nested-model",
        "nested-provider",
        "missing-model",
        "fake-history",
    ],
)
async def test_native_launch_and_resume_use_validated_bound_model_config(
    local_router_harness: _LocalRouterLaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    from omnigent.harnesses.codex_native import kit_cx_catalog
    from omnigent.inner import codex_native_executor
    from omnigent.inner.executor import ExecutorConfig

    harness = local_router_harness
    _write_local_router(harness.home)
    harness.seed_catalog(_FIVE_ROWS)
    harness.snapshot["terminal_launch_args"] = ["-c", "model_auto_compact_token_limit=100000"]
    harness.snapshot["reasoning_effort"] = "xhigh"
    harness.snapshot["labels"] = {"omnigent.codex_native.collaboration_mode": "plan"}
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936c"
    resolve_threads: list[str | None] = []

    def resolve(_route_home: Path, **kwargs: Any) -> kit_cx_catalog.KitCxResolveOutcome:
        resumed = kwargs["thread_id"]
        resolve_threads.append(resumed)
        return kit_cx_catalog.KitCxResolveOutcome(
            ok=True,
            explicit=True,
            provider="fourth",
            binding_ref="bound-fourth",
            harness="codex-native",
            effort="high" if resumed else "medium",
            effective_limits={"auto_compact_token_limit": 215000 if resumed else 180000},
        )

    monkeypatch.setattr(
        kit_cx_catalog,
        "kit_cx_capabilities",
        lambda: kit_cx_catalog.KitCxCapabilities(catalog=False, resolve=True),
    )
    monkeypatch.setattr(kit_cx_catalog, "resolve_kit_cx_selection", resolve)

    launched: list[list[str]] = []

    async def start(_session_id: str, _harness: str, backend: Any) -> None:
        _write_codex_source(Path(backend.codex_home), model="fourth/demo")
        launched.append(
            codex_app._build_native_codex_app_server_argv(
                codex_argv0="codex",
                session_tag="test-session",
                listen_url=backend.listen_url,
                config_overrides=backend.config_overrides,
            )
        )

    monkeypatch.setattr(runner_native, "_start_native_backend", start)
    client = AsyncMock()
    client.request.return_value = {
        "result": {
            "config": {},
            "thread": {"id": thread_id, "modelProvider": "openai"},
            "modelProvider": "openai",
            "model": "fourth/demo",
        }
    }
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout", AsyncMock()
    )
    monkeypatch.setattr(runner_native, "_codex_forward_known_thread", AsyncMock())

    await harness.launch()
    harness.snapshot["external_session_id"] = thread_id
    if mode == "provider-refused":
        rollout = tmp_path / "rollout.jsonl"
        original = '{"type":"session_meta","payload":{"model_provider":"openai"}}\n'
        rollout.write_text(original, encoding="utf-8")
        monkeypatch.setattr(
            "omnigent.harnesses.codex_native.main._find_codex_rollout",
            lambda *_args: rollout,
        )
        refusal = codex_app.CodexAppServerResponseError(
            {
                "code": -32600,
                "message": "managed provider mismatch",
                "data": {
                    "type": "modelProviderMismatch",
                    "currentModelProvider": "other",
                },
            }
        )

        async def request(method: str, _params: dict[str, Any]) -> dict[str, Any]:
            if method == "thread/resume":
                raise refusal
            return {"result": {"config": {}}}

        client.request.side_effect = request
        owned_subagent_router = object()
        owned_turn_router = object()
        subagent_shutdowns: list[tuple[str, Any]] = []
        turn_shutdowns: list[tuple[str, Any]] = []

        async def record_subagent_shutdown(sid: str, router: Any = None) -> None:
            subagent_shutdowns.append((sid, router))

        async def record_turn_shutdown(sid: str, router: Any = None) -> None:
            turn_shutdowns.append((sid, router))

        monkeypatch.setattr(
            runner_native, "_shutdown_session_router_async", record_subagent_shutdown
        )
        monkeypatch.setattr(
            runner_native, "_shutdown_session_turn_router_async", record_turn_shutdown
        )
        monkeypatch.setattr(
            runner_native,
            "_start_subagent_router_for_native_session",
            lambda *_args, **_kwargs: (None, owned_subagent_router),
        )
        monkeypatch.setattr(
            runner_native,
            "_start_turn_router_for_native_session",
            lambda *_args, **_kwargs: owned_turn_router,
        )
        with pytest.raises(codex_app.CodexAppServerResponseError) as caught:
            await harness.launch()
        assert caught.value is refusal
        assert rollout.read_text(encoding="utf-8") == original
        assert [
            call.args[1]["modelProvider"]
            for call in client.request.call_args_list
            if call.args[0] == "thread/resume"
        ] == ["openai"]
        assert _SESSION_ID not in runner_native._AUTO_CODEX_APP_SERVERS
        assert subagent_shutdowns == [(_SESSION_ID, owned_subagent_router)]
        assert turn_shutdowns == [(_SESSION_ID, owned_turn_router)]

        subagent_shutdowns.clear()
        turn_shutdowns.clear()
        client.request.reset_mock()
        monkeypatch.setattr(
            runner_native,
            "_start_subagent_router_for_native_session",
            lambda *_args, **_kwargs: (None, None),
        )
        monkeypatch.setattr(
            runner_native,
            "_start_turn_router_for_native_session",
            lambda *_args, **_kwargs: None,
        )
        with pytest.raises(codex_app.CodexAppServerResponseError) as caught_none:
            await harness.launch()
        assert caught_none.value is refusal
        assert _SESSION_ID not in runner_native._AUTO_CODEX_APP_SERVERS
        assert subagent_shutdowns == []
        assert turn_shutdowns == []
        return
    if mode != "resume":
        result = client.request.return_value["result"]
        if mode == "nested-model":
            result["thread"]["model"] = "other/demo"
        elif mode == "nested-provider":
            result["thread"]["modelProvider"] = "other"
        elif mode == "missing-model":
            del result["model"]
        elif mode == "fake-history":
            result["historyCount"] = 3
        else:
            result[mode] = {"id": "other"} if mode == "thread" else "other"
        with pytest.raises(codex_app.CodexThreadRouteError):
            await harness.launch()
        assert _SESSION_ID not in runner_native._AUTO_CODEX_APP_SERVERS
        return
    await harness.launch()

    assert resolve_threads == [None, None, thread_id, thread_id]
    for argv, effort, limit in zip(launched, ("medium", "high"), (180000, 215000), strict=True):
        assert [arg for arg in argv if arg.startswith("model_reasoning_effort=")][-1] == (
            f'model_reasoning_effort="{effort}"'
        )
        assert [arg for arg in argv if arg.startswith("model_auto_compact_token_limit=")][-1] == (
            f"model_auto_compact_token_limit={limit}"
        )
    resume = next(
        call.args[1] for call in client.request.call_args_list if call.args[0] == "thread/resume"
    )
    assert resume["threadId"] == thread_id
    assert resume["config"]["model_reasoning_effort"] == "high"
    assert resume["config"]["model_auto_compact_token_limit"] == 215000
    assert resume["modelProvider"] == "openai"
    settings_calls = [
        call.args[1]
        for call in client.request.call_args_list
        if call.args[0] == "thread/settings/update"
    ]
    assert settings_calls[-2]["effort"] == "high"
    assert settings_calls[-1]["collaborationMode"]["settings"]["reasoning_effort"] == "high"

    bridge_dir = runner_native._AUTO_CODEX_BRIDGE_DIRS[_SESSION_ID]
    state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert state is not None and state.thread_id == thread_id
    monkeypatch.setattr(
        "omnigent.usage_export.runtime.check_live_route", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "omnigent.usage_export.runtime.link_codex_turn", lambda *_args, **_kwargs: None
    )
    turn_rpc = AsyncMock(return_value={"result": {"turn": {"id": "turn-first"}}})
    monkeypatch.setattr(codex_native_executor, "_native_delivery_request", turn_rpc)
    await codex_native_executor._start_codex_turn(
        client,
        bridge_dir=bridge_dir,
        state=state,
        input_items=[{"type": "text", "text": "first message"}],
        settings_overrides=codex_native_executor._model_effort_overrides(
            ExecutorConfig(model="fourth/demo", extra={"reasoning_effort": "xhigh"})
        ),
    )
    assert client.request.call_args.args == (
        "thread/settings/update",
        {"threadId": thread_id, "model": "fourth/demo", "effort": "high"},
    )
    assert turn_rpc.call_args.args[1] == "turn/start"
    assert turn_rpc.call_args.args[2]["model"] == "fourth/demo"


@pytest.mark.asyncio
async def test_reopen_blocks_when_materialized_codex_home_port_drifts(
    local_router_harness: _LocalRouterLaunchHarness,
) -> None:
    """Reopen validates the session's materialized config.toml port against routes.toml."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        CodexRoutedModelUnavailableError,
    )

    harness = local_router_harness
    _write_local_router(harness.home, port=15731)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(_SESSION_ID)
    codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    _write_codex_source(codex_home, base_url="http://127.0.0.1:19999/codex/omnigent")
    harness.snapshot["model_override"] = "fourth/demo"
    harness.seed_catalog(_FIVE_ROWS)

    with pytest.raises(CodexRoutedModelUnavailableError, match="port"):
        await harness.launch()
    assert harness.builds == []
    assert harness.resets == []


def test_mid_read_policy_recheck_change_and_symlink_stay_unverified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TOCTOU changes during policy read and symlinked policy files never verify as authority."""
    from omnigent.harnesses.codex_native import local_route_guard as guard

    home = tmp_path / "home"
    home.mkdir()
    route_home, _rev = _write_local_router(home, generation=1)
    calls = {"count": 0}
    real_reader = guard._read_running_local_policy_revision

    def changing_reader(path: Path) -> str | None:
        calls["count"] += 1
        value = real_reader(path)
        return value if calls["count"] == 1 else "b" * 64

    monkeypatch.setattr(guard, "_read_running_local_policy_revision", changing_reader)
    allowlist, reason = guard.read_verified_local_route_allowlist(route_home)
    assert allowlist is None
    assert reason == "recheck_changed"

    # Symlinked .cxrouter must stay unsafe and never fall back to .codex-route.
    sym_home = tmp_path / "sym-home"
    sym_home.mkdir()
    target = tmp_path / "real-cxrouter"
    _write_local_router(sym_home, route_dir_name=".codex-route")
    target.mkdir()
    (sym_home / ".cxrouter").symlink_to(target)
    resolved, unsafe = guard.resolve_local_route_home(sym_home)
    assert resolved == sym_home / ".cxrouter"
    assert unsafe is True


def test_posted_and_non_routed_assessments_and_offline_cached_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Report posted rows, skip non-local/bare picks, and keep cached reads offline."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        assess_codex_routed_model_pick,
    )

    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_local_router(home)
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())

    launch = codex_app.resolve_native_codex_launch(model=None)
    posted = assess_codex_routed_model_pick(
        "fourth/demo", launch=launch, source_home=source_home, posted_rows=_FIVE_ROWS
    )
    assert posted.status == "posted"
    assert posted.posted is True

    bare = assess_codex_routed_model_pick(
        "gpt-5.6-sol", launch=launch, source_home=source_home, posted_rows=_FIVE_ROWS
    )
    assert bare.status == "not_applicable"

    remote_launch = codex_app.NativeCodexLaunch(
        config_overrides=[
            'model_provider="remote"',
            'model_providers.remote.base_url="https://router.example.test/codex"',
        ],
        model=None,
        profile=None,
    )
    remote = assess_codex_routed_model_pick(
        "fourth/demo", launch=remote_launch, source_home=source_home, posted_rows=_FOUR_ROWS
    )
    assert remote.status == "not_applicable"

    # Offline cached read returns stored rows without invoking probe_codex_model_options.
    fingerprint = codex_app.codex_catalog_fingerprint(launch, codex_path=sys.executable)
    model_catalog_store.write_catalog("codex-native", fingerprint, _FIVE_ROWS)
    monkeypatch.setattr(
        codex_app,
        "probe_codex_model_options",
        AsyncMock(side_effect=AssertionError("cached read must stay offline")),
    )
    assert (
        codex_app.fresh_codex_launch_catalog(codex_path=sys.executable, launch=launch)
        == _FIVE_ROWS
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["retarget", "disable"])
async def test_launch_reassesses_after_catalog_discovery_and_blocks_drift(
    drift: str,
    local_router_harness: _LocalRouterLaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R1: policy drift during awaited catalog discovery must block backend start."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        CodexRoutedModelUnavailableError,
        read_routed_namespace_binding,
    )

    harness = local_router_harness
    _write_local_router(harness.home, generation=1)
    harness.snapshot["model_override"] = "alias1/demo"
    started = AsyncMock()
    monkeypatch.setattr(runner_native, "_start_native_backend", started)
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def delayed_probe(**_kwargs: Any) -> list[dict[str, Any]]:
        probe_started.set()
        await release_probe.wait()
        return _FIVE_ROWS

    monkeypatch.setattr(codex_app, "probe_codex_model_options", delayed_probe)
    launch_task = asyncio.create_task(harness.launch())
    await asyncio.wait_for(probe_started.wait(), timeout=2.0)

    if drift == "retarget":
        _write_local_router(
            harness.home,
            generation=2,
            policy=_base_policy(aliases={"alias1": "krill"}),
        )
    else:
        disabled = _base_policy()
        disabled["routes"]["fourth"]["enabled"] = False
        disabled["chain"] = ["official", "krill"]
        _write_local_router(harness.home, generation=2, policy=disabled)

    release_probe.set()
    with pytest.raises(CodexRoutedModelUnavailableError):
        await launch_task

    started.assert_not_awaited()
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(_SESSION_ID)
    assert read_routed_namespace_binding(bridge_dir) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target_kind", ["remote", "databricks_profile"])
async def test_late_local_session_model_options_cannot_overwrite_remote_provider_catalog(
    target_kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R2: an old local-routed session must not clobber a switched remote/profile catalog."""
    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_local_router(home)
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_app, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")

    if target_kind == "remote":
        target_launch = codex_app.NativeCodexLaunch(
            config_overrides=[
                'model_provider="remote"',
                'model_providers.remote.base_url="https://remote.example/v1"',
            ],
            model=None,
            profile=None,
        )
    else:
        target_launch = codex_app.NativeCodexLaunch(
            config_overrides=[],
            model=None,
            profile="dbx",
        )
        monkeypatch.setattr(
            codex_app, "_read_databrickscfg_host", lambda _profile: "https://workspace.example"
        )
    monkeypatch.setattr(codex_app, "resolve_native_codex_launch", lambda **_kwargs: target_launch)
    target_fp = codex_app.codex_catalog_fingerprint(target_launch, codex_path=sys.executable)
    model_catalog_store.write_catalog("codex-native", target_fp, _FIVE_ROWS)

    session_home = tmp_path / "session-codex-home"
    _write_codex_source(session_home, base_url="http://127.0.0.1:15731/codex/omnigent")
    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    fake_client = _FakeCodexClient("ws://127.0.0.1:43211", "omnigent-codex-native-runner")
    fake_client.model_list_responses = [{"result": {"data": _FOUR_ROWS}}]
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *args, **kwargs: fake_client)

    async def fake_launch(session_id: str, *args: Any, **kwargs: Any) -> SessionResourceView:
        del args, kwargs
        return SessionResourceView(
            id="terminal_codex_main",
            type="terminal",
            session_id=session_id,
            name="codex:main",
            metadata={"running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal", fake_launch
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = uuid.uuid4().hex
    async with _runner_client(app) as client:
        codex_native_bridge.write_bridge_state(
            codex_native_bridge.bridge_dir_for_bridge_id(session_id),
            codex_native_bridge.CodexNativeBridgeState(
                session_id=session_id,
                socket_path="ws://127.0.0.1:43211",
                thread_id="thread_old_local",
                codex_home=str(session_home),
            ),
        )
        init = RunnerSessionInitEnvelope(
            protocol_version=2,
            server_version="0.14.0",
            session_id=session_id,
            agent_id="test-agent",
            suppress_recovery_turn=True,
            snapshot=RunnerSessionInitSnapshot(
                created_at=0,
                updated_at=0,
                harness_override="codex-native",
            ),
        )
        created = await client.post(
            "/v1/sessions",
            json={
                "session_id": session_id,
                "agent_id": "test-agent",
                "session_init": init.model_dump(mode="json"),
            },
        )
        assert created.status_code == 201, created.text
        resp = await client.get(f"/v1/sessions/{session_id}/codex-model-options")
        assert resp.status_code == 200, resp.text
        assert [row["id"] for row in resp.json()["models"]] == [row["id"] for row in _FOUR_ROWS]
        await asyncio.gather(
            *[
                task
                for task in asyncio.all_tasks()
                if getattr(task.get_coro(), "__name__", "") == "_write_back_codex_catalog"
            ]
        )

    assert model_catalog_store.read_catalog("codex-native", target_fp) == _FIVE_ROWS


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "refused", "cleanup", "lost", "unchanged", "stopped"])
async def test_live_model_change_updates_binding_and_reset_clears_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    """RED-R3a: live model_change keeps alias binding in sync and explicit reset clears it."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        assess_codex_routed_model_pick,
        read_routed_namespace_binding,
    )

    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_local_router(home, generation=1)
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")

    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    fake_client = _FakeCodexClient("ws://127.0.0.1:43212", "omnigent-codex-native-runner")
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *args, **kwargs: fake_client)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = uuid.uuid4().hex
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(session_id)
    session_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    _write_codex_source(session_home)
    async with _runner_client(app) as client:
        codex_native_bridge.write_bridge_state(
            bridge_dir,
            codex_native_bridge.CodexNativeBridgeState(
                session_id=session_id,
                socket_path="ws://127.0.0.1:43212",
                thread_id="thread_live_alias",
                codex_home=str(session_home),
            ),
        )
        init = RunnerSessionInitEnvelope(
            protocol_version=2,
            server_version="0.14.0",
            session_id=session_id,
            agent_id="test-agent",
            suppress_recovery_turn=True,
            snapshot=RunnerSessionInitSnapshot(
                created_at=0,
                updated_at=0,
                harness_override="codex-native",
            ),
        )
        created = await client.post(
            "/v1/sessions",
            json={
                "session_id": session_id,
                "agent_id": "test-agent",
                "session_init": init.model_dump(mode="json"),
            },
        )
        assert created.status_code == 201, created.text
        switched = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "model_change", "model": "alias1/demo"},
        )
        assert switched.status_code == 204, switched.text
        binding = read_routed_namespace_binding(bridge_dir)
        assert binding is not None
        assert binding.pick == "alias1/demo"
        assert binding.kind == "alias"
        assert binding.target == "fourth"

        _write_local_router(home, generation=2, policy=_base_policy(aliases={"alias1": "krill"}))
        launch = codex_app.resolve_native_codex_launch(model=None)
        reopened = assess_codex_routed_model_pick(
            "alias1/demo",
            launch=launch,
            source_home=source_home,
            codex_home=session_home,
            bridge_dir=bridge_dir,
        )
        assert reopened.status == "unavailable"
        assert reopened.reason == "alias_retargeted"

        reselected = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "model_change", "model": "alias1/demo"},
        )
        assert reselected.status_code == 204, reselected.text
        updated_binding = read_routed_namespace_binding(bridge_dir)
        assert updated_binding is not None
        assert updated_binding.target == "krill"

        from omnigent.inner import codex_native_executor

        applied = ["alias1/demo"]
        delivered: list[str] = []

        async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "thread/settings/update" and "model" in params:
                if fault == "refused":
                    return {"result": None}
                if fault == "unchanged":
                    raise TimeoutError
                applied.append(params["model"])
                if fault == "lost":
                    raise TimeoutError
            if method == "thread/read":
                return {"result": {"thread": {"id": params["threadId"], "model": applied[-1]}}}
            if method == "turn/start":
                delivered.append(params.get("model", applied[-1]))
                return {"result": {"turn": {"id": "after-reset"}}}
            return {"result": {"data": []}}

        monkeypatch.setattr(fake_client, "request", request)
        reset = {"type": "model_change", "model": None}
        url = f"/v1/sessions/{session_id}/events"
        if fault == "stopped":
            codex_native_bridge.record_app_server_stopped(bridge_dir)
            connect = AsyncMock(side_effect=ConnectionRefusedError("already stopped"))
            monkeypatch.setattr(fake_client, "connect", connect)
            cold = await client.post(url, json=reset)
            assert cold.status_code == 204
            connect.assert_not_awaited()
            assert read_routed_namespace_binding(bridge_dir) is None
            assert not delivered
            return
        state = codex_native_bridge.read_bridge_state(bridge_dir)
        assert state is not None
        monkeypatch.setattr(
            "omnigent.usage_export.runtime.check_live_route", lambda *a, **kw: None
        )
        monkeypatch.setattr("omnigent.usage_export.runtime.link_codex_turn", lambda *a, **kw: None)

        async def next_turn() -> None:
            await codex_native_executor._start_codex_turn(
                fake_client,
                bridge_dir=bridge_dir,
                state=state,
                input_items=[{"type": "text", "text": "after reset"}],
                settings_overrides={},
            )

        if fault:
            with monkeypatch.context() as failures:
                if fault == "cleanup":
                    unlink = Path.unlink

                    def fail_binding_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
                        if path.name == ".omnigent-routed-namespace.json":
                            raise PermissionError("synthetic cleanup failure")
                        unlink(path, *args, **kwargs)

                    failures.setattr(Path, "unlink", fail_binding_unlink)
                failed = await client.post(url, json=reset)
                assert failed.status_code >= 400
                assert read_routed_namespace_binding(bridge_dir) == updated_binding
                assert not delivered
            if fault in ("cleanup", "lost", "unchanged"):
                assert failed.json()["error"] == "codex_native_settings_update_timeout"
                if fault == "unchanged":
                    with pytest.raises(codex_native_executor._CodexNativeSettingsUpdateFailed):
                        await next_turn()
                    assert not delivered
                else:
                    await next_turn()
                    assert applied == ["alias1/demo", "cxrouter/demo"]
                    assert delivered == ["cxrouter/demo"]
                    assert read_routed_namespace_binding(bridge_dir) is None
                    assert (
                        codex_native_bridge.read_codex_config_model(bridge_dir) == "cxrouter/demo"
                    )
                    return
            fault = None
        cleared = await client.post(url, json=reset)
        assert cleared.status_code == 204, cleared.text
        assert read_routed_namespace_binding(bridge_dir) is None
        assert applied[-1] == "cxrouter/demo"
        assert codex_native_bridge.read_codex_config_model(bridge_dir) == "cxrouter/demo"
        await next_turn()
        assert delivered == ["cxrouter/demo"]


@pytest.mark.asyncio
async def test_alias_launch_fails_closed_when_binding_write_fails(
    local_router_harness: _LocalRouterLaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R3b: losing namespace binding persistence on alias launch must block startup."""
    from omnigent.harnesses.codex_native import local_route_guard as guard

    harness = local_router_harness
    _write_local_router(harness.home, generation=1)
    harness.snapshot["model_override"] = "alias1/demo"
    harness.seed_catalog(_FOUR_ROWS)
    started = AsyncMock()
    monkeypatch.setattr(runner_native, "_start_native_backend", started)
    real_replace = guard.os.replace

    def fail_binding_replace(src: Any, dst: Any) -> None:
        if Path(dst).name == guard._ROUTED_NAMESPACE_RECORD:
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(guard.os, "replace", fail_binding_replace)

    with pytest.raises(guard.CodexRoutedModelUnavailableError) as exc_info:
        await harness.launch()

    assert exc_info.value.assessment.reason == "binding_write_failed"
    started.assert_not_awaited()


def test_invalid_routing_fails_closed_before_unverified_and_redacts_zone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R4: malformed URL and wrong zone must fail closed even on unsafe/unreadable state."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        CodexRoutedModelUnavailableError,
        assess_codex_routed_model_pick,
    )

    source_home = tmp_path / "codex-home"
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    launch = codex_app.NativeCodexLaunch(config_overrides=[], model=None, profile=None)

    sym_home = tmp_path / "sym-home"
    sym_home.mkdir()
    target = tmp_path / "real-cxrouter"
    target.mkdir()
    (sym_home / ".cxrouter").symlink_to(target)
    _write_codex_source(source_home, base_url="http://127.0.0.1:15731/codex?bad=1")
    malformed = assess_codex_routed_model_pick(
        "fourth/demo", launch=launch, source_home=source_home, base=sym_home
    )
    assert malformed.status == "invalid_routing"
    assert malformed.reason == "invalid_router_url"

    bad_routes_home = tmp_path / "bad-routes-home"
    route_home, _ = _write_local_router(bad_routes_home)
    (route_home / "routes.toml").write_text("not = [valid toml", encoding="utf-8")
    sentinel_zone = "sentinel-secret-zone"
    _write_codex_source(source_home, base_url=f"http://127.0.0.1:15731/codex/{sentinel_zone}")
    bad_zone = assess_codex_routed_model_pick(
        "fourth/demo", launch=launch, source_home=source_home, base=bad_routes_home
    )
    assert bad_zone.status == "invalid_routing"
    assert bad_zone.reason == "zone_mismatch"
    assert sentinel_zone not in str(CodexRoutedModelUnavailableError(bad_zone))


def test_symlinked_relay_db_and_policy_files_stay_unverified(tmp_path: Path) -> None:
    """RED-R5: symlinked relay.db or local-policy.toml must never verify as authority."""
    from omnigent.harnesses.codex_native import local_route_guard as guard

    home_db = tmp_path / "home-db"
    route_home_db, _ = _write_local_router(home_db)
    real_db = tmp_path / "real-relay.db"
    (route_home_db / "relay.db").rename(real_db)
    (route_home_db / "relay.db").symlink_to(real_db)
    assert guard.read_verified_local_route_allowlist(route_home_db) == (
        None,
        "policy_unavailable",
    )

    home_pol = tmp_path / "home-pol"
    route_home_pol, _ = _write_local_router(home_pol)
    real_pol = tmp_path / "real-policy.toml"
    (route_home_pol / "local-policy.toml").rename(real_pol)
    (route_home_pol / "local-policy.toml").symlink_to(real_pol)
    assert guard.read_verified_local_route_allowlist(route_home_pol) == (
        None,
        "policy_unavailable",
    )


def test_relay_db_replaced_with_symlink_during_read_stays_unverified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R5b: swapping relay.db to a symlink between lstat and connect returns unverified."""
    from omnigent.harnesses.codex_native import local_route_guard as guard

    home = tmp_path / "home-swap"
    route_home, _ = _write_local_router(home)
    real_db = tmp_path / "swapped-relay.db"
    db_path = route_home / "relay.db"
    real_connect = guard.sqlite3.connect

    def swapping_connect(target: Any, *args: Any, **kwargs: Any) -> Any:
        if not db_path.is_symlink():
            db_path.rename(real_db)
            db_path.symlink_to(real_db)
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(guard.sqlite3, "connect", swapping_connect)
    assert guard.read_verified_local_route_allowlist(route_home) == (
        None,
        "policy_unavailable",
    )


@pytest.mark.asyncio
async def test_launch_reassesses_after_endpoint_admission_patch(
    local_router_harness: _LocalRouterLaunchHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R2-1: policy drift during endpoint admission PATCH must block backend start."""
    from omnigent.harnesses.codex_native.local_route_guard import (
        CodexRoutedModelUnavailableError,
        read_routed_namespace_binding,
    )

    harness = local_router_harness
    _write_local_router(harness.home, generation=1)
    harness.snapshot["model_override"] = "alias1/demo"
    harness.seed_catalog(_FIVE_ROWS)
    started = AsyncMock()
    monkeypatch.setattr(runner_native, "_start_native_backend", started)
    monkeypatch.setattr(
        codex_app,
        "native_codex_launched_endpoint",
        lambda *_a, **_k: "openai/local-router",
    )
    real_patch = harness.server_client.patch

    async def drifting_patch(*args: Any, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        if LAUNCHED_ENDPOINT_LABEL in (body.get("labels") or {}):
            _write_local_router(
                harness.home,
                generation=2,
                policy=_base_policy(aliases={"alias1": "krill"}),
            )
        return await real_patch(*args, **kwargs)

    monkeypatch.setattr(harness.server_client, "patch", drifting_patch)

    with pytest.raises(CodexRoutedModelUnavailableError) as exc_info:
        await harness.launch()

    assert exc_info.value.assessment.reason == "alias_retargeted"
    started.assert_not_awaited()
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(_SESSION_ID)
    assert read_routed_namespace_binding(bridge_dir) is None


@pytest.mark.asyncio
async def test_remote_private_config_with_local_profile_preserves_omitted_pick(
    local_router_harness: _LocalRouterLaunchHarness,
) -> None:
    """RED-R2-2: stale remote private config must not reset pick when profile selects local."""
    harness = local_router_harness
    _write_local_router(harness.home, generation=1)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(_SESSION_ID)
    codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    _write_codex_source(codex_home, base_url="https://remote.example/v1")
    (harness.source_home / "localroute.config.toml").write_text(
        'model_provider = "openai"\nopenai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n',
        encoding="utf-8",
    )
    harness.snapshot["terminal_launch_args"] = ["-p", "localroute"]
    harness.snapshot["model_override"] = "fourth/demo"
    harness.seed_catalog(_FOUR_ROWS)

    await harness.launch()

    assert harness.builds[0]["model"] == "fourth/demo"
    assert harness.snapshot["model_override"] == "fourth/demo"
    assert harness.resets == []
    assert harness.notices == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing_config_remote", "missing_config_dbx", "provider_mismatch"]
)
async def test_write_back_skips_missing_config_and_provider_mismatch(
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R2-3: missing session config or mismatched model_provider must skip write-back."""
    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_codex_source(source_home, base_url="https://remote.example/v1")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")

    if case == "missing_config_dbx":
        target_launch = codex_app.NativeCodexLaunch([], None, "dbx")
        monkeypatch.setattr(
            codex_app, "_read_databrickscfg_host", lambda _p: "https://workspace.example"
        )
    elif case == "provider_mismatch":
        target_launch = codex_app.NativeCodexLaunch(['model_provider="prov_b"'], None, None)
    else:
        target_launch = codex_app.NativeCodexLaunch(
            [
                'model_provider="remote"',
                'model_providers.remote.base_url="https://remote.example/v1"',
            ],
            None,
            None,
        )
    monkeypatch.setattr(codex_app, "resolve_native_codex_launch", lambda **_kw: target_launch)
    target_fp = codex_app.codex_catalog_fingerprint(target_launch, codex_path=sys.executable)
    model_catalog_store.write_catalog("codex-native", target_fp, _FIVE_ROWS)

    session_home = tmp_path / "session-codex-home"
    session_home.mkdir()
    if case == "provider_mismatch":
        (session_home / "config.toml").write_text('model_provider = "prov_a"\n', encoding="utf-8")

    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    fake_client = _FakeCodexClient("ws://127.0.0.1:43215", "omnigent-codex-native-runner")
    fake_client.model_list_responses = [{"result": {"data": _FOUR_ROWS}}]
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *a, **kw: fake_client)

    async def fake_launch(session_id: str, *a: Any, **kw: Any) -> SessionResourceView:
        del a, kw
        return SessionResourceView(
            id="terminal_codex_main",
            type="terminal",
            session_id=session_id,
            name="codex:main",
            metadata={"running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal", fake_launch
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = uuid.uuid4().hex
    async with _runner_client(app) as client:
        codex_native_bridge.write_bridge_state(
            codex_native_bridge.bridge_dir_for_bridge_id(session_id),
            codex_native_bridge.CodexNativeBridgeState(
                session_id=session_id,
                socket_path="ws://127.0.0.1:43215",
                thread_id="thread_missing_cfg",
                codex_home=str(session_home),
            ),
        )
        init = RunnerSessionInitEnvelope(
            protocol_version=2,
            server_version="0.14.0",
            session_id=session_id,
            agent_id="test-agent",
            suppress_recovery_turn=True,
            snapshot=RunnerSessionInitSnapshot(
                created_at=0,
                updated_at=0,
                harness_override="codex-native",
            ),
        )
        created = await client.post(
            "/v1/sessions",
            json={
                "session_id": session_id,
                "agent_id": "test-agent",
                "session_init": init.model_dump(mode="json"),
            },
        )
        assert created.status_code == 201, created.text
        resp = await client.get(f"/v1/sessions/{session_id}/codex-model-options")
        assert resp.status_code == 200, resp.text
        await asyncio.gather(
            *[
                task
                for task in asyncio.all_tasks()
                if getattr(task.get_coro(), "__name__", "") == "_write_back_codex_catalog"
            ]
        )

    assert model_catalog_store.read_catalog("codex-native", target_fp) == _FIVE_ROWS


@pytest.mark.asyncio
async def test_live_model_change_prevalidates_and_fails_on_binding_write_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R2-4: live model_change must reject blocked picks and binding persistence errors."""
    from omnigent.harnesses.codex_native import local_route_guard as guard

    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    disabled = _base_policy()
    disabled["routes"]["fourth"]["enabled"] = False
    disabled["chain"] = ["official", "krill"]
    _write_local_router(home, generation=1, policy=disabled)
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")

    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    sent_methods: list[str] = []

    class _RecordingClient(_FakeCodexClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            sent_methods.append(method)
            return await super().request(method, params)

    fake_client = _RecordingClient("ws://127.0.0.1:43216", "omnigent-codex-native-runner")
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *a, **kw: fake_client)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = uuid.uuid4().hex
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(session_id)
    session_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    _write_codex_source(session_home)
    async with _runner_client(app) as client:
        codex_native_bridge.write_bridge_state(
            bridge_dir,
            codex_native_bridge.CodexNativeBridgeState(
                session_id=session_id,
                socket_path="ws://127.0.0.1:43216",
                thread_id="thread_live_guard",
                codex_home=str(session_home),
            ),
        )
        init = RunnerSessionInitEnvelope(
            protocol_version=2,
            server_version="0.14.0",
            session_id=session_id,
            agent_id="test-agent",
            suppress_recovery_turn=True,
            snapshot=RunnerSessionInitSnapshot(
                created_at=0,
                updated_at=0,
                harness_override="codex-native",
            ),
        )
        created = await client.post(
            "/v1/sessions",
            json={
                "session_id": session_id,
                "agent_id": "test-agent",
                "session_init": init.model_dump(mode="json"),
            },
        )
        assert created.status_code == 201, created.text

        blocked = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "model_change", "model": "fourth/demo"},
        )
        assert blocked.status_code == 409, blocked.text
        assert "thread/settings/update" not in sent_methods

        _write_local_router(home, generation=2, policy=_base_policy())
        prior = guard.RoutedNamespaceBinding(
            pick="krill/demo",
            namespace="krill",
            kind="route",
            target="krill",
            route_home=str((home / ".cxrouter").absolute()),
            source_home=str(source_home.resolve()),
            port=15731,
            zone="omnigent",
        )
        assert guard.write_routed_namespace_binding(bridge_dir, prior)
        real_replace = guard.os.replace

        def fail_binding_replace(src: Any, dst: Any) -> None:
            if Path(dst).name == guard._ROUTED_NAMESPACE_RECORD:
                raise OSError("disk full")
            real_replace(src, dst)

        monkeypatch.setattr(guard.os, "replace", fail_binding_replace)
        write_failed = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "model_change", "model": "alias1/demo"},
        )
        assert write_failed.status_code == 503, write_failed.text
        assert "X-Omnigent-Model-Applied" not in write_failed.headers
        assert "thread/settings/update" not in sent_methods
        assert guard.read_routed_namespace_binding(bridge_dir) == prior


def test_relay_db_wal_reads_from_private_copy_and_rejects_wal_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R2-5: WAL revision reads stay off route_home and reject symlinked relay.db-wal."""
    from omnigent.harnesses.codex_native import local_route_guard as guard

    home = tmp_path / "home-wal"
    route_home, disk_rev = _write_local_router(home, write_db=False)
    assert disk_rev is not None
    db_path = route_home / "relay.db"
    holder = sqlite3.connect(db_path)
    try:
        holder.execute("PRAGMA journal_mode=WAL")
        holder.execute("CREATE TABLE runtime (key TEXT PRIMARY KEY, value TEXT)")
        holder.execute(
            "INSERT INTO runtime (key, value) VALUES (?, ?)",
            ("local_policy_revision", json.dumps(disk_rev)),
        )
        holder.commit()
        assert Path(f"{db_path}-wal").exists()

        connected_targets: list[str] = []
        real_connect = guard.sqlite3.connect

        def spy_connect(target: Any, *args: Any, **kwargs: Any) -> Any:
            connected_targets.append(str(target))
            return real_connect(target, *args, **kwargs)

        monkeypatch.setattr(guard.sqlite3, "connect", spy_connect)
        allowlist, reason = guard.read_verified_local_route_allowlist(route_home)
        assert allowlist is not None
        assert reason == "verified"
        assert len(connected_targets) == 1
        assert guard.read_verified_local_route_allowlist(route_home)[1] == "verified"
        assert len(connected_targets) == 1
        holder.execute("UPDATE runtime SET value=?", (json.dumps("e" * 64),))
        holder.commit()
        assert guard.read_verified_local_route_allowlist(route_home) == (None, "revision_mismatch")
        assert len(connected_targets) == 2
        for target in connected_targets:
            assert str(route_home) not in target
            assert str(route_home.resolve()) not in target

        wal_path = Path(f"{db_path}-wal")
        real_wal = tmp_path / "real.db-wal"
        wal_path.rename(real_wal)
        wal_path.symlink_to(real_wal)
        assert guard.read_verified_local_route_allowlist(route_home) == (
            None,
            "policy_unavailable",
        )
    finally:
        holder.close()


@pytest.mark.asyncio
async def test_forced_refresh_across_policy_generations_does_not_join_obsolete_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RED-R2-6: forced refresh under G2 must start a G2 probe instead of joining G1."""
    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_app, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)

    policy_g1 = _base_policy()
    policy_g1["routes"].pop("fourth")
    policy_g1["chain"] = ["official", "krill"]
    policy_g1["aliases"] = {}
    _write_local_router(home, generation=1, policy=policy_g1)
    launch = codex_app.resolve_native_codex_launch(model=None)
    fp_g1 = codex_app.codex_catalog_fingerprint(launch, codex_path=sys.executable)

    g1_started = asyncio.Event()
    release_g1 = asyncio.Event()
    probe_calls = 0

    async def scripted_probe(**_kwargs: Any) -> list[dict[str, Any]]:
        nonlocal probe_calls
        probe_calls += 1
        if probe_calls == 1:
            g1_started.set()
            await release_g1.wait()
            return _FOUR_ROWS
        return _FIVE_ROWS

    monkeypatch.setattr(codex_app, "probe_codex_model_options", scripted_probe)
    g1_task = asyncio.create_task(
        codex_app.codex_launch_catalog(codex_path=sys.executable, launch=launch)
    )
    await asyncio.wait_for(g1_started.wait(), timeout=2.0)

    _write_local_router(home, generation=2, policy=_base_policy())
    fp_g2 = codex_app.codex_catalog_fingerprint(launch, codex_path=sys.executable)
    assert fp_g1 != fp_g2

    g2_rows = await asyncio.wait_for(
        codex_app.codex_launch_catalog(codex_path=sys.executable, launch=launch, refresh="force"),
        timeout=2.0,
    )
    release_g1.set()
    g1_rows = await g1_task

    assert probe_calls == 2
    assert g2_rows == _FIVE_ROWS
    assert g1_rows is None
    assert model_catalog_store.read_catalog("codex-native", fp_g1) is None
    assert model_catalog_store.read_catalog("codex-native", fp_g2) == _FIVE_ROWS


@pytest.mark.asyncio
async def test_live_model_change_unreachable_recovery_failure_preserves_prior_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """QA-RED: failed unreachable-backend recovery returning 503 must preserve prior binding."""
    from omnigent.harnesses.codex_native import local_route_guard as guard
    from omnigent.runner.resource_registry import CODEX_NATIVE_TERMINAL_ROLE
    from omnigent.terminals import TerminalRegistry

    home = tmp_path / "home"
    source_home = tmp_path / "codex-home"
    home.mkdir()
    _write_local_router(home, generation=1)
    _write_codex_source(source_home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")

    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    connect_calls = 0

    class _RefusingClient(_FakeCodexClient):
        async def connect(self) -> None:
            nonlocal connect_calls
            connect_calls += 1
            raise ConnectionRefusedError("down")

    fake_client = _RefusingClient("ws://127.0.0.1:43217", "omnigent-codex-native-runner")
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *a, **kw: fake_client)
    monkeypatch.setattr(
        SessionResourceRegistry,
        "terminal_resource_role",
        lambda *_a, **_k: CODEX_NATIVE_TERMINAL_ROLE,
    )
    session_id = uuid.uuid4().hex
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(session_id)
    session_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    _write_codex_source(session_home)
    teardown_calls = 0

    async def fake_teardown(conv_id: str, **_kwargs: Any) -> None:
        nonlocal teardown_calls
        teardown_calls += 1
        runner_native._AUTO_CODEX_APP_SERVERS.pop(conv_id, None)
        (bridge_dir / "state.json").unlink(missing_ok=True)

    monkeypatch.setattr(runner_native, "teardown_codex_native_app_server", fake_teardown)
    from tests.runner.helpers import make_test_terminal_instance

    terminal_registry = TerminalRegistry()
    terminal_registry._by_conversation.setdefault(session_id, {})[("codex", "main")] = (
        make_test_terminal_instance("codex", "main", tmp_path)
    )
    runner_native._AUTO_CODEX_APP_SERVERS[session_id] = type(
        "_OwnedBackend", (), {"bridge_dir": bridge_dir, "proc": None}
    )()  # type: ignore[assignment]
    try:
        app = create_runner_app(
            process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
            terminal_registry=terminal_registry,
            spec_resolver=resolve_spec,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )
        async with _runner_client(app) as client:
            codex_native_bridge.write_bridge_state(
                bridge_dir,
                codex_native_bridge.CodexNativeBridgeState(
                    session_id=session_id,
                    socket_path="ws://127.0.0.1:43217",
                    thread_id="thread_refused",
                    codex_home=str(session_home),
                ),
            )
            prior = guard.RoutedNamespaceBinding(
                pick="krill/demo",
                namespace="krill",
                kind="route",
                target="krill",
                route_home=str((home / ".cxrouter").absolute()),
                source_home=str(source_home.resolve()),
                port=15731,
                zone="omnigent",
            )
            assert guard.write_routed_namespace_binding(bridge_dir, prior)
            init = RunnerSessionInitEnvelope(
                protocol_version=2,
                server_version="0.14.0",
                session_id=session_id,
                agent_id="test-agent",
                suppress_recovery_turn=True,
                snapshot=RunnerSessionInitSnapshot(
                    created_at=0,
                    updated_at=0,
                    harness_override="codex-native",
                ),
            )
            created = await client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": "test-agent",
                    "session_init": init.model_dump(mode="json"),
                },
            )
            assert created.status_code == 201, created.text
            monkeypatch.setattr(
                "omnigent.runner.native.orchestration._auto_create_codex_terminal",
                AsyncMock(side_effect=RuntimeError("recovery failed")),
            )
            resp = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "model_change", "model": "alias1/demo"},
            )
            assert connect_calls == 1
            assert teardown_calls == 1
            assert resp.status_code == 503, resp.text
            assert guard.read_routed_namespace_binding(bridge_dir) == prior
    finally:
        runner_native._AUTO_CODEX_APP_SERVERS.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_status", "expected_reason"),
    [
        ("rev_optin_allowed", "hidden", "temporarily_omitted"),
        ("rev_flag_blocked", "unavailable", "reviewer_only"),
        ("rev_flag_alias_blocked", "unavailable", "reviewer_only"),
        ("legacy_reviewer_blocked", "unavailable", "reviewer_only"),
        ("standalone_omitted_allowed", "hidden", "temporarily_omitted"),
        ("invalid_non_bool_reviewer_only", "unverified", "policy_invalid"),
        ("invalid_chain_reviewer_only", "unverified", "policy_invalid"),
    ],
)
async def test_local_policy_fallback_reviewer_only_parity(
    case: str,
    expected_status: str,
    expected_reason: str,
    local_router_harness: _LocalRouterLaunchHarness,
) -> None:
    """Local-policy fallback matches Kit primary_ids semantics for reviewer_only flags."""
    from omnigent.harnesses.codex_native.local_route_guard import assess_codex_routed_model_pick

    harness = local_router_harness
    policy = _base_policy()
    policy["routes"]["rev-optin"] = {
        "kind": "backend",
        "enabled": True,
        "reviewer_only": False,
        "upstream": "https://rev-optin.example/v1",
    }
    policy["routes"]["rev-flag"] = {
        "kind": "backend",
        "enabled": True,
        "reviewer_only": True,
        "upstream": "https://rev-flag.example/v1",
    }
    policy["routes"]["rev-legacy"] = {
        "kind": "backend",
        "enabled": True,
        "upstream": "https://rev-legacy.example/v1",
    }
    policy["routes"]["standalone"] = {
        "kind": "backend",
        "enabled": True,
        "upstream": "https://standalone.example/v1",
    }
    policy["reviewer_chain"] = ["rev-optin", "rev-legacy"]
    policy["aliases"]["rev-flag-alias"] = "rev-flag"

    pick = "rev-optin/demo"
    if case == "rev_flag_blocked":
        pick = "rev-flag/demo"
    elif case == "rev_flag_alias_blocked":
        pick = "rev-flag-alias/demo"
    elif case == "legacy_reviewer_blocked":
        pick = "rev-legacy/demo"
    elif case == "standalone_omitted_allowed":
        pick = "standalone/demo"
    elif case == "invalid_non_bool_reviewer_only":
        policy["routes"]["rev-optin"]["reviewer_only"] = "true"
    elif case == "invalid_chain_reviewer_only":
        policy["routes"]["fourth"]["reviewer_only"] = True

    _write_local_router(harness.home, policy=policy)
    assessment = assess_codex_routed_model_pick(
        pick,
        launch=harness.shape(),
        source_home=harness.source_home,
        use_kit_resolve=False,
    )
    assert assessment.status == expected_status
    assert assessment.reason == expected_reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "correct",
        "wrong-provider",
        "wrong-model",
        "model-omitted",
        "model-null",
        "rejected",
        "null-result",
        "wrong-result",
    ],
)
async def test_codex_discover_thread_backfills_routed_namespace_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Fresh discovery and rollout reset backfill thread_id without clobbering switches."""
    from omnigent.harnesses.codex_native import bridge as codex_native_bridge
    from omnigent.harnesses.codex_native import forwarder as codex_forwarder
    from omnigent.harnesses.codex_native import local_route_guard as guard
    from omnigent.runner.native import orchestration as runner_native

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://runner.test")
    forward = AsyncMock()
    monkeypatch.setattr(codex_forwarder, "supervise_forwarder", forward)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    class _NoopResp:
        status_code = 200

    class _NoopClient:
        async def __aenter__(self) -> _NoopClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def patch(self, *_args: Any, **_kwargs: Any) -> _NoopResp:
            return _NoopResp()

    monkeypatch.setattr("omnigent.cli_auth.open_server_client", lambda *_a, **_kw: _NoopClient())

    def _binding(pick: str, thread_id: str | None) -> guard.RoutedNamespaceBinding:
        return guard.RoutedNamespaceBinding(
            pick=pick,
            namespace=pick.split("/", 1)[0],
            kind="route",
            target=pick.split("/", 1)[0],
            route_home="/opt/work/omnigent/fork/cxrouter",
            source_home="/opt/work/omnigent/fork/codex-home",
            port=15731,
            zone="omnigent",
            host="HOSTA",
            harness="codex-native",
            binding_ref="bind_alpha_1",
            thread_id=thread_id,
        )

    async def events():
        thread: dict[str, object] = {
            "id": "thr_fresh_1",
            "modelProvider": "wrong" if case == "wrong-provider" else "openai",
        }
        if case in ("correct", "wrong-provider", "wrong-model"):
            thread["model"] = "beta/demo-a" if case == "wrong-model" else "alpha/demo-a"
        elif case == "model-null":
            thread["model"] = None
        yield {"method": "thread/started", "params": {"thread": thread}}

    event_client = SimpleNamespace(
        iter_events=events, request=AsyncMock(return_value={"result": {}}), close=AsyncMock()
    )
    if case == "rejected":
        event_client.request.side_effect = RuntimeError("synthetic settings refusal")
    elif case == "null-result":
        event_client.request.return_value = {"result": None}
    elif case == "wrong-result":
        event_client.request.return_value = {"result": {"model": "beta/demo-a"}}

    # 1. Fresh launch with thread_id=None gets backfilled.
    sid_fresh = "sess_fresh"
    bdir_fresh = tmp_path / sid_fresh
    initial = _binding("alpha/demo-a", None)
    assert guard.write_routed_namespace_binding(bdir_fresh, initial)
    published: list[str | None] = []
    original_write = codex_native_bridge.write_bridge_state

    def observe_publication(
        directory: Path, state: codex_native_bridge.CodexNativeBridgeState
    ) -> None:
        if directory == bdir_fresh:
            route = guard.read_routed_namespace_binding(directory)
            published.append(route.thread_id if route else None)
        original_write(directory, state)

    monkeypatch.setattr(codex_native_bridge, "write_bridge_state", observe_publication)
    srv_fresh = SimpleNamespace(workspace_profile=None)
    runner_native._AUTO_CODEX_APP_SERVERS[sid_fresh] = srv_fresh  # type: ignore[assignment]
    try:
        await runner_native._codex_discover_thread_and_forward(
            session_id=sid_fresh,
            bridge_dir=bdir_fresh,
            codex_ws_url="ws://127.0.0.1:19999",
            codex_home=tmp_path / "ch_fresh",
            workspace="/opt/work/omnigent/fork/wt-demo",
            event_client=event_client,  # type: ignore[arg-type]
            routing_summary="alpha",
            app_server=srv_fresh,  # type: ignore[arg-type]
            routed_binding=initial,
            routed_model_provider="openai",
        )
    finally:
        runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_fresh, None)
    after_fresh = guard.read_routed_namespace_binding(bdir_fresh)
    if case in ("wrong-provider", "wrong-model", "rejected", "null-result", "wrong-result"):
        assert published == [] and after_fresh == initial
        forward.assert_not_awaited()
        return
    assert published == ["thr_fresh_1"]
    forward.assert_awaited_once()
    if case in ("model-omitted", "model-null"):
        event_client.request.assert_awaited_once_with(
            "thread/settings/update", {"threadId": "thr_fresh_1", "model": "alpha/demo-a"}
        )
        return
    assert after_fresh is not None and after_fresh.thread_id == "thr_fresh_1"

    # 2. Unreadable-rollout fallback replaces prior broken thread_id matching expected_binding.
    sid_reset = "sess_reset"
    bdir_reset = tmp_path / sid_reset
    broken = _binding("alpha/demo-a", "thr_broken")
    assert guard.write_routed_namespace_binding(bdir_reset, broken)
    monkeypatch.setattr(
        codex_forwarder,
        "wait_for_thread_started",
        lambda *_a, **_kw: asyncio.sleep(0, result="thr_fresh_2"),
    )
    srv_reset = SimpleNamespace(workspace_profile=None)
    runner_native._AUTO_CODEX_APP_SERVERS[sid_reset] = srv_reset  # type: ignore[assignment]
    try:
        await runner_native._codex_discover_thread_and_forward(
            session_id=sid_reset,
            bridge_dir=bdir_reset,
            codex_ws_url="ws://127.0.0.1:19999",
            codex_home=tmp_path / "ch_reset",
            workspace="/opt/work/omnigent/fork/wt-demo",
            event_client=event_client,  # type: ignore[arg-type]
            routing_summary="alpha",
            app_server=srv_reset,  # type: ignore[arg-type]
            routed_binding=broken,
            routed_model_provider="openai",
        )
    finally:
        runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_reset, None)
    after_reset = guard.read_routed_namespace_binding(bdir_reset)
    assert after_reset is not None and after_reset.thread_id == "thr_fresh_2"

    # 3. Concurrent live switch is NOT clobbered.
    sid_switch = "sess_switch"
    bdir_switch = tmp_path / sid_switch
    switched = _binding("beta/demo-a", "thr_beta")
    assert guard.write_routed_namespace_binding(bdir_switch, switched)
    srv_switch = SimpleNamespace(workspace_profile=None)
    runner_native._AUTO_CODEX_APP_SERVERS[sid_switch] = srv_switch  # type: ignore[assignment]
    try:
        await runner_native._codex_discover_thread_and_forward(
            session_id=sid_switch,
            bridge_dir=bdir_switch,
            codex_ws_url="ws://127.0.0.1:19999",
            codex_home=tmp_path / "ch_switch",
            workspace="/opt/work/omnigent/fork/wt-demo",
            event_client=event_client,  # type: ignore[arg-type]
            routing_summary="alpha",
            app_server=srv_switch,  # type: ignore[arg-type]
            routed_binding=initial,
            routed_model_provider="openai",
        )
    finally:
        runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_switch, None)
    assert guard.read_routed_namespace_binding(bdir_switch) == switched

    # 4. Stale replaced app_server skips backfill.
    sid_stale = "sess_stale"
    bdir_stale = tmp_path / sid_stale
    assert guard.write_routed_namespace_binding(bdir_stale, initial)
    srv_old = SimpleNamespace(workspace_profile=None)
    srv_new = SimpleNamespace(workspace_profile=None)
    runner_native._AUTO_CODEX_APP_SERVERS[sid_stale] = srv_new  # type: ignore[assignment]
    try:
        await runner_native._codex_discover_thread_and_forward(
            session_id=sid_stale,
            bridge_dir=bdir_stale,
            codex_ws_url="ws://127.0.0.1:19999",
            codex_home=tmp_path / "ch_stale",
            workspace="/opt/work/omnigent/fork/wt-demo",
            event_client=event_client,  # type: ignore[arg-type]
            routing_summary="alpha",
            app_server=srv_old,  # type: ignore[arg-type]
            routed_binding=initial,
            routed_model_provider="openai",
        )
    finally:
        runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_stale, None)
    assert guard.read_routed_namespace_binding(bdir_stale) == initial

    # 5. Auto/non-routed launch with no binding file creates nothing.
    sid_none = "sess_none"
    bdir_none = tmp_path / sid_none
    bdir_none.mkdir(parents=True, exist_ok=True)
    srv_none = SimpleNamespace(workspace_profile=None)
    runner_native._AUTO_CODEX_APP_SERVERS[sid_none] = srv_none  # type: ignore[assignment]
    try:
        await runner_native._codex_discover_thread_and_forward(
            session_id=sid_none,
            bridge_dir=bdir_none,
            codex_ws_url="ws://127.0.0.1:19999",
            codex_home=tmp_path / "ch_none",
            workspace="/opt/work/omnigent/fork/wt-demo",
            event_client=event_client,  # type: ignore[arg-type]
            routing_summary="auto",
            app_server=srv_none,  # type: ignore[arg-type]
        )
    finally:
        runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_none, None)
    assert guard.read_routed_namespace_binding(bdir_none) is None
    assert codex_native_bridge.read_bridge_state(bdir_none) is not None


def test_codex_thread_backfill_checks_binding_under_bridge_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import local_route_guard as guard
    from omnigent.native.native_bridge_common import try_bridge_dir_cleanup_lock

    bridge_dir = tmp_path / "bridge"
    original = guard.RoutedNamespaceBinding(
        pick="alpha/demo",
        namespace="alpha",
        kind="route",
        target="alpha",
        route_home="/opt/work/router",
        source_home="/opt/work/codex",
        port=15731,
        zone="omnigent",
    )
    assert guard.write_routed_namespace_binding(bridge_dir, original)
    switched = replace(original, pick="beta/demo", namespace="beta", target="beta")
    read_binding = guard.read_routed_namespace_binding

    def read_during_backfill(directory: Path) -> guard.RoutedNamespaceBinding | None:
        with try_bridge_dir_cleanup_lock(directory) as could_acquire:
            assert not could_acquire
        return read_binding(directory)

    with monkeypatch.context() as fixture:
        fixture.setattr(guard, "read_routed_namespace_binding", read_during_backfill)
        assert guard.backfill_routed_namespace_binding_thread_id(
            bridge_dir, "thread-alpha", expected_binding=original
        )
    assert read_binding(bridge_dir) == replace(original, thread_id="thread-alpha")
    assert guard.write_routed_namespace_binding(bridge_dir, switched)
    assert not guard.backfill_routed_namespace_binding_thread_id(
        bridge_dir, "thread-alpha", expected_binding=original
    )
    assert read_binding(bridge_dir) == switched

    # Both launches have identical route settings and are still discovering their threads.
    old_launch = replace(original, native_launch_id="first-launch")
    replacement_launch = replace(original, native_launch_id="replacement-launch")
    assert guard.write_routed_namespace_binding(bridge_dir, old_launch)
    assert guard.write_routed_namespace_binding(bridge_dir, replacement_launch)
    assert not guard.backfill_routed_namespace_binding_thread_id(
        bridge_dir, "old-thread", expected_binding=old_launch
    )
    assert guard.backfill_routed_namespace_binding_thread_id(
        bridge_dir, "replacement-thread", expected_binding=replacement_launch
    )
    assert read_binding(bridge_dir) == replace(replacement_launch, thread_id="replacement-thread")
