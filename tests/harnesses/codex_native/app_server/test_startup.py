"""Startup tests for Codex app server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import psutil
import pytest
from websockets.asyncio.server import ServerConnection, serve

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.codex_egress import CertificateFailure
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerSilentStartTimeout,
    CodexNativeAppServer,
)
from omnigent.harnesses.codex_native.bridge import (
    read_certificate_failure,
    record_certificate_failure,
)
from omnigent.harnesses.codex_native.process_registry import codex_native_session_tag_cmdline_arg
from omnigent.process_logging import HARNESS_STDERR_ENABLED_ENV_VAR
from tests.budgets import budget
from tests.harnesses.codex_native.app_server._support import (
    _disable_codex_startup_rpc,
    _fake_trust_policy_hooks,
    _FakeStartupClient,
    _set_codex_version,
    _test_app_server,
)


async def test_native_start_pins_the_app_server_and_remote_tui_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server as module

    _disable_codex_startup_rpc(monkeypatch)
    version = AsyncMock(return_value=(0, 164, 0))
    monkeypatch.setattr(module, "_codex_cli_version", version)
    select = Mock(return_value=sys.executable)
    monkeypatch.setattr(module, "snapshot_codex_binary", select)
    server = _test_app_server(tmp_path, tmp_path / "home", tmp_path / "bridge", tmp_path)
    server.codex_path = "/opt/work/omnigent/fork/example/codex-launcher"
    try:
        await server.start()
        select.assert_called_once_with(
            "/opt/work/omnigent/fork/example/codex-launcher", env=server.env
        )
        version.assert_awaited_once_with(sys.executable)
        assert server.codex_path == sys.executable
        assert server.proc is not None
    finally:
        await server.close()


async def test_native_wrapper_and_remote_tui_receive_selected_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server as module

    _disable_codex_startup_rpc(monkeypatch)
    runtime = str(tmp_path / "runtime" / "bin" / "codex")

    def select(launcher, *, env):
        env["OMNIGENT_CODEX_RUNTIME_BIN"] = runtime
        return launcher

    monkeypatch.setattr(module, "snapshot_codex_binary", select)
    version = AsyncMock(return_value=(0, 164, 0))
    monkeypatch.setattr(module, "_codex_cli_version", version)
    server = _test_app_server(tmp_path, tmp_path / "home", tmp_path / "bridge", tmp_path)
    try:
        await server.start()
        assert server.codex_path == sys.executable
        assert server.env["OMNIGENT_CODEX_RUNTIME_BIN"] == runtime
        assert module.codex_terminal_env(server)["OMNIGENT_CODEX_RUNTIME_BIN"] == runtime
        version.assert_awaited_once_with(sys.executable, env=server.env)
    finally:
        await server.close()


@pytest.mark.parametrize("inheritance_fails", [False, True])
@pytest.mark.parametrize("close_timing", ["before_start", "during_start"])
async def test_start_reuses_initialized_readiness_client_for_hook_trust(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inheritance_fails: bool,
    close_timing: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Startup trusts hooks over the readiness connection, then closes it."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    _disable_codex_startup_rpc(monkeypatch)
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))

    async def _supported_version(_codex_path: str) -> tuple[int, int, int]:
        return (0, 147, 0)

    startup_client = _FakeStartupClient()
    monkeypatch.setattr(startup_client, "request", AsyncMock(), raising=False)
    trusted_with: list[object] = []

    async def _ready(_self: CodexNativeAppServer) -> _FakeStartupClient:
        return startup_client

    async def _trust(
        _self: CodexNativeAppServer, *, client: CodexAppServerClient | None = None
    ) -> None:
        trusted_with.append(client)

    monkeypatch.setattr(codex_native_app_server, "_codex_cli_version", _supported_version)
    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _trust)
    inherit = AsyncMock()
    if inheritance_fails:
        inherit.side_effect = RuntimeError("hook RPC unavailable")
    monkeypatch.setattr(codex_native_app_server, "inherit_codex_hook_approvals", inherit)
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )

    construction_id = server.resident_incarnation_id
    spawning, allow_spawn = asyncio.Event(), asyncio.Event()
    create_process = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def gated_spawn(*args, **kwargs):
        spawning.set()
        await allow_spawn.wait()
        process = await create_process(*args, **kwargs)
        spawned.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated_spawn)
    if close_timing == "before_start":
        await server._lifecycle_lock.acquire()
        starting = asyncio.create_task(server.start())
        await asyncio.sleep(0)
        queued_close = asyncio.create_task(server.close())
        await asyncio.sleep(0)
        server._lifecycle_lock.release()
        await asyncio.wait_for(spawning.wait(), timeout=5)
    else:
        starting = asyncio.create_task(server.start())
        await asyncio.wait_for(spawning.wait(), timeout=5)
        queued_close = asyncio.create_task(server.close())
        await asyncio.sleep(0)
    allow_spawn.set()
    await starting
    await queued_close
    try:
        incarnation_id, process = server.resident_incarnation_id, server.proc
        assert incarnation_id != construction_id
        if close_timing == "during_start":
            assert process is None and server.exit_confirmed
            return
        assert process is spawned[0] and not server.exit_confirmed
        with pytest.raises(RuntimeError, match="exit is not confirmed"):
            await server.start()
        assert server.proc is process
        assert server.resident_incarnation_id == incarnation_id
        assert trusted_with == [startup_client]
        inherit.assert_awaited_once_with(
            startup_client.request,
            cwd=str(workspace),
            source_home=source_home,
            private_home=server.codex_home,
        )
        assert startup_client.close_calls == 1
        if inheritance_fails:
            assert "Codex user hook approval inheritance failed" in caplog.text
        await server.close()
        assert server.exit_confirmed
        await server.start()
        assert server.resident_incarnation_id != incarnation_id
        assert not server.exit_confirmed
    finally:
        await server.close()


async def test_delayed_helper_close_cannot_adopt_restart_before_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server as module
    from omnigent.runner.native import orchestration

    source_home = tmp_path / "source-home"
    source_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(module, "_codex_cli_version", AsyncMock(return_value=(0, 147, 0)))
    _disable_codex_startup_rpc(monkeypatch)
    monkeypatch.setattr(orchestration, "_AUTO_CODEX_APP_SERVERS", {})
    monkeypatch.setattr(orchestration, "_AUTO_OPENCODE_SERVERS", {})
    monkeypatch.setattr(orchestration, "_CLOSING_NATIVE_BACKENDS", {})
    monkeypatch.setattr(orchestration, "_native_backend_exit_coverage_complete", True)
    monkeypatch.setattr(orchestration, "_RETIRED_NATIVE_OWNERS", {})
    server = _test_app_server(tmp_path, tmp_path / "home", tmp_path / "bridge", tmp_path)
    await server.start()
    old_id = server.resident_incarnation_id
    client_entered, allow_client, client_finished = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    spawning, allow_spawn = asyncio.Event(), asyncio.Event()
    spawned: list[asyncio.subprocess.Process] = []
    create_process = asyncio.create_subprocess_exec

    async def close_client():
        client_entered.set()
        await allow_client.wait()
        client_finished.set()

    async def gated_spawn(*args, **kwargs):
        spawning.set()
        await allow_spawn.wait()
        process = await create_process(*args, **kwargs)
        spawned.append(process)
        return process

    closing = asyncio.create_task(
        orchestration._close_native_backend(
            "owned",
            "codex-native",
            server,
            close_client=close_client,
        )
    )
    starting = None
    try:
        await asyncio.wait_for(client_entered.wait(), timeout=1)
        await server.close()
        assert server.exit_confirmed
        monkeypatch.setattr(asyncio, "create_subprocess_exec", gated_spawn)
        starting = asyncio.create_task(server.start())
        await asyncio.wait_for(spawning.wait(), timeout=5)
        assert server.resident_incarnation_id == old_id
        allow_client.set()
        await asyncio.wait_for(client_finished.wait(), timeout=1)
        await asyncio.sleep(0)
        assert not closing.done()
        allow_spawn.set()
        await starting
        await closing
        assert server.proc is spawned[0]
        assert server.resident_incarnation_id != old_id
        assert not server.exit_confirmed
        snapshot = orchestration.native_backend_resident_inventory()
        (retired,) = snapshot.owners
        assert retired.incarnation_id == old_id
        assert (
            retired.closing and not retired.exit_confirmed and not retired.process_exit_confirmed
        )
        assert not snapshot.exit_coverage_complete
    finally:
        allow_client.set()
        allow_spawn.set()
        await asyncio.gather(
            closing, *([starting] if starting is not None else []), return_exceptions=True
        )


@dataclass
class _RespawnHarness:
    """A start()-ready server whose spawn, readiness and teardown are mocked."""

    server: CodexNativeAppServer
    spawn_calls: list[str] = field(default_factory=list)
    kill_calls: list[object] = field(default_factory=list)
    socket_present_at_spawn: list[bool] = field(default_factory=list)


_SILENT_PID = 4242
_SILENT_STDERR = ["api_key=synthetic-token-marker"]


def _silent_timeout(server: CodexNativeAppServer) -> CodexAppServerSilentStartTimeout:
    """Leave ``server`` holding a live, never-listening process and build its timeout."""
    proc_mock = AsyncMock()
    proc_mock.returncode = None
    proc_mock.pid = _SILENT_PID
    proc_mock.wait = AsyncMock()
    server.proc = proc_mock
    server.recent_stderr = list(_SILENT_STDERR)
    return CodexAppServerSilentStartTimeout(
        "Timed out after 60s waiting for the Codex app-server at ws://127.0.0.1:43121: "
        f"[Errno 111] Connect call failed; stderr={' | '.join(_SILENT_STDERR)}",
        sum(len(line.encode()) for line in _SILENT_STDERR),
        "ConnectionRefusedError",
    )


def _respawn_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    readiness: Callable[[CodexNativeAppServer], Awaitable[_FakeStartupClient]],
) -> _RespawnHarness:
    """
    Build the mocked server shared by the silent-start respawn tests.

    :param tmp_path: Test temp directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param readiness: Replacement for ``_wait_until_ready`` scripting each attempt.
    :returns: The server plus the spawn and termination calls it made.
    """
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    _set_codex_version(monkeypatch, (0, 147, 0))
    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", readiness)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    harness = _RespawnHarness(
        _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    )

    async def _spawn_spy(self: CodexNativeAppServer, resolved_listen: str) -> None:
        harness.spawn_calls.append(resolved_listen)
        harness.socket_present_at_spawn.append(self.socket_path.exists())
        proc_mock = AsyncMock()
        proc_mock.returncode = None
        proc_mock.pid = _SILENT_PID + len(harness.spawn_calls)
        proc_mock.wait = AsyncMock()
        self.proc = proc_mock
        self.exit_confirmed = False
        self.process_exit_confirmed = False
        self.recent_stderr = []
        self.stderr_task = None

    async def _close_spy(self: CodexNativeAppServer) -> None:
        if self.proc is not None and self.proc.returncode is None:
            harness.kill_calls.append(self.proc)
            self.proc.returncode = 0
        self.proc = None
        self.exit_confirmed = True
        self.process_exit_confirmed = True
        if self.context_catalog_task is not None:
            self.context_catalog_task.cancel()
            await asyncio.gather(self.context_catalog_task, return_exceptions=True)
            self.context_catalog_task = None

    monkeypatch.setattr(CodexNativeAppServer, "_close_locked", _close_spy)
    monkeypatch.setattr(CodexNativeAppServer, "_spawn_app_server_process", _spawn_spy)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._terminate_process_tree",
        harness.kill_calls.append,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._kill_process_tree", lambda *args: None
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.unregister_codex_native_process",
        lambda *args: None,
    )
    return harness


@pytest.mark.parametrize(
    ("listen_url", "capture_enabled"),
    [("ws://127.0.0.1:43121", True), (None, False)],
    ids=["ws-capture-on", "unix-capture-off"],
)
async def test_start_respawns_on_silent_startup_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    listen_url: str | None,
    capture_enabled: bool,
) -> None:
    """One silent timeout respawns on the same transport and drops the first attempt's state."""
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1" if capture_enabled else "0")
    startup_client = _FakeStartupClient()
    readiness_calls: list[int] = []
    stale_failure = CertificateFailure(evidence="certificate expired", expired=True)

    async def _ready_with_respawn(_self: CodexNativeAppServer) -> _FakeStartupClient:
        readiness_calls.append(len(readiness_calls) + 1)
        if len(readiness_calls) > 1:
            return startup_client
        timeout = _silent_timeout(_self)
        # Leftovers of the silent attempt must not outlive it: a TLS line it
        # printed, and a socket file it may have created.
        _self.certificate_failure = stale_failure
        record_certificate_failure(_self.bridge_dir, stale_failure)
        _self.socket_path.write_text("stale")
        raise timeout

    harness = _respawn_harness(tmp_path, monkeypatch, _ready_with_respawn)
    server = harness.server
    server.listen_url = listen_url
    resolved_listen = listen_url or f"unix://{server.socket_path}"

    with caplog.at_level(logging.WARNING):
        await server.start()
    try:
        # Callers hand the pre-start transport to the TUI and forwarder, so the
        # respawn must reuse it.
        assert harness.spawn_calls == [resolved_listen, resolved_listen]
        assert server.listen_url == listen_url
        assert len(readiness_calls) == 2
        assert len(harness.kill_calls) == 1
        assert server.certificate_failure is None
        assert read_certificate_failure(tmp_path / "bridge") is None
        # Only a unix transport owns the socket path, so only it unlinks the
        # stale file before the second spawn.
        assert harness.socket_present_at_spawn == [False, listen_url is not None]
        # Exactly one respawn event, describing the silent process; its stderr
        # reaches the log only through the opt-in, redacted snapshot.
        records = [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "codex_app_server_silent_start_respawn"
        ]
        assert len(records) == 1
        attributes = records[0].attributes
        assert attributes["exception_type"] == "CodexAppServerSilentStartTimeout"
        assert attributes["app_server_state"] == "running"
        assert attributes["app_server_pid"] == _SILENT_PID
        assert attributes["recent_stderr_bytes"] == len(_SILENT_STDERR[0])
        assert attributes["last_error_type"] == "ConnectionRefusedError"
        assert attributes["stderr_capture_enabled"] is capture_enabled
        if capture_enabled:
            assert attributes["stderr_tail"] == "api_key=[REDACTED]"
        else:
            assert "stderr_tail" not in attributes
        serialized = json.dumps({"message": records[0].getMessage(), "attributes": attributes})
        assert "synthetic-token-marker" not in serialized
    finally:
        await server.close()


async def test_start_fails_on_second_silent_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second silent timeout fails start() with a plain RuntimeError and no third spawn."""

    async def _always_timeout(_self: CodexNativeAppServer) -> _FakeStartupClient:
        raise _silent_timeout(_self)

    harness = _respawn_harness(tmp_path, monkeypatch, _always_timeout)

    with pytest.raises(RuntimeError) as excinfo:
        await harness.server.start()

    assert type(excinfo.value) is RuntimeError
    assert isinstance(excinfo.value.__cause__, CodexAppServerSilentStartTimeout)
    assert len(harness.spawn_calls) == 2
    # Both attempts were torn down: the silent one before the respawn, the
    # replacement by start()'s failure cleanup.
    assert len(harness.kill_calls) == 2


async def test_start_does_not_respawn_without_confirmed_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An uncertain old process keeps ownership instead of overlapping a new spawn."""

    async def timeout(self: CodexNativeAppServer) -> _FakeStartupClient:
        raise _silent_timeout(self)

    harness = _respawn_harness(tmp_path, monkeypatch, timeout)
    original_close = CodexNativeAppServer._close_locked

    async def unconfirmed_close(self: CodexNativeAppServer) -> None:
        await original_close(self)
        self.exit_confirmed = False

    monkeypatch.setattr(CodexNativeAppServer, "_close_locked", unconfirmed_close)
    with pytest.raises(RuntimeError, match="exit could not be confirmed"):
        await harness.server.start()
    assert len(harness.spawn_calls) == 1


_SILENT_THEN_LISTENING_APP_SERVER = '''\
"""Fake ``codex app-server``: alive but silent on spawn 1, listening on spawn 2."""
import asyncio
import contextlib
import json
import os
import socket
import sys
import time
from pathlib import Path

from websockets.asyncio.server import serve

state_dir = Path(os.environ["FAKE_APP_SERVER_STATE_DIR"])
attempt = len(list(state_dir.glob("attempt-*"))) + 1
(state_dir / f"attempt-{attempt}").write_text(str(os.getpid()))
host, port = sys.argv[sys.argv.index("--listen") + 1].removeprefix("ws://").split(":")
first_mode = os.environ.get("FAKE_APP_SERVER_FIRST_MODE", "no_listener")
if attempt == 1 and first_mode == "no_listener":
    # Bound but never listening: connects are refused; the sleep outlasts the
    # test's readiness budget without lingering if teardown ever regresses.
    with socket.socket() as held:
        held.bind((host, int(port)))
        time.sleep(30)
    sys.exit(0)


async def handle(connection):
    async for raw in connection:
        message = json.loads(raw)
        if "id" in message:
            if attempt == 1 and first_mode == "no_initialize":
                (state_dir / "initialize-received").touch()
                continue
            await connection.send(json.dumps({"id": message["id"], "result": {}}))


async def main():
    async with serve(handle, host, int(port)):
        await asyncio.Future()


asyncio.run(main())
'''


def _free_port_outside_the_ephemeral_range() -> int:
    """
    Pick a free loopback port that ``bind(("127.0.0.1", 0))`` never hands out.

    Linux auto-allocates from 32768 upward and macOS/Windows from 49152, so a
    low, PID-shifted range keeps parallel workers' ephemeral ports away from
    this one and reduces collisions; availability remains racy until the child
    binds.

    :returns: A bindable port between 20000 and 29999.
    """
    for port in range(20000 + os.getpid() % 9000, 30000):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free loopback port between 20000 and 29999")


@pytest.mark.parametrize("first_mode", ["no_listener", "no_initialize"])
async def test_start_respawns_a_silent_app_server_on_the_same_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_mode: str
) -> None:
    """An app-server that never initializes is replaced on the URL callers already hold."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", 3.0)
    _set_codex_version(monkeypatch, (0, 147, 0))
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    # Only the session app-server may run the fake script; its attempts are counted below.
    monkeypatch.setattr(
        codex_native_app_server,
        "_start_codex_model_discovery_process",
        AsyncMock(side_effect=OSError("no provider attribution probe in this test")),
    )

    state_dir = tmp_path / "app-server-state"
    state_dir.mkdir()
    script = tmp_path / "fake_app_server.py"
    script.write_text(_SILENT_THEN_LISTENING_APP_SERVER)
    codex = tmp_path / "codex"
    codex.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    codex.chmod(0o755)
    listen_url = f"ws://127.0.0.1:{_free_port_outside_the_ephemeral_range()}"

    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
        env={
            "FAKE_APP_SERVER_STATE_DIR": str(state_dir),
            "FAKE_APP_SERVER_FIRST_MODE": first_mode,
        },
    )
    server.codex_path = str(codex)
    server.listen_url = listen_url

    await asyncio.wait_for(server.start(), timeout=15)
    try:
        assert sorted(path.name for path in state_dir.glob("attempt-*")) == [
            "attempt-1",
            "attempt-2",
        ]
        assert (state_dir / "initialize-received").exists() is (first_mode == "no_initialize")
        assert server.listen_url == listen_url
        silent_pid = int((state_dir / "attempt-1").read_text())
        # close() awaited the child, so it is reaped, not merely terminated.
        assert not psutil.pid_exists(silent_pid)
        assert server.proc is not None and server.proc.returncode is None
        # The runner and ``omnigent codex`` connect with the URL they captured
        # before start(); the replacement must answer there.
        client = CodexAppServerClient(ws_url=listen_url, client_name="omnigent-test")
        await client.connect()
        await client.close()
    finally:
        await server.close()


async def test_start_cancellation_closes_reused_client_and_app_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cancellation during hook trust closes both startup resources."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))

    async def _supported_version(_codex_path: str) -> tuple[int, int, int]:
        return (0, 147, 0)

    startup_client = _FakeStartupClient()
    trust_started = asyncio.Event()

    async def _ready(_self: CodexNativeAppServer) -> _FakeStartupClient:
        return startup_client

    async def _trust(
        _self: CodexNativeAppServer, *, client: CodexAppServerClient | None = None
    ) -> None:
        assert client is startup_client
        trust_started.set()
        await asyncio.Future()

    monkeypatch.setattr(codex_native_app_server, "_codex_cli_version", _supported_version)
    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _trust)
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )

    task = asyncio.create_task(server.start())
    await trust_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert startup_client.close_calls == 1
    assert server.proc is None
    assert server.stderr_task is None
    assert not any(
        getattr(record, "event_name", None) == "codex_app_server_start_failed"
        for record in caplog.records
    )


@pytest.fixture
def startup_failure_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[CodexNativeAppServer, Path]:
    """Use an owned sleeping child so failure cleanup has live process state."""
    from omnigent.harnesses.codex_native import app_server as module

    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source))

    async def version(_path: str) -> tuple[int, int, int]:
        return (0, 146, 0)

    monkeypatch.setattr(module, "_codex_cli_version", version)
    monkeypatch.setattr(
        module,
        "_build_native_codex_app_server_argv",
        lambda **kwargs: [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            "startup-argv-marker",
            f"omnigent_crash_teardown_tag={kwargs['session_tag']}",
        ],
    )
    server = _test_app_server(tmp_path, tmp_path / "private", tmp_path / "bridge", tmp_path)
    server.session_id = "startup-snapshot-session"
    server.reconcile_process_registry = False
    return server, source


@pytest.mark.parametrize("capture_enabled", [False, True])
async def test_start_failure_snapshots_owned_process_before_cleanup(
    startup_failure_server: tuple[CodexNativeAppServer, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capture_enabled: bool,
) -> None:
    """Failure telemetry retains live metadata while honoring the stderr opt-in."""
    server, source = startup_failure_server
    (source / "config.toml").write_text('developer_instructions = "source-file-marker"\n')
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1" if capture_enabled else "0")
    failure = RuntimeError("original-startup-error-marker")
    processes: list[asyncio.subprocess.Process] = []

    async def ready(self: CodexNativeAppServer) -> _FakeStartupClient:
        assert self.proc is not None and self.proc.returncode is None
        processes.append(self.proc)
        self.recent_stderr = ["api_key=synthetic-token-marker"]
        raise failure

    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", ready)
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as raised:
        await server.start()

    assert raised.value is failure
    assert server.proc is None and server.stderr_task is None
    assert processes[0].returncode is not None
    records = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_app_server_start_failed"
    ]
    assert len(records) == 1
    record = records[0]
    attributes = record.attributes
    assert record.session_id == server.session_id
    assert attributes["harness"] == "codex-native"
    assert attributes["phase"] == "app_server_startup"
    assert attributes["app_server_state"] == "running"
    assert attributes["app_server_pid"] == processes[0].pid
    assert attributes["stderr_reader_state"] == "running"
    assert attributes["codex_version"] == "0.146.0"
    assert attributes["exception_type"] == "RuntimeError"
    assert attributes["stderr_capture_enabled"] is capture_enabled
    if capture_enabled:
        assert attributes["stderr_tail"] == "api_key=[REDACTED]"
    else:
        assert "stderr_tail" not in attributes
    serialized = json.dumps({"message": record.getMessage(), "attributes": attributes})
    for marker in (
        "source-file-marker",
        "startup-argv-marker",
        "original-startup-error-marker",
        "synthetic-token-marker",
    ):
        assert marker not in serialized


@pytest.mark.parametrize("failure_stage", ["collector", "logger"])
async def test_start_failure_diagnostics_cannot_mask_error_or_cleanup(
    startup_failure_server: tuple[CodexNativeAppServer, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_stage: str,
) -> None:
    """Diagnostic collection and logging failures preserve the original startup error."""
    from omnigent.harnesses.codex_native import app_server as module

    server, _source = startup_failure_server
    failure = RuntimeError("original startup error")
    processes: list[asyncio.subprocess.Process] = []
    diagnostic_calls: list[None] = []

    async def ready(self: CodexNativeAppServer) -> _FakeStartupClient:
        assert self.proc is not None
        processes.append(self.proc)
        raise failure

    def fail(*_args: object, **_kwargs: object) -> None:
        diagnostic_calls.append(None)
        raise ValueError("private diagnostic failure detail")

    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", ready)
    if failure_stage == "collector":
        monkeypatch.setattr(module, "collect_codex_startup_diagnostics", fail)
    else:
        monkeypatch.setattr(module._logger, "warning", fail)
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as raised:
        await server.start()

    assert raised.value is failure
    assert len(diagnostic_calls) == 1
    assert server.proc is None and server.stderr_task is None
    assert processes[0].returncode is not None
    records = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_app_server_start_failed"
    ]
    if failure_stage == "collector":
        [record] = records
        assert record.attributes["exception_type"] == "RuntimeError"
        assert record.attributes["diagnostics_error_type"] == "ValueError"
        assert "app_server_pid" not in record.attributes
        serialized = json.dumps({"message": record.getMessage(), "attributes": record.attributes})
        assert "private diagnostic failure detail" not in serialized
    else:
        assert records == []


async def test_wait_until_ready_closes_failed_client_before_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused readiness attempt is closed before returning its retry."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    @dataclass
    class _ProbeClient:
        fail_connect: bool
        connect_calls: int = 0
        close_calls: int = 0

        async def connect(self) -> None:
            self.connect_calls += 1
            if self.fail_connect:
                raise OSError("listener not ready")

        async def close(self) -> None:
            self.close_calls += 1

    first = _ProbeClient(fail_connect=True)
    second = _ProbeClient(fail_connect=False)
    attempts = [first, second]

    def _client(*_args: object, **_kwargs: object) -> _ProbeClient:
        return attempts.pop(0)

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _client)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.proc = Mock(returncode=None)

    connected = await server._wait_until_ready()

    assert connected is second
    assert first.connect_calls == 1
    assert first.close_calls == 1
    assert second.connect_calls == 1
    assert second.close_calls == 0


async def test_wait_until_ready_cancellation_closes_connecting_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation during initialize closes the half-open startup client."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    connect_started = asyncio.Event()

    @dataclass
    class _ConnectingClient:
        close_calls: int = 0

        async def connect(self) -> None:
            connect_started.set()
            await asyncio.Future()

        async def close(self) -> None:
            self.close_calls += 1

    client = _ConnectingClient()
    monkeypatch.setattr(
        codex_native_app_server,
        "CodexAppServerClient",
        lambda *_args, **_kwargs: client,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.proc = Mock(returncode=None)

    task = asyncio.create_task(server._wait_until_ready())
    await connect_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert client.close_calls == 1


@pytest.mark.parametrize("outcome", ["timeout", "cancelled"])
async def test_wait_until_ready_releases_stalled_initialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A stalled initialize cannot outlive its startup deadline or caller cancellation."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    # Scaled: on a loaded runner, connecting alone can outlast an unscaled 0.2s deadline.
    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", budget(0.2))
    initialize_received = asyncio.Event()
    connection_closed = asyncio.Event()

    async def handle(connection: ServerConnection) -> None:
        message = json.loads(await connection.recv())
        assert message["method"] == "initialize"
        initialize_received.set()
        await connection.wait_closed()
        connection_closed.set()

    clients: list[CodexAppServerClient] = []

    def client_for_probe(*, ws_url: str, client_name: str) -> CodexAppServerClient:
        client = CodexAppServerClient(ws_url=ws_url, client_name=client_name)
        clients.append(client)
        return client

    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", client_for_probe)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.proc = Mock(returncode=None)
    async with serve(handle, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        server.listen_url = f"ws://127.0.0.1:{port}"
        task = asyncio.create_task(server._wait_until_ready())
        try:
            await asyncio.wait_for(initialize_received.wait(), timeout=budget(2))
            if outcome == "cancelled":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(CodexAppServerSilentStartTimeout) as excinfo:
                    await asyncio.wait_for(task, timeout=budget(2))
                assert excinfo.value.last_error_type == "TimeoutError"
            await asyncio.wait_for(connection_closed.wait(), timeout=budget(2))
            assert len(clients) == 1
            assert clients[0]._pending_requests == {}
            assert clients[0]._reader_task is None
            assert clients[0]._ws is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_wait_until_ready_accepts_initialize_inside_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delayed initialize reply still succeeds inside the startup budget."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", 2.0)
    initialized = asyncio.Event()

    async def handle(connection: ServerConnection) -> None:
        message = json.loads(await connection.recv())
        assert message["method"] == "initialize"
        await asyncio.sleep(0.05)
        await connection.send(json.dumps({"id": message["id"], "result": {}}))
        notification = json.loads(await connection.recv())
        assert notification["method"] == "initialized"
        initialized.set()
        await connection.wait_closed()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.proc = Mock(returncode=None)
    async with serve(handle, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        server.listen_url = f"ws://127.0.0.1:{port}"
        client = await asyncio.wait_for(server._wait_until_ready(), timeout=3)
        try:
            await asyncio.wait_for(initialized.wait(), timeout=2)
        finally:
            await client.close()


async def test_wait_until_ready_deadline_is_the_app_server_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listener ready after the discovery budget but inside the app-server budget succeeds."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock = {"offset": 0.0}
    monkeypatch.setattr(loop, "time", lambda: real_time() + clock["offset"])
    # Each refused probe costs 5 s of virtual time, so the listener accepts after
    # A loaded listener can become ready after the old 60-second startup cutoff.
    ready_at = loop.time() + 75.0

    @dataclass
    class _SlowListenerClient:
        close_calls: int = 0

        async def connect(self) -> None:
            if loop.time() < ready_at:
                clock["offset"] += 5.0
                raise OSError("[Errno 111] Connect call failed ('127.0.0.1', 57045)")

        async def close(self) -> None:
            self.close_calls += 1

    clients: list[_SlowListenerClient] = []

    def _client(*_args: object, **_kwargs: object) -> _SlowListenerClient:
        clients.append(_SlowListenerClient())
        return clients[-1]

    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _client)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.listen_url = "ws://127.0.0.1:57045"
    server.proc = Mock(returncode=None)

    connected = await server._wait_until_ready()

    assert connected is clients[-1]
    assert connected.close_calls == 0
    assert all(client.close_calls == 1 for client in clients[:-1])
    assert clock["offset"] > codex_native_app_server._CONNECT_TIMEOUT_SECONDS
    assert clock["offset"] > 60.0
    assert clock["offset"] < codex_native_app_server._APP_SERVER_READY_TIMEOUT_SECONDS


@pytest.mark.parametrize("listen_url", ["ws://127.0.0.1:57045", None], ids=["ws", "unix"])
async def test_wait_until_ready_timeout_reports_listen_target_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listen_url: str | None
) -> None:
    """A listener that never accepts fails after the app-server budget, naming the target."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock = {"offset": 0.0}
    monkeypatch.setattr(loop, "time", lambda: real_time() + clock["offset"])

    @dataclass
    class _RefusingClient:
        close_calls: int = 0

        async def connect(self) -> None:
            # Each refused probe costs 25 s of virtual time: three attempts
            # exhaust the 60 s budget without a real wait.
            clock["offset"] += 25.0
            raise ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 57045)")

        async def close(self) -> None:
            self.close_calls += 1

    clients: list[_RefusingClient] = []

    def _client(*_args: object, **_kwargs: object) -> _RefusingClient:
        clients.append(_RefusingClient())
        return clients[-1]

    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _client)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.listen_url = listen_url
    server.proc = Mock(returncode=None)
    server.recent_stderr = ["sample", "stderr"]

    with pytest.raises(RuntimeError) as excinfo:
        await server._wait_until_ready()

    message = str(excinfo.value)
    budget = codex_native_app_server._APP_SERVER_READY_TIMEOUT_SECONDS
    target = listen_url or f"unix://{server.socket_path}"
    assert message.startswith(
        f"Timed out after {budget:g}s waiting for the Codex app-server at {target}: "
    )
    assert "Connect call failed" in message
    assert (str(server.socket_path) in message) is (listen_url is None)
    assert len(clients) == int(budget // 25) + 1
    assert all(client.close_calls == 1 for client in clients)
    # Alive but never listening: the respawnable subclass carries the stderr tail
    # size and the class of the last failed probe.
    assert type(excinfo.value) is codex_native_app_server.CodexAppServerSilentStartTimeout
    assert excinfo.value.recent_stderr_bytes == len("samplestderr")
    assert excinfo.value.last_error_type == "ConnectionRefusedError"


async def test_wait_until_ready_fails_at_once_when_the_process_exited(tmp_path: Path) -> None:
    """An exited app-server raises a plain RuntimeError, never the respawnable subclass."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.proc = Mock(returncode=1)
    server.recent_stderr = ["Exit error"]

    with pytest.raises(RuntimeError, match="exited early: Exit error") as excinfo:
        await server._wait_until_ready()

    assert type(excinfo.value) is RuntimeError
    assert not isinstance(excinfo.value, codex_native_app_server.CodexAppServerSilentStartTimeout)


async def test_wait_until_ready_names_a_missing_model_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exit over an undefined model provider is a config error naming its table."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "user-codex"
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.proc = Mock(returncode=1)
    server.recent_stderr = ["Error: Model provider `Databricks` not found"]

    with pytest.raises(codex_native_app_server.CodexModelProviderMissingError) as excinfo:
        await server._wait_until_ready()

    assert isinstance(excinfo.value, RuntimeError)
    assert excinfo.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert excinfo.value.provider == "Databricks"
    assert "[model_providers.Databricks]" in excinfo.value.message
    assert str(source_home / "config.toml") in excinfo.value.message
    assert "`omnigent setup`" in excinfo.value.message


async def test_wait_until_ready_keeps_legacy_profile_provider_errors_generic(
    tmp_path: Path,
) -> None:
    """The legacy-profile form of the message has another remedy, so it stays generic."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.proc = Mock(returncode=1)
    server.recent_stderr = [
        "Error: error loading default config after config error: "
        "Model provider `Databricks` not found"
    ]

    with pytest.raises(RuntimeError, match="exited early") as excinfo:
        await server._wait_until_ready()

    assert not isinstance(excinfo.value, codex_native_app_server.CodexModelProviderMissingError)


async def test_standalone_hook_trust_closes_client_when_connect_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed standalone trust handshake closes its partially-open client."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    @dataclass
    class _FailingClient:
        close_calls: int = 0

        async def connect(self) -> None:
            raise RuntimeError("initialize failed")

        async def close(self) -> None:
            self.close_calls += 1

    client = _FailingClient()
    monkeypatch.setattr(
        codex_native_app_server,
        "CodexAppServerClient",
        lambda *_args, **_kwargs: client,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )

    with pytest.raises(RuntimeError, match="initialize failed"):
        await server._trust_policy_hooks()

    assert client.close_calls == 1


async def test_start_can_delegate_global_process_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner-owned Codex startup leaves global cleanup to the host janitor."""
    real_codex_home = tmp_path / "real-codex-home"
    real_codex_home.mkdir()
    codex_home = tmp_path / "codex-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(real_codex_home))
    _disable_codex_startup_rpc(monkeypatch)
    reconcile_calls = 0

    def _record_reconcile() -> int:
        nonlocal reconcile_calls
        reconcile_calls += 1
        return 0

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.reconcile_codex_native_process_registry",
        _record_reconcile,
    )
    server = _test_app_server(
        tmp_path,
        codex_home,
        tmp_path / "bridge",
        workspace,
    )
    server.reconcile_process_registry = False

    await server.start()
    await server.close()

    assert reconcile_calls == 0


async def test_start_clears_previous_launch_certificate_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A certificate record left by an earlier launch must not fail this launch's turns."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))

    async def _supported_version(_codex_path: str) -> tuple[int, int, int]:
        return (0, 147, 0)

    monkeypatch.setattr(codex_native_app_server, "_codex_cli_version", _supported_version)
    _disable_codex_startup_rpc(monkeypatch)
    record_certificate_failure(
        bridge_dir, CertificateFailure(evidence="certificate expired", expired=True)
    )
    server = _test_app_server(tmp_path, tmp_path / "codex-home", bridge_dir, workspace)

    await server.start()
    try:
        assert read_certificate_failure(bridge_dir) is None
    finally:
        await server.close()


async def test_start_reports_a_removed_workspace_before_any_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted worktree fails as WORKSPACE_MISSING instead of a bare spawn ENOENT."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))

    async def _supported_version(_codex_path: str) -> tuple[int, int, int]:
        return (0, 147, 0)

    monkeypatch.setattr(codex_native_app_server, "_codex_cli_version", _supported_version)
    _disable_codex_startup_rpc(monkeypatch)
    codex_home = tmp_path / "codex-home"
    server = _test_app_server(tmp_path, codex_home, tmp_path / "bridge", tmp_path / "removed")
    construction_id = server.resident_incarnation_id

    with pytest.raises(OmnigentError) as failure:
        await server.start()

    assert failure.value.code == ErrorCode.WORKSPACE_MISSING
    assert server.proc is None
    assert server.resident_incarnation_id == construction_id
    assert not codex_home.exists()


# Reports a version like the real CLI, records its app-server PID, then never
# opens the --listen socket.
_NEVER_READY_CODEX = """#!/bin/sh
while [ "$1" = "-c" ]; do shift 2; done
case "$1" in
  --version) echo "codex-cli 0.158.0" ;;
  app-server) echo $$ > "$(dirname "$0")/app-server.pid"; sleep 600 & wait ;;
esac
"""


async def test_readiness_failure_records_app_server_state_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A child that never becomes ready is reaped, but its state is logged first."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    codex = tmp_path / "codex"
    codex.write_text(_NEVER_READY_CODEX)
    codex.chmod(0o755)
    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", 1.0)
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.codex_path = str(codex)

    with (
        caplog.at_level(logging.INFO),
        pytest.raises(
            RuntimeError, match=r"^Timed out after 1s waiting for the Codex app-server at "
        ),
    ):
        await server.start()

    child_pid = int((tmp_path / "app-server.pid").read_text())
    assert not psutil.pid_exists(child_pid), "readiness failure left the app-server running"
    assert server.proc is None
    assert server.stderr_task is None
    snapshots = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_app_server_start_failed"
    ]
    assert snapshots, "readiness failure logged no app-server state before cleanup"
    [snapshot] = snapshots
    assert snapshot["app_server_pid"] == child_pid
    assert snapshot["app_server_state"] == "running"
    assert snapshot["stderr_reader_state"] == "running"
    assert snapshot["codex_version"] == "0.158.0"
    assert "--listen" not in repr(snapshot)


async def test_session_app_server_launches_through_the_configured_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured wrapper replaces the Codex executable; Omnigent's argv follows its args."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    spawned: dict[str, object] = {}

    async def _fake_create_subprocess_exec(*args: object, **kwargs: object) -> object:
        spawned["argv"] = args
        spawned["executable"] = kwargs["executable"]
        stderr = asyncio.StreamReader()
        stderr.feed_eof()
        proc = AsyncMock()
        proc.stderr = stderr
        proc.pid = 2147483647
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(
        codex_native_app_server, "acquire_codex_native_process_owner_lock", lambda: None
    )
    workspace = tmp_path / "work"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.app_server_command = ("env", "MODE=omni", "isaac", "codex", "--")
    server.config_overrides = ['model_provider="p"', 'model="m"']

    await server._spawn_app_server_process("unix:///tmp/codex.sock")
    if server.stderr_task is not None:
        await server.stderr_task

    assert spawned["executable"] == "env"
    # Wrapper args, then Omnigent's -c (joining the wrapper's top-level group), then app-server.
    assert spawned["argv"][1:] == (
        "MODE=omni",
        "isaac",
        "codex",
        "--",
        "-c",
        codex_native_session_tag_cmdline_arg(server.process_registry_tag),
        "-c",
        'model_provider="p"',
        "-c",
        'model="m"',
        "app-server",
        "--listen",
        "unix:///tmp/codex.sock",
    )
    # The terminal keeps attaching through Codex itself, not the wrapper.
    assert server.codex_path == sys.executable


@dataclass
class _ConfigReadStartupClient(_FakeStartupClient):
    """Startup client whose ``config/read`` answers a provider or response, fails, or stalls."""

    effective_provider: str | None = None
    response: dict[str, object] | None = None
    read_stalls: bool = False
    requests: list[tuple[str, dict[str, object]]] = field(default_factory=list)

    async def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        self.requests.append((method, params))
        if self.read_stalls:
            await asyncio.Event().wait()
        if self.response is not None:
            return self.response
        if method != "config/read" or self.effective_provider is None:
            raise RuntimeError("config/read unavailable")
        return {"result": {"config": {"model_provider": self.effective_provider}}}


@pytest.mark.parametrize(
    ("version", "overrides", "effective_provider", "expected_overrides", "reads", "read_stalls"),
    [
        pytest.param(
            (0, 166, 0),
            ['model_provider="omnigent_databricks"', 'model="m"'],
            "Databricks",
            ['model_provider="Databricks"', 'model="m"'],
            1,
            False,
            id="managed_provider_wins",
        ),
        pytest.param(
            None,
            ['model_provider="omnigent_databricks"'],
            "Databricks",
            ['model_provider="Databricks"'],
            1,
            False,
            id="unknown_version",
        ),
        pytest.param(
            (0, 166, 0),
            ['model_provider="omnigent_databricks"'],
            "omnigent_databricks",
            ['model_provider="omnigent_databricks"'],
            1,
            False,
            id="pin_already_effective",
        ),
        pytest.param(
            (0, 166, 0),
            ['model_provider="omnigent_databricks"'],
            None,
            ['model_provider="omnigent_databricks"'],
            1,
            False,
            id="read_fails",
        ),
        pytest.param(
            (0, 166, 0),
            ['model_provider="omnigent_databricks"'],
            None,
            ['model_provider="omnigent_databricks"'],
            1,
            True,
            id="read_stalls",
        ),
        pytest.param(
            (0, 165, 0),
            ['model_provider="omnigent_databricks"'],
            "Databricks",
            ['model_provider="omnigent_databricks"'],
            0,
            False,
            id="before_provider_check",
        ),
        pytest.param(
            (0, 166, 0),
            ['model="m"'],
            "Databricks",
            ['model="m"'],
            0,
            False,
            id="no_pin",
        ),
    ],
)
async def test_start_pins_the_terminal_to_codex_effective_model_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    version: tuple[int, int, int] | None,
    overrides: list[str],
    effective_provider: str | None,
    expected_overrides: list[str],
    reads: int,
    read_stalls: bool,
) -> None:
    """A managed provider outranks the launch pin, so the TUI must start its thread under it."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    _set_codex_version(monkeypatch, version)
    monkeypatch.setattr(
        codex_native_app_server, "_MODEL_PROVIDER_READ_TIMEOUT_SECONDS", budget(0.05)
    )
    startup_client = _ConfigReadStartupClient(
        effective_provider=effective_provider, read_stalls=read_stalls
    )

    async def _ready(_self: CodexNativeAppServer) -> _ConfigReadStartupClient:
        return startup_client

    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.config_overrides = list(overrides)

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.codex_native.app_server"):
        await server.start()
    try:
        assert server.config_overrides == expected_overrides
        assert (
            startup_client.requests
            == [("config/read", {"includeLayers": False, "cwd": str(workspace)})] * reads
        )
        assert startup_client.close_calls == 1
        assert ("Could not read Codex's effective model provider" in caplog.text) == (
            effective_provider is None and reads == 1
        )
    finally:
        await server.close()


@pytest.mark.parametrize(
    "response",
    [
        {"result": {"config": {}}},
        {"result": {"config": {"model_provider": ""}}},
        {"result": {"config": {"model_provider": 42}}},
        {"result": {"config": None}},
    ],
    ids=["missing", "empty", "not_a_string", "no_config"],
)
async def test_malformed_config_read_keeps_the_launch_model_provider_pin(
    tmp_path: Path, response: dict[str, object]
) -> None:
    """A ``config/read`` answer naming no usable provider leaves the launch's pin in place."""
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", tmp_path)
    server.codex_cli_version = (0, 166, 0)
    server.config_overrides = ['model_provider="omnigent_databricks"', 'model="m"']
    client = _ConfigReadStartupClient(response=response)

    await server._pin_effective_model_provider(client)

    assert server.config_overrides == ['model_provider="omnigent_databricks"', 'model="m"']
    assert [method for method, _params in client.requests] == ["config/read"]


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("active", [None, [], ["codex"]])
async def test_disabled_mcp_launch_hook_uses_prepared_private_config(
    tmp_path, monkeypatch, active, saved
):
    from tests._helpers.mcp_disabled_servers import launch_activation

    active = launch_activation(active)

    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    if saved:
        disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)

    async def ready(server):
        return _FakeStartupClient()

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    server = harness.server
    server.active_harnesses = active

    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    real_plan = disabled.plan_codex_launch

    def plan(*args, **kwargs):
        private_home = kwargs["codex_home"]
        assert private_home == server.codex_home
        assert "fixture" in (private_home / "config.toml").read_text()
        assert kwargs["cwd"] == server.cwd
        return real_plan(*args, **kwargs)

    hook = Mock(side_effect=plan)
    monkeypatch.setattr(disabled, "plan_codex_launch", hook)
    await server.start()
    try:
        hook.assert_called_once()
        assert hook.call_args.kwargs["executor"] == "codex-native"
        assert hook.call_args.kwargs["active_harnesses"] == active
        baseline = tuple(hook.call_args.args[0])
        expected = (
            (*baseline, "mcp_servers.fixture.enabled=false") if active and saved else baseline
        )
        assert tuple(server.config_overrides) == expected
    finally:
        await server.close()


async def test_disabled_mcp_early_exit_waits_for_returncode(tmp_path, monkeypatch, caplog):
    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)
    attempts = []

    async def ready(server):
        attempts.append(tuple(server.config_overrides))
        if len(attempts) == 1:
            process = server.proc

            async def notify_exit():
                await asyncio.sleep(0)
                process.returncode = 1
                return 1

            process.wait = notify_exit
            raise BrokenPipeError("EOF before exit notification")
        return _FakeStartupClient()

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    harness.server.active_harnesses = ["codex"]
    try:
        await harness.server.start()
        assert attempts[0] == (*attempts[1], "mcp_servers.fixture.enabled=false")
        assert len(harness.spawn_calls) == 2
        assert caplog.text.count(disabled.RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
    finally:
        await harness.server.close()


async def test_disabled_mcp_early_exit_does_not_retry_without_confirmed_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exited wrapper cannot authorize replacing its unconfirmed process group."""
    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)

    async def ready(server: CodexNativeAppServer) -> _FakeStartupClient:
        assert server.proc is not None
        server.proc.returncode = 1
        raise RuntimeError("early exit")

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    harness.server.active_harnesses = ["codex"]
    original_close = CodexNativeAppServer._close_locked

    async def unconfirmed_close(server: CodexNativeAppServer) -> None:
        await original_close(server)
        server.exit_confirmed = False

    monkeypatch.setattr(CodexNativeAppServer, "_close_locked", unconfirmed_close)
    with pytest.raises(RuntimeError, match="exit could not be confirmed"):
        await harness.server.start()
    assert len(harness.spawn_calls) == 1
    assert "mcp_servers.fixture.enabled=false" in harness.server.config_overrides


@pytest.mark.parametrize("second_fails", [False, True])
@pytest.mark.parametrize("error_type", [RuntimeError, BrokenPipeError, ConnectionResetError])
async def test_disabled_mcp_early_exit_retries_once(
    tmp_path, monkeypatch, caplog, second_fails, error_type
):
    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)
    attempts = []

    async def ready(server):
        attempts.append(tuple(server.config_overrides))
        if len(attempts) > 1:
            assert server.certificate_failure is None
            assert read_certificate_failure(server.bridge_dir) is None
        if len(attempts) == 1 or second_fails:
            failure = CertificateFailure(evidence="certificate expired", expired=True)
            server.certificate_failure = failure
            record_certificate_failure(server.bridge_dir, failure)
            server.proc.returncode = 1
            raise error_type("early exit")
        return _FakeStartupClient()

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    harness.server.active_harnesses = ["codex"]
    if second_fails:
        with pytest.raises(error_type, match="early exit"):
            await harness.server.start()
    else:
        await harness.server.start()
    try:
        assert len(harness.spawn_calls) == 2
        assert attempts[0] == (*attempts[1], "mcp_servers.fixture.enabled=false")
        assert caplog.text.count(disabled.RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
        assert "mcp_servers.fixture.enabled=false" not in harness.server.config_overrides
    finally:
        await harness.server.close()


@pytest.mark.parametrize("last_attempt", ["ready", "silent", "exited"])
async def test_disabled_mcp_retry_then_silent_respawn_keeps_fallback(
    tmp_path, monkeypatch, caplog, last_attempt
):
    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)
    attempts = []

    async def ready(server):
        attempts.append(tuple(server.config_overrides))
        if len(attempts) == 1 or (len(attempts) == 3 and last_attempt == "exited"):
            server.proc.returncode = 1
            raise RuntimeError("early exit")
        if len(attempts) == 2 or last_attempt == "silent":
            raise _silent_timeout(server)
        return _FakeStartupClient()

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    harness.server.active_harnesses = ["codex"]
    try:
        if last_attempt == "ready":
            await harness.server.start()
        else:
            with pytest.raises(RuntimeError):
                await harness.server.start()
        assert len(attempts) == len(harness.spawn_calls) == 3
        assert attempts[0] == (*attempts[1], "mcp_servers.fixture.enabled=false")
        assert attempts[1] == attempts[2]
        assert caplog.text.count(disabled.RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
    finally:
        await harness.server.close()


@pytest.mark.parametrize("error_type", [RuntimeError, BrokenPipeError, ConnectionResetError])
async def test_disabled_mcp_live_initialize_failure_does_not_retry(
    tmp_path, monkeypatch, caplog, error_type
):
    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)

    async def ready(_server):
        raise error_type("still running")

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    harness.server.active_harnesses = ["codex"]
    with pytest.raises(error_type, match="still running"):
        await harness.server.start()
    assert len(harness.spawn_calls) == 1
    assert disabled.RELAUNCH_WITHOUT_OVERRIDES_EVENT not in caplog.text


_STALLED_REGISTRY_LOCK_HOLDER = """
import os, pathlib, sys, time
from omnigent.harnesses.codex_native import process_registry as registry

reg_path = pathlib.Path(sys.argv[1])
ready_path = pathlib.Path(sys.argv[2])
with registry._registry_lock(reg_path):
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(60)
"""


@(pytest.mark.timeout(5, method="signal") if os.name == "posix" else pytest.mark.timeout(30))
@pytest.mark.parametrize("reconcile_process_registry", [False, True])
async def test_native_launch_proceeds_when_registry_lock_stalled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reconcile_process_registry: bool,
) -> None:
    """A stalled registry lock holder bounds launch wait, warns, skips bookkeeping, and starts."""
    from omnigent.harnesses.codex_native import app_server as module
    from omnigent.harnesses.codex_native import process_registry
    from tests._helpers.polling import poll_until

    _disable_codex_startup_rpc(monkeypatch)
    monkeypatch.setattr(module, "_codex_cli_version", AsyncMock(return_value=(0, 164, 0)))
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(state_dir))
    reg_path = process_registry.codex_native_process_registry_path()
    lock_path = Path(f"{reg_path}.lock")
    ready_path = tmp_path / "holder-ready"
    repo_root = str(Path(process_registry.__file__).resolve().parents[3])
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _STALLED_REGISTRY_LOCK_HOLDER,
            str(reg_path),
            str(ready_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": repo_root},
    )
    holder_pid: int | None = None
    ticks = 0
    stop_heartbeat = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal ticks
        while not stop_heartbeat.is_set():
            ticks += 1
            await asyncio.sleep(0.02)

    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.reconcile_process_registry = reconcile_process_registry
    heartbeat_task: asyncio.Task[None] | None = None
    try:
        poll_until(
            lambda: ready_path.exists() or holder.poll() is not None,
            timeout_s=10.0,
            interval_s=0.02,
        )
        if not ready_path.exists():
            _, stderr = holder.communicate(timeout=5.0)
            pytest.fail(f"lock holder exited early ({holder.returncode}): {stderr}")
        holder_pid = int(ready_path.read_text(encoding="utf-8").strip())

        monkeypatch.setattr(process_registry, "_REGISTRY_LOCK_TIMEOUT_S", 0.2, raising=False)
        heartbeat_task = asyncio.create_task(_heartbeat())
        with caplog.at_level(logging.WARNING, logger=process_registry._logger.name):
            started = time.monotonic()
            await asyncio.wait_for(server.start(), timeout=2.0)
            elapsed = time.monotonic() - started

        assert elapsed < 1.5
        assert server.proc is not None
        assert server._resident_spawned is True
        assert ticks >= 3
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and str(lock_path) in record.getMessage()
        ]
        assert len(warnings) == 1
        assert str(holder_pid) in warnings[0]
        assert not reg_path.exists()
    finally:
        stop_heartbeat.set()
        if heartbeat_task is not None:
            await asyncio.gather(heartbeat_task, return_exceptions=True)
        try:
            await asyncio.wait_for(server.close(), timeout=2.0)
        finally:
            if holder_pid is not None:
                try:
                    proc = psutil.Process(holder_pid)
                    proc.kill()
                    proc.wait(timeout=5.0)
                except psutil.Error:
                    pass
            if holder.poll() is None:
                holder.kill()
            holder.wait(timeout=5.0)


@pytest.mark.parametrize(
    "mode",
    ["reconcile-writeback", "silent-respawn", "mcp-fallback"],
)
async def test_launch_bookkeeping_timeout_skips_rest_of_launch_across_respawns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """One lock timeout skips registry bookkeeping (wait & warning) across the rest of launch."""
    from omnigent import mcp_disabled_servers as disabled
    from omnigent.harnesses.codex_native import app_server as module
    from omnigent.harnesses.codex_native import process_registry

    _disable_codex_startup_rpc(monkeypatch)
    monkeypatch.setattr(module, "_codex_cli_version", AsyncMock(return_value=(0, 164, 0)))
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(state_dir))
    reg_path = process_registry.codex_native_process_registry_path()
    lock_path = Path(f"{reg_path}.lock")
    repo_root = str(Path(process_registry.__file__).resolve().parents[3])

    acquire_calls = 0
    register_calls = 0
    orig_acquire = module.acquire_codex_native_process_owner_lock
    orig_register = module.register_codex_native_process
    orig_close_locked = CodexNativeAppServer._close_locked

    def _counting_acquire():
        nonlocal acquire_calls
        acquire_calls += 1
        return orig_acquire()

    def _counting_register(*args: object, **kwargs: object) -> bool:
        nonlocal register_calls
        register_calls += 1
        return orig_register(*args, **kwargs)  # type: ignore[arg-type]

    async def _confirming_close(self_server: CodexNativeAppServer) -> None:
        await orig_close_locked(self_server)
        self_server.exit_confirmed = True

    monkeypatch.setattr(module, "acquire_codex_native_process_owner_lock", _counting_acquire)
    monkeypatch.setattr(module, "register_codex_native_process", _counting_register)
    monkeypatch.setattr(module, "_DEFAULT_REGISTER_PROCESS", _counting_register, raising=False)
    monkeypatch.setattr(CodexNativeAppServer, "_close_locked", _confirming_close)

    holders: list[tuple[subprocess.Popen[str], int]] = []

    def _spawn_holder() -> int:
        from tests._helpers.polling import poll_until

        ready_path = tmp_path / f"holder-ready-{len(holders)}"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _STALLED_REGISTRY_LOCK_HOLDER,
                str(reg_path),
                str(ready_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": repo_root},
        )
        poll_until(
            lambda: ready_path.exists() or proc.poll() is not None,
            timeout_s=10.0,
            interval_s=0.02,
        )
        if not ready_path.exists():
            _, stderr = proc.communicate(timeout=5.0)
            pytest.fail(f"lock holder exited early ({proc.returncode}): {stderr}")
        holder_pid = int(ready_path.read_text(encoding="utf-8").strip())
        holders.append((proc, holder_pid))
        return holder_pid

    attempt = 0

    async def _ready(self_server: CodexNativeAppServer) -> _FakeStartupClient:
        nonlocal attempt
        attempt += 1
        if attempt == 1 and mode == "silent-respawn":
            raise CodexAppServerSilentStartTimeout(
                "silent start", recent_stderr_bytes=0, last_error_type=None
            )
        if attempt == 1 and mode == "mcp-fallback":
            assert self_server.proc is not None
            if self_server.proc.returncode is None:
                self_server.proc.kill()
                await self_server.proc.wait()
            raise RuntimeError("early exit")
        return _FakeStartupClient()

    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)
    if mode == "mcp-fallback":
        monkeypatch.setattr(
            disabled,
            "plan_codex_launch",
            lambda overrides, **_k: disabled.CodexLaunchPlan(
                config_overrides=(*tuple(overrides), "mcp_servers.fixture.enabled=false"),
                fallback_config_overrides=tuple(overrides),
                outcome="applied",
                dropped=(),
            ),
        )

    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    if mode == "reconcile-writeback":
        stale_lock = tmp_path / "stale-owner.lock"
        if process_registry.IS_WINDOWS:
            from omnigent.native import owner_claim

            monkeypatch.setattr(
                owner_claim, "_windows_boot_id", lambda: "boot-test", raising=False
            )
            owner_claim.write_owner_claim(tmp_path, filename="stale-owner.lock.owner")
            marker = tmp_path / "stale-owner.lock.owner"
            marker.write_text(
                marker.read_text(encoding="utf-8").replace(str(os.getpid()), "424242", 1),
                encoding="utf-8",
            )
        monkeypatch.setattr(
            process_registry,
            "_owner_lock_held",
            lambda path: path != str(stale_lock),
        )
        orig_register(
            pid=111,
            pgid=111,
            session_tag="tag-stale-writeback",
            owner_lock_path=stale_lock,
            registry_path=reg_path,
        )
        if process_registry.IS_WINDOWS:
            monkeypatch.setattr(
                process_registry,
                "_reap_windows_entry",
                lambda *_a, **_k: _spawn_holder() or True,
            )
        else:
            monkeypatch.setattr(process_registry, "_process_matches_entry", lambda _e: True)
            monkeypatch.setattr(
                process_registry,
                "_terminate_process_group",
                lambda *_a, **_k: _spawn_holder() or True,
            )
    else:
        server.reconcile_process_registry = False
        _spawn_holder()

    monkeypatch.setattr(process_registry, "_REGISTRY_LOCK_TIMEOUT_S", 0.2, raising=False)
    try:
        with caplog.at_level(logging.WARNING, logger=process_registry._logger.name):
            await asyncio.wait_for(server.start(), timeout=5.0)
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and str(lock_path) in record.getMessage()
        ]
        assert len(warnings) == 1
        assert str(holders[0][1]) in warnings[0]
        if mode == "reconcile-writeback":
            assert attempt == 1
            assert acquire_calls == 0
            assert register_calls == 0
        else:
            assert attempt == 2
            assert acquire_calls == 1
            assert register_calls == 1
    finally:
        try:
            await asyncio.wait_for(server.close(), timeout=2.0)
        finally:
            for proc, holder_pid in holders:
                with contextlib.suppress(psutil.Error):
                    psutil.Process(holder_pid).kill()
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5.0)


async def test_cancel_during_owner_lock_acquire_closes_opened_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling startup while acquiring the owner lock still closes the opened descriptor."""
    from omnigent.harnesses.codex_native import app_server as module
    from omnigent.harnesses.codex_native import process_registry

    _disable_codex_startup_rpc(monkeypatch)
    monkeypatch.setattr(module, "_codex_cli_version", AsyncMock(return_value=(0, 164, 0)))
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(state_dir))

    orig_acquire = process_registry.acquire_codex_native_process_owner_lock
    acquire_entered = threading.Event()
    allow_acquire_return = threading.Event()
    captured: list[process_registry.CodexNativeProcessOwnerLock] = []

    def _slow_acquire() -> process_registry.CodexNativeProcessOwnerLock | None:
        lock = orig_acquire()
        assert lock is not None
        captured.append(lock)
        acquire_entered.set()
        assert allow_acquire_return.wait(timeout=5.0)
        return lock

    monkeypatch.setattr(module, "acquire_codex_native_process_owner_lock", _slow_acquire)
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.reconcile_process_registry = False

    start_task = asyncio.create_task(server.start())
    try:
        while not acquire_entered.is_set():
            await asyncio.sleep(0.01)
        lock = captured[0]
        os.fstat(lock.fd)
        start_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(start_task, timeout=2.0)
        allow_acquire_return.set()
        await server.close()
        with pytest.raises(OSError):
            os.fstat(lock.fd)
        assert not lock.path.exists()
        assert not lock.path.with_name(lock.path.name + ".owner").exists()
    finally:
        allow_acquire_return.set()
        if not start_task.done():
            start_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await start_task
        await server.close()


@pytest.mark.parametrize("confirmed_exit", [True, False])
async def test_cancel_during_registration_settles_before_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    confirmed_exit: bool,
) -> None:
    """Wait for pending registration before running unregister and owner cleanup."""
    from omnigent.harnesses.codex_native import app_server as module
    from omnigent.harnesses.codex_native import process_registry

    _disable_codex_startup_rpc(monkeypatch)
    monkeypatch.setattr(module, "_codex_cli_version", AsyncMock(return_value=(0, 164, 0)))
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(state_dir))
    reg_path = process_registry.codex_native_process_registry_path()

    reg_entered = threading.Event()
    allow_reg = threading.Event()
    events: list[str] = []
    captured_lock: list[process_registry.CodexNativeProcessOwnerLock] = []
    orig_acquire = process_registry.acquire_codex_native_process_owner_lock
    orig_register = process_registry.register_codex_native_process
    orig_unregister = process_registry.unregister_codex_native_process
    orig_lock_close = process_registry.CodexNativeProcessOwnerLock.close

    def _capture_acquire() -> process_registry.CodexNativeProcessOwnerLock | None:
        lock = orig_acquire()
        if lock is not None:
            captured_lock.append(lock)
        return lock

    def _slow_register(*args: object, **kwargs: object) -> bool:
        reg_entered.set()
        assert allow_reg.wait(timeout=5.0)
        ok = orig_register(*args, **kwargs)  # type: ignore[arg-type]
        events.append("registered")
        return ok

    def _spy_unregister(session_tag: str, **kwargs: object) -> None:
        orig_unregister(session_tag, **kwargs)  # type: ignore[arg-type]
        events.append("unregistered")

    def _spy_lock_close(
        lock_self: process_registry.CodexNativeProcessOwnerLock,
        **kwargs: object,
    ) -> None:
        orig_lock_close(lock_self, **kwargs)  # type: ignore[arg-type]
        events.append("owner_closed")

    monkeypatch.setattr(module, "acquire_codex_native_process_owner_lock", _capture_acquire)
    monkeypatch.setattr(module, "register_codex_native_process", _slow_register)
    monkeypatch.setattr(module, "_DEFAULT_REGISTER_PROCESS", _slow_register, raising=False)
    monkeypatch.setattr(module, "unregister_codex_native_process", _spy_unregister)
    monkeypatch.setattr(module, "_DEFAULT_UNREGISTER_PROCESS", _spy_unregister, raising=False)
    monkeypatch.setattr(process_registry.CodexNativeProcessOwnerLock, "close", _spy_lock_close)
    monkeypatch.setattr(
        module,
        "_reap_process_group_survivors",
        AsyncMock(return_value=confirmed_exit),
    )
    monkeypatch.setattr(module, "reap_windows_tagged_processes", lambda *_a, **_k: confirmed_exit)

    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.reconcile_process_registry = False

    start_task = asyncio.create_task(server.start())
    try:
        while not reg_entered.is_set():
            await asyncio.sleep(0.01)
        start_task.cancel()
        await asyncio.sleep(0.05)
        assert "owner_closed" not in events
        allow_reg.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(start_task, timeout=3.0)

        owner_lock = captured_lock[0]
        owner_marker = owner_lock.path.with_name(owner_lock.path.name + ".owner")
        with pytest.raises(OSError):
            os.fstat(owner_lock.fd)
        remaining = process_registry._read_registry(reg_path)
        if confirmed_exit:
            assert events == ["registered", "unregistered", "owner_closed"]
            assert remaining == []
            assert not owner_marker.exists()
        else:
            assert events == ["registered", "owner_closed"]
            assert remaining is not None and len(remaining) == 1
            if process_registry.IS_WINDOWS:
                assert owner_marker.exists()
    finally:
        allow_reg.set()
        if not start_task.done():
            start_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await start_task
        await server.close()


async def test_cancel_during_unregister_still_releases_owner_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling close() while unregister waits still closes the owner lock in finally."""
    from omnigent.harnesses.codex_native import app_server as module
    from omnigent.harnesses.codex_native import process_registry

    _disable_codex_startup_rpc(monkeypatch)
    monkeypatch.setattr(module, "_codex_cli_version", AsyncMock(return_value=(0, 164, 0)))
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(state_dir))
    reg_path = process_registry.codex_native_process_registry_path()

    monkeypatch.setattr(module, "_reap_process_group_survivors", AsyncMock(return_value=True))
    monkeypatch.setattr(module, "reap_windows_tagged_processes", lambda *_a, **_k: True)

    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.reconcile_process_registry = False
    unreg_entered = threading.Event()
    allow_unreg = threading.Event()
    orig_unregister = process_registry.unregister_codex_native_process

    def _slow_unregister(session_tag: str, **kwargs: object) -> None:
        unreg_entered.set()
        assert allow_unreg.wait(timeout=5.0)
        orig_unregister(session_tag, **kwargs)  # type: ignore[arg-type]

    try:
        await asyncio.wait_for(server.start(), timeout=5.0)
        owner_lock = server.process_owner_lock
        registered_entries = process_registry._read_registry(reg_path)
        assert owner_lock is not None
        assert registered_entries is not None and len(registered_entries) == 1
        owner_fd = owner_lock.fd
        owner_path = owner_lock.path
        os.fstat(owner_fd)

        monkeypatch.setattr(module, "unregister_codex_native_process", _slow_unregister)
        monkeypatch.setattr(module, "_DEFAULT_UNREGISTER_PROCESS", _slow_unregister, raising=False)

        close_task = asyncio.create_task(server.close())
        while not unreg_entered.is_set():
            await asyncio.sleep(0.01)
        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(close_task, timeout=2.0)

        assert server.process_owner_lock is None
        with pytest.raises(OSError):
            os.fstat(owner_fd)
        assert not owner_path.exists()

        allow_unreg.set()
        pending = list(module._discovery_cleanup_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        assert process_registry._read_registry(reg_path) == []
        assert not owner_path.with_name(owner_path.name + ".owner").exists()
    finally:
        allow_unreg.set()
        pending = list(module._discovery_cleanup_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await server.close()
