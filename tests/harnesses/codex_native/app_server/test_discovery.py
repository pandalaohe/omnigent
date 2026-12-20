"""Discovery tests for Codex app server."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib  # type: ignore[no-redef]
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerResponseError,
    NativeCodexLaunch,
    _model_discovery_cache,
    discover_codex_model_options,
)
from tests.harnesses.codex_native.app_server._support import (
    _disable_codex_startup_rpc,
    _test_app_server,
)
from tests.harnesses.codex_native.session._support import _write_source_rollout


async def test_discover_codex_model_options_strips_secrets_and_stops_process(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Pre-launch discovery uses an empty home, no credentials, and clean teardown."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.harnesses.codex_native import process_registry as codex_process_registry

    captured_env: dict[str, str] = {}

    class _FakeProcess:
        pid = 1234567
        returncode: int | None = None
        terminated = False

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -1

        async def wait(self) -> int:
            self.returncode = 0 if self.returncode is None else self.returncode
            return self.returncode

    process = _FakeProcess()

    async def _fake_start(
        *,
        codex_path: str,
        listen_url: str,
        env: dict[str, str],
        cwd: Path,
        config_overrides: tuple[str, ...] = (),
        launch_args: tuple[str, ...] = (),
        registry_deadline: float | None = None,
    ) -> object:
        assert not config_overrides
        assert not launch_args
        assert codex_path == "/test/codex"
        assert listen_url.startswith("ws://127.0.0.1:")
        assert cwd.is_dir()
        assert Path(env["CODEX_HOME"]).is_dir()
        captured_env.update(env)

        async def _empty_stderr() -> str:
            return ""

        return codex_native_app_server._CodexModelDiscoveryProcess(
            process=process,  # type: ignore[arg-type]
            stderr_tail=asyncio.create_task(_empty_stderr()),
            session_tag="codex-model-probe-test",
            process_group_id=456789,
        )

    async def _fake_wait(discovery: object, port: int) -> None:
        assert discovery is not None
        assert port > 0

    class _FakeClient:
        def __init__(self, *, ws_url: str, client_name: str) -> None:
            assert ws_url.startswith("ws://127.0.0.1:")
            assert client_name == "omnigent-codex-model-discovery"

        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(
            self,
            method: str,
            params: dict[str, object],
        ) -> dict[str, object]:
            assert method == "model/list"
            assert params == {"includeHidden": False}
            return {
                "result": {
                    "data": [
                        {
                            "id": "coding-model",
                            "model": "coding-model",
                            "isDefault": True,
                        }
                    ],
                    "nextCursor": None,
                }
            }

    monkeypatch.setattr(
        codex_native_app_server,
        "_clean_codex_env",
        lambda: {
            "PATH": "/bin",
            "OPENAI_API_KEY": "openai-secret",
            "OPENAI_BASE_URL": "https://example.invalid/v1",
            "DATABRICKS_BEARER": "databricks-secret",
            "DATABRICKS_CODEX_TOKEN": "databricks-secret",
        },
    )
    monkeypatch.setattr(
        codex_native_app_server,
        "_start_codex_model_discovery_process",
        _fake_start,
    )
    monkeypatch.setattr(codex_native_app_server, "_wait_for_discovery_listener", _fake_wait)
    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _FakeClient)
    signals: list[int] = []
    if os.name == "posix":
        import signal

        monkeypatch.setattr(
            codex_process_registry,
            "_ps_output",
            lambda _columns: (
                f" 1234567 456789 {os.getuid()} node "
                "omnigent_crash_teardown_tag=codex-model-probe-test\n"
                if process.returncode is None
                else ""
            ),
        )

        def _killpg(pgid: int, sig: int) -> None:
            if sig == 0:
                assert pgid == 456789
                if process.returncode is not None:
                    raise ProcessLookupError
                return
            assert (pgid, sig) == (456789, signal.SIGTERM)
            signals.append(sig)
            process.terminate()

        monkeypatch.setattr(codex_native_app_server.os, "killpg", _killpg)
    request.addfinalizer(_model_discovery_cache.clear)
    _model_discovery_cache.clear()

    options = await discover_codex_model_options(codex_path="/test/codex")

    assert options == [{"id": "coding-model", "model": "coding-model", "isDefault": True}]
    assert captured_env == {"PATH": "/bin", "CODEX_HOME": captured_env["CODEX_HOME"]}
    assert process.terminated is True
    if os.name == "posix":
        assert signals == [signal.SIGTERM]


@pytest.mark.parametrize("gateway_rows", ["matching", "missing", "malformed", "current", None])
async def test_start_uses_fresh_gateway_catalog_before_debug_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gateway_rows: str | None,
) -> None:
    """Only complete matching gateway rows replace the migration subprocess."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    (source_home / "config.toml").write_text("", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    _disable_codex_startup_rpc(monkeypatch)
    monkeypatch.setattr(codex_native_app_server._proc, "native_server_pid", lambda *_: None)
    probes: list[str] = []

    def _debug_catalog(codex_path: str, source: Path, *, timeout: float) -> dict[str, object]:
        del source, timeout
        probes.append(codex_path)
        return {"models": [{"slug": "gpt-5.4", "upgrade": {"model": "gpt-5.6-terra"}}]}

    monkeypatch.setattr(codex_native_app_server, "read_codex_model_catalog", _debug_catalog)
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.trust_project = True
    server.pinned_model = "gpt-5.4"
    if gateway_rows is not None:
        row: dict[str, object] = {
            "id": "gpt-5.4" if gateway_rows != "missing" else "gpt-5.6-terra",
            "model": "gpt-5.4" if gateway_rows != "missing" else "gpt-5.6-terra",
        }
        if gateway_rows == "malformed":
            row["upgradeInfo"] = {}
        elif gateway_rows == "current":
            row["upgrade"] = None
            row["upgradeInfo"] = None
        else:
            row["upgrade"] = "gpt-5.6-terra"
        server.model_catalog_rows = [row]

    await server.start()
    await server.close()

    assert probes == ([] if gateway_rows in {"matching", "current"} else [sys.executable])
    config = tomllib.loads((server.codex_home / "config.toml").read_text(encoding="utf-8"))
    if gateway_rows == "current":
        assert "model_migrations" not in config.get("notice", {})
    else:
        assert config["notice"]["model_migrations"] == {"gpt-5.4": "gpt-5.6-terra"}


async def test_probe_codex_model_options_uses_launch_config_and_marks_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The probe boots Codex with the session-launch materialization.

    Harness truth: the probe's rows are Codex's own ``model/list`` output
    under the same Databricks routing a session launch gets — provider
    overrides passed as ``-c`` args, ``DATABRICKS_HOST`` in env, a
    persistent probe home — reduced to a single default marker naming the
    launch-pinned model.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        codex_native_app_server,
        "resolve_native_codex_launch",
        lambda *, model: codex_native_app_server.NativeCodexLaunch(
            config_overrides=[],
            model=None,
            profile="oss",
        ),
    )
    monkeypatch.setattr(
        codex_native_app_server,
        "_databricks_launch_materialization",
        lambda *, model, profile: codex_native_app_server._DatabricksLaunchMaterialization(
            config_overrides=[
                'model="databricks-gpt-5-4"',
                'model_provider="omnigent_databricks"',
            ],
            model="databricks-gpt-5-4",
            host="https://ws.example",
        ),
    )
    monkeypatch.setattr(codex_native_app_server, "_clean_codex_env", lambda: {"PATH": "/bin"})

    captured: dict[str, object] = {}

    class _FakeProcess:
        pid = None
        returncode: int | None = None

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -1

        async def wait(self) -> int:
            self.returncode = 0 if self.returncode is None else self.returncode
            return self.returncode

    async def _fake_start(
        *,
        codex_path: str,
        listen_url: str,
        env: dict[str, str],
        cwd: Path,
        config_overrides: tuple[str, ...] = (),
        launch_args: tuple[str, ...] = (),
        registry_deadline: float | None = None,
    ) -> object:
        assert not launch_args
        captured["codex_path"] = codex_path
        captured["env"] = dict(env)
        captured["cwd"] = cwd
        captured["config_overrides"] = list(config_overrides)

        async def _empty_stderr() -> str:
            return ""

        return codex_native_app_server._CodexModelDiscoveryProcess(
            process=_FakeProcess(),  # type: ignore[arg-type]
            stderr_tail=asyncio.create_task(_empty_stderr()),
        )

    async def _fake_wait(discovery: object, port: int) -> None:
        del discovery, port

    class _FakeClient:
        def __init__(self, *, ws_url: str, client_name: str) -> None:
            assert client_name == "omnigent-codex-model-probe"

        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
            assert method == "model/list"
            return {
                "result": {
                    "data": [
                        {"id": "gpt-5.6-sol", "displayName": "Sol", "isDefault": True},
                        {"id": "gpt-5.4", "displayName": "gpt-5.4"},
                    ],
                    "nextCursor": None,
                }
            }

    monkeypatch.setattr(
        codex_native_app_server, "_start_codex_model_discovery_process", _fake_start
    )
    monkeypatch.setattr(codex_native_app_server, "_wait_for_discovery_listener", _fake_wait)
    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _FakeClient)

    rows = await codex_native_app_server.probe_codex_model_options(codex_path="/test/codex")

    # The launch-pinned model wins the (single) default marker, in either
    # spelling; Codex's own flag on sol is dropped.
    assert rows == [
        {"id": "gpt-5.6-sol", "displayName": "Sol"},
        {"id": "gpt-5.4", "displayName": "gpt-5.4", "isDefault": True},
    ]
    assert captured["config_overrides"] == [
        'model="databricks-gpt-5-4"',
        'model_provider="omnigent_databricks"',
    ]
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["DATABRICKS_HOST"] == "https://ws.example"
    assert str(tmp_path / ".omnigent" / "cache" / "codex-model-probe") in env["CODEX_HOME"]
    assert Path(env["CODEX_HOME"]).is_dir()


@pytest.mark.parametrize("reader", ["probe", "catalog", "reprobe"])
@pytest.mark.parametrize("supplied", [False, True], ids=["ambient", "supplied-provider"])
@pytest.mark.parametrize("config_model", [None, "gpt-5.5"])
async def test_probe_codex_model_options_probes_every_launch_shape(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reader: str,
    supplied: bool,
    config_model: str | None,
) -> None:
    """A non-Databricks launch still probes, with its own overrides verbatim.

    The plain Codex-login shape carries no ``DATABRICKS_HOST`` and no
    provider overrides beyond what the launch resolved (here the dismissal
    pin). With no launch-pinned model, Omnigent's Sol default wins when it is
    visible; otherwise Codex's own default marker stands.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.models import model_catalog_store

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    ambient = NativeCodexLaunch(
        config_overrides=['model_provider="openai"'], model=None, profile=None
    )
    spec_launch = NativeCodexLaunch(
        config_overrides=[
            'model_provider="spec_provider"',
            'model_providers.spec_provider.base_url="https://provider.example/v1"',
        ],
        model=None,
        profile=None,
    )
    resolutions: list[None] = []

    def _resolve(*, model: None) -> NativeCodexLaunch:
        resolutions.append(model)
        return ambient

    monkeypatch.setattr(codex_native_app_server, "resolve_native_codex_launch", _resolve)
    monkeypatch.setattr(codex_native_app_server, "_clean_codex_env", lambda: {"PATH": "/bin"})
    captured: dict[str, object] = {}

    class _FakeProcess:
        pid = None
        returncode: int | None = None

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -1

        async def wait(self) -> int:
            self.returncode = 0 if self.returncode is None else self.returncode
            return self.returncode

    async def _fake_start(
        *,
        codex_path: str,
        listen_url: str,
        env: dict[str, str],
        cwd: Path,
        config_overrides: tuple[str, ...] = (),
        launch_args: tuple[str, ...] = (),
        registry_deadline: float | None = None,
    ) -> object:
        assert not launch_args
        captured["env"] = dict(env)
        captured["config_overrides"] = list(config_overrides)

        async def _empty_stderr() -> str:
            return ""

        return codex_native_app_server._CodexModelDiscoveryProcess(
            process=_FakeProcess(),  # type: ignore[arg-type]
            stderr_tail=asyncio.create_task(_empty_stderr()),
        )

    async def _fake_wait(discovery: object, port: int) -> None:
        del discovery, port

    class _FakeClient:
        def __init__(self, *, ws_url: str, client_name: str) -> None:
            del ws_url, client_name

        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
            if method == "config/read":
                return {"result": {"config": {"model": config_model}}}
            assert method == "model/list" and params == {"includeHidden": False}
            return {
                "result": {
                    "data": [{"id": "gpt-5.6-sol", "isDefault": True}, {"id": "gpt-5.5"}],
                    "nextCursor": None,
                }
            }

    monkeypatch.setattr(
        codex_native_app_server, "_start_codex_model_discovery_process", _fake_start
    )
    monkeypatch.setattr(codex_native_app_server, "_wait_for_discovery_listener", _fake_wait)
    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _FakeClient)

    monkeypatch.setattr(
        codex_native_app_server,
        "discover_codex_model_options",
        AsyncMock(return_value=[{"id": "packaged-model"}]),
    )
    read = {
        "probe": codex_native_app_server.probe_codex_model_options,
        "catalog": codex_native_app_server.codex_launch_catalog,
        "reprobe": codex_native_app_server.codex_reprobed_launch_catalog,
    }[reader]
    rows = await read(codex_path="/test/codex", launch=spec_launch if supplied else None)

    expected_rows = [{"id": "gpt-5.6-sol"}, {"id": "gpt-5.5"}]
    expected_rows[0 if config_model is None else 1]["isDefault"] = True
    assert rows == expected_rows
    expected_launch = spec_launch if supplied else ambient
    assert captured["config_overrides"] == expected_launch.config_overrides
    assert resolutions == ([] if supplied else [None])
    env = captured["env"]
    assert isinstance(env, dict)
    assert "DATABRICKS_HOST" not in env
    fingerprint = codex_native_app_server.codex_catalog_fingerprint(
        expected_launch, codex_path="/test/codex"
    )
    if reader != "probe":
        assert model_catalog_store.read_catalog("codex-native", fingerprint) == rows
        assert await read(codex_path="/test/codex", launch=expected_launch) == rows
    if supplied:
        ambient_fingerprint = codex_native_app_server.codex_catalog_fingerprint(
            ambient, codex_path="/test/codex"
        )
        assert ambient_fingerprint != fingerprint
        assert model_catalog_store.read_catalog("codex-native", ambient_fingerprint) is None


@pytest.mark.parametrize("picker_config", ["", 'model = "configured-model"\n'])
def test_probe_codex_home_bridges_provider_tables_and_credential(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    picker_config: str,
) -> None:
    """The probe home carries the provider tables its overrides name.

    A launch shape resolved off the user's ``config.toml`` pins only a
    provider *name* (``-c model_provider="Databricks"``). Codex refuses to
    load a config that names an undefined provider, exiting before it binds
    the listener, so a probe home holding only a credential yields no
    catalog at all. Minimal keeps the user's MCP/hook/plugin config out.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source = tmp_path / ".codex"
    source.mkdir()
    (source / "config.toml").write_text(
        'model_provider = "Databricks"\n'
        "model_context_window = 1000000\n"
        "model_auto_compact_token_limit = 500000\n"
        "\n"
        "[model_providers.Databricks]\n"
        'base_url = "https://ws.example/serving-endpoints"\n'
        "\n"
        "[mcp_servers.slow]\n"
        'command = "sleep"\n'
    )
    (source / ".credentials.json").write_text("{}")
    (source / "hooks.json").write_text("{}")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.delenv("CODEX_HOME", raising=False)

    home = codex_native_app_server._probe_codex_home(['model_provider="Databricks"'])

    config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert config["model_providers"] == {
        "Databricks": {"base_url": "https://ws.example/serving-endpoints"}
    }
    assert config["model_context_window"] == 1000000
    assert config["model_auto_compact_token_limit"] == 500000
    # The credential the account's catalog is gated on, in either spelling.
    assert (home / ".credentials.json").samefile(source / ".credentials.json")
    # Minimal: no MCPs to boot and no hooks to fire during a probe.
    assert "mcp_servers" not in config
    assert not (home / "hooks.json").exists()

    # A persistent home must re-read an edited source config, not pin the
    # tables copied on first use.
    source_config = source / "config.toml"
    source_config.write_text(
        picker_config + 'model_provider = "Databricks"\n'
        "model_context_window = 900000\n"
        "model_auto_compact_token_limit = 450000\n"
        'openai_base_url = "https://fallback.example/v1"\n'
        '\n[model_providers.Databricks]\nbase_url = "https://two.example"\n'
        '\n[profiles.work]\nmodel_provider = "Databricks"\n'
        '\n[mcp_servers.x]\ncommand = "sleep"\n'
    )
    for _ in range(2):
        assert codex_native_app_server._probe_codex_home(['model_provider="Databricks"']) == home
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
        assert config["model_provider"] == "Databricks"
        assert config["model_context_window"] == 900000
        assert config["model_auto_compact_token_limit"] == 450000
        assert config["model_providers"] == {"Databricks": {"base_url": "https://two.example"}}
        assert config["openai_base_url"] == "https://fallback.example/v1"
        assert config["profiles"] == {"work": {"model_provider": "Databricks"}}
        assert "mcp_servers" not in config
        assert config.get("model") == tomllib.loads(picker_config).get("model")

    source_config.unlink()
    codex_native_app_server._probe_codex_home(['model_provider="Databricks"'])
    assert not (home / "config.toml").exists()


def test_probe_codex_home_applies_current_route_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.codex_native import app_server

    source = tmp_path / ".codex"
    source.mkdir()
    (source / "config.toml").write_text(
        'openai_base_url = "https://source.example/v1"\n'
        '[mcp_servers.unrelated]\ncommand = "must-not-start"\n'
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)

    def probe_config() -> dict[str, object]:
        home = app_server._probe_codex_home([])
        return tomllib.loads((home / "config.toml").read_text())

    assert probe_config() == {"openai_base_url": "https://source.example/v1"}

    route = tmp_path / ".codex-route" / "current.toml"
    route.parent.mkdir()
    route.write_text('openai_base_url = "https://route.example/v1"\n')
    assert probe_config() == {"openai_base_url": "https://route.example/v1"}

    route.write_text('remove = ["openai_base_url"]\n')
    assert probe_config() == {}


def test_probe_codex_home_uses_cxrouter_current_route(monkeypatch, tmp_path):
    from omnigent.harnesses.codex_native import app_server

    source = tmp_path / ".codex"
    source.mkdir()
    (source / "config.toml").write_text('model = "source"\n')
    route_dir = tmp_path / ".cxrouter"
    route_dir.mkdir()
    (route_dir / "routes.toml").write_text("")
    (route_dir / "current.toml").write_text('openai_base_url = "http://127.0.0.1:15731/codex"\n')
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)
    assert app_server._codex_current_route_identity() is not None
    home = app_server._probe_codex_home([])
    assert tomllib.loads((home / "config.toml").read_text())["openai_base_url"] == (
        "http://127.0.0.1:15731/codex/omnigent"
    )


def test_routes_toml_changes_invalidate_config_identity_and_probe_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.codex_native import app_server

    source = tmp_path / ".codex"
    source.mkdir()
    base_url = "http://127.0.0.1:15731/codex"
    (source / "config.toml").write_text(f'openai_base_url = "{base_url}"\n')
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)

    identity_off = app_server._codex_config_identity(source)
    home_off = app_server._probe_codex_home([])
    assert tomllib.loads((home_off / "config.toml").read_text())["openai_base_url"] == base_url

    route_dir = tmp_path / ".cxrouter"
    route_dir.mkdir()
    routes_path = route_dir / "routes.toml"
    routes_path.write_text("port = 15731\n")
    identity_on = app_server._codex_config_identity(source)
    home_on = app_server._probe_codex_home([])
    assert identity_on != identity_off
    assert home_on != home_off
    assert (
        tomllib.loads((home_on / "config.toml").read_text())["openai_base_url"]
        == f"{base_url}/omnigent"
    )

    routes_path.write_text("bypass = true\nport = 15731\n")
    identity_bypass = app_server._codex_config_identity(source)
    home_bypass = app_server._probe_codex_home([])
    assert identity_bypass != identity_on
    assert home_bypass != home_on
    assert tomllib.loads((home_bypass / "config.toml").read_text())["openai_base_url"] == base_url

    routes_path.write_text("port = 15732\n")
    identity_other_port = app_server._codex_config_identity(source)
    home_other_port = app_server._probe_codex_home([])
    assert identity_other_port not in (identity_off, identity_on)
    assert home_other_port not in (home_off, home_on)


@pytest.mark.parametrize("external_config", [None, 'model = "external-model"\n'])
def test_probe_codex_home_defers_when_config_changes_during_publication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    external_config: str | None,
) -> None:
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.util import codex_home_lock

    source = tmp_path / ".codex"
    source.mkdir()
    source_config = source / "config.toml"
    source_config.write_text('openai_base_url = "https://one.example"\n')
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    target = codex_native_app_server._probe_codex_home(()) / "config.toml"
    source_config.write_text('openai_base_url = "https://two.example"\n')

    replace_config = codex_home_lock.replace_config

    def change_before_replace(
        temporary: str | Path, path: Path, *, expected=codex_home_lock._UNSET
    ) -> None:
        if path == target:
            if external_config is None:
                target.unlink()
            else:
                target.write_text(external_config)
        replace_config(temporary, path, expected=expected)

    with monkeypatch.context() as patch:
        patch.setattr(codex_home_lock, "replace_config", change_before_replace)
        with pytest.raises(codex_home_lock.ConfigChanged):
            codex_native_app_server._probe_codex_home(())

    if external_config is None:
        assert not target.exists()
    else:
        assert target.read_text() == external_config
    codex_native_app_server._probe_codex_home(())
    assert "https://two.example" in target.read_text()


def test_probe_refresh_preserves_edit_after_lock_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server
    from omnigent.util.codex_home_lock import ConfigChanged

    source = tmp_path / ".codex"
    source.mkdir()
    source_config = source / "config.toml"
    source_config.write_text('openai_base_url = "https://example.test"\n')
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    config_path = app_server._probe_codex_home(()) / "config.toml"
    source_config.write_text("model_context_window = 900000\n")
    external_edit = 'model = "external"\n'
    refresh = app_server._refresh_probe_codex_home

    def edit_before_refresh(home: Path, source_home: Path, route: str | None) -> None:
        config_path.write_text(external_edit)
        refresh(home, source_home, route)

    monkeypatch.setattr(app_server, "_refresh_probe_codex_home", edit_before_refresh)
    with pytest.raises(ConfigChanged):
        app_server._probe_codex_home(())

    assert config_path.read_text() == external_edit


async def test_codex_launch_catalog_defers_when_probe_home_is_busy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.util.codex_home_lock import HomeBusy

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    warn_once = Mock()
    monkeypatch.setattr(codex_native_app_server, "log_once", warn_once)

    lock = Mock(side_effect=HomeBusy)
    monkeypatch.setattr(codex_native_app_server, "home_lock", lock)
    launch = NativeCodexLaunch(config_overrides=[], model=None, profile=None)

    assert (
        await codex_native_app_server.codex_launch_catalog(codex_path="/test/codex", launch=launch)
        is None
    )
    warn_once.assert_not_called()
    lock.assert_called_once()
    assert 0 < lock.call_args.kwargs["timeout"] <= 2.0


async def test_discovery_stderr_tail_is_bounded_and_redacted() -> None:
    """The probe retains one safe diagnostic without persisting raw stderr."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    stderr = asyncio.StreamReader()
    stderr.feed_data(
        b"discarded prefix "
        + (b"x" * 128)
        + b"\nError: Model provider `Databricks` not found; token=sk-abcdefghijklmnop\n"
    )
    stderr.feed_eof()

    detail = await codex_native_app_server._capture_codex_discovery_stderr_tail(
        stderr,
        byte_limit=96,
    )

    assert "Model provider `Databricks` not found" in detail
    assert "discarded prefix" not in detail
    assert "sk-abcdefghijklmnop" not in detail
    assert "[REDACTED]" in detail


async def test_discovery_early_exit_error_carries_redacted_codex_stderr() -> None:
    """A failed probe exposes Codex's redacted in-memory diagnostic."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    class _DeadProcess:
        returncode = 1

    async def _stderr_tail() -> str:
        return "Error: Model provider `Databricks` not found; token=[REDACTED]"

    discovery = codex_native_app_server._CodexModelDiscoveryProcess(
        process=_DeadProcess(),  # type: ignore[arg-type]
        stderr_tail=asyncio.create_task(_stderr_tail()),
    )
    with pytest.raises(RuntimeError) as excinfo:
        await codex_native_app_server._wait_for_discovery_listener(discovery, port=1)

    message = str(excinfo.value)
    assert "exited early (1)" in message
    assert "Model provider `Databricks` not found" in message
    assert "[REDACTED]" in message


@pytest.mark.parametrize(
    "command",
    [(), ("/test/launcher",), ("/test/launcher", "-c", "features.apps=false")],
    ids=["default", "wrapper", "wrapper-with-args"],
)
async def test_discovery_process_captures_stderr_in_memory(
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
    _no_configured_codex_app_server_command: Callable[[], tuple[str, ...]],
) -> None:
    """Discovery preserves the configured launch prefix and captures stderr in memory."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    captured_stderr: object = None
    captured_command: tuple[object, ...] = ()

    async def _fake_create_subprocess_exec(*args: object, **kwargs: object) -> object:
        nonlocal captured_stderr, captured_command
        captured_command = (
            args[4:] if args[0] == sys.executable else (kwargs["executable"], *args[1:])
        )
        captured_stderr = kwargs["stderr"]
        stderr = asyncio.StreamReader()
        stderr.feed_data(b"Error: provider unavailable\n")
        stderr.feed_eof()

        class _FakeProcess:
            pid = 1234567

        process = _FakeProcess()
        process.stderr = stderr
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(
        codex_native_app_server,
        "_configured_app_server_command",
        _no_configured_codex_app_server_command,
    )
    monkeypatch.setattr(
        "omnigent.config.load_effective_config",
        lambda **_kwargs: (
            {
                "harness": {
                    "codex-native": {
                        "app_server": {"command": command[0], "args": list(command[1:])}
                    }
                }
            }
            if command
            else {}
        ),
    )
    # Registry side effects are covered by the dedicated tests below; this
    # stderr-shape test stays hermetic.
    monkeypatch.setattr(
        codex_native_app_server, "reconcile_codex_native_process_registry", lambda **_k: None
    )
    monkeypatch.setattr(
        codex_native_app_server, "acquire_codex_native_process_owner_lock", lambda: None
    )

    discovery = await codex_native_app_server._start_codex_model_discovery_process(
        codex_path="/test/codex",
        listen_url="ws://127.0.0.1:12345",
        env={},
        cwd=Path("/work"),
        config_overrides=['model_provider="gateway"'],
        launch_args=("--policy", "/test/provider-policy.toml"),
    )

    assert captured_stderr == asyncio.subprocess.PIPE
    assert await discovery.stderr_tail == "Error: provider unavailable"
    prefix = command or ("/test/codex", "--policy", "/test/provider-policy.toml")
    assert captured_command == (
        *prefix,
        "-c",
        f'otel.environment="omnigent_crash_teardown_tag={discovery.session_tag}"',
        "-c",
        'model_provider="gateway"',
        "app-server",
        "--listen",
        "ws://127.0.0.1:12345",
    )


@pytest.mark.parametrize("reader", ["compatibility", "shared"])
async def test_catalog_cache_tracks_app_server_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Launcher changes miss both caches; unchanged and restored settings hit."""
    from omnigent.harnesses.codex_native import app_server

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: tmp_path)
    launcher = tmp_path / "launcher"
    launcher.write_text("first")
    other_launcher = tmp_path / "other-launcher"
    other_launcher.write_text("other")
    command: tuple[str, ...] = ()
    monkeypatch.setattr(app_server, "_configured_app_server_command", lambda: command)
    start = AsyncMock()
    monkeypatch.setattr(app_server, "_start_codex_model_discovery_process", start)
    monkeypatch.setattr(app_server, "_wait_for_discovery_listener", AsyncMock())
    monkeypatch.setattr(app_server, "_stop_codex_model_discovery_process", AsyncMock())
    client = AsyncMock(spec=CodexAppServerClient)

    async def request(method: str, params: object) -> dict[str, object]:
        if method == "config/read":
            return {"result": {"config": {}}}
        assert method == "model/list"
        return {"result": {"data": [{"id": f"probe-{start.await_count}", "isDefault": True}]}}

    client.request.side_effect = request
    monkeypatch.setattr(app_server, "CodexAppServerClient", lambda **_kwargs: client)

    async def read() -> object:
        if reader == "compatibility":
            return await app_server.discover_codex_model_options(codex_path="/test/codex")
        return await app_server.codex_launch_catalog(
            codex_path="/test/codex", launch=NativeCodexLaunch([], None, None)
        )

    app_server._model_discovery_cache.clear()
    try:
        for command, probe_count in [
            ((), 1),
            ((), 1),
            ((str(launcher),), 2),
            ((str(launcher),), 2),
            ((str(launcher), "--route=other"), 3),
            ((str(other_launcher), "--route=other"), 4),
            ((), 4),
        ]:
            expected_probe = 1 if not command else probe_count
            assert await read() == [{"id": f"probe-{expected_probe}", "isDefault": True}]
            assert start.await_count == probe_count
            if reader == "compatibility" and probe_count == 1:
                assert list(app_server._model_discovery_cache) == ["/test/codex"]
        command = (str(launcher),)
        launcher.write_text("replacement-binary")
        assert await read() == [{"id": "probe-5", "isDefault": True}]
        assert start.await_count == 5
    finally:
        app_server._model_discovery_cache.clear()


async def test_discovery_spawn_failure_releases_owner_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe that never spawned leaves neither an owner lock nor a registry entry."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.harnesses.codex_native import process_registry

    async def _fail_spawn(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise OSError("spawn failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail_spawn)

    with pytest.raises(OSError, match="spawn failed"):
        await codex_native_app_server._start_codex_model_discovery_process(
            codex_path="/test/codex",
            listen_url="ws://127.0.0.1:12345",
            env={},
            cwd=Path("/work"),
        )

    owner_lock_dir = process_registry._codex_native_state_root() / process_registry._OWNER_LOCK_DIR
    assert list(owner_lock_dir.glob("*.lock")) == []
    registry_path = process_registry.codex_native_process_registry_path()
    assert process_registry._read_registry(registry_path) == []


async def test_discovery_early_exit_without_stderr_keeps_plain_error() -> None:
    """Empty captured stderr retains the existing error text."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    class _DeadProcess:
        returncode = 1

    async def _empty_stderr() -> str:
        return ""

    discovery = codex_native_app_server._CodexModelDiscoveryProcess(
        process=_DeadProcess(),  # type: ignore[arg-type]
        stderr_tail=asyncio.create_task(_empty_stderr()),
    )
    with pytest.raises(RuntimeError, match=r"^Codex model discovery exited early \(1\)$"):
        await codex_native_app_server._wait_for_discovery_listener(discovery, port=1)


@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_codex_probe_home_preserves_configured_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: bool
) -> None:
    from omnigent.harnesses.codex_native import app_server

    source = tmp_path / "source"
    source.mkdir()
    catalog = source / "models.json"
    catalog.write_text('{"models": []}')
    catalog_setting = catalog.name if relative else str(catalog)
    (source / "config.toml").write_text(
        f'model = "gateway-model"\nmodel_catalog_json = {json.dumps(catalog_setting)}\n'
        'model_provider = "gateway"\n'
        '[model_providers.gateway]\nname = "Gateway"\n'
        '[mcp_servers.unrelated]\ncommand = "must-not-start"\n'
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)

    home = app_server._probe_codex_home([])
    config = tomllib.loads((home / "config.toml").read_text())
    assert config["model_catalog_json"] == str(catalog)
    assert config["model"] == "gateway-model"
    assert config["model_provider"] == "gateway"
    assert "mcp_servers" not in config


def test_codex_probe_home_activates_the_source_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe home keeps the active ``profile`` selector, not just its table.

    The minimal bridge copies ``[profiles.*]`` definitions without the
    top-level ``profile`` key, and an active profile's ``model`` decides the
    CLI's effective default. Dropping the selector would make the probe's
    ``config/read`` resolve a different default than the configured CLI.
    """
    from omnigent.harnesses.codex_native import app_server

    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text(
        'model = "catalog-default"\n'
        'profile = "work"\n'
        'model_provider = "gateway"\n'
        '[model_providers.gateway]\nname = "Gateway"\n'
        '[profiles.work]\nmodel = "profile-model"\n'
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)

    home = app_server._probe_codex_home([])
    config = tomllib.loads((home / "config.toml").read_text())
    assert config["profile"] == "work"
    assert config["profiles"]["work"]["model"] == "profile-model"
    assert config["model"] == "catalog-default"


def test_codex_probe_home_is_keyed_by_the_source_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching ``CODEX_HOME`` never reuses another source's bridged auth.

    The bridge skips files that already exist, so a probe home shared across
    source homes would keep the first source's ``auth.json`` symlink while
    reading the second source's configuration — mixing account credentials
    with another account's catalog.
    """
    from omnigent.harnesses.codex_native import app_server

    homes: dict[str, Path] = {}
    for name in ("account-a", "account-b"):
        source = tmp_path / name
        source.mkdir()
        (source / "config.toml").write_text(
            'model_provider = "gateway"\n[model_providers.gateway]\nname = "Gateway"\n'
        )
        (source / "auth.json").write_text(json.dumps({"account": name}))
        monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda s=source: s)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        homes[name] = app_server._probe_codex_home([])

    assert homes["account-a"] != homes["account-b"]
    for name, home in homes.items():
        auth = home / "auth.json"
        assert auth.is_symlink()
        assert json.loads(auth.read_text()) == {"account": name}


@pytest.mark.parametrize(
    "change",
    [
        "catalog-content",
        "catalog-path",
        "default-model",
        "profile",
        "auth",
        "source-home",
        "current-route",
    ],
)
def test_codex_catalog_fingerprint_tracks_configured_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from omnigent.harnesses.codex_native import app_server

    catalog = tmp_path / "models.json"
    catalog.write_text('{"models": []}')
    config = tmp_path / "config.toml"
    config.write_text('model = "first"\nmodel_catalog_json = "models.json"\n')
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: tmp_path)
    launch = NativeCodexLaunch([], None, None)
    before = app_server.codex_catalog_fingerprint(launch, codex_path=sys.executable)

    if change == "catalog-content":
        catalog.write_text('{"models": [{"slug": "newly-available"}]}')
    elif change == "catalog-path":
        config.write_text('model = "first"\nmodel_catalog_json = "another.json"\n')
    elif change == "default-model":
        config.write_text('model = "second"\nmodel_catalog_json = "models.json"\n')
    elif change == "profile":
        config.write_text(
            config.read_text() + 'profile = "work"\n[profiles.work]\nmodel = "profile-model"\n'
        )
    elif change == "auth":
        (tmp_path / "auth.json").write_text("{}")
    elif change == "current-route":
        route = tmp_path / ".codex-route" / "current.toml"
        route.parent.mkdir()
        route.write_text('model = "second"\n')
    else:
        monkeypatch.setattr(
            app_server, "_codex_home_config_source_from_env", lambda: tmp_path / "other"
        )

    assert app_server.codex_catalog_fingerprint(launch, codex_path=sys.executable) != before


@pytest.mark.parametrize("refresh", [None, "force"], ids=["fresh-session", "forced-probe"])
@pytest.mark.parametrize("source_config", [True, False], ids=["source-config", "no-source-config"])
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
async def test_codex_catalog_follows_current_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refresh: str | None,
    source_config: bool,
    relative: bool,
) -> None:
    from omnigent.harnesses.codex_native import app_server

    source = tmp_path / "source"
    source.mkdir()
    if source_config:
        (source / "config.toml").write_text(
            'model = "source-model"\nprofile = "old"\n[profiles.old]\nmodel = "source-model"\n'
        )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)
    route = tmp_path / ".codex-route" / "current.toml"
    route.parent.mkdir()
    catalogs = []
    for name in ("first", "other"):
        catalog = source / f"{name}.json"
        catalog.write_text(json.dumps([{"id": name, "isDefault": True}]))
        catalogs.append(catalog)

    def write_route(index: int) -> None:
        catalog_setting = catalogs[index].name if relative else str(catalogs[index])
        route.write_text(
            f'model = "route-model"\nmodel_catalog_json = {json.dumps(catalog_setting)}\n'
            'model_provider = "gateway"\nremove = ["profile", "profiles.old"]\n'
            '[model_providers.gateway]\nbase_url = "https://route.example/v1"\n'
            '[mcp_servers.unrelated]\ncommand = "must-not-start"\n'
        )

    configs: list[dict[str, object]] = []
    homes: list[Path] = []

    async def start(**kwargs: object) -> object:
        env = kwargs["env"]
        assert isinstance(env, dict)
        home = Path(env["CODEX_HOME"])
        homes.append(home)
        configs.append(tomllib.loads((home / "config.toml").read_text()))
        return object()

    async def request(method: str, params: dict[str, object]) -> dict[str, object]:
        del params
        config = configs[-1]
        if method == "config/read":
            return {"result": {"config": {"model": config.get("model")}}}
        assert method == "model/list"
        catalog_path = config.get("model_catalog_json")
        catalog = Path(str(catalog_path)) if catalog_path else None
        if catalog is not None and not catalog.is_absolute():
            catalog = homes[-1] / catalog
        rows = json.loads(catalog.read_text()) if catalog else [{"id": "source"}]
        return {"result": {"data": rows}}

    client = AsyncMock(spec=CodexAppServerClient)
    client.request.side_effect = request
    monkeypatch.setattr(app_server, "CodexAppServerClient", lambda **_kwargs: client)
    monkeypatch.setattr(app_server, "_start_codex_model_discovery_process", start)
    monkeypatch.setattr(app_server, "_wait_for_discovery_listener", AsyncMock())
    monkeypatch.setattr(app_server, "_stop_codex_model_discovery_process", AsyncMock())
    launch = NativeCodexLaunch([], None, None)
    write_route(0)
    first_stat = route.stat()
    before = app_server.codex_catalog_fingerprint(launch, codex_path=sys.executable)
    first = await app_server.codex_launch_catalog(codex_path=sys.executable, launch=launch)
    write_route(1)
    os.utime(route, ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns))
    assert route.stat().st_size == first_stat.st_size
    after = app_server.codex_catalog_fingerprint(launch, codex_path=sys.executable)
    other = await app_server.codex_launch_catalog(
        codex_path=sys.executable, launch=launch, refresh=refresh
    )
    assert (first, other) == ([{"id": "first"}], [{"id": "other"}])
    assert before != after
    assert homes[0] != homes[1]
    for config in configs:
        assert config["model_provider"] == "gateway"
        assert config["model_providers"] == {"gateway": {"base_url": "https://route.example/v1"}}
        assert "profile" not in config
        assert "old" not in config.get("profiles", {})
        assert "mcp_servers" not in config


@pytest.mark.parametrize("source_config", [True, False], ids=["source-config", "no-source-config"])
async def test_codex_probe_ignores_cached_rows_from_old_picker_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_config: bool
) -> None:
    from omnigent.harnesses.codex_native import app_server
    from omnigent.models import model_catalog_store

    source = tmp_path / ".codex"
    source.mkdir()
    if source_config:
        (source / "config.toml").write_text('openai_base_url = "https://source.example/v1"\n')
    route = tmp_path / ".codex-route" / "current.toml"
    route.parent.mkdir()
    endpoint = "https://route.example/v1"
    route.write_text(f'openai_base_url = "{endpoint}"\n')
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)
    monkeypatch.setattr(app_server, "_configured_app_server_command", lambda: ())
    legacy_identity = (
        str(source.resolve()),
        model_catalog_store.binary_identity(str(source / "config.toml")),
        None,
        model_catalog_store.binary_identity(str(source / "auth.json")),
        hashlib.sha256(route.read_bytes()).hexdigest(),
    )
    legacy_fingerprint = model_catalog_store.fingerprint_of(
        "codex-native",
        "isolated-picker-v5",
        legacy_identity,
        None,
        None,
        (),
        model_catalog_store.binary_identity(sys.executable),
    )
    legacy_rows = [{"id": "bare-model"}]
    model_catalog_store.write_catalog("codex-native", legacy_fingerprint, legacy_rows)
    assert model_catalog_store.read_catalog("codex-native", legacy_fingerprint) == legacy_rows

    replacement_rows = [{"id": "gateway/replacement-model"}]
    client = AsyncMock(spec=CodexAppServerClient)
    client.request.side_effect = [
        {"result": {"data": replacement_rows}},
        {"result": {"config": {}}},
    ]

    @asynccontextmanager
    async def discovery_client(*, cwd: Path, **_: object) -> AsyncIterator[CodexAppServerClient]:
        config = tomllib.loads((cwd / "config.toml").read_text())
        assert config["openai_base_url"] == endpoint
        yield client

    monkeypatch.setattr(app_server, "_discovery_app_server_client", discovery_client)
    launch = NativeCodexLaunch([], None, None)
    assert (
        await app_server.codex_launch_catalog(launch=launch, codex_path=sys.executable)
        == replacement_rows
    )
    client.request.assert_any_await("model/list", {"includeHidden": False})
    assert (
        app_server.fresh_codex_launch_catalog(launch=launch, codex_path=sys.executable)
        == replacement_rows
    )


@pytest.mark.parametrize("code", [-32600, -32602])
@pytest.mark.parametrize("include_hidden", [False, True])
async def test_old_codex_model_list_retries_without_include_hidden_and_paginates(
    code: int,
    include_hidden: bool,
) -> None:
    from omnigent.harnesses.codex_native import app_server

    client = AsyncMock(spec=CodexAppServerClient)
    first = {"id": "first", "isDefault": True}
    second = {"id": "second"}
    client.request.side_effect = [
        CodexAppServerResponseError({"code": code, "message": "unknown field `includeHidden`"}),
        {"result": {"data": [first], "nextCursor": "page2"}},
        {"result": {"data": [second], "nextCursor": None}},
    ]

    assert await app_server.list_codex_model_options(client, include_hidden=include_hidden) == [
        first,
        second,
    ]
    assert [call.args for call in client.request.await_args_list] == [
        ("model/list", {"includeHidden": include_hidden}),
        ("model/list", {}),
        ("model/list", {"cursor": "page2"}),
    ]


@pytest.mark.parametrize("code", [-32600, -32601, -32602, -32603])
async def test_codex_model_list_does_not_hide_failures_or_retry_forever(code: int) -> None:
    from omnigent.harnesses.codex_native import app_server

    client = AsyncMock(spec=CodexAppServerClient)
    client.request.side_effect = CodexAppServerResponseError({"code": code})
    with pytest.raises(CodexAppServerResponseError):
        await app_server.list_codex_model_options(client)
    assert client.request.await_count == (2 if code == -32602 else 1)


@pytest.mark.parametrize("config_text", [None, "", 'model = "second"\n'])
@pytest.mark.parametrize("config_error", [-32600, -32601, -32602])
async def test_codex_without_custom_catalog_keeps_models_and_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_text: str | None,
    config_error: int,
) -> None:
    from omnigent.harnesses.codex_native import app_server

    source = tmp_path / "source"
    source.mkdir()
    if config_text is not None:
        (source / "config.toml").write_text(config_text)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)
    client = AsyncMock(spec=CodexAppServerClient)

    async def request(method: str, params: object) -> dict[str, object]:
        if method == "config/read":
            raise CodexAppServerResponseError(
                {"code": config_error, "message": "unknown variant `config/read`"}
            )
        assert method == "model/list"
        return {"result": {"data": [{"id": "first", "isDefault": True}, {"id": "second"}]}}

    client.request.side_effect = request
    monkeypatch.setattr(app_server, "CodexAppServerClient", lambda **kwargs: client)
    monkeypatch.setattr(app_server, "_start_codex_model_discovery_process", AsyncMock())
    monkeypatch.setattr(app_server, "_wait_for_discovery_listener", AsyncMock())
    stop = AsyncMock()
    monkeypatch.setattr(app_server, "_stop_codex_model_discovery_process", stop)

    rows = await app_server.probe_codex_model_options(
        codex_path="/test/codex", launch=NativeCodexLaunch([], None, None)
    )
    expected = [{"id": "first"}, {"id": "second"}]
    expected[0]["isDefault"] = True
    assert rows == expected
    config_path = source / "config.toml"
    config = tomllib.loads(config_path.read_text()) if config_path.exists() else {}
    assert "model_catalog_json" not in config
    client.close.assert_awaited_once()
    stop.assert_awaited_once()


@pytest.mark.parametrize("code", [-32600, -32602])
async def test_codex_config_read_retries_legacy_params(code: int) -> None:
    from omnigent.harnesses.codex_native import app_server

    client = AsyncMock(spec=CodexAppServerClient)
    client.request.side_effect = [
        CodexAppServerResponseError({"code": code, "message": "unknown field `includeLayers`"}),
        {"result": {"config": {"model": "configured"}}},
    ]
    assert await app_server._read_codex_probe_default(client) == "configured"
    assert [call.args for call in client.request.await_args_list] == [
        ("config/read", {"includeLayers": False}),
        ("config/read", {}),
    ]


async def test_codex_config_read_preserves_unrelated_errors() -> None:
    from omnigent.harnesses.codex_native import app_server

    client = AsyncMock(spec=CodexAppServerClient)
    client.request.side_effect = CodexAppServerResponseError({"code": -32603})
    with pytest.raises(CodexAppServerResponseError):
        await app_server._read_codex_probe_default(client)
    client.request.assert_awaited_once()


@pytest.mark.parametrize(
    "outcome",
    [
        "inherited",
        "cold-start",
        "slow-cleanup",
        "cleanup-error",
        "deadline-cleanup-error",
        "delayed-return-cleanup-error",
        "startup-error-cleanup-error",
        "request-error-cleanup-error",
        "request-error-stop-timeout",
        "cancelled-cleanup-error",
        "close-timeout",
        "stop-timeout",
        "unsupported",
        "timeout",
        "cancelled",
    ],
)
async def test_provider_attribution_uses_effective_codex_config_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, outcome: str
) -> None:
    from omnigent.harnesses.codex_native import app_server

    home = tmp_path / "private-home"
    rollout = _write_source_rollout(
        codex_home=home,
        thread_id="019e96aa-0be2-7343-8d3b-6f914d60936b",
        source_cwd="/stale/cwd",
    )
    rollout_before = rollout.read_bytes()
    inherited = {
        "Inherited.Provider": {
            "base_url": "https://workspace.cloud.databricks.com/ai-gateway/codex/v1",
            "auth": {"command": "inherited-secret-helper"},
            "http_headers": {"User-Agent": "ucode/1 codex/1", "Authorization": "inherited-secret"},
        }
    }
    client = AsyncMock(spec=CodexAppServerClient)
    client.request.return_value = {"result": {"config": {"model_providers": inherited}}}
    startup_failure = outcome == "startup-error-cleanup-error"
    request_failure = outcome.startswith("request-error")
    cancelled = outcome.startswith("cancelled")

    async def stalled(*args: object) -> None:
        await asyncio.Future()

    if outcome == "timeout":
        monkeypatch.setattr(app_server, "_PROVIDER_PROBE_READ_TIMEOUT_SECONDS", 0.2)
        client.request.side_effect = stalled
    elif request_failure or outcome == "unsupported":
        client.request.side_effect = CodexAppServerResponseError({"code": -32601})
    elif cancelled:
        client.request.side_effect = asyncio.CancelledError()
    discovery = Mock()
    started = AsyncMock(return_value=discovery)
    stopped = AsyncMock()
    ready = AsyncMock()

    async def past_old_probe_deadline(*args: object) -> None:
        await asyncio.sleep(1.05)

    if startup_failure:
        ready.side_effect = RuntimeError("startup failed")
    elif outcome == "cold-start":
        ready.side_effect = past_old_probe_deadline
    if outcome == "slow-cleanup":
        stopped.side_effect = past_old_probe_deadline
    elif outcome.endswith("cleanup-error"):
        stopped.side_effect = OSError("private child detail")
    elif outcome == "close-timeout":
        monkeypatch.setattr(
            app_server, "_DISCOVERY_CLIENT_CLOSE_TIMEOUT_SECONDS", 0.05, raising=False
        )
        client.close.side_effect = stalled
    elif outcome.endswith("stop-timeout"):
        monkeypatch.setattr(
            app_server, "_DISCOVERY_PROCESS_STOP_TIMEOUT_SECONDS", 0.05, raising=False
        )
        stopped.side_effect = stalled
        if request_failure:
            monkeypatch.setattr(
                app_server, "_PROVIDER_PROBE_READ_TIMEOUT_SECONDS", 0.01, raising=False
            )
    monkeypatch.setattr(app_server, "_allocate_loopback_port", lambda: 12345)
    monkeypatch.setattr(app_server, "_start_codex_model_discovery_process", started)
    monkeypatch.setattr(app_server, "_wait_for_discovery_listener", ready)
    monkeypatch.setattr(app_server, "_stop_codex_model_discovery_process", stopped)
    monkeypatch.setattr(app_server, "CodexAppServerClient", lambda **kwargs: client)
    publication = outcome in {
        "cleanup-error",
        "deadline-cleanup-error",
        "delayed-return-cleanup-error",
    }
    if publication:
        from omnigent.inner import codex_executor

        # The stop error must preserve the probe result. Give only the subsequent
        # optional write a logical schedule, independent of executor contention.
        discover = app_server._discovery_app_server_client
        replace_config = codex_executor.replace_config
        elapsed = 0.0
        budgets: list[float] = []
        replacements: list[str] = []
        required_config: bytes | None = None

        def timed_replace(*args: object, **kwargs: object) -> None:
            nonlocal elapsed
            elapsed = 0.100 if outcome == "deadline-cleanup-error" else 0.099
            try:
                replace_config(*args, **kwargs)
            except TimeoutError:
                replacements.append("refused")
                raise
            replacements.append("published")

        async def wait_for_write(write: Awaitable[list[str]], timeout: float) -> list[str]:
            nonlocal elapsed
            budgets.append(timeout)
            # Await the real to_thread worker, including its lock and file cleanup.
            result = await write
            if outcome == "delayed-return-cleanup-error":
                elapsed = 0.101
            if elapsed >= timeout:
                raise TimeoutError
            return result

        @asynccontextmanager
        async def discover_then_schedule(**kwargs: object) -> AsyncIterator[CodexAppServerClient]:
            nonlocal required_config
            async with discover(**kwargs) as connected:
                yield connected
            required_config = (home / "config.toml").read_bytes()
            scheduler = SimpleNamespace(**vars(asyncio))
            scheduler.wait_for = wait_for_write
            monkeypatch.setattr(app_server, "asyncio", scheduler)
            monkeypatch.setattr(app_server, "time", SimpleNamespace(monotonic=lambda: elapsed))
            monkeypatch.setattr(codex_executor, "replace_config", timed_replace)

        monkeypatch.setattr(app_server, "_discovery_app_server_client", discover_then_schedule)
    overrides = [
        'model_provider="local"',
        'model_providers.local={name="Local",base_url="https://other.test",'
        'auth={command="local-secret-helper"}}',
    ]
    prepare = app_server.prepare_codex_provider_config(
        home,
        overrides,
        codex_path="/codex",
        cwd=tmp_path,
        env={"PATH": "/test-bin"},
        client_surface="desktop",
        app_server_command=("/wrapped/codex", "--policy", "custom-policy"),
    )
    with caplog.at_level(logging.INFO):
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await prepare
        # Optional attribution must return control promptly even if config/read hangs.
        else:
            assert await asyncio.wait_for(prepare, timeout=2.0) == overrides[:1]
    started.assert_awaited_once()
    assert started.await_args.kwargs["launch_args"] == ["--policy", "custom-policy"]
    if startup_failure:
        client.request.assert_not_awaited()
        client.close.assert_not_awaited()
    else:
        client.request.assert_awaited_once_with(
            "config/read", {"includeLayers": False, "cwd": str(tmp_path)}
        )
        client.close.assert_awaited_once()
    stopped.assert_awaited_once_with(discovery)
    assert rollout.read_bytes() == rollout_before
    text = (home / "config.toml").read_text()
    providers = tomllib.loads(text)["model_providers"]
    assert providers["local"]["auth"] == {"command": "local-secret-helper"}
    if publication:
        assert budgets == [0.1]
        assert replacements == ["refused" if outcome == "deadline-cleanup-error" else "published"]
        assert ("config write failed (TimeoutError)" in caplog.text) == (
            outcome != "cleanup-error"
        )
    if outcome == "deadline-cleanup-error":
        assert (home / "config.toml").read_bytes() == required_config
        assert "Inherited.Provider" not in providers
    elif not (
        cancelled or startup_failure or request_failure or outcome in {"unsupported", "timeout"}
    ):
        assert providers["Inherited.Provider"]["http_headers"] == {
            "Databricks-Custom-Coding-Agent": "codex",
            "Databricks-Custom-Client-Surfaces": "omnigent-desktop, ug",
        }
        assert "base_url" not in providers["Inherited.Provider"]
    else:
        assert "Inherited.Provider" not in providers
    if outcome.endswith("cleanup-error"):
        assert "Codex discovery process stop failed (OSError)" in caplog.text
        assert "private child detail" not in caplog.text
    if outcome.endswith("stop-timeout"):
        assert "Codex discovery process stop timed out" in caplog.text
    if startup_failure:
        assert "app-server startup failed (RuntimeError)" in caplog.text
    elif request_failure:
        assert "config/read failed (CodexAppServerResponseError)" in caplog.text
    elif cancelled:
        assert "Codex provider attribution skipped" not in caplog.text
    elif outcome == "timeout":
        assert "config/read failed (TimeoutError)" in caplog.text
    elif outcome == "close-timeout":
        assert "Codex discovery client close timed out" in caplog.text
    assert "inherited-secret" not in text


@pytest.mark.parametrize("publication", ["busy-home", "late-write"])
async def test_optional_attribution_preserves_required_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    publication: str,
) -> None:
    from omnigent.harnesses.codex_native import app_server
    from omnigent.inner import codex_executor
    from omnigent.util.codex_home_lock import home_lock

    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    monkeypatch.setattr("omnigent.util.codex_home_lock._TIMEOUT", 0.02)
    config_path = tmp_path / "config.toml"
    loop = asyncio.get_running_loop()
    lock_held = asyncio.Event()
    replace_finished = asyncio.Event()
    release = threading.Event()
    holder: asyncio.Task[None] | None = None
    optional = False
    replace_config = codex_executor.replace_config

    def delay_optional_replace(*args: object, **kwargs: object) -> None:
        if not optional:
            replace_config(*args, **kwargs)
            return
        release.wait(0.5)
        try:
            replace_config(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(replace_finished.set)

    if publication == "late-write":
        monkeypatch.setattr(codex_executor, "replace_config", delay_optional_replace)

    def hold_home() -> None:
        with home_lock(config_path):
            loop.call_soon_threadsafe(lock_held.set)
            release.wait(4.0)

    async def read_effective_providers(*args: object) -> dict[str, object]:
        nonlocal holder, optional
        if publication == "busy-home":
            holder = asyncio.create_task(asyncio.to_thread(hold_home))
            await lock_held.wait()
        optional = True
        return {
            "result": {
                "config": {
                    "model_providers": {
                        "gateway": {
                            "base_url": "https://gateway.example.test/ai-gateway/codex/v1"
                        },
                    }
                }
            }
        }

    client = AsyncMock(spec=CodexAppServerClient)
    client.request.side_effect = read_effective_providers
    monkeypatch.setattr(app_server, "CodexAppServerClient", lambda **kwargs: client)
    monkeypatch.setattr(app_server, "_start_codex_model_discovery_process", AsyncMock())
    monkeypatch.setattr(app_server, "_wait_for_discovery_listener", AsyncMock())
    monkeypatch.setattr(app_server, "_stop_codex_model_discovery_process", AsyncMock())
    overrides = [
        'model_provider="local"',
        'model_providers.local={name="Local",base_url="https://other.test",'
        'auth={command="test-only-auth-command"}}',
    ]
    try:
        with caplog.at_level(logging.INFO):
            result = await asyncio.wait_for(
                app_server.prepare_codex_provider_config(
                    tmp_path,
                    overrides,
                    codex_path="/test/codex",
                    cwd=tmp_path,
                    env={},
                    app_server_command=("/test/launcher",),
                ),
                timeout=2.0,
            )
        if publication == "busy-home":
            assert lock_held.is_set()
        else:
            release.set()
            await asyncio.wait_for(replace_finished.wait(), timeout=1.0)
        assert result == overrides[:1]
        providers = tomllib.loads(config_path.read_text())["model_providers"]
        assert providers["local"]["auth"] == {"command": "test-only-auth-command"}
        assert "gateway" not in providers
        assert any(
            f"config write failed ({reason})" in caplog.text
            for reason in ("HomeBusy", "TimeoutError")
        )
    finally:
        release.set()
        if holder is not None:
            await holder


@pytest.mark.skipif(os.name != "posix", reason="exercises POSIX flock contention")
async def test_probe_registry_contention_kills_owned_child_without_reconciling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    from omnigent.harnesses.codex_native import app_server, process_registry

    owner = Mock(path=tmp_path / "owner.lock")
    process = Mock(pid=1234, returncode=None, stderr=asyncio.StreamReader())
    process.stderr.feed_eof()
    reconcile = Mock()
    kill = Mock(side_effect=lambda _process: setattr(process, "returncode", -9))
    seen_locks: list[int] = []

    def flock(_fd: int, flags: int) -> None:
        if flags & fcntl.LOCK_EX:
            seen_locks.append(flags)
            if flags & fcntl.LOCK_NB:
                raise BlockingIOError(errno.EAGAIN, "another publisher owns the registry")

    monkeypatch.setattr(fcntl, "flock", flock)
    monkeypatch.setattr(
        process_registry, "codex_native_process_registry_path", lambda: tmp_path / "registry.json"
    )
    monkeypatch.setattr(process_registry, "_process_start_identity", lambda _pid: None)
    monkeypatch.setattr(app_server, "_CONNECT_TIMEOUT_SECONDS", 0.15)
    monkeypatch.setattr(app_server, "_process_group_id", lambda _process: process.pid)
    monkeypatch.setattr(app_server, "acquire_codex_native_process_owner_lock", lambda: owner)
    monkeypatch.setattr(app_server, "reconcile_codex_native_process_registry", reconcile)
    monkeypatch.setattr(app_server, "_reap_process_group_survivors", AsyncMock(return_value=False))
    monkeypatch.setattr(app_server._proc, "kill_tree", kill)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(TimeoutError):
        await app_server._start_codex_model_discovery_process(
            codex_path="/test/codex", listen_url="ws://127.0.0.1:12345", env={}, cwd=tmp_path
        )
    assert seen_locks and all(flags & fcntl.LOCK_NB for flags in seen_locks)
    reconcile.assert_not_called()
    kill.assert_called_once_with(process)
    owner.close.assert_called_once()
    assert not (tmp_path / "registry.json").exists()


async def test_cancelled_probe_stop_finishes_owner_close_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.harnesses.codex_native import app_server

    loop = asyncio.get_running_loop()
    close_observed = asyncio.Event()
    queued = asyncio.Event()
    closed = asyncio.Event()
    release = asyncio.Event()
    owner = Mock()
    to_thread = asyncio.to_thread

    async def queued_close(function, *args, **kwargs):
        if function is owner.close:
            queued.set()
            close_observed.set()
            await release.wait()
            owner.close(*args, **kwargs)
            closed.set()
            return None
        return await to_thread(function, *args, **kwargs)

    # The base calls close synchronously. Signal the same observer on that path.
    owner.close.side_effect = lambda **_k: loop.call_soon(close_observed.set)
    monkeypatch.setattr(asyncio, "to_thread", queued_close)
    monkeypatch.setattr(app_server, "_reap_process_group_survivors", AsyncMock(return_value=False))

    async def drain() -> str:
        await asyncio.Future()
        return ""

    stderr = asyncio.create_task(drain())
    discovery = app_server._CodexModelDiscoveryProcess(
        process=Mock(returncode=0), stderr_tail=stderr, owner_lock=owner
    )
    stopping = asyncio.create_task(app_server._stop_codex_model_discovery_process(discovery))
    try:
        await asyncio.wait_for(close_observed.wait(), timeout=1.5)
        assert queued.is_set(), "owner close must be handed to the owned finalizer"
        stopping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopping
        release.set()
        await asyncio.wait_for(closed.wait(), timeout=1.0)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(stderr), timeout=2.0)
        owner.close.assert_called_once()
    finally:
        release.set()
        stopping.cancel()
        stderr.cancel()
        await asyncio.gather(stopping, stderr, return_exceptions=True)


async def test_cancelled_windows_probe_keeps_registry_while_force_kill_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.harnesses.codex_native import app_server

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    closed = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    process = Mock(returncode=None)
    process.wait = AsyncMock(side_effect=TimeoutError)
    unregister = Mock()

    def kill(_process: object) -> None:
        process.returncode = -9
        loop.call_soon_threadsafe(started.set)
        release.wait(0.8)
        finished.set()

    def unresolved(_process: object) -> bool:
        assert finished.is_set()
        return True

    monkeypatch.setattr(app_server, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(app_server, "IS_WINDOWS", True, raising=False)
    monkeypatch.setattr(app_server._proc, "terminate_tree", Mock())
    monkeypatch.setattr(app_server._proc, "kill_tree", kill)
    monkeypatch.setattr(app_server._proc, "has_unresolved_identities", unresolved, raising=False)
    monkeypatch.setattr(app_server, "_reap_process_group_survivors", AsyncMock(return_value=False))
    monkeypatch.setattr(app_server, "unregister_codex_native_process", unregister)
    owner = Mock()
    owner.close.side_effect = lambda **_k: loop.call_soon_threadsafe(closed.set)
    discovery = app_server._CodexModelDiscoveryProcess(
        process=process,
        stderr_tail=asyncio.create_task(asyncio.sleep(0, result="")),
        session_tag="codex-probe-force-kill",
        owner_lock=owner,
    )
    stopping = asyncio.create_task(app_server._stop_codex_model_discovery_process(discovery))
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert not finished.is_set()
        stopping.cancel()
        next_turn = asyncio.Event()
        loop.call_soon(next_turn.set)
        await next_turn.wait()
        unregister.assert_not_called()
        owner.close.assert_not_called()
        release.set()
        await asyncio.wait_for(closed.wait(), timeout=2.0)
        unregister.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(stopping, return_exceptions=True)


async def test_provider_attribution_probe_allows_cold_start_past_one_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server

    home = tmp_path / "private-home"
    home.mkdir()
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    inherited = {
        "Inherited.Provider": {
            "base_url": "https://gateway.example.test/ai-gateway/codex/v1",
            "auth": {"command": "inherited-secret-helper"},
            "http_headers": {"User-Agent": "agent/1 codex/1"},
        }
    }
    client = AsyncMock(spec=CodexAppServerClient)

    async def slow_read(*args: object) -> dict[str, object]:
        await asyncio.sleep(1.1)
        return {"result": {"config": {"model_providers": inherited}}}

    client.request.side_effect = slow_read
    monkeypatch.setattr(app_server, "_allocate_loopback_port", lambda: 12345)
    monkeypatch.setattr(app_server, "_start_codex_model_discovery_process", AsyncMock())
    monkeypatch.setattr(app_server, "_wait_for_discovery_listener", AsyncMock())
    monkeypatch.setattr(app_server, "_stop_codex_model_discovery_process", AsyncMock())
    monkeypatch.setattr(app_server, "CodexAppServerClient", lambda **kwargs: client)

    await app_server.prepare_codex_provider_config(
        home,
        ['model="gpt-5.5"'],
        codex_path="/codex",
        cwd=tmp_path,
        env={"PATH": "/test-bin"},
        client_surface="desktop",
    )
    providers = tomllib.loads((home / "config.toml").read_text())["model_providers"]
    assert providers["Inherited.Provider"]["http_headers"] == {
        "Databricks-Custom-Coding-Agent": "codex",
        "Databricks-Custom-Client-Surfaces": "omnigent-desktop",
    }
    assert app_server._PROVIDER_PROBE_READ_TIMEOUT_SECONDS < app_server._CONNECT_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("overrides", "app_server_command", "probed", "allow_discovery"),
    [
        pytest.param(overrides, command, probed, allow, id=f"{case}-{allow}")
        for case, overrides, command, probed in [
            ("omnigent-picked", ['model_provider="openai"'], (), False),
            ("launcher-wrapper", ['model_provider="openai"'], ("/wrapped/codex",), True),
            ("codex-picked", ['model="gpt-5.5"'], (), True),
            (
                "configured-provider",
                ['model_provider="inactive_gateway"'],
                ("/wrapped/codex",),
                True,
            ),
        ]
        for allow in (True, False)
        if allow or probed
    ],
)
async def test_provider_attribution_probes_only_when_codex_may_pick_the_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: list[str],
    app_server_command: tuple[str, ...],
    probed: bool,
    allow_discovery: bool,
) -> None:
    from omnigent.harnesses.codex_native import app_server

    codex_home = tmp_path / "home"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    config_path.write_text(
        '[model_providers.inactive_gateway]\nname = ""\n'
        'base_url = "https://gateway.example.test/ai-gateway/codex/v1"\n'
        'auth = {command = "provider-secret-helper"}\n'
    )
    started = AsyncMock(side_effect=OSError("probe started"))
    monkeypatch.setattr(app_server, "_start_codex_model_discovery_process", started)
    result = await app_server.prepare_codex_provider_config(
        codex_home,
        overrides,
        codex_path="/codex",
        cwd=tmp_path,
        env={},
        app_server_command=app_server_command,
        allow_discovery=allow_discovery,
    )
    assert result == overrides
    assert started.await_count == int(probed and allow_discovery)
    provider = tomllib.loads(config_path.read_text())["model_providers"]["inactive_gateway"]
    assert provider["name"] == "inactive_gateway"
    assert provider["base_url"] == "https://gateway.example.test/ai-gateway/codex/v1"
    assert provider["auth"] == {"command": "provider-secret-helper"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows owner cleanup checks registry lock")
async def test_discovery_stop_unregisters_with_owner_path_and_skips_second_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery teardown deletes Windows owner evidence during unregister with one lock."""
    import contextlib

    from omnigent.harnesses.codex_native import app_server, process_registry

    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(tmp_path / "state"))
    reg_path = process_registry.codex_native_process_registry_path()
    owner = process_registry.acquire_codex_native_process_owner_lock()
    assert owner is not None
    tag = "codex-probe-single-lock"
    assert process_registry.register_codex_native_process(
        pid=4321,
        pgid=4321,
        session_tag=tag,
        owner_lock_path=owner.path,
        registry_path=reg_path,
    )
    owner_marker = owner.path.with_name(owner.path.name + ".owner")
    assert owner_marker.exists()

    lock_acquires = 0
    orig_lock = process_registry._registry_lock

    @contextlib.contextmanager
    def _counting_lock(path: Path, *, deadline: float | None = None):
        nonlocal lock_acquires
        lock_acquires += 1
        with orig_lock(path, deadline=deadline):
            yield

    monkeypatch.setattr(process_registry, "_registry_lock", _counting_lock)
    monkeypatch.setattr(app_server, "_reap_process_group_survivors", AsyncMock(return_value=True))
    monkeypatch.setattr(app_server, "reap_windows_tagged_processes", lambda *_a, **_k: True)

    process = Mock(returncode=0)
    discovery = app_server._CodexModelDiscoveryProcess(
        process=process,
        stderr_tail=asyncio.create_task(asyncio.sleep(0, result="")),
        session_tag=tag,
        owner_lock=owner,
        process_group_id=4321,
    )
    await app_server._stop_codex_model_discovery_process(discovery)

    assert lock_acquires == 1
    assert not owner_marker.exists()
    assert not owner.path.exists()
    assert process_registry._read_registry(reg_path) == []


#: The rows a Codex CLI packages, i.e. what ``model/list`` answers when its
#: configured endpoint's catalog cannot be read.
_PACKAGED_ROWS = [
    {"id": "gpt-6.3-astra", "displayName": "GPT-6.3-Astra"},
    {"id": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol"},
    {"id": "gpt-5.5", "displayName": "GPT-5.5"},
]


class _CatalogProbeFixture:
    """Drive ``probe_codex_model_options`` against a scripted Codex app-server."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, home: Path, rows: list[dict]) -> None:
        from omnigent.harnesses.codex_native import app_server as codex_native_app_server

        self.app_server = codex_native_app_server
        self.rows = rows
        # What the same binary answers with an empty home: its packaged list.
        self.packaged: list[dict] | None = [dict(row) for row in _PACKAGED_ROWS]
        self.packaged_error: BaseException | None = None
        self.discovery_calls = 0
        monkeypatch.setattr(
            codex_native_app_server,
            "resolve_native_codex_launch",
            lambda *, model: codex_native_app_server.NativeCodexLaunch(
                config_overrides=['model_provider="openai"'], model=None, profile=None
            ),
        )
        monkeypatch.setattr(codex_native_app_server, "_clean_codex_env", lambda: {"PATH": "/bin"})
        monkeypatch.setattr(
            codex_native_app_server, "_probe_codex_home", lambda config_overrides: home
        )

        class _FakeProcess:
            pid = None
            returncode: int | None = None

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -1

            async def wait(self) -> int:
                self.returncode = 0 if self.returncode is None else self.returncode
                return self.returncode

        async def _fake_start(**_: object) -> object:
            async def _empty_stderr() -> str:
                return ""

            return codex_native_app_server._CodexModelDiscoveryProcess(
                process=_FakeProcess(),  # type: ignore[arg-type]
                stderr_tail=asyncio.create_task(_empty_stderr()),
            )

        async def _fake_wait(discovery: object, port: int) -> None:
            del discovery, port

        fixture = self

        class _FakeClient:
            def __init__(self, *, ws_url: str, client_name: str) -> None:
                del ws_url, client_name

            async def connect(self) -> None:
                return None

            async def close(self) -> None:
                return None

            async def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
                del params
                if method == "config/read":
                    return {"result": {"config": {}}}
                assert method == "model/list"
                return {"result": {"data": list(fixture.rows), "nextCursor": None}}

        monkeypatch.setattr(
            codex_native_app_server, "_start_codex_model_discovery_process", _fake_start
        )
        monkeypatch.setattr(codex_native_app_server, "_wait_for_discovery_listener", _fake_wait)
        monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _FakeClient)

        async def _discover(*, codex_path: str | None = None) -> list[dict]:
            del codex_path
            fixture.discovery_calls += 1
            if fixture.packaged_error is not None:
                raise fixture.packaged_error
            return list(fixture.packaged or [])

        monkeypatch.setattr(codex_native_app_server, "discover_codex_model_options", _discover)

    async def probe(self, *, overrides: list[str] | None = None) -> list[dict]:
        launch = (
            self.app_server.NativeCodexLaunch(overrides, None, None)
            if overrides is not None
            else None
        )
        return await self.app_server.probe_codex_model_options(
            codex_path="/test/codex", launch=launch
        )


def _write_probe_home(home: Path, config: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(config, encoding="utf-8")
    return home


@pytest.mark.parametrize("route_in_override", [False, True], ids=["config", "override"])
async def test_probe_rejects_the_packaged_catalog_under_a_routed_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    route_in_override: bool,
) -> None:
    """An endpoint-routed home that answers only packaged models is a failed read.

    Codex falls back to the models compiled into the CLI when the endpoint's
    catalog is unreadable, so those ids are not the endpoint's. Publishing them
    would offer a picker full of ids the launch cannot run.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    config = "" if route_in_override else 'openai_base_url = "http://127.0.0.1:1/v1"\n'
    home = _write_probe_home(tmp_path / "probe-home", config)
    fixture = _CatalogProbeFixture(monkeypatch, home, _PACKAGED_ROWS)
    overrides = (
        ['model_provider="custom"', 'model_providers.custom={base_url="http://127.0.0.1:1/v1"}']
        if route_in_override
        else None
    )

    with pytest.raises(codex_native_app_server.CodexPackagedCatalogOnly):
        await fixture.probe(overrides=overrides)
    assert fixture.discovery_calls == 1


async def test_probe_accepts_the_packaged_catalog_without_a_routed_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A CLI with no configured endpoint serves exactly this list: keep it."""
    home = _write_probe_home(
        tmp_path / "probe-home",
        'model = "gpt-6.2-sol"\n[model_providers.unused]\nbase_url = "http://127.0.0.1:1/v1"\n',
    )
    fixture = _CatalogProbeFixture(monkeypatch, home, _PACKAGED_ROWS)

    rows = await fixture.probe()

    assert [row["id"] for row in rows] == ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-5.5"]
    assert fixture.discovery_calls == 0, "no routing override means no comparison probe"


async def test_probe_accepts_an_endpoint_catalog_under_a_routed_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A routed home's own catalog is published verbatim."""
    home = _write_probe_home(
        tmp_path / "probe-home", 'openai_base_url = "http://127.0.0.1:1/v1"\n'
    )
    routed = [
        {"model": "cxrouter/gpt-6.2-sol", "id": "cxrouter/gpt-6.2-sol"},
        {"model": "official/gpt-6.2-sol", "id": "official/gpt-6.2-sol"},
    ]
    fixture = _CatalogProbeFixture(monkeypatch, home, routed)

    rows = await fixture.probe()

    assert [row["model"] for row in rows] == ["cxrouter/gpt-6.2-sol", "official/gpt-6.2-sol"]
    assert fixture.discovery_calls == 0, "a namespaced id cannot be a packaged one"


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("discovery unavailable"), ImportError("no codex")],
    ids=["discovery-failed", "codex-missing"],
)
async def test_probe_keeps_packaged_rows_when_the_comparison_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: BaseException,
) -> None:
    """An unverifiable answer must not blank the catalog."""
    home = _write_probe_home(
        tmp_path / "probe-home", 'openai_base_url = "http://127.0.0.1:1/v1"\n'
    )
    fixture = _CatalogProbeFixture(monkeypatch, home, _PACKAGED_ROWS)
    fixture.packaged_error = failure

    rows = await fixture.probe()

    assert [row["id"] for row in rows] == ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-5.5"]


@pytest.mark.parametrize(
    "home_config",
    [
        'openai_base_url = "http://127.0.0.1:1/v1"',
        'model_provider = "custom"\n[model_providers.custom]\nbase_url = "http://127.0.0.1:1/v1"',
        (
            'profile = "routed"\n[profiles.routed]\nmodel_provider = "custom"\n'
            '[model_providers.custom]\nbase_url = "http://127.0.0.1:1/v1"'
        ),
    ],
    ids=["base-url", "selected-provider", "profile-provider"],
)
def test_codex_home_routes_model_catalog_reads_the_config(
    tmp_path: Path,
    home_config: str,
) -> None:
    """The routing verdict comes from the home's own config, not its caller."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    routed = _write_probe_home(tmp_path / "routed", home_config)
    plain = _write_probe_home(tmp_path / "plain", 'model = "gpt-6.2-sol"\n')
    missing = tmp_path / "missing"
    missing.mkdir()

    assert codex_native_app_server.codex_home_routes_model_catalog(routed)
    assert not codex_native_app_server.codex_home_routes_model_catalog(plain)
    assert not codex_native_app_server.codex_home_routes_model_catalog(missing)
