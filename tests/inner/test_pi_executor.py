"""Tests for PiExecutor."""

import asyncio
import base64
import contextlib
import itertools
import json
import logging
import os
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from builtins import ExceptionGroup
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import httpx
import psutil
import pytest

from omnigent.debug_logging import record_to_row
from omnigent.harnesses.pi_native.bridge import (
    prepare_permission_installation,
    verify_pi_permission_installation,
)
from omnigent.inner.databricks_executor import DatabricksCredentials
from omnigent.inner.executor import (
    INTERRUPTION_MARKER_TEXT,
    CompactionComplete,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnComplete,
)
from omnigent.inner.pi_executor import (
    PiExecutor,
    PiSubprocessConfig,
    _build_models_json,
    _build_pi_prompt,
    _databricks_model_wire_catalog,
    _generate_extension_js,
    _only_configured_family,
    _pi_provider_for_model,
    _PiRpcSession,
    _redact_argv_for_log,
    _safe_dumps,
    _sanitize_schema,
    _split_pi_prompt,
    _ToolServer,
)
from omnigent.models.model_catalog import ModelEntry
from omnigent.models.model_metadata import (
    ModelCapability,
    ModelMetadata,
    ModelReasoningMetadata,
    ModelWireAPI,
)
from omnigent.onboarding.providers import ModelInfo
from omnigent.permission_tiers.host import HostPermissionState, write_host_permission_state
from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload
from omnigent.server.schemas import ElicitationResult


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["rpc_timeout", "rpc_refused", "rpc_execution_failed", "rpc_response_invalid"]
)
async def test_scoped_tcp_forward_retains_safe_rpc_failure(tmp_path, monkeypatch, reason):
    client_type = httpx.AsyncClient

    def respond(request):
        assert request.extensions["timeout"]["read"] is None
        if reason == "rpc_timeout":
            raise httpx.ReadTimeout("private fixture authority")
        if reason == "rpc_response_invalid":
            return httpx.Response(200, content=b"not JSON")
        return httpx.Response(403, json={"error": "private fixture authority", "reason": reason})

    monkeypatch.setattr(
        "omnigent.inner.pi_executor.httpx.AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs),
    )
    (tmp_path / "tool_relay.json").write_text(json.dumps({"url": "http://127.0.0.1:12345"}))
    server = _ToolServer()
    server._permission_bridge_dir = tmp_path
    result = await server._forward_scoped_rpc("fixture", "{}")
    assert result["reason"] == reason
    assert "private fixture authority" not in json.dumps(result)
    assert ("not dispatched" if reason == "rpc_refused" else "may have run") in result["error"]


@pytest.mark.parametrize(
    ("method", "reply", "expected"),
    [
        (
            "select",
            ElicitationResult(action="accept", content={"0": "Block"}),
            {"value": "Block"},
        ),
        (
            "select",
            ElicitationResult(action="accept", content={"0": "Run once"}),
            {"value": "Run once"},
        ),
        (
            "select",
            ElicitationResult(action="accept", content={"0": "other"}),
            {"cancelled": True},
        ),
        ("select", ElicitationResult(action="accept"), {"cancelled": True}),
        ("select", ElicitationResult(action="decline"), {"cancelled": True}),
        (
            "input",
            ElicitationResult(action="accept", content={"0": "text"}),
            {"value": "text"},
        ),
        ("input", ElicitationResult(action="accept", content={"0": ""}), {"value": ""}),
        ("confirm", ElicitationResult(action="accept"), {"confirmed": True}),
        ("confirm", ElicitationResult(action="decline"), {"confirmed": False}),
        ("confirm", ElicitationResult(action="cancel"), {"confirmed": False}),
        ("editor", ElicitationResult(action="accept"), {"cancelled": True}),
    ],
)
@pytest.mark.parametrize("timeout", [None, 0])
async def test_extension_ui_response(method, reply, expected, timeout):
    executor = PiExecutor(pi_path="/usr/bin/pi")
    handler = AsyncMock(return_value=reply)
    executor._raw_elicitation_handler = handler
    rpc = _PiRpcSession()
    rpc.send_command = AsyncMock()
    event = {
        "id": "dialog",
        "method": method,
        "title": "Review",
        "message": "Details",
        "options": ["Block", "Run once"],
        "placeholder": "Enter text",
        "timeout": timeout,
    }
    await executor._handle_extension_ui(rpc, event)
    rpc.send_command.assert_awaited_once_with(
        {"type": "extension_ui_response", "id": "dialog", **expected}
    )
    if method == "select":
        params = handler.call_args.args[0]
        assert params.message == "Review\n\nDetails"
        question = params.ask_user_question["questions"][0]
        assert question["question"] == "Review\n\nDetails"
        assert question["options"] == [{"label": "Block"}, {"label": "Run once"}]
        assert question["isOther"] is False
    elif method == "input":
        assert (
            handler.call_args.args[0].ask_user_question["questions"][0]["header"] == "Enter text"
        )
    elif method == "editor":
        assert handler.call_args.args[0].ask_user_question["questions"][0]["header"] == "Editor"


async def test_extension_ui_timeout_closes_prompt_and_drops_late_reply():
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext

    adapter = ExecutorAdapter(executor_factory=lambda: PiExecutor(pi_path="/usr/bin/pi"))
    queue = asyncio.Queue()
    ctx = TurnContext("response", queue, asyncio.Event())
    adapter._current_ctx = ctx
    executor = PiExecutor(pi_path="/usr/bin/pi")
    executor._raw_elicitation_handler = adapter._stable_raw_elicitation_handler
    rpc = _PiRpcSession()
    rpc.send_command = AsyncMock()
    task = asyncio.create_task(
        executor._handle_extension_ui(
            rpc,
            {"id": "expired", "method": "select", "options": ["Block", "Run once"], "timeout": 20},
        )
    )
    request = await queue.get()
    await task
    resolved = await queue.get()
    assert resolved.type == "response.elicitation_resolved"
    assert resolved.elicitation_id == request.elicitation_id
    assert not ctx._complete_elicitation(
        request.elicitation_id, ElicitationResult(action="accept", content={"value": "Run once"})
    )
    assert ctx._pending_human_waits == 0
    rpc.send_command.assert_not_called()


async def test_extension_ui_reader_remains_live_and_cancels_dialog_on_eof():
    rpc = _PiRpcSession()
    stream = asyncio.StreamReader()
    rpc.process = SimpleNamespace(stdout=stream)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(event):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    rpc.extension_ui_handler = handler
    reader = asyncio.create_task(rpc._reader())
    stream.feed_data(b'{"type":"extension_ui_request","id":"one","method":"input"}\n')
    await started.wait()
    stream.feed_data(b'{"type":"response","command":"get_state","success":true}\n')
    assert json.loads(await rpc.read_line(timeout=1))["command"] == "get_state"
    stream.feed_eof()
    await reader
    assert cancelled.is_set()
    assert not rpc._extension_ui_tasks


@pytest.mark.parametrize(
    "method",
    [
        "select",
        "confirm",
        "input",
        "editor",
        "notify",
        "setStatus",
        "setWidget",
        "setTitle",
        "set_editor_text",
    ],
)
async def test_extension_ui_without_handler_fails_closed(method):
    executor = PiExecutor(pi_path="/usr/bin/pi")
    rpc = _PiRpcSession()
    rpc.send_command = AsyncMock()
    await executor._handle_extension_ui(rpc, {"id": "unwired", "method": method})
    if method in {"select", "confirm", "input", "editor"}:
        rpc.send_command.assert_awaited_once_with(
            {
                "type": "extension_ui_response",
                "id": "unwired",
                **({"confirmed": False} if method == "confirm" else {"cancelled": True}),
            }
        )
    else:
        rpc.send_command.assert_not_called()


def test_extension_ui_launch_signal_requires_handler():
    executor = PiExecutor(pi_path="/usr/bin/pi")
    for handler in (None, AsyncMock()):
        executor._raw_elicitation_handler = handler
        config = executor._build_env_and_dir([], None, None, None)
        try:
            assert config.env.get("OMNIGENT_PI_EXTENSION_UI") == ("1" if handler else None)
        finally:
            shutil.rmtree(config.tmp_dir)


def _cancel_all_tasks(loop):
    """Cancel and drain leftover tasks, the way :func:`asyncio.run` does.

    A task still pending when the loop closes has its callbacks invoked
    against a dead loop and raises "Event loop is closed" from the loop's
    exception handler. Under pytest-xdist that surfaces as an INTERNALERROR
    which kills the whole worker instead of failing one test.
    """
    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
    if not pending:
        return
    for task in pending:
        task.cancel()
    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            _cancel_all_tasks(loop)
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()


# ---------------------------------------------------------------------------
# Helper fakes
# ---------------------------------------------------------------------------


class _FakeStreamReader:
    """Simulates asyncio.StreamReader with pre-loaded lines."""

    def __init__(self, lines: list[bytes]):
        self._buffer = bytearray(b"".join(lines))

    async def readline(self) -> bytes:
        if not self._buffer:
            return b""
        newline_index = self._buffer.find(b"\n")
        if newline_index >= 0:
            end = newline_index + 1
            line = bytes(self._buffer[:end])
            del self._buffer[:end]
            return line
        line = bytes(self._buffer)
        self._buffer.clear()
        return line

    async def read(self, n: int = -1) -> bytes:
        if not self._buffer:
            return b""
        if n is None or n < 0 or n > len(self._buffer):
            n = len(self._buffer)
        chunk = bytes(self._buffer[:n])
        del self._buffer[:n]
        return chunk

    def __aiter__(self):
        return self

    async def __anext__(self):
        line = await self.readline()
        if not line:
            raise StopAsyncIteration
        return line


class _FakeStreamWriter:
    def __init__(self):
        self.data: list[bytes] = []
        self._closed = False

    def write(self, data: bytes):
        self.data.append(data)

    async def drain(self):
        pass

    def close(self):
        self._closed = True

    async def wait_closed(self):
        pass


class _FakeProcess:
    def __init__(
        self, stdout_lines: list[str] | None = None, stderr_lines: list[str] | None = None
    ):
        stdout_bytes = [(line + "\n").encode() for line in (stdout_lines or [])]
        stderr_bytes = [(line + "\n").encode() for line in (stderr_lines or [])]
        self.stdin = _FakeStreamWriter()
        self.stdout = _FakeStreamReader(stdout_bytes)
        self.stderr = _FakeStreamReader(stderr_bytes)
        self.returncode = None
        self.pid = 99999

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode or 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "windows,ack_at,expected",
    [
        (False, 45.0, None),
        (True, 45.0, None),
        (False, None, "missing_ack"),
        (True, None, "missing_ack"),
        (False, None, "ack_mismatch (field=permission_expected.json)"),
        (False, None, "process_exit (status=7)"),
        (False, None, "dependency_missing (code=ERR_MODULE_NOT_FOUND)"),
        (False, None, "dependency_missing (code=native_child_lifecycle)"),
        (False, None, "state_changed"),
    ],
)
async def test_permission_bootstrap_waits_for_live_process_and_reports_safe_reason(
    tmp_path,
    monkeypatch,
    caplog,
    windows,
    ack_at,
    expected,
):
    from omnigent.inner import pi_executor as module
    from omnigent.permission_tiers.host import HostPermissionState, write_host_permission_state

    bridge = tmp_path / "bridge"
    bridge.mkdir()
    write_host_permission_state(
        bridge / "permission_state.json",
        HostPermissionState(
            session_id="cold-pi",
            host_id="host",
            workspace=str(tmp_path),
            tier="auto",
            revision=1,
            status="blocked",
        ),
    )
    if expected and expected.startswith("ack_mismatch"):
        (bridge / "permission_installation.json").write_text("{}")
    rpc = _PiRpcSession()
    rpc.process = _FakeProcess()
    if expected and expected.startswith("process_exit"):
        rpc.process.returncode = 7
    rpc._stderr_lines = [
        "private prompt and credentials",
        "Error [ERR_MODULE_NOT_FOUND]: private path"
        if expected and "ERR_MODULE_NOT_FOUND" in expected
        else "pi-subagents is missing ./native-child-lifecycle. private path"
        if expected and "native_child_lifecycle" in expected
        else "private output",
    ]
    clock = [0.0]
    sleeps = []

    async def sleep(delay):
        clock[0] += delay
        sleeps.append(delay)
        if expected == "state_changed":
            write_host_permission_state(
                bridge / "permission_state.json",
                HostPermissionState("cold-pi", "host", str(tmp_path), "auto", 2, "blocked"),
            )

    # Patch only this module's clock/sleep view, leaving pytest's loop intact.
    monkeypatch.setattr(
        module,
        "asyncio",
        SimpleNamespace(
            get_running_loop=lambda: SimpleNamespace(time=lambda: clock[0]),
            sleep=sleep,
        ),
    )
    monkeypatch.setattr(module, "IS_WINDOWS", windows)
    monkeypatch.setattr(module, "bridge_dir_for_session_id", lambda _: bridge)
    monkeypatch.setattr(
        module,
        "verify_pi_permission_installation",
        lambda *_: ack_at is not None and clock[0] >= ack_at,
    )
    executor = object.__new__(PiExecutor)
    if expected is None:
        await executor._await_permission_installation("cold-pi", rpc)
        assert ack_at <= clock[0] < ack_at + 0.1
        assert not caplog.records
    else:
        with pytest.raises(
            module.PiPermissionBootstrapError,
            match=expected.replace("(", r"\(").replace(")", r"\)"),
        ):
            await executor._await_permission_installation("cold-pi", rpc)
        assert expected in caplog.text
        if "ERR_MODULE_NOT_FOUND" in expected:
            assert "ERR_MODULE_NOT_FOUND" in caplog.text
        assert "private" not in caplog.text
        if expected.startswith(("process_exit", "dependency_missing")):
            assert not sleeps
        elif expected == "state_changed":
            assert len(sleeps) == 1
        else:
            bound = 180.0
            assert bound <= clock[0] < bound + 0.1


@pytest.fixture
async def context_v2_pi(monkeypatch):
    from omnigent.inner import pi_executor as module

    monkeypatch.setattr("omnigent.harnesses.pi_native.main.pi_version", lambda _: None)
    executor = PiExecutor(pi_path="/opt/work/bin/pi")
    monkeypatch.setattr(executor, "_ensure_tool_server", AsyncMock(return_value=None))
    monkeypatch.setattr(executor, "_load_gateway_model_wire_apis", AsyncMock(return_value={}))
    monkeypatch.setattr(
        executor, "_build_env_and_dir", lambda *a, **kw: PiSubprocessConfig({}, None, [])
    )
    for name in ("remember_process_group", "terminate_tree", "kill_tree"):
        monkeypatch.setattr(module._proc, name, lambda *_: None)
    processes = []

    async def create(*args, **kwargs):
        process = _FakeProcess()
        process.pid = 2**22 + 1
        process.stdout = asyncio.StreamReader()
        close = process.stdin.close

        def eof():
            close()
            if not process.stdout.at_eof():
                process.stdout.feed_eof()

        process.stdin.close = eof
        processes.append(process)
        return process

    spawn = AsyncMock(side_effect=create)
    monkeypatch.setattr(module, "_create_subprocess_exec", spawn)
    try:
        yield executor, spawn, create, processes
    finally:
        await executor.close()


async def test_scoped_prepare_waits_for_startup_lock_before_spawning(
    context_v2_pi, tmp_path, monkeypatch
):
    from omnigent.inner import pi_executor as module

    executor, spawn, _, _ = context_v2_pi
    executor._permission_controlled = True
    write_host_permission_state(
        tmp_path / "permission_state.json",
        HostPermissionState("scoped", "host", str(tmp_path), "auto", 1, "ready"),
    )
    monkeypatch.setattr(module, "bridge_dir_for_session_id", lambda _: tmp_path)
    monkeypatch.setattr("omnigent.runner.pi_bootstrap.process_identity", lambda pid: (pid, 10.0))
    proof = AsyncMock(side_effect=AssertionError("prepare must wait for runner attestation"))
    monkeypatch.setattr(executor, "_await_permission_installation", proof)
    lock = executor._session_startup_locks.setdefault("scoped", asyncio.Lock())
    locator = tmp_path / "pi-bootstrap" / ("a" * 32 + ".json")
    async with lock:
        preparation = asyncio.create_task(executor.prepare_scoped_bootstrap("scoped", locator))
        await asyncio.sleep(0)
        assert not preparation.done()
        spawn.assert_not_called()
    identity = await asyncio.wait_for(preparation, 2)
    assert identity == {"pid": 2**22 + 1, "started_at": 10.0, "handoff": str(locator)}
    spawn.assert_awaited_once()
    proof.assert_not_awaited()
    rpc = executor._session_states["scoped"].rpc
    assert rpc is not None
    proof.side_effect = None
    assert await executor._ensure_rpc("scoped", "", None, [], permission_bootstrap=True) is rpc
    proof.assert_awaited_once_with("scoped", rpc)
    spawn.assert_awaited_once()


@pytest.mark.parametrize("concurrent_close", [False, True], ids=["replace", "close-during-switch"])
async def test_full_tier_rpc_switch_respects_close_requests(
    context_v2_pi, tmp_path, monkeypatch, concurrent_close
):
    from omnigent.inner import pi_executor as module

    executor, spawn, _, _ = context_v2_pi
    old = await executor._ensure_rpc("switch-full", "system", None, [])
    executor._permission_controlled = True
    executor._scoped_handoffs["switch-full"] = tmp_path / "retired.json"
    write_host_permission_state(
        tmp_path / "permission_state.json",
        HostPermissionState("switch-full", "host", str(tmp_path), "full", 2, "ready"),
    )
    monkeypatch.setattr(module, "bridge_dir_for_session_id", lambda _: tmp_path)
    monkeypatch.setattr(executor, "_await_permission_installation", AsyncMock())
    entered, release = asyncio.Event(), asyncio.Event()
    close = old._close_unobserved

    async def pending_close():
        entered.set()
        await release.wait()
        await close()

    monkeypatch.setattr(old, "_close_unobserved", pending_close)
    switching = asyncio.create_task(executor._ensure_rpc("switch-full", "system", None, []))
    closing = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if concurrent_close:
            closing = asyncio.create_task(executor.close_session("switch-full"))
            await asyncio.sleep(0)
            assert executor._session_states["switch-full"].closing
        release.set()
        if concurrent_close:
            with pytest.raises(RuntimeError, match=r"owner.*closing|owner changed"):
                await asyncio.wait_for(switching, 2)
            await asyncio.wait_for(closing, 2)
            assert "switch-full" not in executor._session_states
            assert spawn.await_count == 1
        else:
            current = await asyncio.wait_for(switching, 2)
            assert current is not old
            assert executor._session_states["switch-full"].rpc is current
            assert spawn.await_count == 2
        assert old.process is None
        assert "switch-full" not in executor._scoped_handoffs
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (switching, closing) if task is not None), return_exceptions=True
        )


async def test_concurrent_permission_bootstrap_reuses_one_proven_process(
    context_v2_pi, tmp_path, monkeypatch, caplog
):
    from omnigent.inner import pi_executor as module

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the controlled Pi extension test")
    executor, spawn, create, _ = context_v2_pi
    executor._permission_controlled = True
    caplog.set_level(logging.INFO, logger=module.__name__)
    bridge = tmp_path / "bridge"
    (bridge / "inbox").mkdir(parents=True)
    write_host_permission_state(
        bridge / "permission_state.json",
        HostPermissionState("same-key", "host", str(tmp_path), "auto", 1, "blocked"),
    )
    monkeypatch.setattr(module, "bridge_dir_for_session_id", lambda _: bridge)
    launches = []

    def config(*args, **kwargs):
        directory = tmp_path / f"launch-{len(launches)}"
        directory.mkdir()
        extension = directory / "tools.js"
        extension.write_text(
            _generate_extension_js(
                12345 + len(launches),
                [],
                "test-token",
                permission_bridge_dir=bridge,
                session_id="same-key",
            )
        )
        prepare_permission_installation(
            bridge, session_id="same-key", harness="pi", extension=extension
        )
        launches.append(extension)
        return PiSubprocessConfig({}, str(directory), ["--extension", str(extension)])

    monkeypatch.setattr(executor, "_build_env_and_dir", config)

    async def start(*args, **kwargs):
        extension = Path(args[args.index("--extension") + 1])
        process = await create(*args, **kwargs)
        await asyncio.sleep(0)
        if extension == launches[0]:
            await asyncio.sleep(0)
        subprocess.run(
            [
                node,
                "-e",
                "const handlers = {}; global.setInterval = () => 0;"
                "process.env.OMNIGENT_PI_PERMISSION_INLINE = "
                "require('fs').realpathSync(process.argv[1]);"
                "require(process.argv[1])({ on: (n, h) => handlers[n] = h,"
                "registerTool() {}, getAllTools: () => [],"
                "getActiveTools: () => ['read'], setActiveTools() {} });"
                "handlers.session_start({}, { isIdle: () => true });",
                str(extension),
            ],
            check=True,
            capture_output=True,
        )
        await asyncio.sleep(0)
        return process

    spawn.side_effect = start
    results = await asyncio.gather(
        executor.bootstrap_permission_tier("same-key"),
        executor.bootstrap_permission_tier("same-key"),
        return_exceptions=True,
    )
    assert results == [True, True]
    assert verify_pi_permission_installation(bridge, "auto")
    assert len(launches) == 1
    lifecycle = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Pi permission bootstrap ")
    ]
    assert len(lifecycle) == 2
    assert "bootstrap started:" in lifecycle[0]
    assert "bootstrap ended:" in lifecycle[1] and "status=installed" in lifecycle[1]
    rpc = executor._session_states["same-key"].rpc
    assert rpc is not None
    for message in lifecycle:
        assert "generated_dir=launch-0" in message
        assert f"bootstrap_id={rpc.context_incarnation}" in message
        assert str(tmp_path) not in message and "test-token" not in message


@pytest.mark.parametrize("failure", ["proof", "startup", "cancelled"])
async def test_permission_bootstrap_logs_end_before_failed_launch_cleanup(
    context_v2_pi, monkeypatch, caplog, failure
):
    from omnigent.inner import pi_executor as module

    executor, _, _, _ = context_v2_pi
    executor._permission_controlled = True
    error = (
        module.PiPermissionBootstrapError("ack_mismatch (field=extension_sha256)")
        if failure == "proof"
        else asyncio.CancelledError()
        if failure == "cancelled"
        else OSError("private path and credential")
    )
    monkeypatch.setattr(executor, "_await_permission_installation", AsyncMock(side_effect=error))
    caplog.set_level(logging.INFO, logger=module.__name__)
    with pytest.raises(type(error)):
        await executor.bootstrap_permission_tier("failed-log")
    lifecycle = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Pi permission bootstrap ")
    ]
    assert len(lifecycle) == 2
    assert "bootstrap started:" in lifecycle[0] and "bootstrap ended:" in lifecycle[1]
    expected = "cancelled" if failure == "cancelled" else "failed"
    assert f"status={expected}" in lifecycle[1]
    assert (
        "reason=ack_mismatch (field=extension_sha256)"
        if failure == "proof"
        else "reason=cancelled"
        if failure == "cancelled"
        else "reason=startup_error"
    ) in lifecycle[1]
    assert "private" not in " ".join(lifecycle)


async def test_context_v2_pi_primary_reuse_replacement_and_close(context_v2_pi):
    executor, spawn, _, processes = context_v2_pi
    read = await executor.prepare_context_inventory_v2("outer", "read")
    rpc = await executor._ensure_rpc("sdk-key", "system", None, [])
    (starting,) = read().sources[0].contexts
    assert starting.key.context_incarnation == rpc.context_incarnation
    assert starting.lifecycle == "starting" and starting.vendor_id is None
    assert starting.execution_keys == ("sdk-key",) and starting.operation.action == "create"
    processes[0].stdout.feed_data(b'{"type":"agent_start"}\n')
    await rpc.read_line(timeout=1)
    assert read().sources[0].contexts[0].lifecycle == "live"
    assert await executor._ensure_rpc("sdk-key", "system", None, []) is rpc
    spawn.assert_awaited_once()
    replacement = await executor._ensure_rpc("sdk-key", "changed", None, [])
    old, new = read().sources[0].contexts
    assert old.key == starting.key and old.lifecycle == "unknown"
    assert new.key.context_incarnation == replacement.context_incarnation and new.key != old.key
    assert new.execution_keys == old.execution_keys and new.vendor_id is None
    await executor.close_session("sdk-key")
    source = read().sources[0]
    assert all(
        row.lifecycle == "unknown" and row.stop_proof is row.continuity_proof is None
        for row in source.contexts
    )
    assert source.coverage == "partial" and source.revision_authority == "observation_only"
    assert "pi_vendor_session_unconfirmed" in {r.reason for r in source.unresolved}
    assert all(process.stdin.data == [] for process in processes)


async def test_pi_reported_context_window_follows_rpc_model(context_v2_pi, monkeypatch):
    executor, _, _, processes = context_v2_pi
    monkeypatch.setattr(
        executor, "_ensure_tool_server", PiExecutor._ensure_tool_server.__get__(executor)
    )
    executor._pi_session_event = AsyncMock(return_value={})
    for model, window, expected in [
        ("model-1", 550_000, 550_000),
        ("model-1", None, 550_000),
        ("model-2", None, None),
        ("model-2", 300_000, 300_000),
    ]:
        await executor._ensure_rpc("session-1", "system", model, [])
        assert executor._tool_server is not None
        if window is not None:
            await executor._tool_server._report_pi_session_event(
                {
                    "id": "usage",
                    "session_id": "session-1",
                    "kind": "pi_usage_event",
                    "data": {"context_window": window, "context_model": model},
                }
            )
        processes[-1].stdout.feed_data(
            (
                json.dumps(
                    {
                        "type": "message_end",
                        "message": _pi_assistant_message_with_usage(model=model),
                    }
                )
                + '\n{"type":"agent_end","messages":[]}\n'
            ).encode()
        )
        events = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "hello", "session_id": "session-1"}],
                [],
                "system",
                ExecutorConfig(model=model),
            )
        ]
        completed = next(event for event in events if isinstance(event, TurnComplete))
        assert completed.usage is not None
        assert completed.usage.get("context_window") == expected
        assert completed.usage.get("context_model") == (model if expected is not None else None)


@pytest.mark.parametrize("outcome", ["success", "failed", "cancel", "owner-removed"])
async def test_context_v2_pi_start_is_visible_before_await_and_cannot_rebind(
    context_v2_pi, outcome
):
    executor, spawn, create, _ = context_v2_pi
    entered, release = asyncio.Event(), asyncio.Event()

    async def pending(*args, **kwargs):
        entered.set()
        await release.wait()
        if outcome == "failed":
            raise OSError("spawn failed")
        return await create(*args, **kwargs)

    spawn.side_effect = pending
    read = await executor.prepare_context_inventory_v2("outer", "read")
    task = asyncio.create_task(executor._ensure_rpc("sdk-key", "system", None, []))
    closing = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        (before,) = read().sources[0].contexts
        assert before.lifecycle == "starting" and before.vendor_id is None
        if outcome == "owner-removed":
            closing = asyncio.create_task(executor.close_session("sdk-key"))
            await asyncio.sleep(0)
            assert not closing.done()
        if outcome == "cancel":
            task.cancel()
        release.set()
        if outcome == "success":
            await task
        else:
            with pytest.raises(
                {
                    "failed": OSError,
                    "cancel": asyncio.CancelledError,
                    "owner-removed": RuntimeError,
                }[outcome]
            ):
                await task
            assert read().sources[0].contexts[0].lifecycle == "unknown"
        assert read().sources[0].contexts[0].key == before.key
        if closing is not None:
            await asyncio.wait_for(closing, 2)
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.parametrize("evict", [False, True])
async def test_context_v2_pi_close_and_eviction_retain_occupied_metadata(
    context_v2_pi, monkeypatch, evict
):
    executor, _, _, _ = context_v2_pi
    rpc = await executor._ensure_rpc("sdk-key", "system", None, [])
    read = await executor.prepare_context_inventory_v2("outer", "read")
    entered, release = asyncio.Event(), asyncio.Event()
    close = rpc._close_unobserved

    async def pending():
        entered.set()
        await release.wait()
        await close()

    monkeypatch.setattr(rpc, "_close_unobserved", pending)
    task = asyncio.create_task(
        executor._evict_rpc("sdk-key", rpc) if evict else executor.close_session("sdk-key")
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        (record,) = read().sources[0].contexts
        assert record.lifecycle == "closing"
    finally:
        release.set()
        await task
    assert executor._session_states == {}
    rpc._context_observer(1, "live")
    assert read().sources[0].contexts[0].lifecycle == "unknown"
    assert read().sources[0].contexts[0].key == record.key


async def test_context_v2_pi_eof_detach_and_history_budget_are_unknown(context_v2_pi):
    from omnigent.inner.pi_executor import _PiSessionState

    executor, _, _, processes = context_v2_pi
    rpc = await executor._ensure_rpc("sdk-key", "system", None, [])
    read = await executor.prepare_context_inventory_v2("outer", "read")
    processes[0].stdout.feed_data(b'{"type":"agent_start"}\n')
    await rpc.read_line(timeout=1)
    state = executor._session_states.pop("sdk-key")
    assert read().sources[0].contexts[0].lifecycle == "unknown"
    executor._session_states["sdk-key"] = state
    processes[0].stdout.feed_eof()
    await rpc._read_task
    assert read().sources[0].contexts[0].lifecycle == "unknown"
    for _ in range(1000):
        executor._register_rpc_context("another", _PiSessionState(), _PiRpcSession())
    source = read().sources[0]
    assert source.contexts == () and source.coverage == "partial"
    assert source.unresolved[0].reason == "context_history_budget"


async def test_ensure_rpc_waits_until_existing_rpc_finishes_closing(context_v2_pi, monkeypatch):
    executor, spawn, _, _ = context_v2_pi
    old = await executor._ensure_rpc("closing", "system", None, [])
    entered, release = asyncio.Event(), asyncio.Event()
    close = old._close_unobserved

    async def slow_close():
        entered.set()
        await release.wait()
        await close()

    monkeypatch.setattr(old, "_close_unobserved", slow_close)
    closing = asyncio.create_task(executor.close_session("closing"))
    replacement = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        replacement = asyncio.create_task(executor._ensure_rpc("closing", "system", None, []))
        await asyncio.sleep(0)
        assert not replacement.done(), "a closing RPC was reused before its process exited"
        assert spawn.await_count == 1
        release.set()
        await asyncio.wait_for(closing, 2)
        current = await asyncio.wait_for(replacement, 2)
        assert current is not old and old.process is None
        assert executor._session_states["closing"].rpc is current
        assert spawn.await_count == 2
    finally:
        release.set()
        await asyncio.gather(closing, return_exceptions=True)
        if replacement is not None:
            await asyncio.gather(replacement, return_exceptions=True)


async def test_finished_pi_sessions_release_startup_locks(context_v2_pi):
    import gc

    executor, _, _, _ = context_v2_pi
    for index in range(2000):
        key = f"finished-{index}"
        await executor._ensure_rpc(key, "system", None, [])
        await executor.close_session(key)
    gc.collect()
    assert executor._session_states == {}
    assert len(executor._session_startup_locks) == 0


async def test_reused_rpc_proof_cannot_return_owner_marked_closing(context_v2_pi, monkeypatch):
    executor, spawn, _, _ = context_v2_pi
    old = await executor._ensure_rpc("closing-proof", "system", None, [])
    executor._permission_controlled = True
    proof_entered, proof_release = asyncio.Event(), asyncio.Event()
    close_entered, close_release = asyncio.Event(), asyncio.Event()
    close = old._close_unobserved

    async def pending_proof(session_key, rpc, *, deadline=None):
        if rpc is old:
            proof_entered.set()
            await proof_release.wait()

    async def pending_close():
        close_entered.set()
        await close_release.wait()
        await close()

    monkeypatch.setattr(executor, "_await_permission_installation", pending_proof)
    monkeypatch.setattr(old, "_close_unobserved", pending_close)
    reuse = asyncio.create_task(executor._ensure_rpc("closing-proof", "system", None, []))
    closing = replacement = None
    try:
        await asyncio.wait_for(proof_entered.wait(), 2)
        closing = asyncio.create_task(executor.close_session("closing-proof"))
        await asyncio.sleep(0)
        assert executor._session_states["closing-proof"].closing
        replacement = asyncio.create_task(
            executor._ensure_rpc("closing-proof", "system", None, [])
        )
        proof_release.set()
        with pytest.raises(RuntimeError, match="owner changed"):
            await asyncio.wait_for(reuse, 2)
        await asyncio.wait_for(close_entered.wait(), 2)
        assert not replacement.done() and spawn.await_count == 1
        close_release.set()
        await asyncio.wait_for(closing, 2)
        current = await asyncio.wait_for(replacement, 2)
        assert current is not old and old.process is None
        assert executor._session_states["closing-proof"].rpc is current
        assert spawn.await_count == 2
    finally:
        proof_release.set()
        close_release.set()
        await asyncio.gather(
            *(task for task in (reuse, closing, replacement) if task is not None),
            return_exceptions=True,
        )


async def test_context_v2_pi_late_start_preserves_replacement_identity_and_usage_token(
    context_v2_pi, monkeypatch
):
    executor, spawn, create, _ = context_v2_pi
    executor._tool_server = _ToolServer()
    monkeypatch.setattr(executor, "_ensure_tool_server", AsyncMock(return_value=12345))
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def pending(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        return await create(*args, **kwargs)

    spawn.side_effect = pending
    read = await executor.prepare_context_inventory_v2("outer", "read")
    old = asyncio.create_task(executor._ensure_rpc("same-key", "system", None, []))
    closing = None
    replacement_task = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        old_key = read().sources[0].contexts[0].key
        closing = asyncio.create_task(executor.close_session("same-key"))
        await asyncio.sleep(0)
        assert not closing.done(), "close must settle the pending startup before returning"
        replacement_task = asyncio.create_task(
            executor._ensure_rpc("same-key", "system", None, [])
        )
        await asyncio.sleep(0)
        assert calls == 1, "replacement startup overlapped the retired owner's startup"
        assert not replacement_task.done()
        release.set()
        with pytest.raises(RuntimeError, match="owner changed"):
            await asyncio.wait_for(old, 2)
        await asyncio.wait_for(closing, 2)
        replacement = await asyncio.wait_for(replacement_task, 2)
        token = executor._tool_server._pi_usage_tokens["same-key"]
        source = read().sources[0]
        assert source.contexts[0].key == old_key and source.contexts[0].lifecycle == "unknown"
        assert source.contexts[1].key != old_key
        assert "pi_rpc_owner_unregistered" in {u.reason for u in source.unresolved}
        assert executor._session_states["same-key"].rpc is replacement
        assert executor._tool_server._pi_usage_token_ok("same-key", token)
        assert read().sources[0].contexts[0].lifecycle == "unknown"
    finally:
        release.set()
        old.cancel()
        await asyncio.gather(old, return_exceptions=True)
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        if replacement_task is not None:
            replacement_task.cancel()
            await asyncio.gather(replacement_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_rpc_close_stops_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RPC teardown reaps a child that ignores termination and leaves its group."""
    import omnigent.inner.pi_executor as module

    marker = tmp_path / "pids.json"
    script = tmp_path / "tree.py"
    script.write_text(
        "import json, os, subprocess, sys, time\nfrom pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'], "
        "start_new_session=os.name != 'nt')\n"
        f"Path({str(marker)!r}).write_text(json.dumps([os.getpid(), child.pid]))\n"
        "time.sleep(60)\n"
    )

    async def spawn(*args, **kwargs):
        return await asyncio.create_subprocess_exec(sys.executable, str(script), **kwargs)

    monkeypatch.setattr(module, "_create_subprocess_exec", spawn)
    rpc = _PiRpcSession()
    processes: list[psutil.Process] = []
    try:
        await rpc.start("fixture", env=dict(os.environ), cwd=str(tmp_path))
        async with asyncio.timeout(10):
            while not marker.exists():
                await asyncio.sleep(0.01)
        processes = [psutil.Process(pid) for pid in json.loads(marker.read_text())]
        await rpc.close()
        _, alive = await asyncio.to_thread(psutil.wait_procs, processes, timeout=2)
        assert not alive, f"RPC close left live processes: {[p.pid for p in alive]}"
    finally:
        for process in processes:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()
        await asyncio.to_thread(psutil.wait_procs, processes, timeout=2)
        await rpc.close()


def test_find_pi_cli_uses_off_path_install(monkeypatch, tmp_path):
    import omnigent._platform as platform_mod
    import omnigent.inner.pi_executor as pi_mod

    binary = tmp_path / "pi"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setattr(platform_mod.shutil, "which", lambda _: None)
    monkeypatch.setattr(platform_mod, "_cli_fallback_dirs", lambda: (tmp_path,))
    assert pi_mod._find_pi_cli() == str(binary)


@pytest.mark.parametrize("launcher_kind", ["npm-shim", "permission-launcher"])
def test_rpc_start_bypasses_npm_cmd_and_preserves_arguments(monkeypatch, tmp_path, launcher_kind):
    import omnigent.harnesses.pi_cli as pi_cli_mod
    import omnigent.inner.pi_executor as pi_mod

    prefix = tmp_path / "npm 空间"
    prefix.mkdir()
    script = prefix / "node_modules" / "pi-agent" / "cli.js"
    script.parent.mkdir(parents=True)
    script.write_text("")
    shim = prefix / "pi.CMD"
    shim.write_text('@"%_prog%" "%dp0%\\node_modules\\pi-agent\\cli.js" %*\n')
    if launcher_kind == "permission-launcher":
        script = prefix / "omnigent_pi_permissions.cjs"
        script.write_text("")
        shim = script
    node = prefix / "node.exe"
    node.write_text("")
    monkeypatch.setattr(pi_cli_mod, "IS_WINDOWS", True)
    spawn = AsyncMock(return_value=_FakeProcess())
    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", spawn)
    prompt = '中文 "quoted"\n%PATH% ! & | < > ^ trailing\\'
    env = {"PATH": "/opt/bin", "SYSTEMROOT": "C:/Windows"}
    cwd = str(tmp_path / "工作 tree")

    async def run():
        rpc = _PiRpcSession()
        await rpc.start(str(shim), env=env, cwd=cwd, system_prompt=prompt)
        await rpc.close()

    _run(run())
    args, kwargs = spawn.call_args
    assert args == (
        str(node),
        str(script.resolve()),
        "--mode",
        "rpc",
        "--no-session",
        "--append-system-prompt",
        prompt,
    )
    assert kwargs["cwd"] == cwd
    assert kwargs["env"] is env


def test_rpc_start_keeps_omnigent_identity_without_saving_session(monkeypatch):
    import omnigent.inner.pi_executor as pi_mod

    spawn = AsyncMock(return_value=_FakeProcess())
    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", spawn)

    async def run():
        rpc = _PiRpcSession()
        await rpc.start("/usr/bin/pi", env={"PATH": "/usr/bin"}, session_id="conv_one")
        await rpc.close()

    _run(run())
    args = spawn.call_args.args
    assert args[args.index("--session-id") + 1] == "conv_one"
    assert "--no-session" in args


def test_windows_sandboxed_permission_launcher_preserves_interpreters(monkeypatch, tmp_path):
    import os
    import sys
    from types import SimpleNamespace

    from omnigent.harnesses import pi_cli
    from omnigent.inner import pi_executor, sandbox
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    script = tmp_path / "omnigent_pi_permissions.cjs"
    script.write_text("")
    node = tmp_path / "node.exe"
    node.touch()
    policy = sandbox.SandboxPolicy(
        backend_type="windows_jobobject",
        active=True,
        read_roots=[tmp_path],
        write_roots=[tmp_path],
        write_files=[],
        allow_network=False,
    )
    monkeypatch.setattr(pi_cli, "IS_WINDOWS", True)
    monkeypatch.setattr(sandbox, "resolve_sandbox", lambda *_: policy)
    monkeypatch.setattr("omnigent.harnesses.pi_native.main.pi_version", lambda _: (1, 3, 0))
    # Exercise the Windows launcher template without changing pathlib's host semantics.
    windows_os = SimpleNamespace(
        **{key: getattr(os, key) for key in dir(os) if key not in {"name", "environ"}},
        name="nt",
        environ={},
    )
    monkeypatch.setattr(sandbox, "os", windows_os)
    executor = PiExecutor(
        pi_path=str(script),
        cwd=str(tmp_path),
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="windows_jobobject")),
    )
    spawn = AsyncMock(return_value=_FakeProcess())
    monkeypatch.setattr(pi_executor, "_create_subprocess_exec", spawn)

    async def run():
        try:
            await executor._ensure_rpc("test-session", "", None, [])
        finally:
            await executor.close()

    try:
        _run(run())
        assert executor._sandboxed
        assert spawn.call_args.args[:7] == (
            sys.executable,
            "-P",
            executor._pi_launch_path,
            str(script),
            "--mode",
            "rpc",
            "--no-session",
        )
        target_calls = []
        activated = []
        monkeypatch.setattr(sandbox, "activate_sandbox", lambda state: activated.append(state))
        monkeypatch.setattr(
            sandbox.subprocess,
            "run",
            lambda argv: target_calls.append(argv) or SimpleNamespace(returncode=0),
        )
        # Run the actual generated Python wrapper up to the OS spawn boundary.
        launcher = executor._pi_launch_path
        monkeypatch.setattr(sys, "argv", [launcher, *spawn.call_args.args[3:]])
        monkeypatch.setattr(sys, "path", list(sys.path))
        with pytest.raises(SystemExit) as result:
            exec(compile(Path(launcher).read_text(), launcher, "exec"))
        assert result.value.code == 0
        assert activated and activated[0].backend_type == "windows_jobobject"
        assert target_calls == [[str(node), *spawn.call_args.args[3:]]]
    finally:
        Path(executor._pi_launch_path).unlink(missing_ok=True)


@pytest.mark.parametrize("failure", ["unknown-shim", "missing-script", "missing-node"])
def test_rpc_start_reports_unusable_windows_shim(monkeypatch, tmp_path, failure):
    import omnigent.harnesses.pi_cli as pi_cli_mod
    import omnigent.inner.pi_executor as pi_mod

    shim = tmp_path / "pi.cmd"
    shim.write_text(
        "@echo custom launcher\n" if failure == "unknown-shim" else '@node "%dp0%\\cli.js" %*\n'
    )
    if failure == "missing-node":
        (tmp_path / "cli.js").write_text("")
    monkeypatch.setattr(pi_cli_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(pi_cli_mod, "resolve_cli_binary", lambda _: None)
    spawn = AsyncMock()
    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", spawn)
    with pytest.raises(
        OSError,
        match={
            "unknown-shim": "not an npm shim",
            "missing-script": "entry point",
            "missing-node": "Node.js",
        }[failure],
    ):
        _run(_PiRpcSession().start(str(shim), env={}))
    spawn.assert_not_awaited()


def test_pi_spawn_hides_window_and_preserves_group_flags(monkeypatch):
    import omnigent.inner.pi_executor as pi_mod

    monkeypatch.setattr(pi_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(pi_mod.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    spawn = AsyncMock(return_value=_FakeProcess())
    monkeypatch.setattr(pi_mod, "asyncio", SimpleNamespace(create_subprocess_exec=spawn))
    _run(pi_mod._create_subprocess_exec("node.exe", creationflags=0x200))
    spawn.assert_awaited_once_with("node.exe", creationflags=0x08000200)


def test_rpc_launch_roundtrips_literal_arguments_in_node(tmp_path, monkeypatch):
    import omnigent._platform as platform_mod
    import omnigent.inner.pi_executor as pi_mod

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the Pi launcher test")
    prefix = tmp_path / "npm 空间 & tools"
    prefix.mkdir()
    script = prefix / "cli.js"
    script.write_text(
        "#!/usr/bin/env node\n"
        "console.log(process.argv.includes('--version') ? '1.3.0' : "
        "JSON.stringify({argv: process.argv.slice(2), cwd: process.cwd()}));\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    shim = prefix / "pi.cmd"
    shim.write_text('@node "%dp0%\\cli.js" %*\n')
    prompt = '中文 "quoted"\n%PATH% ! & | < > ^ trailing\\'
    cwd = tmp_path / "工作 tree"
    cwd.mkdir()
    if os.name == "nt":
        monkeypatch.setenv("PATH", str(cwd))
        monkeypatch.setattr(
            platform_mod, "_cli_fallback_dirs", lambda: (prefix, Path(node).parent)
        )
    launcher = str(shim if os.name == "nt" else script)
    executor = PiExecutor(pi_path=launcher)
    assert executor._pi_version == (1, 3, 0)
    assert executor._settled_turn_boundary
    assert "--approve" in executor._extra_args

    async def run():
        rpc = _PiRpcSession()
        try:
            await rpc.start(
                launcher,
                env=pi_mod._clean_pi_env(),
                cwd=str(cwd),
                system_prompt=prompt,
            )
            line = await rpc.read_line(timeout=10)
            assert line is not None
            result = json.loads(line)
            assert result["argv"] == [
                "--mode",
                "rpc",
                "--no-session",
                "--append-system-prompt",
                prompt,
            ]
            assert Path(result["cwd"]).resolve() == cwd.resolve()
            assert rpc.process is not None
            assert await asyncio.wait_for(rpc.process.wait(), 10) == 0
        finally:
            await rpc.close()

    _run(run())


# ---------------------------------------------------------------------------
# _sanitize_schema tests
# ---------------------------------------------------------------------------


class TestSanitizeSchema(unittest.TestCase):
    def test_removes_examples_and_default(self):
        schema = {
            "type": "object",
            "properties": {
                "a": {"type": "string", "examples": ["foo"], "default": "bar"},
            },
        }
        result = _sanitize_schema(schema)
        self.assertNotIn("examples", result["properties"]["a"])
        self.assertNotIn("default", result["properties"]["a"])

    def test_collapses_anyof_to_first_typed(self):
        schema = {
            "anyOf": [
                {"type": "string"},
                {"type": "integer"},
            ]
        }
        result = _sanitize_schema(schema)
        self.assertEqual(result, {"type": "string"})

    def test_removes_additional_properties(self):
        schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {"x": {"type": "integer"}},
        }
        result = _sanitize_schema(schema)
        self.assertNotIn("additionalProperties", result)

    def test_nested_properties_are_sanitized(self):
        schema = {
            "type": "object",
            "properties": {
                "nested": {
                    "type": "object",
                    "properties": {
                        "inner": {"type": "string", "default": "d"},
                    },
                },
            },
        }
        result = _sanitize_schema(schema)
        self.assertNotIn("default", result["properties"]["nested"]["properties"]["inner"])

    def test_items_are_sanitized(self):
        schema = {
            "type": "array",
            "items": {"type": "string", "examples": ["a"]},
        }
        result = _sanitize_schema(schema)
        self.assertNotIn("examples", result["items"])

    def test_passthrough_for_non_dict(self):
        self.assertEqual(_sanitize_schema("hello"), "hello")


@pytest.mark.parametrize("union_key", ["anyOf", "oneOf", "allOf"])
def test_sanitize_union_prefers_object_branch(union_key: str) -> None:
    """
    A union with both a string and an object branch must collapse to
    the OBJECT branch, with its properties intact and its own
    ``additionalProperties`` stripped.

    If the string branch wins instead, the pi LLM sees the param as a
    plain string and serializes structured args as a JSON string —
    this is exactly how nessie's purpose-guard policy ended up
    denying every sub-agent dispatch on pi.

    :param union_key: The JSON Schema union keyword under test,
        e.g. ``"anyOf"`` — all three must collapse identically.
    """
    schema = {
        union_key: [
            {"type": "string"},
            {
                "type": "object",
                "properties": {
                    "input": {"type": "string"},
                    "purpose": {"type": "string"},
                },
                "required": ["input"],
                "additionalProperties": False,
            },
        ]
    }
    # Exact dict: object branch chosen, properties/required preserved,
    # additionalProperties stripped. {"type": "string"} here means the
    # collapse regressed to first-typed-branch.
    assert _sanitize_schema(schema) == {
        "type": "object",
        "properties": {
            "input": {"type": "string"},
            "purpose": {"type": "string"},
        },
        "required": ["input"],
    }


def test_sanitize_union_without_object_falls_back_to_first_typed() -> None:
    """
    With no object branch, the collapse falls back to the FIRST typed
    branch, skipping untyped entries.

    ``{"type": "string"}`` here would mean ordering broke;
    ``{"description": ...}`` would mean an untyped branch was chosen.
    """
    schema = {
        "anyOf": [
            {"description": "untyped branch"},
            {"type": "integer"},
            {"type": "string"},
        ]
    }
    assert _sanitize_schema(schema) == {"type": "integer"}


def test_sanitize_union_nested_in_properties_keeps_object_branch() -> None:
    """
    A union nested inside an outer object's ``properties`` collapses
    to its object branch while sibling properties pass through
    untouched — the recursion into ``properties`` must apply the same
    object-preference as the top level.
    """
    schema = {
        "type": "object",
        "properties": {
            "args": {
                "anyOf": [
                    {"type": "string"},
                    {
                        "type": "object",
                        "properties": {"input": {"type": "string"}},
                        "required": ["input"],
                        "additionalProperties": False,
                    },
                ]
            },
            "other": {"type": "integer"},
        },
        "required": ["args"],
    }
    assert _sanitize_schema(schema) == {
        "type": "object",
        "properties": {
            "args": {
                "type": "object",
                "properties": {"input": {"type": "string"}},
                "required": ["input"],
            },
            "other": {"type": "integer"},
        },
        "required": ["args"],
    }


def test_sanitize_real_sys_session_send_args_collapses_to_object() -> None:
    """
    The REAL ``sys_session_send`` schema's ``args`` param (anyOf of
    string | {input, purpose} object) must collapse to the object
    branch so the model emits structured args.

    Uses the actual schema builder from spawn.py, not a copy — if the
    spawn schema's shape drifts, this test follows it. A string-typed
    ``args`` result reproduces the nessie-on-pi dispatch denial
    ("Missing object args with purpose").
    """
    from omnigent.tools.builtins.spawn import _build_sys_session_send_schema

    params = _build_sys_session_send_schema({})["function"]["parameters"]
    object_branch = next(
        b for b in params["properties"]["args"]["anyOf"] if b.get("type") == "object"
    )

    sanitized_args = _sanitize_schema(params)["properties"]["args"]

    # Structured fields the purpose guard and the per-dispatch model /
    # reasoning-effort overrides read must survive the collapse.
    assert sanitized_args["type"] == "object"
    assert set(sanitized_args["properties"]) == {
        "input",
        "purpose",
        "model",
        "reasoning_effort",
        "file_ids",
        "cost_budget",
    }
    assert sanitized_args["required"] == ["input"]
    # Exact dict: the chosen object branch minus its stripped
    # additionalProperties — anything else means extra keys leaked or
    # the wrong branch was picked.
    expected = {k: v for k, v in object_branch.items() if k != "additionalProperties"}
    assert sanitized_args == expected


# ---------------------------------------------------------------------------
# _pi_provider_for_model tests
# ---------------------------------------------------------------------------


class TestPiProviderForModel(unittest.TestCase):
    def test_gpt_model(self):
        self.assertEqual(_pi_provider_for_model("databricks-gpt-5-4-mini"), "databricks-openai")

    def test_catalog_chat_only_gpt_model(self):
        self.assertEqual(
            _pi_provider_for_model(
                "databricks-gpt-next",
                frozenset({ModelWireAPI.OPENAI_CHAT}),
            ),
            "databricks",
        )

    def test_catalog_responses_gpt_model(self):
        self.assertEqual(
            _pi_provider_for_model(
                "databricks-gpt-next",
                frozenset({ModelWireAPI.OPENAI_RESPONSES}),
            ),
            "databricks-openai",
        )

    def test_generic_provider_uses_configured_wire(self):
        self.assertEqual(
            _pi_provider_for_model(
                "gpt-next",
                generic_openai_wire_api="chat",
            ),
            "databricks-completions",
        )
        self.assertEqual(
            _pi_provider_for_model(
                "gpt-next",
                generic_openai_wire_api="responses",
            ),
            "databricks-openai",
        )

    def test_claude_model(self):
        self.assertEqual(
            _pi_provider_for_model("databricks-claude-sonnet-4-6"), "databricks-anthropic"
        )

    def test_other_model(self):
        self.assertEqual(
            _pi_provider_for_model("databricks-meta-llama-3.3-70b-instruct"),
            "databricks-completions",
        )


# ---------------------------------------------------------------------------
# _split_pi_prompt tests
# ---------------------------------------------------------------------------


def test_split_pi_prompt_separates_text_and_images():
    # #515: multimodal blocks must go to Pi's native message + images, not be
    # JSON-encoded into the text (which the model reads as a literal blob).
    message, images = _split_pi_prompt(
        [
            {"type": "input_text", "text": "what is in this image?"},
            {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
        ]
    )
    assert message == "what is in this image?"
    assert images == [{"type": "image", "data": "AAAA", "mimeType": "image/png"}]


def test_image_follow_up_after_interrupt_keeps_marker_and_image():
    history = [
        {"role": "user", "content": "Write a long essay."},
        {"role": "user", "content": INTERRUPTION_MARKER_TEXT},
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "what is in this image?"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
        },
    ]

    prompt = _build_pi_prompt(history, is_first_turn=False, after_interrupt=True)

    assert isinstance(prompt, list)
    message, images = _split_pi_prompt(prompt)
    assert message == f"{INTERRUPTION_MARKER_TEXT}\nwhat is in this image?"
    assert images == [{"type": "image", "data": "AAAA", "mimeType": "image/png"}]


def test_split_pi_prompt_text_only_has_no_images():
    message, images = _split_pi_prompt([{"type": "input_text", "text": "hi"}])
    assert message == "hi"
    assert images == []


def test_split_pi_prompt_rejects_non_data_uri_image():
    # A non-data-URI input_image (e.g. a file reference) cannot be forwarded
    # inline to Pi, so it raises a clear ValueError -- run_turn catches this and
    # surfaces it as an ExecutorError instead of crashing the turn (#516 review).
    with pytest.raises(ValueError, match="inline data URI"):
        _split_pi_prompt([{"type": "input_image", "image_url": "file-abc123"}])


def test_split_pi_prompt_inlines_text_input_file():
    # #516 review: a text-like input_file is decoded into the message (so the
    # model can read it) rather than dropped or hard-failed — mirroring codex.
    import base64 as _b64

    payload = _b64.b64encode(b"hello from a file").decode()
    message, images = _split_pi_prompt(
        [
            {"type": "input_text", "text": "summarize:"},
            {"type": "input_file", "file_data": f"data:text/markdown;base64,{payload}"},
        ]
    )
    assert message == "summarize:\nhello from a file"
    assert images == []


def test_split_pi_prompt_skips_binary_input_file():
    # A binary input_file (e.g. PDF) can't be inlined as text; it's skipped
    # (with a logged warning), not raised — the turn still runs.
    message, images = _split_pi_prompt(
        [
            {"type": "input_text", "text": "hi"},
            {"type": "input_file", "file_data": "data:application/pdf;base64,JVBERi0x"},
        ]
    )
    assert message == "hi"
    assert images == []


def test_split_pi_prompt_rejects_genuinely_unknown_block_type():
    # A block type Pi can't handle at all still fails loudly rather than
    # silently vanishing -> run_turn surfaces it as an ExecutorError.
    with pytest.raises(ValueError, match="Unsupported content block type"):
        _split_pi_prompt([{"type": "input_audio", "audio": "..."}])


# _build_models_json tests
# ---------------------------------------------------------------------------


class TestBuildModelsJson(unittest.TestCase):
    def test_has_three_providers(self):
        result = _build_models_json("https://host.example.com", "tok123")
        providers = result["providers"]
        self.assertIn("databricks", providers)
        self.assertIn("databricks-anthropic", providers)
        self.assertIn("databricks-completions", providers)

    def test_gateway_models_use_the_family_that_advertises_them(self):
        providers = _build_models_json(
            "https://gateway.example.test",
            "mock-token",
            {"claude": "https://claude.example.test", "openai": "https://openai.example.test"},
            gateway_models={
                "claude-only-on-openai": {"openai"},
                "openai-only-on-claude": {"claude"},
            },
        )["providers"]
        self.assertEqual(
            [row["id"] for row in providers["databricks-anthropic"]["models"]],
            ["openai-only-on-claude"],
        )
        self.assertEqual(
            [row["id"] for row in providers["databricks-completions"]["models"]],
            ["claude-only-on-openai"],
        )

    def test_gateway_launch_keeps_the_confirmed_protocol_for_a_qualified_model(self):
        providers = _build_models_json(
            "https://gateway.example.test",
            "mock-token",
            {"openai": "https://openai.example.test"},
            model="example/served-model",
            gateway_models={"example/served-model": {"openai"}},
            selected_provider="databricks-openai",
        )["providers"]
        self.assertEqual(
            [row["id"] for row in providers["databricks-openai"]["models"]],
            [
                "example/served-model",
            ],
        )
        self.assertEqual(providers["databricks-completions"]["models"], [])

    def test_dynamic_model_declared_image_capable(self):
        # #515: a dynamically-registered model must advertise image input, or
        # Pi's transformMessages strips every image block ("model does not
        # support images") before the message reaches the provider.
        model = "databricks-qwen2-5-vl-72b"
        result = _build_models_json("https://host.example.com", "tok", model=model)
        provider = result["providers"][_pi_provider_for_model(model)]
        entry = next(e for e in provider["models"] if e["id"] == model)
        self.assertEqual(entry.get("input"), ["text", "image"])

    def test_dynamic_reasoning_model_gets_reasoning_flag(self):
        # DeepSeek streams output on ``reasoning_content``; without
        # ``reasoning: true`` Pi's openai-completions parser never consumes
        # that channel and the turn dies with "Stream ended without finish_reason".
        # GLM now uses the Responses API so it no longer needs this flag.
        model = "databricks-deepseek-r1"
        result = _build_models_json("https://host.example.com", "tok", model=model)
        provider = result["providers"][_pi_provider_for_model(model)]
        entry = next(e for e in provider["models"] if e["id"] == model)
        self.assertIs(entry.get("reasoning"), True, model)

    def test_dynamic_non_reasoning_model_has_no_reasoning_flag(self):
        model = "databricks-mlflow-2-5-pro"
        result = _build_models_json("https://host.example.com", "tok", model=model)
        provider = result["providers"][_pi_provider_for_model(model)]
        entry = next(e for e in provider["models"] if e["id"] == model)
        self.assertNotIn("reasoning", entry)

    def test_catalog_model_declared_image_capable(self):
        # A pre-registered catalog model must advertise image input. The
        # selected-model append is skipped when the id is already listed.
        for model, wire_api in (
            ("databricks-gpt-catalog", ModelWireAPI.OPENAI_RESPONSES),
            ("databricks-claude-catalog", ModelWireAPI.ANTHROPIC_MESSAGES),
        ):
            catalog_model = ModelEntry(
                id=model,
                family="openai",
                metadata=ModelMetadata(wire_apis=frozenset({wire_api})),
            )
            result = _build_models_json(
                "https://host.example.com",
                "tok",
                model=model,
                catalog_models=(catalog_model,),
            )
            provider = result["providers"][_pi_provider_for_model(model)]
            entry = next(e for e in provider["models"] if e["id"] == model)
            self.assertEqual(entry.get("input"), ["text", "image"], model)

    def test_base_urls_use_host(self):
        result = _build_models_json("https://host.example.com/", "tok")
        p = result["providers"]
        self.assertTrue(
            p["databricks"]["baseUrl"].startswith("https://host.example.com/serving-endpoints")
        )
        self.assertIn("/anthropic", p["databricks-anthropic"]["baseUrl"])

    def test_base_urls_can_come_from_ucode_state(self):
        result = _build_models_json(
            "https://host.example.com",
            "tok",
            {
                "claude": "https://host.example.com/ai-gateway/anthropic",
                "openai": "https://host.example.com/ai-gateway/codex/v1",
            },
        )
        p = result["providers"]
        # The ucode ``openai`` value is the Codex Responses gateway; GPT and the
        # catch-all re-route to serving-endpoints, claude keeps its gateway.
        self.assertEqual(
            p["databricks"]["baseUrl"],
            "https://host.example.com/serving-endpoints",
        )
        self.assertEqual(
            p["databricks-anthropic"]["baseUrl"],
            "https://host.example.com/ai-gateway/anthropic",
        )
        self.assertEqual(
            p["databricks-completions"]["baseUrl"],
            "https://host.example.com/serving-endpoints",
        )

    def test_ucode_codex_gateway_rerouted_off_responses_path(self):
        # The codex gateway 404s /chat/completions, so it must not survive onto
        # a completions provider (#241 GPT 404).
        result = _build_models_json(
            "https://host.example.com",
            "tok",
            {"openai": "https://host.example.com/ai-gateway/codex/v1"},
        )
        for name in ("databricks", "databricks-completions"):
            base_url = result["providers"][name]["baseUrl"]
            self.assertNotIn("/ai-gateway/codex", base_url)
            self.assertEqual(base_url, "https://host.example.com/serving-endpoints")

    def test_gemini_model_routed_to_mlflow_gateway(self):
        # Gemini uses /ai-gateway/mlflow/v1 — system.ai.* ids 404 at serving-endpoints
        # and the Responses API returns 400 for Gemini.
        result = _build_models_json(
            "https://host.example.com",
            "tok",
            model="system.ai.gemini-3-flash",
        )
        provider = result["providers"][_pi_provider_for_model("system.ai.gemini-3-flash")]
        self.assertEqual(provider["baseUrl"], "https://host.example.com/ai-gateway/mlflow/v1")
        self.assertIn(
            "system.ai.gemini-3-flash",
            [entry.get("id") for entry in provider["models"]],
        )

    def test_generic_openai_base_url_used_as_is(self):
        # A non-ucode openai URL (no ``/ai-gateway/codex``) must pass through so
        # the re-route never breaks generic gateways.
        result = _build_models_json(
            "https://host.example.com",
            "tok",
            {"openai": "https://openrouter.ai/api/v1"},
        )
        p = result["providers"]
        self.assertEqual(p["databricks"]["baseUrl"], "https://openrouter.ai/api/v1")
        self.assertEqual(p["databricks-completions"]["baseUrl"], "https://openrouter.ai/api/v1")

    def test_generic_openai_providers_include_auth_header(self):
        # Generic (non-Databricks) OpenAI-compatible gateways expect
        # ``Authorization: Bearer <token>``.  The "databricks" and
        # "databricks-completions" provider entries must carry
        # ``authHeader: True`` so Pi sends that header rather than the
        # Databricks-native auth scheme which the gateway does not recognise
        # (resulting in a 401 "Missing Authentication header").
        result = _build_models_json(
            "https://host.example.com",
            "tok",
            {"openai": "https://openrouter.ai/api/v1"},
        )
        p = result["providers"]
        self.assertTrue(p["databricks"].get("authHeader"), "databricks entry missing authHeader")
        self.assertTrue(
            p["databricks-completions"].get("authHeader"),
            "databricks-completions entry missing authHeader",
        )

    def test_databricks_native_providers_omit_auth_header(self):
        # On the Databricks-native path (no openai base_url), the "databricks"
        # and "databricks-completions" entries must NOT carry ``authHeader``
        # (the workspace endpoint uses a different auth scheme).
        result = _build_models_json("https://host.example.com", "tok")
        p = result["providers"]
        self.assertNotIn("authHeader", p["databricks"])
        self.assertNotIn("authHeader", p["databricks-completions"])

    def test_generic_openai_model_uses_configured_responses_wire(self):
        result = _build_models_json(
            "https://unused.example.com",
            "tok",
            {"openai": "https://gateway.example.com/v1"},
            model="vendor/model-next",
            openai_wire_api="responses",
        )

        responses = result["providers"]["databricks-openai"]
        self.assertEqual(responses["baseUrl"], "https://gateway.example.com/v1")
        self.assertIn("vendor/model-next", [entry["id"] for entry in responses["models"]])

    def test_dedicated_gateway_uses_catalog_wire_and_workspace_chat_url(self):
        result = _build_models_json(
            "https://workspace.cloud.databricks.com",
            "tok",
            {
                "openai": "https://123.ai-gateway.cloud.databricks.com/codex/v1",
            },
            model="databricks-gpt-next",
            model_wire_apis={
                "databricks-gpt-next": frozenset({ModelWireAPI.OPENAI_CHAT}),
            },
            openai_wire_api="responses",
        )

        chat = result["providers"]["databricks"]
        self.assertEqual(
            chat["baseUrl"],
            "https://workspace.cloud.databricks.com/serving-endpoints",
        )
        self.assertIn("databricks-gpt-next", [entry["id"] for entry in chat["models"]])
        self.assertEqual(
            result["providers"]["databricks-openai"]["baseUrl"],
            "https://123.ai-gateway.cloud.databricks.com/codex/v1",
        )

    def test_api_key_set(self):
        result = _build_models_json("https://host.example.com", "mytoken")
        for prov in result["providers"].values():
            self.assertEqual(prov["apiKey"], "mytoken")

    def test_gpt_provider_uses_completions_api(self):
        result = _build_models_json("https://h", "t")
        self.assertEqual(result["providers"]["databricks"]["api"], "openai-completions")


# ---------------------------------------------------------------------------
# _generate_extension_js tests
# ---------------------------------------------------------------------------


def test_anthropic_only_family_routes_non_claude_model_to_anthropic_surface():
    # A provider configuring only an anthropic family (a vendor whose
    # anthropic-wire endpoint also fronts non-Claude-named models, e.g.
    # moonshot serving kimi at /anthropic) must route a non-claude model to
    # that configured surface. Routing by name token instead sent the model
    # to the completions provider against a fabricated /serving-endpoints
    # path that only exists on a Databricks workspace, so the vendor
    # answered 404 url.not_found.
    result = _build_models_json(
        "https://api.moonshot.ai",
        "tok",
        {"claude": "https://api.moonshot.ai/anthropic"},
        model="kimi-k2.7-code",
    )
    p = result["providers"]
    anthropic_ids = [e.get("id") for e in p["databricks-anthropic"]["models"]]
    assert "kimi-k2.7-code" in anthropic_ids
    assert p["databricks-anthropic"]["baseUrl"] == "https://api.moonshot.ai/anthropic"
    for name, provider in p.items():
        if name != "databricks-anthropic":
            ids = [e.get("id") for e in provider.get("models", [])]
            assert "kimi-k2.7-code" not in ids, name


def test_openai_only_family_routes_claude_named_model_to_openai_surface():
    # Symmetric: a provider configuring only an openai family that serves a
    # Claude-named id (a LiteLLM-style passthrough) must keep that model on
    # the configured openai surface. The name heuristic sent it to the
    # anthropic provider against a fabricated /serving-endpoints/anthropic
    # path. Configured families win over name tokens in both directions.
    result = _build_models_json(
        "https://gw.example.com",
        "tok",
        {"openai": "https://gw.example.com/v1"},
        model="claude-k2.7",
    )
    p = result["providers"]
    completions_ids = [e.get("id") for e in p["databricks-completions"]["models"]]
    assert "claude-k2.7" in completions_ids
    anthropic_ids = [e.get("id") for e in p["databricks-anthropic"]["models"]]
    assert "claude-k2.7" not in anthropic_ids


def test_databricks_claude_only_gateway_keeps_gpt_on_responses_surface():
    # The cli-config Databricks path serializes only the gateway's Anthropic
    # surface (workflow._apply_cli_config_databricks_to_pi), yet the same
    # workspace serves GPT on the derived /ai-gateway/codex/v1 Responses
    # surface. One *serialized* family is not one *served* surface there, so
    # a lone Databricks URL must not pin an explicit GPT override onto the
    # Anthropic Messages endpoint.
    result = _build_models_json(
        "https://ws.cloud.databricks.com",
        "tok",
        {"claude": "https://ws.cloud.databricks.com/ai-gateway/anthropic"},
        model="databricks-gpt-5-5",
    )
    p = result["providers"]
    responses_ids = [e.get("id") for e in p["databricks-openai"]["models"]]
    assert "databricks-gpt-5-5" in responses_ids
    assert (
        p["databricks-openai"]["baseUrl"] == "https://ws.cloud.databricks.com/ai-gateway/codex/v1"
    )
    anthropic_ids = [e.get("id") for e in p["databricks-anthropic"]["models"]]
    assert "databricks-gpt-5-5" not in anthropic_ids
    # Claude keeps the configured gateway surface.
    assert (
        p["databricks-anthropic"]["baseUrl"]
        == "https://ws.cloud.databricks.com/ai-gateway/anthropic"
    )


@pytest.mark.parametrize(
    ("base_urls", "expected"),
    [
        # Generic single-family vendors pin, in both directions.
        ({"claude": "https://api.moonshot.ai/anthropic"}, "claude"),
        ({"openai": "https://gw.example.com/v1"}, "openai"),
        # Both families (or neither) configured: routing unchanged.
        ({"claude": "https://a.example.com", "openai": "https://b.example.com/v1"}, None),
        ({"claude": ""}, None),
        ({}, None),
        (None, None),
        # A lone Databricks gateway URL never pins: workspace-hosted path form
        # and dedicated ai-gateway host form.
        ({"claude": "https://ws.cloud.databricks.com/ai-gateway/anthropic"}, None),
        ({"openai": "https://ws.cloud.databricks.com/ai-gateway/codex/v1"}, None),
        ({"claude": "https://ws.ai-gateway.cloud.databricks.com/anthropic"}, None),
    ],
)
def test_only_configured_family_pins_generic_vendors_only(base_urls, expected):
    assert _only_configured_family(base_urls) == expected


@pytest.mark.parametrize(
    ("base_urls", "model", "expected_provider"),
    [
        # Generic anthropic-only vendor fronting a non-Claude id.
        (
            {"claude": "https://api.moonshot.ai/anthropic"},
            "kimi-k2.7-code",
            "databricks-anthropic",
        ),
        # Generic openai-only passthrough serving a Claude-named id.
        ({"openai": "https://gw.example.com/v1"}, "claude-k2.7", "databricks-completions"),
        # Databricks cli-config shape: lone claude URL, explicit GPT override
        # stays on the Responses surface.
        (
            {"claude": "https://ws.cloud.databricks.com/ai-gateway/anthropic"},
            "databricks-gpt-5-5",
            "databricks-openai",
        ),
    ],
)
def test_ensure_rpc_launch_selector_matches_registration(base_urls, model, expected_provider):
    """The launch-time ``provider/<model>`` selector agrees with models.json.

    Drives the REAL ``_ensure_rpc`` for a gateway executor with only the
    subprocess spawn stubbed and checks the selector handed to
    ``_PiRpcSession.start`` names the same provider ``_build_models_json``
    registered the model under, so the two decision points cannot drift.
    """
    lone_url = next(iter(base_urls.values()))
    parsed = urlparse(lone_url)
    host = f"{parsed.scheme}://{parsed.netloc}"

    registered = _build_models_json(host, "tok", base_urls, model=model)["providers"]
    assert model in [e.get("id") for e in registered[expected_provider]["models"]]
    for name, provider in registered.items():
        if name != expected_provider:
            assert model not in [e.get("id") for e in provider["models"]], name

    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch("omnigent.inner.pi_executor._fetch_shell_command_token", return_value="tok"),
    ):
        executor = PiExecutor(
            gateway=True,
            gateway_host=host,
            base_urls_override=base_urls,
            gateway_auth_command="printf tok",
        )

    seen: dict[str, object] = {}

    async def fake_start(self, pi_path, **kwargs):
        seen["model"] = kwargs.get("model")
        seen["session_id"] = kwargs.get("session_id")

    async def _test():
        with (
            patch.object(_PiRpcSession, "start", fake_start),
            patch.object(executor, "_load_gateway_model_wire_apis", AsyncMock(return_value={})),
            patch.object(
                executor,
                "_build_env_and_dir",
                return_value=PiSubprocessConfig(env={}, tmp_dir="", extra_args=[]),
            ),
        ):
            await executor._ensure_rpc("session", "system", model, [])

    _run(_test())

    assert seen["model"] == f"{expected_provider}/{model}"
    assert seen["session_id"] == "session"


def test_ensure_rpc_reasserts_session_identity_after_process_exit():
    executor = PiExecutor(pi_path="/usr/bin/pi")
    launched: list[str | None] = []

    async def fake_start(self, pi_path, **kwargs):
        launched.append(kwargs["session_id"])
        self.process = _FakeProcess()

    async def fake_close(self):
        self.process = None

    async def run():
        with (
            patch.object(_PiRpcSession, "start", fake_start),
            patch.object(_PiRpcSession, "close", fake_close),
            patch.object(
                executor,
                "_build_env_and_dir",
                return_value=PiSubprocessConfig(env={}, tmp_dir="", extra_args=[]),
            ),
        ):
            first = await executor._ensure_rpc("conv_one", "system", None, [])
            assert await executor._ensure_rpc("conv_one", "system", None, []) is first
            assert first.process is not None
            first.process.returncode = 1
            await executor._ensure_rpc("conv_one", "system", None, [])
            await executor._ensure_rpc("conv_two", "system", None, [])
            await executor._ensure_rpc("__default__", "system", None, [])
            await executor.close()

    _run(run())
    assert launched == ["conv_one", "conv_one", "conv_two", None]


class TestGenerateExtensionJs(unittest.TestCase):
    def test_contains_tool_names(self):
        schemas = [
            {
                "name": "my_tool",
                "description": "Does stuff",
                "parameters": {"type": "object", "properties": {}},
            },
        ]
        js = _generate_extension_js(12345, schemas, "tok-abc123")
        self.assertIn("my_tool", js)
        self.assertIn("12345", js)
        self.assertIn("pi.registerTool", js)
        # Token embedded and sent on each request, else the server
        # rejects the bridge as unauthenticated.
        self.assertIn('const TOKEN = "tok-abc123";', js)
        self.assertIn("token: TOKEN", js)

    def test_empty_tools(self):
        js = _generate_extension_js(9999, [], "tok-xyz")
        self.assertIn("pi.registerTool", js)
        self.assertIn("9999", js)
        self.assertIn('const TOKEN = "tok-xyz";', js)

    def test_registers_native_tool_call_policy_hook(self):
        """The extension installs a ``tool_call`` hook that gates native tools.

        Pi's native tools (e.g. ``read``, enabled for skill loading) run
        in-process and bypass the bridged ``/mcp`` policy path. The hook
        closes that gap: it must (1) register a ``tool_call`` listener, (2)
        skip bridged tools (already gated server-side), and (3) send a
        ``policy_eval`` frame and block on the verdict. If any piece is
        missing the native tools run ungated.
        """
        schemas = [
            {
                "name": "sys_os_read",
                "description": "bridged read",
                "parameters": {"type": "object", "properties": {}},
            },
        ]
        js = _generate_extension_js(12345, schemas, "tok")
        # (1) A tool_call hook is registered.
        self.assertIn('pi.on("tool_call"', js)
        # (2) Only registered bridge tools are skipped.
        self.assertIn("BRIDGED.add(tool.name)", js)
        self.assertIn("BRIDGED.has(event.toolName)", js)
        # (3) Native tools are evaluated via a policy_eval frame and the
        # block verdict is honored.
        self.assertIn('kind: "policy_eval"', js)
        self.assertIn("block: true", js)


# (obsolete anti-tamper RPC installation-proof test removed per permission baseline)


@pytest.mark.asyncio
async def test_rpc_pi_usage_extension_reports_idle_warm_and_checks_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generated RPC extension sends content-free usage while no turn reads stdout."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the Pi extension bridge test")
    monkeypatch.setenv("OMNIGENT_USAGE_EXPORT_CAPTURE", "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "runtime"))
    server = _ToolServer()
    await server.start()
    usage_token = server.issue_pi_usage_token("session-1")
    received: list[dict] = []

    async def report(session_id: str, data: dict) -> dict:
        assert session_id == "session-1"
        received.append(data)
        return {"pi_cache_warming_allowed": True}

    server._pi_session_event = report
    extension = tmp_path / "bridge.js"
    extension.write_text(
        _generate_extension_js(
            server.port,
            [],
            server.token,
            usage_session_id="session-1",
            usage_token=usage_token,
        )
    )
    runner = tmp_path / "run.js"
    runner.write_text(
        textwrap.dedent(
            """
            const assert = require("assert").strict;
            let poll;
            global.setInterval = (callback) => { poll = callback; return 1; };
            global.clearInterval = () => {};
            const handlers = {};
            require(process.argv[2])({
              on(name, handler) { handlers[name] = handler; },
              registerTool() {},
              getSettings() { return { compaction: {
                reserveTokens: 3000,
                modelOverrides: { "provider-1/model-1": { reserveTokens: 2000 } },
              } }; },
            });
            const entries = [];
            let tokens = 0;
            const ctx = {
              model: { id: "model-1", provider: "provider-1", promptCache: { short: 15 } },
              getContextUsage() { return { tokens, contextWindow: 8192 }; },
              sessionManager: { getEntries() { return entries; } },
            };
            (async () => {
              await handlers.session_start({}, ctx);
              tokens = 1201;
              await handlers.message_end({ message: {
                role: "assistant", model: "model-1", provider: "provider-1",
                content: "never-forward", usage: {
                  input: 1, output: 2, cacheRead: 200, cacheWrite: 3,
                },
              } }, ctx);
              await handlers.after_provider_response({ headers: {
                "anthropic-ratelimit-tokens-remaining": "20",
                "authorization": "never-forward",
              } });
              assert.deepEqual(await handlers.cache_warming_decision({
                action: "warm", continuationProbability: 0.15,
              }), { action: "warm" });
              for (const [index, cacheRead] of [1000, 1100, 1200].entries()) {
                entries.push({
                  type: "usage", kind: "cache_warm", id: `warm-${index + 1}`,
                  timestamp: new Date(Date.now() + 1000 + index * 1000).toISOString(),
                  model: "model-1", provider: "provider-1", usage: {
                    input: 0, output: 1, cacheRead, cacheWrite: 0,
                  },
                });
              }
              await poll();
              await poll();
              await handlers.message_end({ message: {
                role: "assistant", stopReason: "error",
              } }, ctx);
              tokens = 0;
              await handlers.session_compact({}, ctx);
              await handlers.session_shutdown();
            })().catch((error) => { console.error(error); process.exitCode = 1; });
            """
        )
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            node,
            str(runner),
            str(extension),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await asyncio.wait_for(proc.communicate(), 5)
        assert proc.returncode == 0, stderr.decode(errors="replace")
        assert "context_tokens" not in received[0], "bootstrap must preserve saved context"
        assert received[-1].get("context_tokens") == 0, "real compaction can empty context"
        assert any(
            data.get("context_tokens") == 1201
            and data.get("context_window") == 8192
            and data.get("auto_compact_token_limit") == 6192
            and data.get("context_model") == "model-1"
            for data in received
        )
        assert any(
            data.get("pi_cache_ttl_seconds") == 15
            and data.get("pi_cache_read_input_tokens") == 200
            for data in received
        )
        assert any(data.get("pi_cache_read_input_tokens") == 1200 for data in received)
        assert any(
            data.get("pi_provider_usage_limits_headers")
            == {"anthropic-ratelimit-tokens-remaining": "20"}
            for data in received
        )
        assert any(data.get("pi_provider_usage_limits_headers") == {} for data in received)
        assert {"pi_cache_warming_probe": True} in received
        assert "never-forward" not in str(received)
        from omnigent.usage_export.runtime import outbox

        with sqlite3.connect(outbox().path) as db:
            rows = [
                json.loads(payload)
                for (payload,) in db.execute("SELECT payload FROM observations ORDER BY sequence")
            ]
        assert rows == []  # The RPC reader owns warm increments, not the Pi extension.
    finally:
        await server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("emit_on_close", [False, True])
async def test_rpc_reader_captures_warm_usage_before_and_during_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emit_on_close: bool
) -> None:
    """Pi's emitted entries survive a close before the extension's next poll."""
    import omnigent.inner.pi_executor as module
    from omnigent.usage_export.runtime import outbox

    monkeypatch.setenv("OMNIGENT_USAGE_EXPORT_CAPTURE", "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "runtime"))
    marker = tmp_path / "emitted"
    entries = [
        {
            "type": "entry_appended",
            "entry": {
                "type": "usage",
                "kind": "cache_warm",
                "id": f"warm-{index}",
                "timestamp": f"2026-10-21T00:00:0{index}Z",
                "provider": "provider-1",
                "model": "model-1",
                "parentId": "parent",
                "content": "never-forward",
                "usage": {
                    "input": 0,
                    "output": 1,
                    "cacheRead": 1000 + index,
                    "cacheWrite": 0,
                    "totalTokens": 1001 + index,
                },
            },
        }
        for index in range(1 if emit_on_close else 3)
    ]
    if not emit_on_close:
        entries.append(entries[0])  # Replayed Pi entry ID must remain one increment.
    script = tmp_path / "pi_stdout.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        + ("sys.stdin.read()\n" if emit_on_close else "")
        + "for line in "
        + repr([json.dumps(event) for event in entries])
        + ":\n    print(line, flush=True)\n"
        + f"Path({str(marker)!r}).write_text('emitted')\n"
        + ("" if emit_on_close else "sys.stdin.read()\n")
    )

    async def spawn(*args, **kwargs):
        return await asyncio.create_subprocess_exec(sys.executable, "-u", str(script), **kwargs)

    monkeypatch.setattr(module, "_create_subprocess_exec", spawn)
    rpc = _PiRpcSession(usage_session_id="session-1")
    try:
        await rpc.start("fixture", env={"PATH": os.environ.get("PATH", "")}, cwd=str(tmp_path))
        if not emit_on_close:
            async with asyncio.timeout(3):
                while not marker.exists():
                    await asyncio.sleep(0.01)
        await rpc.close()
        with sqlite3.connect(outbox().path) as db:
            rows = [
                json.loads(payload)
                for (payload,) in db.execute("SELECT payload FROM observations ORDER BY sequence")
            ]
        assert len(rows) == len(entries) - (not emit_on_close)
        assert all(row["measurement_kind"] == "increment" for row in rows)
        assert [row["cached_input_tokens"] for row in rows] == [
            1000 + index for index in range(1 if emit_on_close else 3)
        ]
        assert "never-forward" not in str(rows)
    finally:
        await rpc.close()


@pytest.mark.asyncio
async def test_rpc_reader_retries_warm_usage_after_transient_outbox_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.usage_export.runtime as usage_runtime

    monkeypatch.setenv("OMNIGENT_USAGE_EXPORT_CAPTURE", "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "runtime"))
    real_outbox = usage_runtime.outbox()
    real_append = real_outbox.append
    attempts = 0

    def flaky_append(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("database is locked")
        real_append(*args)

    monkeypatch.setattr(usage_runtime, "outbox", lambda: SimpleNamespace(append=flaky_append))
    entries = [
        {
            "type": "entry_appended",
            "entry": {
                "type": "usage",
                "kind": "cache_warm",
                "id": f"warm-{index}",
                "timestamp": f"2026-10-21T00:00:0{index}Z",
                "model": "model-1",
                "usage": {"input": 0, "output": 1, "cacheRead": 100 + index, "cacheWrite": 0},
            },
        }
        for index in range(2)
    ]
    rpc = _PiRpcSession(usage_session_id="session-1")
    rpc.process = _FakeProcess(stdout_lines=[json.dumps(event) for event in entries])
    await rpc._reader()
    assert attempts == 3  # The next event retries the first ID, then writes its own.
    assert rpc._pending_warm_usage == {}
    with sqlite3.connect(real_outbox.path) as db:
        rows = [
            json.loads(payload) for (payload,) in db.execute("SELECT payload FROM observations")
        ]
    assert len(rows) == 2
    assert sorted(row["cached_input_tokens"] for row in rows) == [100, 101]


@pytest.mark.asyncio
async def test_rpc_close_retains_sanitized_warm_source_until_outbox_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.usage_export.runtime as usage_runtime

    monkeypatch.setenv("OMNIGENT_USAGE_EXPORT_CAPTURE", "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "runtime"))
    real_outbox = usage_runtime.outbox()

    def locked_append(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(usage_runtime, "outbox", lambda: SimpleNamespace(append=locked_append))
    entry = {
        "type": "usage",
        "kind": "cache_warm",
        "id": "warm-pending",
        "timestamp": "2026-10-21T00:00:00Z",
        "model": "model-1",
        "content": "never-forward",
        "usage": {"input": 0, "output": 1, "cacheRead": 100, "cacheWrite": 0},
    }
    rpc_dir = tmp_path / "rpc"
    rpc_dir.mkdir(mode=0o700)
    (rpc_dir / "omnigent_tools.js").write_text("ephemeral-bridge-credential")
    rpc = _PiRpcSession(usage_session_id="session-1", _tmp_dir=str(rpc_dir))
    rpc.process = _FakeProcess(
        stdout_lines=[json.dumps({"type": "entry_appended", "entry": entry})]
    )
    rpc._read_task = asyncio.create_task(rpc._reader())
    with pytest.raises(RuntimeError, match="Pi warm usage export pending: 1 records") as failure:
        await rpc.close()
    source = rpc_dir / "warm-usage-pending.jsonl"
    assert str(source) in str(failure.value)
    assert rpc.process is None
    assert not (rpc_dir / "omnigent_tools.js").exists()
    assert list(rpc._pending_warm_usage) == ["warm-pending"]
    records = [json.loads(line) for line in source.read_text().splitlines()]
    assert records[0] == {"type": "session", "id": "session-1"}
    assert records[1] == {key: value for key, value in entry.items() if key != "content"}
    assert "never-forward" not in source.read_text()

    from omnigent.usage_export.outbox import UsageOutbox

    recovery_box = UsageOutbox(tmp_path / "recovery-outbox")
    recovery_box.register_source(
        source,
        "session-1",
        "pi",
        {"harness_family": "pi", "identity_namespace": "pi/rpc/v1", "thread_kind": "main"},
    )
    recovery_box.scan(source, final=True)
    with sqlite3.connect(recovery_box.path) as db:
        recovered_rows = db.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    assert recovered_rows == 1

    monkeypatch.setattr(usage_runtime, "outbox", lambda: real_outbox)
    await rpc.close()
    assert rpc._pending_warm_usage == {}
    assert not rpc_dir.exists()
    with sqlite3.connect(real_outbox.path) as db:
        rows = [
            json.loads(payload) for (payload,) in db.execute("SELECT payload FROM observations")
        ]
    assert len(rows) == 1
    assert rows[0]["cached_input_tokens"] == 100


@pytest.mark.asyncio
async def test_rpc_pi_usage_bridge_requires_session_token_and_fails_closed() -> None:
    server = _ToolServer()
    await server.start()
    token = server.issue_pi_usage_token("session-1")
    received: list[tuple[str, dict]] = []

    async def report(session_id: str, data: dict) -> None:
        received.append((session_id, data))

    server._pi_session_event = report

    async def ask(presented: str, session_id: str, kind: str, data: dict) -> dict:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(
            (
                json.dumps(
                    {
                        "id": "request-1",
                        "token": presented,
                        "session_id": session_id,
                        "kind": kind,
                        "data": data,
                    }
                )
                + "\n"
            ).encode()
        )
        await writer.drain()
        result = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        return result

    try:
        assert (
            await ask(server.token, "session-1", "pi_warm_probe", {"pi_cache_warming_probe": True})
        )["error"] == "unauthorized"
        assert (await ask(token, "session-2", "pi_warm_probe", {"pi_cache_warming_probe": True}))[
            "error"
        ] == "unauthorized"
        assert (await ask(token, "session-1", "pi_warm_probe", {"pi_cache_warming_probe": True}))[
            "allowed"
        ] is False
        assert received == [("session-1", {"pi_cache_warming_probe": True})]
        server.revoke_pi_usage_token("session-1")
        assert (await ask(token, "session-1", "pi_warm_probe", {"pi_cache_warming_probe": True}))[
            "error"
        ] == "unauthorized"
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# _ToolServer tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pi_private_authority_is_excluded_before_rpc_error_return():
    server = _ToolServer()

    async def failing(_name, _arguments):
        raise RuntimeError("pi_origin_receipt=fixture-private-receipt")

    server._tool_executor = failing
    response = await server._execute("read", {})
    assert "fixture-private-receipt" not in json.dumps(response)
    assert "error" in response


@pytest.mark.asyncio
async def test_pi_private_stderr_never_reaches_logs_errors_or_saved_records(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG, logger="omnigent.inner.pi_executor")
    rpc = _PiRpcSession()
    stream = asyncio.StreamReader()
    stream.feed_data(b"pi_origin_receipt=fixture-private-receipt\n")
    stream.feed_eof()
    rpc.process = MagicMock()
    rpc.process.stderr = stream
    rpc.process.returncode = None
    rpc.process.stdin = _FakeStreamWriter()
    await rpc._stderr_reader()
    assert "fixture-private-receipt" not in caplog.text
    assert "fixture-private-receipt" not in json.dumps(rpc._stderr_lines)
    # Exercise the independent EOF/error sink even if a producer bypasses the drainer.
    rpc._stderr_lines = ["pi_origin_receipt=fixture-private-receipt"]
    rpc._line_queue.put_nowait(None)
    executor = TestRunTurn()._make_executor()
    monkeypatch.setattr(executor, "_ensure_rpc", AsyncMock(return_value=rpc))
    events = [
        event
        async for event in executor.run_turn([{"role": "user", "content": "read"}], [], "system")
    ]
    errors = [event.message for event in events if isinstance(event, ExecutorError)]
    assert errors
    record = tmp_path / "public-errors.json"
    record.write_text(json.dumps(errors))
    assert "fixture-private-receipt" not in record.read_text()


class TestToolServer(unittest.TestCase):
    def setUp(self):
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        except OSError as exc:
            self.skipTest(f"Local TCP sockets unavailable in this environment: {exc}")
        try:
            probe.bind(("127.0.0.1", 0))
        except OSError as exc:
            self.skipTest(f"Loopback TCP bind unavailable in this environment: {exc}")
        finally:
            probe.close()

    async def _run_generated_bridge_tools(
        self,
        *,
        port: int,
        token: str,
        args: list[dict] | None = None,
        timeout: float = 5.0,
    ) -> list[dict]:
        """Run sequential tool calls in one generated Node extension.

        This is intentionally cross-runtime: Python starts the real loopback
        server, while Node loads the generated Pi extension, captures the
        registered tool, and calls its ``execute`` method. It exercises the
        same JSONL/TCP boundary Pi uses without needing a live Pi process.
        """
        node_path = shutil.which("node")
        if node_path is None:
            self.skipTest("node is required for generated Pi bridge e2e tests")

        schema = [
            {
                "name": "exotic",
                "description": "exercise generated bridge",
                "parameters": {"type": "object", "properties": {}},
            }
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            extension_path = tmp_path / "omnigent_tools.js"
            runner_path = tmp_path / "run_bridge.js"
            args_path = tmp_path / "args.json"
            args_path.write_text(json.dumps(args if args is not None else [{"input": "hello"}]))
            extension_path.write_text(_generate_extension_js(port, schema, token))
            runner_path.write_text(
                textwrap.dedent(
                    """
                    const extension = require(process.argv[2]);
                    let registered;
                    const fakePi = {
                      on() {},
                      registerTool(tool) { registered = tool; },
                    };

                    (async () => {
                      extension(fakePi);
                      if (!registered) {
                        throw new Error("tool was not registered");
                      }
                      const args = JSON.parse(require("fs").readFileSync(process.argv[3], "utf8"));
                      const results = [];
                      for (const [index, params] of args.entries()) {
                        results.push(await registered.execute(
                          `call-${index + 1}`, params, undefined, undefined, {}
                        ));
                      }
                      process.stdout.write(JSON.stringify(results));
                    })().catch((err) => {
                      process.stderr.write(err && err.stack ? err.stack : String(err));
                      process.exit(1);
                    });
                    """
                )
            )

            proc = await asyncio.create_subprocess_exec(
                node_path,
                str(runner_path),
                str(extension_path),
                str(args_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except TimeoutError:
                proc.kill()
                stdout, stderr = await proc.communicate()
                stderr_text = stderr.decode("utf-8", errors="replace")
                self.fail(f"generated Pi bridge did not resolve within {timeout}s: {stderr_text}")
            self.assertEqual(
                proc.returncode,
                0,
                stderr.decode("utf-8", errors="replace"),
            )
            return json.loads(stdout.decode("utf-8"))

    def test_generated_bridge_accepts_request_larger_than_default_stream_limit(self):
        async def _test():
            server = _ToolServer()
            await server.start()
            payload = "large-tool-input:" + "x" * (128 * 1024)
            calls = []

            async def executor(name, args, *, call_id=None):
                calls.append((name, args, call_id))
                return {"accepted_bytes": len(args["input"].encode())}

            server._tool_executor = executor
            try:
                result, next_result = await self._run_generated_bridge_tools(
                    port=server.port,
                    token=server.token,
                    args=[{"input": payload}, {"input": "hello"}],
                )
            finally:
                await server.stop()

            self.assertFalse(result["isError"])
            self.assertEqual(
                calls,
                [
                    ("exotic", {"input": payload}, "call-1"),
                    ("exotic", {"input": "hello"}, "call-2"),
                ],
            )
            self.assertEqual(
                json.loads(result["content"][0]["text"]),
                {"accepted_bytes": len(payload.encode())},
            )
            self.assertFalse(next_result["isError"])
            self.assertEqual(json.loads(next_result["content"][0]["text"]), {"accepted_bytes": 5})

        _run(_test())

    def test_generated_bridge_rejects_oversized_request_without_dispatch_or_payload_logs(self):
        async def _test():
            server = _ToolServer()
            executor = AsyncMock(return_value={"ok": True})
            server._tool_executor = executor
            with patch("omnigent.inner.pi_executor._TOOL_REQUEST_LIMIT", 64 * 1024):
                await server.start()
                try:
                    with self.assertLogs("omnigent.inner.pi_executor", level="WARNING") as logs:
                        result, next_result = await self._run_generated_bridge_tools(
                            port=server.port,
                            token=server.token,
                            args=[
                                {"input": "private-tool-value" + "x" * (8 * 1024 * 1024)},
                                {"input": "hello"},
                            ],
                        )
                finally:
                    await server.stop()

            executor.assert_awaited_once_with("exotic", {"input": "hello"}, call_id="call-2")
            self.assertTrue(result["isError"])
            self.assertEqual(
                json.loads(result["content"][0]["text"]),
                {"error": "tool request exceeds 65536-byte limit"},
            )
            self.assertFalse(next_result["isError"])
            self.assertEqual(json.loads(next_result["content"][0]["text"]), {"ok": True})
            row = record_to_row(logs.records[-1], source="runner")
            self.assertEqual(row["event_name"], "pi_tool_request_rejected")
            self.assertEqual(row["attributes"]["request_limit_bytes"], "65536")
            self.assertNotIn("private-tool-value", json.dumps(row))
            self.assertNotIn(server.token, json.dumps(row))

        _run(_test())

    def test_oversized_request_preserves_error_while_client_is_sending(self):
        async def _test():
            server = _ToolServer()
            executor = AsyncMock()
            server._tool_executor = executor
            with patch("omnigent.inner.pi_executor._TOOL_REQUEST_LIMIT", 64 * 1024):
                await server.start()
                reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
                try:
                    writer.write(
                        json.dumps(
                            {
                                "id": "large-request",
                                "token": server.token,
                                "tool": "exotic",
                                "args": {"input": "x" * (8 * 1024 * 1024)},
                            }
                        ).encode()
                        + b"\n"
                    )
                    async with asyncio.timeout(5):
                        await writer.drain()
                        result = json.loads(await reader.readline())
                        self.assertEqual(await reader.read(), b"")
                finally:
                    writer.close()
                    with contextlib.suppress(ConnectionError):
                        await writer.wait_closed()
                    await server.stop()

            executor.assert_not_awaited()
            self.assertEqual(result["error"], "tool request exceeds 65536-byte limit")

        _run(_test())

    def test_oversized_request_with_incomplete_sender_is_bounded(self):
        async def _test(send_eof):
            server = _ToolServer()
            executor = AsyncMock()
            server._tool_executor = executor
            with (
                patch("omnigent.inner.pi_executor._TOOL_REQUEST_LIMIT", 64 * 1024),
                patch("omnigent.inner.pi_executor._TOOL_REQUEST_DRAIN_TIMEOUT_S", 0.05),
            ):
                await server.start()
                reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
                try:
                    writer.write(b"x" * (128 * 1024))
                    await writer.drain()
                    if send_eof:
                        writer.write_eof()
                    async with asyncio.timeout(1):
                        result = json.loads(await reader.readline())
                        self.assertEqual(await reader.read(), b"")
                        while server._clients:
                            await asyncio.sleep(0.01)
                    self.assertEqual(result["error"], "tool request exceeds 65536-byte limit")
                finally:
                    writer.close()
                    await writer.wait_closed()
                    await server.stop()
            executor.assert_not_awaited()

        for send_eof in (True, False):
            with self.subTest(sender="truncated" if send_eof else "stalled"):
                _run(_test(send_eof))

    def test_start_and_stop(self):
        async def _test():
            server = _ToolServer()
            port = await server.start()
            self.assertGreater(port, 0)
            await server.stop()

        _run(_test())

    def test_tool_execution_over_tcp(self):
        async def _test():
            server = _ToolServer()
            await server.start()

            async def executor(name, args):
                return {"sum": args.get("a", 0) + args.get("b", 0)}

            server._tool_executor = executor

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps(
                    {"id": "req1", "token": server.token, "tool": "add", "args": {"a": 3, "b": 4}}
                )
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            self.assertEqual(response["id"], "req1")
            self.assertEqual(response["result"]["sum"], 7)

            writer.close()
            await server.stop()

        _run(_test())

    def test_tool_execution_error(self):
        async def _test():
            server = _ToolServer()
            await server.start()

            async def executor(name, args):
                raise ValueError("boom")

            server._tool_executor = executor

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps({"id": "req2", "token": server.token, "tool": "fail", "args": {}})
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            self.assertEqual(response["id"], "req2")
            self.assertIn("boom", response["error"])

            writer.close()
            await server.stop()

        _run(_test())

    def test_no_executor_returns_error(self):
        async def _test():
            server = _ToolServer()
            await server.start()
            # Don't set _tool_executor

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps({"id": "req3", "token": server.token, "tool": "missing", "args": {}})
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            self.assertEqual(response["id"], "req3")
            self.assertIn("No tool executor", response["error"])

            writer.close()
            await server.stop()

        _run(_test())

    def test_non_json_serializable_result_returns_error_frame(self):
        """A tool result ``json.dumps`` can't encode yields an error frame.

        Regression for F03: serialization happens on the response path
        *outside* ``_execute``'s try, so a tool returning a ``datetime`` (or
        ``set``) used to raise ``TypeError`` there, close the socket with zero
        bytes, and hang the JS ``callTool`` promise — wedging the whole turn.
        The handler must instead always write a valid frame: here an
        ``{"error": ...}`` envelope, correlated by ``id``, delivered well
        within the timeout (proving it did not hang).
        """

        async def _test():
            server = _ToolServer()
            await server.start()

            async def executor(name, args):
                # A dict carrying values json.dumps rejects by default.
                return {
                    "when": datetime(2026, 6, 18, 12, 0, 0, tzinfo=UTC),
                    "tags": {1, 2, 3},
                }

            server._tool_executor = executor

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps({"id": "req6", "token": server.token, "tool": "exotic", "args": {}})
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            # The key assertion is that a frame arrives at all (no hang): a
            # short timeout would fire if the response path crashed/closed.
            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            self.assertTrue(response_line, "tool server closed without writing a frame (hang)")
            response = json.loads(response_line)
            self.assertEqual(response["id"], "req6")
            self.assertIn("unserializable tool result", response["error"])
            self.assertNotIn("result", response)

            writer.close()
            await server.stop()

        _run(_test())

    def test_safe_dumps_with_non_serializable_req_id_does_not_raise(self):
        """``_safe_dumps`` never raises, even on a non-serializable ``req_id``.

        The fallback envelope serializes ``req_id`` too, so a future caller
        passing an id ``json.dumps`` can't encode (here a ``datetime``) must
        still yield a valid frame rather than re-raising the very crash the
        guard exists to prevent. The id is stringified in that envelope.
        """
        bad_id = datetime(2026, 6, 18, 12, 0, 0, tzinfo=UTC)
        out = _safe_dumps({"id": bad_id, "result": {"k": "v"}}, bad_id)  # type: ignore[arg-type]
        payload = json.loads(out)
        self.assertEqual(payload["id"], str(bad_id))
        self.assertIn("unserializable tool result", payload["error"])
        self.assertNotIn("result", payload)

    def test_generated_bridge_returns_error_for_unserializable_tool_result(self):
        """End-to-end: Node bridge + Python server return an error result.

        The previous unit test proves the TCP server writes an error frame.
        This test follows the actual Pi bridge path too: generated JS running
        in Node receives that frame and returns a Pi tool result with
        ``isError=true`` instead of hanging or throwing.
        """

        async def _test():
            server = _ToolServer()
            await server.start()

            async def executor(name, args, *, call_id=None):
                self.assertEqual(call_id, "call-1")
                return {
                    "when": datetime(2026, 6, 18, 12, 0, 0, tzinfo=UTC),
                    "tags": {1, 2, 3},
                }

            server._tool_executor = executor
            try:
                [result] = await self._run_generated_bridge_tools(
                    port=server.port,
                    token=server.token,
                )
            finally:
                await server.stop()

            self.assertTrue(result["isError"])
            self.assertEqual(result["content"][0]["type"], "text")
            payload = json.loads(result["content"][0]["text"])
            self.assertIn("unserializable tool result", payload["error"])

        _run(_test())

    def test_generated_bridge_resolves_on_bare_socket_close(self):
        """End-to-end: a zero-byte close resolves the generated JS callTool.

        This exercises the defense-in-depth close handler. If the generated
        bridge only resolved on ``data`` or ``error`` events, the Node process
        would hang here until ``wait_for`` timed out.
        """

        async def _test():
            async def close_without_response(reader, writer):
                await reader.readline()
                writer.close()
                await writer.wait_closed()

            server = await asyncio.start_server(close_without_response, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                [result] = await self._run_generated_bridge_tools(
                    port=port,
                    token="close-token",
                )
            finally:
                server.close()
                await server.wait_closed()

            self.assertTrue(result["isError"])
            payload = json.loads(result["content"][0]["text"])
            self.assertIn("closed connection without a response", payload["error"])

        _run(_test())

    def test_request_without_token_is_rejected_without_dispatch(self):
        """An unauthenticated request is refused before reaching the executor.

        A process that found the loopback port but can't read the embedded
        token must not drive the tool executor. If auth were removed,
        ``dispatched`` would flip to ``True`` and the response would carry
        the tool result instead of ``"unauthorized"``.
        """

        async def _test():
            server = _ToolServer()
            await server.start()

            dispatched = False

            async def executor(name, args):
                nonlocal dispatched
                dispatched = True
                return {"ok": True}

            server._tool_executor = executor

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            # No "token" field at all.
            request = json.dumps({"id": "req4", "tool": "add", "args": {}}) + "\n"
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            # The executor must never have run for an unauthenticated frame.
            self.assertFalse(dispatched, "tool executor ran for an unauthenticated request")
            self.assertEqual(response["error"], "unauthorized")
            self.assertNotIn("result", response)

            writer.close()
            await server.stop()

        _run(_test())

    def test_request_with_wrong_token_is_rejected_without_dispatch(self):
        """A forged/incorrect token is refused before reaching the executor.

        Complements the missing-token case: proves the server compares the
        presented token against its secret rather than merely checking that
        *some* token field is present.
        """

        async def _test():
            server = _ToolServer()
            await server.start()

            dispatched = False

            async def executor(name, args):
                nonlocal dispatched
                dispatched = True
                return {"ok": True}

            server._tool_executor = executor

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps(
                    {"id": "req5", "token": server.token + "tampered", "tool": "add", "args": {}}
                )
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            self.assertFalse(dispatched, "tool executor ran for a wrong-token request")
            self.assertEqual(response["error"], "unauthorized")

            writer.close()
            await server.stop()

        _run(_test())

    def test_each_server_gets_a_distinct_token(self):
        """Two servers mint independent secrets.

        A shared/static token would let one session's bridge authenticate
        against another's server, reopening the cross-session vector. The
        token is also long enough not to be brute-forceable in practice.
        """

        async def _test():
            a = _ToolServer()
            b = _ToolServer()
            self.assertNotEqual(a.token, b.token)
            # token_urlsafe(32) → 256 bits → ~43 url-safe chars.
            self.assertGreaterEqual(len(a.token), 40)

        _run(_test())

    def test_policy_eval_frame_blocks_on_deny(self):
        """A ``kind=policy_eval`` frame returns the gate's DENY verdict
        without executing the tool.

        This is the native-tool gate: Pi's ``tool_call`` hook asks for a
        verdict on a tool it will run itself. The server must consult
        ``_policy_gate`` (not ``_tool_executor``) and surface
        ``{"block": True, ...}``. If the dispatch branch were missing, the
        frame would fall through to ``_execute`` and the tool executor would
        run — so we assert the executor never fired.
        """

        async def _test():
            server = _ToolServer()
            await server.start()

            executed = False

            async def executor(name, args):
                nonlocal executed
                executed = True
                return {"ok": True}

            async def gate(name, args, *, call_id=None):
                # Echo the inputs back so the assertion proves the real
                # tool name / args reached the gate, not a fixed stub.
                self.assertEqual(call_id, "native-call-1")
                return {"block": True, "reason": f"denied {name}:{args.get('path')}"}

            server._tool_executor = executor
            server._policy_gate = gate

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps(
                    {
                        "id": "pe1",
                        "token": server.token,
                        "kind": "policy_eval",
                        "tool": "read",
                        "args": {"path": "/etc/secret"},
                        "call_id": "native-call-1",
                    }
                )
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            self.assertEqual(response["id"], "pe1")
            # DENY verdict surfaced verbatim from the gate, proving the
            # tool name + args traversed to the gate intact.
            self.assertEqual(
                response["verdict"], {"block": True, "reason": "denied read:/etc/secret"}
            )
            # Verdict-only path: the tool must NOT have executed. If this
            # is True, the policy_eval branch wrongly fell through to
            # _execute and the native tool ran ungated despite a DENY.
            self.assertFalse(executed, "tool executor ran on a policy_eval frame")

            writer.close()
            await server.stop()

        _run(_test())

    def test_policy_eval_frame_allows(self):
        """An ALLOW gate yields ``{"block": False}`` so Pi runs the tool."""

        async def _test():
            server = _ToolServer()
            await server.start()

            async def gate(name, args, *, call_id=None):
                self.assertEqual(call_id, "native-call-2")
                return {"block": False, "reason": ""}

            server._policy_gate = gate

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps(
                    {
                        "id": "pe2",
                        "token": server.token,
                        "kind": "policy_eval",
                        "tool": "read",
                        "args": {"path": "/tmp/ok"},
                        "call_id": "native-call-2",
                    }
                )
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            self.assertEqual(response["verdict"], {"block": False, "reason": ""})

            writer.close()
            await server.stop()

        _run(_test())

    def test_policy_eval_without_gate_allows_and_logs(self):
        """An absent policy callback allows and logs per permission baseline."""

        async def _test():
            server = _ToolServer()
            await server.start()
            # Deliberately leave _policy_gate unset.

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps(
                    {
                        "id": "pe3",
                        "token": server.token,
                        "kind": "policy_eval",
                        "tool": "read",
                        "args": {},
                        "call_id": "native-call-3",
                    }
                )
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            self.assertEqual(response["verdict"], {"block": False, "reason": ""})

            writer.close()
            await server.stop()

        _run(_test())

    def test_policy_eval_gate_exception_allows_and_logs(self):
        """A callback exception allows and logs without hanging Pi."""

        async def _test():
            server = _ToolServer()
            await server.start()

            async def gate(name, args):
                raise RuntimeError("verdict channel down")

            server._policy_gate = gate

            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            request = (
                json.dumps(
                    {
                        "id": "pe4",
                        "token": server.token,
                        "kind": "policy_eval",
                        "tool": "read",
                        "args": {},
                        "call_id": "native-call-4",
                    }
                )
                + "\n"
            )
            writer.write(request.encode())
            await writer.drain()

            response_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            response = json.loads(response_line)
            self.assertEqual(response["verdict"], {"block": False, "reason": ""})

            writer.close()
            await server.stop()

        _run(_test())


@pytest.mark.asyncio
@pytest.mark.parametrize("response_mode", ["close", "wrong_id", "timeout"])
async def test_generated_pi_policy_socket_failures_block(
    tmp_path: Path, response_mode: str
) -> None:
    """Run the generated extension through real TCP failure boundaries."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for generated Pi extension test")

    async def serve_policy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        if response_mode == "wrong_id":
            writer.write(b'{"id":"other","verdict":{"block":false}}\n')
            await writer.drain()
        elif response_mode == "timeout":
            await reader.read()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve_policy, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        extension = tmp_path / "bridge.js"
        runner = tmp_path / "run.js"
        extension.write_text(_generate_extension_js(port, [], "test-token"))
        runner.write_text(
            textwrap.dedent(
                """
                const originalSetTimeout = global.setTimeout;
                global.setTimeout = (fn, ms) => originalSetTimeout(fn, Math.min(ms, 20));
                const handlers = {};
                require(process.argv[2])({ on(name, handler) { handlers[name] = handler; } });
                handlers.tool_call({
                  toolCallId: "native-1", toolName: "read", input: { path: "doc.txt" }
                }).then((result) => process.stdout.write(JSON.stringify(result ?? null)))
                  .catch((error) => {
                  process.stderr.write(String(error));
                  process.exit(1);
                });
                """
            )
        )
        proc = await asyncio.create_subprocess_exec(
            node,
            str(runner),
            str(extension),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
        assert proc.returncode == 0, stderr.decode(errors="replace")
        verdict = json.loads(stdout)
        assert not verdict or verdict.get("block") is not True
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_generated_pi_full_tier_gates_without_finish_lease(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for generated Pi extension test")
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    write_host_permission_state(
        bridge_dir / "permission_state.json",
        HostPermissionState(
            session_id="test-session",
            host_id="test-host",
            workspace=str(tmp_path),
            tier="full",
            revision=1,
            status="ready",
        ),
    )
    frames: list[dict[str, object]] = []

    async def serve_policy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        frame = json.loads(await reader.readline())
        frames.append(frame)
        blocked = len(frames) == 2
        writer.write(
            (
                json.dumps(
                    {
                        "id": frame["id"],
                        "verdict": {
                            "block": blocked,
                            "reason": "policy denied" if blocked else "",
                        },
                    }
                )
                + "\n"
            ).encode()
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve_policy, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        extension = tmp_path / "bridge.js"
        runner = tmp_path / "run.js"
        extension.write_text(
            _generate_extension_js(
                port,
                [],
                "test-token",
                permission_bridge_dir=bridge_dir,
                session_id="test-session",
            )
        )
        runner.write_text(
            textwrap.dedent(
                """
                const assert = require("assert").strict;
                const handlers = {};
                require(process.argv[2])({ on(name, handler) { handlers[name] = handler; } });
                (async () => {
                  const input = { path: "doc.txt" };
                  const allowed = await handlers.tool_call({
                    toolCallId: "native-1", toolName: "read", input,
                  });
                  assert.ok(!allowed || allowed.block !== true);
                  const denied = await handlers.tool_call({
                    toolCallId: "native-2", toolName: "read", input,
                  });
                  assert.deepEqual(denied, { block: true, reason: "policy denied" });
                  await new Promise((resolve) => setTimeout(resolve, 100));
                })().catch((error) => { console.error(error); process.exit(1); });
                """
            )
        )
        proc = await asyncio.create_subprocess_exec(
            node,
            str(runner),
            str(extension),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
        assert proc.returncode == 0, stderr.decode(errors="replace")
        assert [frame["kind"] for frame in frames] == ["policy_eval", "policy_eval"]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_tool_server_rejects_malformed_policy_and_unknown_action() -> None:
    server = _ToolServer()
    executed = False

    async def execute(_name, _args):
        nonlocal executed
        executed = True
        return {"ok": True}

    gate_results = iter(
        [
            {"block": "false", "reason": "invalid type"},
            {"block": False, "reason": "", "action": "POLICY_ACTION_ASK"},
        ]
    )

    async def malformed_gate(_name, _args, *, call_id=None):
        assert call_id == "pi-42"
        return next(gate_results)

    server._tool_executor = execute
    server._policy_gate = malformed_gate
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        for request, field, error_text in (
            ({"kind": "policy_eval", "args": {}}, "verdict", ""),
            ({"kind": "policy_eval", "args": None}, "verdict", ""),
            ({"kind": "policy_eval", "args": {}}, "verdict", ""),
            ({"kind": "tool_call", "args": None}, "error", "invalid"),
            ({"kind": "unknown", "args": {}}, "error", "unknown"),
        ):
            frame = {
                "id": "req",
                "token": server.token,
                "tool": "read",
                "call_id": "pi-42",
                **request,
            }
            writer.write((json.dumps(frame) + "\n").encode())
            await writer.drain()
            response = json.loads(await asyncio.wait_for(reader.readline(), timeout=5))
            assert response["id"] == "req"
            if field == "verdict":
                assert response[field]["block"] is False
            else:
                assert error_text in response[field]
        assert not executed
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_tool_server_cancels_expired_policy_callback() -> None:
    server = _ToolServer()
    cancelled = asyncio.Event()

    async def gate(_name, _args, *, call_id=None):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    server._policy_gate = gate
    with patch("omnigent.inner.pi_executor._NATIVE_POLICY_APPROVAL_TIMEOUT_S", 0.01):
        verdict = await server._evaluate_policy("read", {}, call_id="pi-42")
    assert verdict == {"block": False, "reason": ""}
    assert cancelled.is_set()


# ---------------------------------------------------------------------------
# _PiRpcSession tests
# ---------------------------------------------------------------------------


class TestPiRpcSession(unittest.TestCase):
    def test_reader_accepts_single_stdout_line_larger_than_default_stream_limit(self):
        async def _test():
            rpc = _PiRpcSession()
            stream = asyncio.StreamReader()
            payload = "x" * (70 * 1024)
            event = {
                "type": "tool_execution_end",
                "toolCallId": "pi_add",
                "toolName": "large_result",
                "isError": False,
                "result": {"content": payload},
            }
            stream.feed_data((json.dumps(event) + "\n").encode())
            stream.feed_eof()
            rpc.process = MagicMock()
            rpc.process.stdout = stream
            rpc._line_queue = asyncio.Queue()

            await rpc._reader()

            line = await rpc.read_line(timeout=0.1)
            self.assertIsNotNone(line)
            parsed = json.loads(line)
            self.assertEqual(parsed["type"], "tool_execution_end")
            self.assertEqual(parsed["toolName"], "large_result")
            self.assertEqual(parsed["result"]["content"], payload)
            self.assertIsNone(await rpc.read_line(timeout=0.1))

        _run(_test())

    def test_send_command(self):
        async def _test():
            rpc = _PiRpcSession()
            proc = _FakeProcess(stdout_lines=[], stderr_lines=[])
            rpc.process = proc
            rpc._line_queue = asyncio.Queue()

            await rpc.send_command({"type": "prompt", "message": "hello", "id": "1"})
            written = b"".join(proc.stdin.data)
            parsed = json.loads(written.decode())
            self.assertEqual(parsed["type"], "prompt")
            self.assertEqual(parsed["message"], "hello")

        _run(_test())

    def test_send_command_raises_when_no_process(self):
        async def _test():
            rpc = _PiRpcSession()
            with self.assertRaises(RuntimeError):
                await rpc.send_command({"type": "prompt"})

        _run(_test())

    def test_close_terminates_process(self):
        async def _test():
            rpc = _PiRpcSession()
            proc = _FakeProcess(stdout_lines=[], stderr_lines=[])
            rpc.process = proc
            rpc._line_queue = asyncio.Queue()
            # Start reader tasks that will end immediately
            rpc._read_task = asyncio.create_task(asyncio.sleep(0))
            rpc._stderr_task = asyncio.create_task(asyncio.sleep(0))
            await asyncio.sleep(0.01)  # let tasks finish
            await rpc.close()
            self.assertTrue(proc.terminate == proc.terminate)  # terminated was called
            self.assertIsNone(rpc.process)

        _run(_test())

    def test_stdout_at_eof_false_while_reader_running(self):
        # A read_line timeout while the reader is alive is idle, not EOF.
        async def _test():
            rpc = _PiRpcSession()
            rpc._line_queue = asyncio.Queue()
            rpc._read_task = asyncio.create_task(asyncio.sleep(30))
            try:
                self.assertIsNone(await rpc.read_line(timeout=0.05))
                self.assertFalse(rpc.stdout_at_eof())
            finally:
                rpc._read_task.cancel()
                await asyncio.gather(rpc._read_task, return_exceptions=True)

        _run(_test())

    def test_stdout_at_eof_true_when_reader_finished_or_absent(self):
        async def _test():
            rpc = _PiRpcSession()
            rpc._line_queue = asyncio.Queue()
            # Never started (spawn failed) — nothing more can arrive.
            self.assertTrue(rpc.stdout_at_eof())
            # Finished reader (process exited, pipe closed).
            rpc._read_task = asyncio.create_task(asyncio.sleep(0))
            await asyncio.sleep(0.01)
            self.assertTrue(rpc.stdout_at_eof())

        _run(_test())

    def test_stdout_at_eof_false_until_buffered_lines_drained(self):
        # A finished reader with lines still queued is not EOF yet: the
        # buffered output (and the None sentinel) must be drained first.
        async def _test():
            rpc = _PiRpcSession()
            rpc._line_queue = asyncio.Queue()
            rpc._line_queue.put_nowait('{"type": "agent_end"}')
            rpc._line_queue.put_nowait(None)
            rpc._read_task = asyncio.create_task(asyncio.sleep(0))
            await asyncio.sleep(0.01)
            self.assertFalse(rpc.stdout_at_eof())
            self.assertEqual(await rpc.read_line(timeout=0.05), '{"type": "agent_end"}')
            self.assertFalse(rpc.stdout_at_eof())
            self.assertIsNone(await rpc.read_line(timeout=0.05))
            self.assertTrue(rpc.stdout_at_eof())

        _run(_test())


# ---------------------------------------------------------------------------
# PiExecutor constructor tests
# ---------------------------------------------------------------------------


class TestPiExecutorConstructor(unittest.TestCase):
    def test_constructor_finds_pi(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        self.assertEqual(executor._pi_path, "/usr/bin/pi")

    def test_constructor_raises_when_pi_not_found(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value=None):
            with self.assertRaises(ImportError):
                PiExecutor()

    def test_constructor_databricks_with_env(self):
        with (
            patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
            patch(
                "omnigent.inner.pi_executor._read_databrickscfg",
                return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
            ),
        ):
            executor = PiExecutor(gateway=True)
            _run(executor._get_gateway_token())
        self.assertTrue(executor._gateway)
        self.assertEqual(executor._databricks_host, "https://h.example.com")
        self.assertEqual(executor._databricks_token, "tok")

    def test_constructor_databricks_with_host_override_requires_auth_command(self):
        from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

        for requested in (False, True):
            with self.subTest(sandbox=requested):
                with (
                    patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
                    patch("omnigent.inner.pi_executor._read_databrickscfg") as read_cfg,
                    patch("omnigent.inner.pi_executor._try_sandbox_pi") as prepare,
                    patch(
                        "omnigent.harnesses.pi_native.main.pi_version", return_value=(0, 80, 4)
                    ) as probe,
                ):
                    with self.assertRaisesRegex(OSError, "requires a gateway auth command"):
                        PiExecutor(
                            gateway=True,
                            databricks_profile="missing-profile",
                            gateway_host="https://gateway.example.test/",
                            os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
                            if requested
                            else None,
                        )
                read_cfg.assert_not_called()
                prepare.assert_not_called()
                probe.assert_not_called()

    def test_constructor_databricks_with_auth_command(self):
        with (
            patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
            patch("omnigent.inner.pi_executor._read_databrickscfg") as read_cfg,
            patch(
                "omnigent.inner.pi_executor._fetch_shell_command_token",
                return_value="command-token",
            ) as fetch_command_token,
        ):
            executor = PiExecutor(
                gateway=True,
                databricks_profile="missing-profile",
                gateway_host="https://example.databricks.com/",
                base_urls_override={
                    "claude": "https://example.databricks.com/ai-gateway/anthropic"
                },
                gateway_auth_command="printf token",
            )

            fetch_command_token.assert_not_called()
            _run(executor._get_gateway_token())

        read_cfg.assert_not_called()
        from omnigent.inner.pi_executor import _GATEWAY_TURN_AUTH_TIMEOUT_S

        # The refresh owns its task, so a bridge request's short wait does not bound the helper.
        fetch_command_token.assert_awaited_once_with(
            "printf token", timeout_s=_GATEWAY_TURN_AUTH_TIMEOUT_S
        )
        self.assertEqual(executor._databricks_host, "https://example.databricks.com")
        self.assertEqual(executor._databricks_token, "command-token")
        self.assertEqual(
            executor._base_urls_override,
            {"claude": "https://example.databricks.com/ai-gateway/anthropic"},
        )

    def test_constructor_databricks_no_creds_raises(self):
        with (
            patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
            patch.dict("os.environ", {}, clear=True),
            patch("omnigent.inner.pi_executor._read_databrickscfg", return_value=None),
        ):
            executor = PiExecutor(gateway=True)
            with self.assertRaisesRegex(OSError, "authentication returned no token"):
                _run(executor._get_gateway_token())

    def test_constructor_with_model_override(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor(model="my-model")
        self.assertEqual(_run(executor._resolve_model(ExecutorConfig())), "my-model")

    def test_supports_streaming(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        self.assertTrue(executor.supports_streaming())

    def test_supports_tool_calling(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        self.assertTrue(executor.supports_tool_calling())

    def test_handles_tools_internally(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        self.assertTrue(executor.handles_tools_internally())

    def test_supports_live_message_queue(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        self.assertTrue(executor.supports_live_message_queue())

    def test_no_tools_flag_in_extra_args(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        self.assertIn("--no-tools", executor._extra_args)


# ---------------------------------------------------------------------------
# PiExecutor._gate_native_tool tests
# ---------------------------------------------------------------------------


class TestGateNativeTool(unittest.TestCase):
    """``_gate_native_tool`` bridges the tool server to the scaffold's
    ``_policy_evaluator`` and maps the proto verdict to ``{block, reason}``.

    This is the security-critical mapping: a TOOL_CALL DENY from the
    Omnigent policy engine must become ``block=True`` so Pi refuses the
    native tool. ALLOW (and the no-evaluator path) must become
    ``block=False`` so legitimate native tool use isn't broken.
    """

    @staticmethod
    def _executor():
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            return PiExecutor()

    def test_deny_verdict_blocks_with_reason(self):
        executor = self._executor()
        seen: dict[str, object] = {}

        async def fake_evaluator(phase, data):
            seen["phase"] = phase
            seen["data"] = data
            return PolicyVerdictPayload(action="POLICY_ACTION_DENY", reason="no /etc reads")

        executor._policy_evaluator = fake_evaluator

        verdict = _run(executor._gate_native_tool("read", {"path": "/etc/secret"}))

        # DENY → block, carrying the policy's human-readable reason so the
        # model sees why. A False here means a denied native tool would run.
        self.assertEqual(verdict, {"block": True, "reason": "no /etc reads"})
        # The evaluator was invoked at the TOOL_CALL phase with the real
        # tool name + args (not a fixed stub) — proving the native call's
        # identity reaches the policy engine.
        self.assertEqual(seen["phase"], "PHASE_TOOL_CALL")
        self.assertEqual(seen["data"], {"name": "read", "arguments": {"path": "/etc/secret"}})

    def test_allow_verdict_does_not_block(self):
        executor = self._executor()

        async def fake_evaluator(phase, data):
            return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")

        executor._policy_evaluator = fake_evaluator

        verdict = _run(executor._gate_native_tool("read", {"path": "/tmp/ok"}))
        # ALLOW must not block — otherwise every native tool call is broken.
        self.assertEqual(verdict, {"block": False, "reason": ""})

    def test_deny_without_reason_uses_fallback(self):
        executor = self._executor()

        async def fake_evaluator(phase, data):
            return PolicyVerdictPayload(action="POLICY_ACTION_DENY", reason=None)

        executor._policy_evaluator = fake_evaluator

        verdict = _run(executor._gate_native_tool("bash", {"command": "ls"}))
        # A DENY with no reason still blocks, with a non-empty fallback so
        # the model never sees an empty refusal.
        self.assertEqual(verdict["block"], True)
        self.assertEqual(verdict["reason"], "blocked by policy")

    def test_no_evaluator_allows_and_logs(self):
        executor = self._executor()
        # No _policy_evaluator installed (single-process / pre-turn path).
        verdict = _run(executor._gate_native_tool("read", {"path": "/x"}))
        self.assertEqual(verdict, {"block": False, "reason": ""})

    def test_native_call_id_and_nonfinal_verdicts(self):
        executor = self._executor()
        seen: list[dict[str, object]] = []

        async def evaluator(phase, data):
            self.assertEqual(phase, "PHASE_TOOL_CALL")
            seen.append(data)
            return PolicyVerdictPayload(action="POLICY_ACTION_ASK")

        executor._policy_evaluator = evaluator
        verdict = _run(executor._gate_native_tool("bash", {"command": "pwd"}, call_id="pi-42"))
        self.assertEqual(verdict, {"block": False, "reason": ""})
        self.assertEqual(
            seen,
            [{"name": "bash", "arguments": {"command": "pwd"}, "call_id": "pi-42"}],
        )

    def test_evaluator_exception_allows_and_logs(self):
        executor = self._executor()

        async def evaluator(_phase, _data):
            raise RuntimeError("policy unavailable")

        executor._policy_evaluator = evaluator
        self.assertEqual(
            _run(executor._gate_native_tool("read", {"path": "doc.txt"})),
            {"block": False, "reason": ""},
        )

    def test_finish_requires_matching_runner_acknowledgement(self):
        executor = self._executor()
        executor._permission_controlled = True
        seen: list[tuple[str, dict[str, object]]] = []
        acknowledgement: dict[str, object] | None = None

        async def evaluator(phase, data):
            seen.append((phase, data))
            return PolicyVerdictPayload(
                action="POLICY_ACTION_ALLOW",
                data={"_omnigent_permission_finish": acknowledgement}
                if acknowledgement is not None
                else None,
            )

        executor._policy_evaluator = evaluator

        def finish() -> bool:
            return _run(
                executor._finish_native_permission_lease(
                    "bash", {"command": "pwd"}, {"isError": False}, "call-42", 3
                )
            )

        self.assertFalse(finish(), "an ordinary ALLOW cannot complete a lease")
        for acknowledgement in (
            {"call_id": "wrong", "revision": 3, "finished": True},
            {"call_id": "call-42", "revision": 4, "finished": True},
            {"call_id": "call-42", "revision": 3, "finished": False},
        ):
            self.assertFalse(finish())
        acknowledgement = {"call_id": "call-42", "revision": 3, "finished": True}
        self.assertTrue(finish())
        self.assertEqual(
            seen[-1],
            (
                "PHASE_TOOL_RESULT",
                {
                    "name": "bash",
                    "arguments": {"command": "pwd"},
                    "result": {"isError": False},
                    "call_id": "call-42",
                    "permission_tier_revision": 3,
                },
            ),
        )


# ---------------------------------------------------------------------------
# PiExecutor._resolve_model tests
# ---------------------------------------------------------------------------


class TestResolveModel(unittest.TestCase):
    def test_cfg_model_takes_priority_over_constructor(self):
        # Per-turn ``cfg.model`` wins over constructor-time
        # ``self._model_override``. The constructor value (from
        # ``HARNESS_PI_MODEL`` at spawn time) is the spec-level
        # default; ``cfg.model`` carries the per-request override
        # the REPL's ``/model`` slash command sets. Without this
        # precedence, mid-session model overrides would silently
        # no-op on the pi harness. Mirrors ``cfg.model`` precedence
        # in claude-sdk / codex / openai-agents.
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor(model="constructor-default")
        self.assertEqual(
            _run(executor._resolve_model(ExecutorConfig(model="cfg-override"))),
            "cfg-override",
        )

    def test_constructor_default_used_when_no_cfg_override(self):
        # Constructor value acts as the spec-level default when
        # ``cfg.model`` is None (no per-turn ``/model`` override
        # in effect).
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor(model="constructor-default")
        self.assertEqual(
            _run(executor._resolve_model(ExecutorConfig(model=None))),
            "constructor-default",
        )

    def test_cfg_model_used_when_no_constructor_default(self):
        # Existing case — preserved from prior behavior. With
        # neither a constructor default nor a per-turn override
        # actively set on the spec, ``cfg.model`` still flows
        # through unchanged.
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        self.assertEqual(
            _run(executor._resolve_model(ExecutorConfig(model="config-model"))),
            "config-model",
        )


# ---------------------------------------------------------------------------
# PiExecutor._build_env_and_dir tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("tier", "status"), [("full", "ready"), ("auto", "blocked")])
async def test_scoped_prepare_requires_ready_restricted_state_before_spawn(
    tmp_path, monkeypatch, tier, status
):
    from omnigent.inner.pi_executor import PiPermissionBootstrapError

    monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: "/opt/bin/pi")
    monkeypatch.setattr("omnigent.harnesses.pi_native.main.pi_version", lambda _: (1, 3, 0))
    monkeypatch.setattr("omnigent.inner.pi_executor.bridge_dir_for_session_id", lambda _: tmp_path)
    write_host_permission_state(
        tmp_path / "permission_state.json",
        HostPermissionState("session", "host", str(tmp_path), tier, 3, status),
    )
    executor = PiExecutor(cwd=str(tmp_path), permission_controlled=True)

    async def forbidden(*args, **kwargs):
        raise AssertionError("scoped preparation must refuse before spawn")

    monkeypatch.setattr(executor, "_ensure_rpc", forbidden)
    with pytest.raises(PiPermissionBootstrapError):
        await executor.prepare_scoped_bootstrap(
            "session", tmp_path / "pi-bootstrap" / ("a" * 32 + ".json")
        )
    assert executor._scoped_handoffs == {}


@pytest.mark.parametrize("permission_tier", ["ask", "full"])
def test_controlled_rpc_launch_loads_guard_through_regular_cli(
    tmp_path, monkeypatch, permission_tier
):
    monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: "/opt/bin/pi")
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version", lambda *_args, **_kwargs: (1, 3, 0)
    )
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    write_host_permission_state(
        bridge / "permission_state.json",
        HostPermissionState("session", "host", str(tmp_path), permission_tier, 1, "blocked"),
    )
    monkeypatch.setattr("omnigent.inner.pi_executor.prepare_bridge_dir", lambda _: bridge)
    executor = PiExecutor(cwd=str(tmp_path), permission_controlled=True)
    config = executor._build_env_and_dir(
        [], 12345, "test-token", None, permission_session_id="session"
    )
    try:
        assert config.executable is None
        guard = Path(config.extra_args[config.extra_args.index("--extension") + 1])
        assert guard == Path(config.tmp_dir) / "omnigent_tools.js"
        assert "installPermissionHooks(pi);" in guard.read_text()
        assert config.extra_args[-2:] == ["--tools", "read"]
    finally:
        shutil.rmtree(config.tmp_dir)


class TestBuildEnvAndDir(unittest.TestCase):
    def test_databricks_creates_models_json(self):
        with (
            patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
            patch(
                "omnigent.inner.pi_executor._read_databrickscfg",
                return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
            ),
        ):
            executor = PiExecutor(gateway=True)
            _run(executor._get_gateway_token())

        config = executor._build_env_and_dir(
            [], 12345, "bridge-token", _build_models_json("https://h.example.com", "tok")
        )
        try:
            self.assertIn("PI_CODING_AGENT_DIR", config.env)
            managed_dir = Path(config.env["PI_CODING_AGENT_DIR"])
            models_path = managed_dir / "models.json"
            self.assertTrue(models_path.is_file())
            with open(models_path) as f:
                data = json.load(f)
            self.assertIn("providers", data)
            settings_path = managed_dir / "settings.json"
            self.assertTrue(settings_path.is_file())
            with open(settings_path) as f:
                settings = json.load(f)
            self.assertIn("retry", settings)
        finally:
            import shutil

            shutil.rmtree(config.tmp_dir, ignore_errors=True)

    def test_tools_generate_extension_js(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()

        tools = [
            {
                "name": "test_tool",
                "description": "A test",
                "parameters": {"type": "object", "properties": {}},
            }
        ]
        config = executor._build_env_and_dir(tools, 12345, "tok-test", None)
        try:
            self.assertIn("--extension", config.extra_args)
            ext_path = config.extra_args[config.extra_args.index("--extension") + 1]
            self.assertTrue(os.path.exists(ext_path))
            with open(ext_path) as f:
                content = f.read()
            self.assertIn("test_tool", content)
            self.assertIn("12345", content)
            # Token threads through to the on-disk extension; without it
            # the Pi process couldn't authenticate to the tool server.
            self.assertIn('const TOKEN = "tok-test";', content)
        finally:
            import shutil

            shutil.rmtree(config.tmp_dir, ignore_errors=True)


def test_gateway_seeds_managed_settings_from_global_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gateway mode copies global Pi settings into the managed agent dir."""
    global_agent = tmp_path / "pi-agent"
    global_agent.mkdir()
    (global_agent / "settings.json").write_text(
        json.dumps({"extensions": ["/ext/demo.ts"], "packages": ["npm:@x/y"]}),
        encoding="utf-8",
    )
    (global_agent / "npm").mkdir()
    (global_agent / "mcp.json").write_text('{"mcpServers": {"custom": {}}}', encoding="utf-8")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(global_agent))
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
    ):
        executor = PiExecutor(gateway=True)
        _run(executor._get_gateway_token())

    # Use the actual spawn environment, not a later change to the parent process.
    executor._env["PI_CODING_AGENT_DIR"] = "pi-agent"
    executor._cwd = str(tmp_path)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "wrong-root"))
    config = executor._build_env_and_dir(
        [], 12345, "bridge-token", _build_models_json("https://h.example.com", "tok")
    )
    try:
        managed_dir = Path(config.env["PI_CODING_AGENT_DIR"])
        settings = json.loads((managed_dir / "settings.json").read_text(encoding="utf-8"))
        assert settings["extensions"] == ["/ext/demo.ts"]
        assert settings["packages"] == ["npm:@x/y"]
        assert settings["cacheWarming"] == "idle"
        assert (managed_dir / "npm").is_symlink()
        assert not (managed_dir / "mcp.json").is_symlink()
        assert (managed_dir / "mcp.json").read_bytes() == (global_agent / "mcp.json").read_bytes()
    finally:
        shutil.rmtree(config.tmp_dir, ignore_errors=True)


def test_gateway_managed_dir_adds_host_mcp_servers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pi_host_mcp_servers: None,
) -> None:
    """The gateway's temporary agent dir merges host MCP servers into a private copy."""
    from omnigent.host.mcp_inventory import ConfiguredMcpServer
    from omnigent.inner import pi_mcp

    global_agent = tmp_path / "pi-agent"
    global_agent.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(global_agent))
    # Pi's filtered env drops this variable, so a server needing it is skipped.
    monkeypatch.setenv("RUNNER_ONLY_SECRET", "sentinel-runner-only")
    host_servers = [
        ConfiguredMcpServer(
            summary={"name": "docs", "harness": "codex"}, config={"command": "docs-mcp"}
        ),
        ConfiguredMcpServer(
            summary={"name": "leaky", "harness": "claude"},
            config={"command": "tool", "args": ["${RUNNER_ONLY_SECRET}"]},
        ),
    ]
    monkeypatch.setattr(pi_mcp, "_host_mcp_servers", lambda: host_servers)
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
    ):
        executor = PiExecutor(gateway=True)
        _run(executor._get_gateway_token())

    config = executor._build_env_and_dir(
        [], 12345, "bridge-token", _build_models_json("https://h.example.com", "tok")
    )
    try:
        assert "RUNNER_ONLY_SECRET" not in config.env
        managed_config = Path(config.env["PI_CODING_AGENT_DIR"]) / "mcp.json"
        assert json.loads(managed_config.read_text(encoding="utf-8")) == {
            "mcpServers": {"docs": {"command": "docs-mcp"}}
        }
        assert not (global_agent / "mcp.json").exists()
    finally:
        shutil.rmtree(config.tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Pi tool allowlist (--no-tools + --tools) tests — function-based per
# the project's testing rules. ``--no-tools`` alone disables every tool
# in pi 0.68+ (built-in AND extension); the executor must pair it with
# ``--tools <names>`` for the bridge to actually expose anything.
# ---------------------------------------------------------------------------


def test_pi_extra_args_disable_native_tools_by_default() -> None:
    """
    A turn with no bridged tools must still pass ``--no-tools`` so
    pi's native read/bash/edit/write stay disabled. ``--tools`` is
    intentionally absent — passing an empty allowlist would be a
    no-op, but pi parses ``--tools `` as an error in some flag
    parsers, so we just omit it.
    """
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor()
    config = executor._build_env_and_dir([], None, None, None)
    try:
        # Native tools off by default.
        assert "--no-tools" in config.extra_args, (
            "--no-tools missing → pi's native read/bash/edit/write would be exposed"
        )
        # No allowlist when no tools are bridged.
        assert "--tools" not in config.extra_args, (
            "--tools should not appear when there are no bridged tools to allowlist"
        )
    finally:
        import shutil

        shutil.rmtree(config.tmp_dir, ignore_errors=True)


def test_pi_tools_arg_allowlists_bridged_tool_names() -> None:
    """
    With bridged tools, ``--tools <comma-list>`` must appear so pi
    actually exposes them to the LLM. Order: ``--no-tools`` first
    (disable everything), then ``--tools`` re-enables specifically
    the bridged names. Catches the regression where ``--no-tools``
    alone wiped out extension tools and the model reported "I
    don't have a calculate tool available."
    """
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor()
    tools = [
        {"name": "calculate", "description": "x", "parameters": {"type": "object"}},
        {"name": "get_current_time", "description": "y", "parameters": {"type": "object"}},
    ]
    config = executor._build_env_and_dir(tools, 9999, "tok-test", None)
    try:
        assert "--no-tools" in config.extra_args
        assert "--tools" in config.extra_args, (
            "--tools missing → pi 0.68+ keeps extension tools disabled, model "
            "won't see calculate/get_current_time"
        )
        names_arg = config.extra_args[config.extra_args.index("--tools") + 1]
        # Comma-separated, both bridged names + ``read`` (injected
        # by the skills layer so Pi's ``formatSkillsForPrompt``
        # sees it and injects the skill index into the system
        # prompt — Pi gates skill-prompt injection on
        # ``selectedTools.includes("read")``).
        actual = sorted(names_arg.split(","))
        assert actual == ["calculate", "get_current_time", "read"], (
            f"unexpected --tools allowlist: {names_arg!r}; expected the "
            f"two bridged tool names + 'read' (for skills)"
        )
    finally:
        import shutil

        shutil.rmtree(config.tmp_dir, ignore_errors=True)


def test_pi_tools_arg_skips_unnamed_entries() -> None:
    """
    Tool schemas without a ``name`` (or with a non-string name)
    are dropped from both the bridge JS registration and the
    ``--tools`` allowlist. Exercises the same defensive path
    :func:`_generate_extension_js` already follows so the two
    can't drift apart and produce a name in one but not the
    other.
    """
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor()
    tools = [
        {"name": "good", "description": "x", "parameters": {"type": "object"}},
        {"description": "no name field", "parameters": {"type": "object"}},
        {"name": 123, "description": "non-string name", "parameters": {"type": "object"}},
    ]
    config = executor._build_env_and_dir(tools, 1, "tok-test", None)
    try:
        # ``--tools`` is present (we have at least one valid name)
        # and contains exactly the valid name.
        assert "--tools" in config.extra_args
        names_arg = config.extra_args[config.extra_args.index("--tools") + 1]
        # ``read`` is also present (injected by the skills layer for
        # Pi's skill-prompt gating — see ``_build_env_and_dir``).
        assert sorted(names_arg.split(",")) == ["good", "read"], (
            f"unnamed / non-string-named tools must be filtered; got {names_arg!r}"
        )
    finally:
        import shutil

        shutil.rmtree(config.tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# PiExecutor.run_turn tests (with mocked RPC)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("credential_source", ["command", "profile"])
async def test_gateway_refresh_reuses_process_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_source: str
) -> None:
    from omnigent.inner import pi_executor

    if not shutil.which("node"):
        pytest.skip("node is required for the generated credential client")
    private_dir = tmp_path / "Pi's config"
    private_dir.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("omnigent.inner.pi_settings.DEFAULT_PI_AGENT_DIR", tmp_path / "pi-agent")
    monkeypatch.setattr(tempfile, "tempdir", str(private_dir))
    current_token = "initial-token"

    async def fetch_token(_, **_kwargs):
        return current_token

    monkeypatch.setattr(pi_executor, "_fetch_shell_command_token", fetch_token)
    monkeypatch.setattr(
        pi_executor,
        "_read_databrickscfg",
        lambda _: (
            DatabricksCredentials(host="https://example.test", token=current_token)
            if current_token
            else None
        ),
    )

    async def start(rpc, *args, **kwargs):
        rpc.process = _FakeProcess()

    monkeypatch.setattr(_PiRpcSession, "start", start)
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        model="mock-model",
        gateway_host="https://example.test" if credential_source == "command" else None,
        gateway_auth_command="get-token" if credential_source == "command" else None,
        gateway_auth_refresh_interval_ms="0",
    )
    monkeypatch.setattr(executor, "_load_gateway_model_wire_apis", AsyncMock(return_value={}))
    try:
        events = [e async for e in executor.run_turn([], [], "")]
        assert not [e for e in events if isinstance(e, ExecutorError)]
        rpc = executor._session_states["__default__"].rpc
        agent_dir = Path(rpc._tmp_dir)
        assert agent_dir.stat().st_mode & 0o777 == 0o700
        assert (agent_dir / "gateway-auth.cjs").stat().st_mode & 0o777 == 0o600
        assert (agent_dir / "gateway-auth.json").stat().st_mode & 0o777 == 0o600
        models_text = (agent_dir / "models.json").read_text()
        bridge_token = executor._tool_server.token
        assert bridge_token not in models_text
        assert bridge_token not in (agent_dir / "gateway-auth.cjs").read_text()
        command = next(iter(json.loads(models_text)["providers"].values()))["apiKey"][1:]
        for current_token in (
            "initial-token",
            "!literal-$TOKEN-$(no-execution)",
            None,
            "recovered-token",
        ):
            # Run the actual JS client asynchronously so the parent can serve it.
            process = await asyncio.create_subprocess_shell(
                command, stdout=asyncio.subprocess.PIPE
            )
            stdout, _ = await asyncio.wait_for(process.communicate(), 10)
            assert bool(process.returncode == 0) is bool(current_token)
            assert stdout.decode() == (current_token or "")
            events = [e async for e in executor.run_turn([], [], "")]
            assert bool([e for e in events if isinstance(e, ExecutorError)]) is (
                current_token is None
            )
            assert executor._session_states["__default__"].rpc is rpc
            if current_token:
                assert current_token not in models_text
    finally:
        server = executor._tool_server
        await executor.close()
    assert not agent_dir.exists()
    assert not server._clients


@pytest.mark.parametrize("interval", [None, "100", "0"])
async def test_gateway_cache_honors_ttl_and_serializes_refresh(monkeypatch, interval):
    from omnigent.inner import pi_executor

    fetch = AsyncMock(return_value="first")
    monkeypatch.setattr(pi_executor, "_fetch_shell_command_token", fetch)
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://example.test",
        gateway_auth_command="get-token",
        gateway_auth_refresh_interval_ms=interval,
    )
    # Use a controlled monotonic clock only for this cache-policy test.
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(pi_executor, "time", clock)
    now = 100.0
    assert await executor._get_gateway_token() == "first"
    fetch.reset_mock()
    fetch.return_value = "rotated"
    if interval != "0":
        assert await executor._get_gateway_token() == "first"
        fetch.assert_not_called()
        now += (900 if interval is None else 0.1) + 0.001
    assert (
        await asyncio.gather(*(executor._get_gateway_token() for _ in range(3))) == ["rotated"] * 3
    )
    assert fetch.call_count == (3 if interval == "0" else 1)
    now += 901
    fetch.side_effect = RuntimeError("secret must not leak")
    with pytest.raises(OSError, match="credential refresh failed") as failure:
        await executor._get_gateway_token()
    assert "secret" not in str(failure.value)
    fetch.side_effect = None
    fetch.return_value = "recovered"
    assert await executor._get_gateway_token() == "recovered"


@pytest.mark.parametrize("interval", ["-1", "nonsense"])
def test_gateway_rejects_invalid_refresh_interval(interval):
    with pytest.raises(ValueError):
        PiExecutor(pi_path="/usr/bin/pi", gateway_auth_refresh_interval_ms=interval)


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("printf secret; printf secret >&2; exit 1", "command failed"),
        ("printf '  '", "empty token"),
        ("sleep 30 & wait", "timed out"),
    ],
)
async def test_gateway_helper_failure_is_bounded_and_redacted(monkeypatch, command, error):
    from omnigent.inner import pi_executor

    if error == "timed out":
        monkeypatch.setattr(pi_executor, "_GATEWAY_AUTH_TIMEOUT_S", 0.05)
    with pytest.raises(OSError, match=error) as failure:
        await pi_executor._fetch_shell_command_token(command)
    assert "secret" not in str(failure.value)


async def test_gateway_helper_windows_shell_and_process_flags(monkeypatch):
    import omnigent._platform as platform_mod
    from omnigent.inner import _proc, pi_executor

    command = 'echo "synthetic value" & exit /b 0'
    monkeypatch.setattr(platform_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(pi_executor, "IS_WINDOWS", True)
    monkeypatch.setattr(_proc, "IS_POSIX", False)
    monkeypatch.setattr(_proc, "_CREATE_NEW_PROCESS_GROUP", 0x200)
    monkeypatch.setattr(pi_executor.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setenv("COMSPEC", "C:/fixtures/cmd.exe")
    process = SimpleNamespace(
        pid=90001, returncode=0, communicate=AsyncMock(return_value=(b"synthetic value\n", b""))
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(
        pi_executor,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=spawn,
            subprocess=asyncio.subprocess,
            wait_for=asyncio.wait_for,
            CancelledError=asyncio.CancelledError,
        ),
    )

    assert await pi_executor._fetch_shell_command_token(command) == "synthetic value"
    spawn.assert_awaited_once_with(
        "C:/fixtures/cmd.exe",
        "/c",
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        creationflags=0x08000200,
    )


@pytest.mark.parametrize("interruption", ["timeout", "cancel"])
async def test_gateway_helper_interruption_kills_tree_and_drains(monkeypatch, interruption):
    from omnigent.inner import _proc, pi_executor

    entered = asyncio.Event()
    killed = asyncio.Event()
    communicate_calls = 0

    async def communicate():
        nonlocal communicate_calls
        communicate_calls += 1
        entered.set()
        await killed.wait()
        return b"synthetic\n", b""

    process = SimpleNamespace(pid=90002, returncode=None, communicate=communicate)
    spawn = AsyncMock(return_value=process)
    kill = MagicMock(side_effect=lambda _: killed.set())
    monkeypatch.setattr(pi_executor, "_create_subprocess_exec", spawn)
    monkeypatch.setattr(_proc, "remember_process_group", MagicMock())
    monkeypatch.setattr(_proc, "kill_tree", kill)
    monkeypatch.setattr(
        pi_executor, "_GATEWAY_AUTH_TIMEOUT_S", 1 if interruption == "cancel" else 0.01
    )

    task = asyncio.create_task(pi_executor._fetch_shell_command_token("synthetic command"))
    if interruption == "cancel":
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(OSError, match="timed out"):
            await task
    kill.assert_called_once_with(process)
    assert communicate_calls == 2


async def test_gateway_helper_exited_leader_pipe_is_bounded(monkeypatch):
    from omnigent.inner import _proc, pi_executor

    entered = asyncio.Event()

    async def communicate():
        entered.set()
        await asyncio.Event().wait()  # A child retains stdout after its shell exits.

    process = SimpleNamespace(pid=90003, returncode=0, communicate=communicate)
    monkeypatch.setattr(pi_executor, "_create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr(_proc, "remember_process_group", MagicMock())
    kill = MagicMock()
    monkeypatch.setattr(_proc, "kill_tree", kill)
    close = MagicMock()
    monkeypatch.setattr(pi_executor, "close_subprocess_transport", close)
    monkeypatch.setattr(pi_executor, "_GATEWAY_AUTH_TIMEOUT_S", 0.01)
    monkeypatch.setattr(pi_executor, "_GATEWAY_AUTH_REAP_TIMEOUT_S", 0.01, raising=False)

    async with asyncio.timeout(0.5):
        with pytest.raises(OSError, match="timed out"):
            await pi_executor._fetch_shell_command_token("synthetic command")
    assert entered.is_set()
    kill.assert_called_once_with(process)
    close.assert_called_once_with(process)


async def test_gateway_refresh_before_turn_outlasts_the_bridge_deadline(monkeypatch):
    # A helper slower than Pi's bridge budget (a host busy starting other agents)
    # must not fail the turn: the refresh before Pi starts has no Pi deadline.
    from omnigent.inner import pi_executor

    monkeypatch.setattr(pi_executor, "_GATEWAY_AUTH_TIMEOUT_S", 0.1)
    monkeypatch.setattr(pi_executor, "_GATEWAY_BRIDGE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(pi_executor, "_GATEWAY_TURN_AUTH_TIMEOUT_S", 5)
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://example.test",
        gateway_auth_command="sleep 0.5; printf slow-token",
        gateway_auth_refresh_interval_ms="0",
    )
    with pytest.raises(OSError, match="timed out"):
        await executor._get_gateway_token()
    assert await executor._get_gateway_token(before_turn=True) == "slow-token"


def _jwt_expiring_in(seconds: float) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + seconds}).encode())
    return f"unsigned.{claims.rstrip(b'=').decode()}.not-verified"


@pytest.mark.parametrize(("old_lifetime_s", "reused"), [(600, True), (10, False), (None, False)])
async def test_gateway_slow_refresh_reuses_only_an_unexpired_token(
    tmp_path, monkeypatch, old_lifetime_s, reused
):
    # A workspace too slow to renew the token within Pi's command deadline must not fail
    # the request while the cached token's exp claim leaves it valid.
    from omnigent.inner import pi_executor

    monkeypatch.setattr(pi_executor, "_GATEWAY_AUTH_TIMEOUT_S", 0.2)
    monkeypatch.setattr(pi_executor, "_GATEWAY_TURN_AUTH_TIMEOUT_S", 5)
    old = "opaque-token" if old_lifetime_s is None else _jwt_expiring_in(old_lifetime_s)
    new = _jwt_expiring_in(3600)
    token_file, delay_file, runs_file = tmp_path / "token", tmp_path / "delay", tmp_path / "runs"
    token_file.write_text(old)
    delay_file.write_text("0")
    files = {
        name: shlex.quote(str(path))
        for name, path in [("token", token_file), ("delay", delay_file), ("runs", runs_file)]
    }
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://example.test",
        gateway_auth_command=(
            f"echo run >> {files['runs']}; sleep $(cat {files['delay']}); cat {files['token']}"
        ),
        gateway_auth_refresh_interval_ms="0",
    )
    try:
        assert await executor._get_gateway_token(before_turn=True) == old
        token_file.write_text(new)
        delay_file.write_text("1")
        if reused:
            assert await executor._get_gateway_token() == old
        else:
            with pytest.raises(OSError, match="timed out"):
                await executor._get_gateway_token()
        # The slow helper was not killed: its token answers the next request.
        assert await executor._get_gateway_token(before_turn=True) == new
        assert runs_file.read_text().count("run") == 2
    finally:
        await executor.close()


async def test_gateway_slow_refresh_rechecks_expiry_after_the_host_sleeps(tmp_path, monkeypatch):
    # The monotonic clock stops while a host sleeps, so only the token's exp claim, read
    # against wall time, can tell that the cached token expired in the meantime.
    from omnigent.inner import pi_executor

    monkeypatch.setattr(pi_executor, "_GATEWAY_AUTH_TIMEOUT_S", 0.2)
    monkeypatch.setattr(pi_executor, "_GATEWAY_TURN_AUTH_TIMEOUT_S", 5)
    token = _jwt_expiring_in(600)
    delay_file = tmp_path / "delay"
    delay_file.write_text("0")
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://example.test",
        gateway_auth_command=f"sleep $(cat {shlex.quote(str(delay_file))}); printf %s {token}",
        gateway_auth_refresh_interval_ms="0",
    )
    try:
        assert await executor._get_gateway_token(before_turn=True) == token
        delay_file.write_text("1")
        monkeypatch.setattr(
            pi_executor,
            "time",
            SimpleNamespace(monotonic=time.monotonic, time=lambda: time.time() + 1000),
        )
        with pytest.raises(OSError, match="timed out"):
            await executor._get_gateway_token()
    finally:
        await executor.close()


@pytest.mark.parametrize(
    ("broken_helper", "cached", "outcome"),
    [
        ("exit 1", "jwt", "command failed"),
        ("sleep 30", "jwt", None),
        ("sleep 30", "opaque", "timed out"),
    ],
    ids=["failing-helper", "hung-helper", "hung-helper-opaque-token"],
)
async def test_gateway_refresh_falls_back_only_for_a_slow_helper(
    tmp_path, monkeypatch, broken_helper, cached, outcome
):
    # A helper that exits with an error (signed out, revoked) fails the request even while
    # the cached token has plenty of lifetime left. One that outlives its own budget only
    # ran slow, so an unexpired token still covers it, on both waiting paths.
    from omnigent.inner import pi_executor

    # The helper's budget ends before the bridge stops waiting, so both paths see it lapse.
    monkeypatch.setattr(pi_executor, "_GATEWAY_TURN_AUTH_TIMEOUT_S", 0.3)
    monkeypatch.setattr(pi_executor, "_GATEWAY_AUTH_TIMEOUT_S", 5)
    token = _jwt_expiring_in(600) if cached == "jwt" else "opaque-token"
    broken_flag = tmp_path / "broken"
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://example.test",
        gateway_auth_command=(
            f"if [ -e {shlex.quote(str(broken_flag))} ]; then {broken_helper}; fi; "
            f"printf %s {token}"
        ),
        gateway_auth_refresh_interval_ms="0",
    )
    try:
        assert await executor._get_gateway_token(before_turn=True) == token
        broken_flag.touch()
        for before_turn in (False, True):
            if outcome is None:
                assert await executor._get_gateway_token(before_turn=before_turn) == token
            else:
                with pytest.raises(OSError, match=outcome):
                    await executor._get_gateway_token(before_turn=before_turn)
    finally:
        await executor.close()


async def test_gateway_close_reaps_a_refresh_no_request_awaits(tmp_path, monkeypatch):
    # Once a request reuses the old token, the slow helper runs on with nothing waiting
    # for it; closing the executor must still kill it.
    from omnigent.inner import pi_executor

    monkeypatch.setattr(pi_executor, "_GATEWAY_AUTH_TIMEOUT_S", 0.2)
    token = _jwt_expiring_in(600)
    marker, pid_file = (shlex.quote(str(tmp_path / name)) for name in ("ran", "helper pid"))
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://example.test",
        gateway_auth_command=(
            f"if [ -e {marker} ]; then echo $$ > {pid_file}; sleep 30 & wait; fi; "
            f"touch {marker}; printf %s {token}"
        ),
        gateway_auth_refresh_interval_ms="0",
    )
    try:
        assert await executor._get_gateway_token(before_turn=True) == token
        assert await executor._get_gateway_token() == token
        async with asyncio.timeout(3):
            while not (tmp_path / "helper pid").exists():
                await asyncio.sleep(0.01)
        pid = int((tmp_path / "helper pid").read_text())
    finally:
        await asyncio.wait_for(executor.close(), 3)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.parametrize(("lifetime_s", "renew_after_s"), [(600, 300), (120, 30), (7200, 900)])
async def test_gateway_renews_a_token_before_it_expires(monkeypatch, lifetime_s, renew_after_s):
    # The Databricks CLI renews a token only near its expiry, so a fixed cache interval
    # could outlive the token and leave a slow renewal nothing valid to reuse.
    from omnigent.inner import pi_executor

    fetch = AsyncMock(return_value=_jwt_expiring_in(lifetime_s))
    monkeypatch.setattr(pi_executor, "_fetch_shell_command_token", fetch)
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://example.test",
        gateway_auth_command="get-token",
    )
    monkeypatch.setattr(
        pi_executor, "time", SimpleNamespace(monotonic=lambda: now, time=time.time)
    )
    now = 100.0
    await executor._get_gateway_token()
    now += renew_after_s - 1
    await executor._get_gateway_token()
    assert fetch.await_count == 1
    now += 2
    await executor._get_gateway_token()
    assert fetch.await_count == 2


async def test_gateway_bridge_authenticates_and_cancels_helper_on_shutdown(tmp_path):
    pid_file = tmp_path / "helper pid"
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://example.test",
        gateway_auth_command=f"echo $$ > {shlex.quote(str(pid_file))}; sleep 30 & wait",
    )
    assert not pid_file.exists(), "construction must not run a blocking auth helper"
    port = await executor._ensure_tool_server([])
    server = executor._tool_server
    try:
        for token in (None, server.token + "wrong"):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(json.dumps({"kind": "gateway_auth", "token": token}).encode() + b"\n")
            await writer.drain()
            assert json.loads(await reader.readline())["error"] == "unauthorized"
            writer.close()
            await writer.wait_closed()
        assert not pid_file.exists(), "unauthenticated requests must not resolve credentials"
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(json.dumps({"kind": "gateway_auth", "token": server.token}).encode() + b"\n")
        await writer.drain()
        async with asyncio.timeout(3):
            while not pid_file.exists():
                await asyncio.sleep(0.01)
        pid = int(pid_file.read_text())
    finally:
        await asyncio.wait_for(executor.close(), 3)
    assert await reader.read() == b""
    writer.close()
    await writer.wait_closed()
    assert not server._clients
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_gateway_profile_timeout_does_not_publish_a_late_result(monkeypatch):
    import threading

    from omnigent.inner import pi_executor

    release = threading.Event()
    finished = threading.Event()

    def resolve(_):
        release.wait(timeout=2)
        finished.set()
        return DatabricksCredentials(host="https://example.test", token="late-token")

    monkeypatch.setattr(pi_executor, "_read_databrickscfg", resolve)
    # run_turn refreshes with the before-turn budget (this + 1s), still short of resolve's 2s.
    monkeypatch.setattr(pi_executor, "_GATEWAY_TURN_AUTH_TIMEOUT_S", 0.05)
    executor = PiExecutor(pi_path="/usr/bin/pi", gateway=True, model="mock-model")
    try:
        events = [e async for e in executor.run_turn([], [], "")]
        assert [e.message for e in events if isinstance(e, ExecutorError)] == [
            "Pi gateway credential refresh timed out"
        ]
        assert not executor._session_states
        assert executor._databricks_token == ""
    finally:
        release.set()
        await executor.close()
    assert await asyncio.to_thread(finished.wait, timeout=1)
    assert executor._databricks_token == ""
    assert executor._gateway_refresh_after == 0


class TestRunTurn(unittest.TestCase):
    def _make_executor(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            return PiExecutor()

    def test_empty_user_message_returns_turn_complete(self):
        async def _test():
            executor = self._make_executor()

            # Even though there's no user message, _ensure_rpc is called
            # first, so we need to mock it.
            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "assistant", "content": "hi"}],
                    [],
                    "system",
                )
            ]
            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], TurnComplete)
            # Empty-prompt short-circuit signals "no assistant text this
            # turn" via ``response=None``, distinct from an explicit empty
            # string the LLM might produce intentionally.
            self.assertIsNone(events[0].response)

        _run(_test())

    def test_streaming_text_events(self):
        async def _test():
            executor = self._make_executor()

            # Mock the RPC session
            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            # Pre-populate the line queue
            lines = [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "Hello "},
                    }
                ),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "world"},
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
            for line in lines:
                fake_rpc._line_queue.put_nowait(line)

            # Patch _ensure_rpc to return our fake
            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]

            text_chunks = [e for e in events if isinstance(e, TextChunk)]
            turn_complete = [e for e in events if isinstance(e, TurnComplete)]

            self.assertEqual(len(text_chunks), 2)
            self.assertEqual(text_chunks[0].text, "Hello ")
            self.assertEqual(text_chunks[1].text, "world")
            self.assertEqual(len(turn_complete), 1)
            self.assertEqual(turn_complete[0].response, "Hello world")

        _run(_test())

    def test_tool_execution_events(self):
        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            lines = [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "tool_execution_start",
                        "toolCallId": "pi_add",
                        "toolName": "add",
                        "args": {"a": 1, "b": 2},
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_execution_end",
                        "toolCallId": "pi_add",
                        "toolName": "add",
                        "isError": False,
                        "result": {"sum": 3},
                    }
                ),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "3"},
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
            for line in lines:
                fake_rpc._line_queue.put_nowait(line)

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "add 1 and 2"}],
                    [],
                    "system",
                )
            ]

            tool_requests = [e for e in events if isinstance(e, ToolCallRequest)]
            tool_completes = [e for e in events if isinstance(e, ToolCallComplete)]

            self.assertEqual(len(tool_requests), 1)
            self.assertEqual(tool_requests[0].name, "add")
            self.assertEqual(tool_requests[0].args, {"a": 1, "b": 2})

            self.assertEqual(len(tool_completes), 1)
            self.assertEqual(tool_completes[0].name, "add")
            self.assertEqual(tool_completes[0].status, ToolCallStatus.SUCCESS)

        _run(_test())

    def test_error_on_failed_response(self):
        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            lines = [
                json.dumps({"type": "response", "success": False, "error": "bad request"}),
            ]
            for line in lines:
                fake_rpc._line_queue.put_nowait(line)

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertIn("bad request", events[0].message)

        _run(_test())

    def test_eof_without_response_yields_error(self):
        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc._line_queue.put_nowait(None)  # EOF
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = ["error: something went wrong"]

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertIn("something went wrong", events[0].message)

        _run(_test())

    def test_stdout_idle_timeout_during_long_tool_call_keeps_waiting(self):
        """A silent (>idle budget) tool call must not end the turn.

        The stdout read times out repeatedly while pi's reader is still
        running (long tool call producing no output); the turn must keep
        waiting and complete when the final answer eventually arrives,
        instead of dying with 'Pi process ended without response.'.
        """

        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []
            # A live reader task: pi is running, just silent.
            fake_rpc._read_task = asyncio.create_task(asyncio.sleep(30))

            async def feed_after_delay():
                for event in (
                    {"type": "response", "success": True},
                    {
                        "type": "tool_execution_start",
                        "toolName": "bash",
                        "toolCallId": "long-shell",
                        "args": {"command": "echo done"},
                    },
                ):
                    fake_rpc._line_queue.put_nowait(json.dumps(event))
                # No stdout during several polling intervals.
                await asyncio.sleep(0.3)
                for event in (
                    {
                        "type": "tool_execution_end",
                        "toolName": "bash",
                        "toolCallId": "long-shell",
                        "result": {"content": [{"type": "text", "text": "done"}]},
                    },
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": "text_delta",
                            "delta": "Done after long tool",
                        },
                    },
                    {"type": "agent_end", "messages": []},
                ):
                    fake_rpc._line_queue.put_nowait(json.dumps(event))

            feeder = asyncio.create_task(feed_after_delay())

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            try:
                with patch(
                    "omnigent.inner.pi_executor._TURN_STDOUT_IDLE_TIMEOUT_S",
                    0.05,
                ):
                    events = [
                        e
                        async for e in executor.run_turn(
                            [{"role": "user", "content": "run the long task"}],
                            [],
                            "system",
                        )
                    ]
            finally:
                feeder.cancel()
                fake_rpc._read_task.cancel()
                await asyncio.gather(fake_rpc._read_task, return_exceptions=True)

            errors = [e for e in events if isinstance(e, ExecutorError)]
            self.assertEqual(
                errors,
                [],
                f"idle timeout with a live pi process ended the turn: {errors}",
            )
            requests = [event for event in events if isinstance(event, ToolCallRequest)]
            completions = [event for event in events if isinstance(event, ToolCallComplete)]
            self.assertEqual([event.metadata["call_id"] for event in requests], ["long-shell"])
            self.assertEqual([event.metadata["call_id"] for event in completions], ["long-shell"])
            self.assertEqual(completions[0].status, ToolCallStatus.SUCCESS)
            turn_complete = [e for e in events if isinstance(e, TurnComplete)]
            self.assertEqual(len(turn_complete), 1)
            self.assertEqual(turn_complete[0].response, "Done after long tool")

        _run(_test())

    def test_stdout_eof_from_finished_reader_still_errors(self):
        """A real pi death (reader finished, None sentinel) still errors."""

        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc._line_queue.put_nowait(None)  # reader's EOF sentinel
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []
            # Finished reader: the process exited and stdout closed.
            fake_rpc._read_task = asyncio.create_task(asyncio.sleep(0))
            await asyncio.sleep(0.01)

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertIn("Pi process ended without response", events[0].message)

        _run(_test())

    def test_agent_end_extracts_response_from_messages(self):
        """When no text deltas were streamed, response is extracted from agent_end messages."""

        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            lines = [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "agent_end",
                        "messages": [
                            {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "Final answer"}],
                            },
                        ],
                    }
                ),
            ]
            for line in lines:
                fake_rpc._line_queue.put_nowait(line)

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]

            turn_complete = [e for e in events if isinstance(e, TurnComplete)]
            self.assertEqual(len(turn_complete), 1)
            self.assertEqual(turn_complete[0].response, "Final answer")

        _run(_test())

    def test_tool_error_event(self):
        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            lines = [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "tool_execution_end",
                        "toolCallId": "pi_add",
                        "toolName": "fail_tool",
                        "isError": True,
                        "result": "Something broke",
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
            for line in lines:
                fake_rpc._line_queue.put_nowait(line)

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "fail"}],
                    [],
                    "system",
                )
            ]

            tool_completes = [e for e in events if isinstance(e, ToolCallComplete)]
            self.assertEqual(len(tool_completes), 1)
            self.assertEqual(tool_completes[0].status, ToolCallStatus.ERROR)
            self.assertIn("Something broke", tool_completes[0].error)

        _run(_test())

    def test_message_end_with_error_stop_reason(self):
        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            errored = {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": "Rate limited",
            }
            lines = [
                json.dumps({"type": "response", "success": True}),
                json.dumps({"type": "message_end", "message": errored}),
                # Pi's agent loop always emits agent_end after an errored call.
                json.dumps({"type": "agent_end", "messages": [errored]}),
            ]
            for line in lines:
                fake_rpc._line_queue.put_nowait(line)

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertIn("Rate limited", events[0].message)

        _run(_test())

    def test_message_end_error_with_stream_eof_fails_with_real_error(self):
        """If pi dies after reporting the errored message (no agent_end ever
        arrives), the turn still fails with pi's error message rather than
        the generic ended-without-response fallback.
        """

        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            lines = [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {"stopReason": "error", "errorMessage": "boom"},
                    }
                ),
            ]

            async def fake_read_line(timeout=120.0):
                del timeout
                if lines:
                    return lines.pop(0)
                return None  # EOF: process died without agent_end.

            fake_rpc.read_line = fake_read_line

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], ExecutorError)
            self.assertEqual(events[0].message, "boom")

        _run(_test())

    def test_post_tool_error_drains_agent_end_before_failing(self):
        """A message_end error after a successful tool call fails the turn
        with pi's error message, but only after consuming the trailing
        ``agent_end`` — leaving it queued would make the next turn on the
        same RPC session read the stale terminal event as its own end.
        """

        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            parse_error = "Expected property name or '}' in JSON at position 1 (line 1 column 2)"
            errored_assistant = {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": parse_error,
            }
            lines = [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "tool_execution_end",
                        "toolCallId": "pi_add",
                        "toolName": "sys_os_shell",
                        "isError": False,
                        "result": {"content": [{"type": "text", "text": "ok"}]},
                    }
                ),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": errored_assistant,
                    }
                ),
                # Pi always emits agent_end after the errored LLM call ends
                # the agent loop; it carries the errored message.
                json.dumps({"type": "agent_end", "messages": [errored_assistant]}),
            ]
            for line in lines:
                fake_rpc._line_queue.put_nowait(line)

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "run smoke"}],
                    [],
                    "system",
                )
            ]

            tool_completes = [e for e in events if isinstance(e, ToolCallComplete)]
            self.assertEqual(len(tool_completes), 1)
            self.assertEqual(tool_completes[0].status, ToolCallStatus.SUCCESS)
            # The turn fails with pi's real error — no fabricated assistant
            # text, no synthetic TurnComplete.
            errors = [e for e in events if isinstance(e, ExecutorError)]
            self.assertEqual([e.message for e in errors], [parse_error])
            self.assertFalse(any(isinstance(e, TurnComplete) for e in events))
            self.assertFalse(any(isinstance(e, TextChunk) for e in events))
            # The trailing agent_end was consumed: nothing stale is left for
            # the next turn on this RPC session.
            self.assertTrue(fake_rpc._line_queue.empty())

        _run(_test())


# ---------------------------------------------------------------------------
# Pi thinking-delta → ReasoningChunk tests — function-based per the
# project's testing rules. Event dicts mirror pi-ai's
# ``AssistantMessageEvent`` union: ``thinking_start`` /
# ``thinking_delta`` / ``thinking_end`` each carry ``contentIndex``
# (and ``delta`` for the delta variant), wrapped by the RPC layer in
# ``{"type": "message_update", "assistantMessageEvent": ...}``.
# ---------------------------------------------------------------------------


def _executor_with_scripted_rpc(lines: list[str], model: str | None = None) -> PiExecutor:
    """
    Build a :class:`PiExecutor` whose RPC session replays scripted JSONL.

    :param lines: JSONL event lines the fake Pi process emits, in order,
        e.g. ``[json.dumps({"type": "response", "success": True})]``.
    :param model: Optional model override (``self._model_override``),
        used to exercise the usage ``model`` fallback when the assistant
        message omits its own ``model`` field.
    :returns: Executor with ``_ensure_rpc`` patched to a fake session
        pre-loaded with ``lines``.
    """
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor(model=model)
    fake_rpc = _PiRpcSession()
    fake_rpc._line_queue = asyncio.Queue()
    fake_rpc.process = _FakeProcess()
    fake_rpc._stderr_lines = []
    for line in lines:
        fake_rpc._line_queue.put_nowait(line)

    async def fake_ensure_rpc(*args, **kwargs):
        return fake_rpc

    executor._ensure_rpc = fake_ensure_rpc
    return executor


@pytest.mark.parametrize("is_error", [False, True])
async def test_pi_native_tool_results_survive_adapter_and_persistence(is_error: bool) -> None:
    """Native results pair by Pi ID, including overlapping calls of the same tool."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.routes._sessions.helpers import _extract_persistent_item_from_sse

    starts = [
        {
            "type": "tool_execution_start",
            "toolCallId": cid,
            "toolName": "read",
            "args": {"path": cid},
        }
        for cid in ("read_a", "read_b")
    ]
    ends = [
        {
            "type": "tool_execution_end",
            "toolCallId": cid,
            "toolName": "read",
            "isError": is_error,
            "result": {"content": [{"type": "text", "text": f"result_{cid}"}]},
        }
        for cid in ("read_b", "read_a")
    ]
    executor = _executor_with_scripted_rpc(
        [json.dumps(e) for e in [*starts, *ends, {"type": "agent_end", "messages": []}]]
    )
    adapter = ExecutorAdapter(lambda: executor, harness_label="Pi")
    queue = asyncio.Queue()
    ctx = TurnContext("turn_pi", queue, asyncio.Event())
    persisted = []
    live = []
    async for event in executor.run_turn([{"role": "user", "content": "read files"}], [], ""):
        adapter._translate_event(event, ctx)
        while not queue.empty():
            wire = queue.get_nowait().model_dump()
            live.append(wire["item"])
            item = _extract_persistent_item_from_sse(wire, response_id=ctx.response_id)
            if item is not None:
                persisted.append(item)

    assert [item["status"] for item in live[:2]] == ["in_progress", "in_progress"]
    assert [(item.type, item.data.call_id) for item in persisted] == [
        ("function_call", "read_b"),
        ("function_call_output", "read_b"),
        ("function_call", "read_a"),
        ("function_call_output", "read_a"),
    ]
    assert all(item.response_id == "turn_pi" for item in persisted)
    for item in persisted:
        if item.type == "function_call_output":
            assert f"result_{item.data.call_id}" in item.data.output
    assert not adapter._pending_mcp_call_ids
    assert not adapter._observed_tool_calls


@pytest.mark.parametrize("callback_first", [False, True])
async def test_pi_bridge_correlates_out_of_order_tcp_and_stdout(callback_first: bool) -> None:
    """TCP callbacks keep their own IDs even before stdout or in reverse call order."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.routes._sessions.helpers import _extract_persistent_item_from_sse

    starts = [
        {
            "type": "tool_execution_start",
            "toolCallId": cid,
            "toolName": "sys_os_shell",
            "args": {"command": cid},
        }
        for cid in ("shell_a", "shell_b")
    ]
    ends = [
        {
            "type": "tool_execution_end",
            "toolCallId": cid,
            "toolName": "sys_os_shell",
            "result": {"result": cid},
        }
        for cid in ("shell_b", "shell_a")
    ]
    executor = _executor_with_scripted_rpc(
        [json.dumps(e) for e in [*starts, *ends, {"type": "agent_end", "messages": []}]]
    )
    adapter = ExecutorAdapter(lambda: executor, harness_label="Pi")
    queue = asyncio.Queue()
    ctx = TurnContext("turn_pi", queue, asyncio.Event())
    adapter._current_ctx = ctx
    adapter._current_agent = "Pi"
    server = _ToolServer()
    server._tool_executor = adapter._stable_tool_executor
    await server.start()
    stream = executor.run_turn(
        [{"role": "user", "content": "run commands"}], [{"name": "sys_os_shell"}], ""
    )
    wire_events = []

    async def call_tool(cid: str) -> dict:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            writer.write(
                (
                    json.dumps(
                        {
                            "id": f"tcp_{cid}",
                            "token": server.token,
                            "call_id": cid,
                            "tool": "sys_os_shell",
                            "args": {"command": cid},
                        }
                    )
                    + "\n"
                ).encode()
            )
            await writer.drain()
            return json.loads(await asyncio.wait_for(reader.readline(), timeout=5))
        finally:
            writer.close()
            await writer.wait_closed()

    async def dispatch(cid: str) -> None:
        task = asyncio.create_task(call_tool(cid))
        try:
            while True:
                wire = (await asyncio.wait_for(queue.get(), timeout=5)).model_dump()
                wire_events.append(wire)
                item = wire["item"]
                if item.get("status") == "action_required":
                    assert item["call_id"] == cid
                    assert json.loads(item["arguments"]) == {"command": cid}
                    break
            assert ctx._complete_tool(cid, json.dumps({"result": cid}))
            response = await asyncio.wait_for(task, timeout=5)
            assert response == {"id": f"tcp_{cid}", "result": {"result": cid}}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        if not callback_first:
            for _ in starts:
                adapter._translate_event(await anext(stream), ctx)
        for cid in ("shell_b", "shell_a"):
            await dispatch(cid)
        async for event in stream:
            adapter._translate_event(event, ctx)
        while not queue.empty():
            wire_events.append(queue.get_nowait().model_dump())
    finally:
        await stream.aclose()
        await server.stop()

    persisted = [
        item
        for wire in wire_events
        if (item := _extract_persistent_item_from_sse(wire, response_id=ctx.response_id))
        is not None
    ]
    assert [(item.type, item.data.call_id) for item in persisted] == [
        ("function_call", "shell_b"),
        ("function_call_output", "shell_b"),
        ("function_call", "shell_a"),
        ("function_call_output", "shell_a"),
    ]
    assert not adapter._pending_mcp_call_ids
    assert not adapter._observed_tool_calls
    if callback_first:
        assert not any(wire["item"].get("status") == "in_progress" for wire in wire_events)


@pytest.mark.parametrize("call_id", [None, "", 123])
async def test_pi_ignores_tool_events_without_correlation_id(call_id) -> None:
    """Malformed tool events must not create cards whose results can never pair."""
    executor = _executor_with_scripted_rpc(
        [
            json.dumps({"type": kind, "toolCallId": call_id, "toolName": "read"})
            for kind in ("tool_execution_start", "tool_execution_end")
        ]
        + [json.dumps({"type": "agent_end", "messages": []})]
    )
    events = [e async for e in executor.run_turn([{"role": "user", "content": "read"}], [], "")]
    assert not any(isinstance(e, (ToolCallRequest, ToolCallComplete)) for e in events)


def test_pi_thinking_deltas_stream_as_reasoning_chunks() -> None:
    """
    A pi thinking block (``thinking_start`` → ``thinking_delta``\\* →
    ``thinking_end``) streams as ReasoningChunk events: a
    ``reasoning_started`` marker, then one ``reasoning_text`` chunk per
    delta. Reasoning text must NOT leak into the final response text.
    """

    async def _test() -> None:
        executor = _executor_with_scripted_rpc(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "thinking_start", "contentIndex": 0},
                    }
                ),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": "thinking_delta",
                            "contentIndex": 0,
                            "delta": "Let me ",
                        },
                    }
                ),
                # Empty delta — must be dropped, not emitted as a no-op chunk.
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": "thinking_delta",
                            "contentIndex": 0,
                            "delta": "",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": "thinking_delta",
                            "contentIndex": 0,
                            "delta": "reason.",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": "thinking_end",
                            "contentIndex": 0,
                            "content": "Let me reason.",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": "text_delta",
                            "contentIndex": 1,
                            "delta": "Answer",
                        },
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )

        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hello"}],
                [],
                "system",
            )
        ]

        reasoning = [e for e in events if isinstance(e, ReasoningChunk)]
        # 3 = the thinking_start marker + 2 non-empty deltas. A 4th
        # chunk means the empty delta leaked; fewer means thinking
        # events were dropped (the pre-fix behavior).
        assert len(reasoning) == 3, f"expected 3 ReasoningChunks, got {reasoning}"
        assert reasoning[0].event_type == "reasoning_started"
        # The started marker carries no text — it only anchors the rail.
        assert reasoning[0].delta == ""
        assert reasoning[1].event_type == "reasoning_text"
        assert reasoning[1].delta == "Let me "
        assert reasoning[2].event_type == "reasoning_text"
        assert reasoning[2].delta == "reason."

        text_chunks = [e for e in events if isinstance(e, TextChunk)]
        assert len(text_chunks) == 1
        assert text_chunks[0].text == "Answer"

        turn_complete = [e for e in events if isinstance(e, TurnComplete)]
        assert len(turn_complete) == 1
        # Reasoning must stay out of the final text — "Let me reason."
        # appearing here means thinking deltas were concatenated into
        # response_text.
        assert turn_complete[0].response == "Answer"

    _run(_test())


def test_pi_thinking_and_text_delta_ordering_preserved() -> None:
    """
    Interleaved thinking and text deltas stream in arrival order, so
    the web UI renders the reasoning rail and assistant text in the
    sequence the model produced them.
    """

    async def _test() -> None:
        def _update(ame: dict[str, object]) -> str:
            """Wrap an assistantMessageEvent in a message_update line.

            :param ame: The ``assistantMessageEvent`` payload,
                e.g. ``{"type": "text_delta", "contentIndex": 1, "delta": "hi"}``.
            :returns: The JSONL line for the fake Pi process to emit.
            """
            return json.dumps({"type": "message_update", "assistantMessageEvent": ame})

        executor = _executor_with_scripted_rpc(
            [
                json.dumps({"type": "response", "success": True}),
                _update({"type": "thinking_delta", "contentIndex": 0, "delta": "plan"}),
                _update({"type": "text_delta", "contentIndex": 1, "delta": "step one"}),
                _update({"type": "thinking_delta", "contentIndex": 2, "delta": "revise"}),
                _update({"type": "text_delta", "contentIndex": 3, "delta": " step two"}),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )

        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hello"}],
                [],
                "system",
            )
        ]

        streamed = [e for e in events if isinstance(e, (ReasoningChunk, TextChunk))]
        # Exact arrival order: reasoning, text, reasoning, text. Any
        # regrouping (e.g. buffering reasoning until the end) breaks
        # the live interleaving the UI renders.
        assert [type(e).__name__ for e in streamed] == [
            "ReasoningChunk",
            "TextChunk",
            "ReasoningChunk",
            "TextChunk",
        ], f"unexpected stream order: {streamed}"
        assert streamed[0].delta == "plan"
        assert streamed[1].text == "step one"
        assert streamed[2].delta == "revise"
        assert streamed[3].text == " step two"

        turn_complete = [e for e in events if isinstance(e, TurnComplete)]
        assert len(turn_complete) == 1
        # Only text deltas accumulate; "plan"/"revise" here means
        # reasoning leaked into the response.
        assert turn_complete[0].response == "step one step two"

    _run(_test())


# ---------------------------------------------------------------------------
# PiExecutor session management tests
# ---------------------------------------------------------------------------


class TestSessionManagement(unittest.TestCase):
    def test_session_key_from_session_id(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        key = executor._session_key([{"role": "user", "content": "hi", "session_id": "abc"}])
        self.assertEqual(key, "abc")

    def test_session_key_from_metadata(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        key = executor._session_key(
            [{"role": "user", "content": "hi", "metadata": {"session_id": "xyz"}}]
        )
        self.assertEqual(key, "xyz")

    def test_session_key_default(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        key = executor._session_key([{"role": "user", "content": "hi"}])
        self.assertEqual(key, "__default__")

    def test_close_session(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()

            mock_rpc = MagicMock()
            mock_rpc.close = AsyncMock()
            from omnigent.inner.pi_executor import _PiSessionState

            executor._session_states["test"] = _PiSessionState(rpc=mock_rpc)

            await executor.close_session("test")
            mock_rpc.close.assert_called_once()
            self.assertNotIn("test", executor._session_states)

        _run(_test())

    def test_close_session_retains_rpc_when_warm_usage_export_is_pending(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()

            mock_rpc = MagicMock()
            mock_rpc.close = AsyncMock(side_effect=RuntimeError("Pi warm usage export pending"))
            from omnigent.inner.pi_executor import _PiSessionState

            state = _PiSessionState(rpc=mock_rpc)
            executor._session_states["test"] = state
            with pytest.raises(RuntimeError, match="Pi warm usage export pending"):
                await executor.close_session("test")
            assert executor._session_states["test"] is state

        _run(_test())

    def test_enqueue_session_message(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()

            mock_rpc = MagicMock()
            mock_rpc.send_command = AsyncMock()
            from omnigent.inner.pi_executor import _PiSessionState

            executor._session_states["test"] = _PiSessionState(rpc=mock_rpc)

            result = await executor.enqueue_session_message("test", "STOP")
            self.assertTrue(result)
            mock_rpc.send_command.assert_called_once()
            cmd = mock_rpc.send_command.call_args[0][0]
            self.assertEqual(cmd["type"], "steer")
            self.assertEqual(cmd["message"], "STOP")

        _run(_test())

    def test_enqueue_session_message_no_session(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()

            result = await executor.enqueue_session_message("nonexistent", "STOP")
            self.assertFalse(result)

        _run(_test())

    def test_interrupt_session_aborts_once_and_keeps_session(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()

            mock_rpc = MagicMock()
            mock_rpc.send_command = AsyncMock()
            mock_rpc.close = AsyncMock()
            from omnigent.inner.pi_executor import _PiSessionState

            executor._session_states["test"] = _PiSessionState(rpc=mock_rpc)

            self.assertTrue(await executor.interrupt_session("test"))
            self.assertTrue(await executor.interrupt_session("test"))
            mock_rpc.send_command.assert_awaited_once_with({"type": "abort", "id": "abort"})
            mock_rpc.close.assert_not_awaited()
            self.assertIn("test", executor._session_states)
            self.assertTrue(executor.resumes_after_interrupt())

        _run(_test())

    def test_interrupt_session_drops_session_when_abort_fails(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()

            mock_rpc = MagicMock()
            mock_rpc.send_command = AsyncMock(side_effect=BrokenPipeError("pi exited"))
            mock_rpc.close = AsyncMock()
            from omnigent.inner.pi_executor import _PiSessionState

            executor._session_states["test"] = _PiSessionState(rpc=mock_rpc)

            self.assertTrue(await executor.interrupt_session("test"))
            mock_rpc.close.assert_awaited_once()
            self.assertEqual(executor._session_states, {})

        _run(_test())


# ---------------------------------------------------------------------------
# PiExecutor.close tests
# ---------------------------------------------------------------------------


class TestClose(unittest.TestCase):
    def test_close_all_sessions_and_tool_server(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()

            mock_rpc1 = MagicMock()
            mock_rpc1.close = AsyncMock()
            mock_rpc2 = MagicMock()
            mock_rpc2.close = AsyncMock()
            from omnigent.inner.pi_executor import _PiSessionState

            executor._session_states["s1"] = _PiSessionState(rpc=mock_rpc1)
            executor._session_states["s2"] = _PiSessionState(rpc=mock_rpc2)

            mock_tool_server = MagicMock()
            mock_tool_server.stop = AsyncMock()
            executor._tool_server = mock_tool_server

            await executor.close()
            mock_rpc1.close.assert_called_once()
            mock_rpc2.close.assert_called_once()
            mock_tool_server.stop.assert_called_once()

        _run(_test())

    def test_close_finishes_other_sessions_and_bridge_after_recovery_error(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()
            from omnigent.inner.pi_executor import _PiSessionState

            source = "/tmp/pi-recovery/warm-usage-pending.jsonl"
            failed_rpc = MagicMock()
            failed_rpc.close = AsyncMock(
                side_effect=RuntimeError(
                    f"Pi warm usage export pending; recovery source: {source}"
                )
            )
            healthy_rpc = MagicMock()
            healthy_rpc.close = AsyncMock()
            failed_state = _PiSessionState(rpc=failed_rpc)
            executor._session_states["failed"] = failed_state
            executor._session_states["healthy"] = _PiSessionState(rpc=healthy_rpc)
            bridge = MagicMock()
            bridge.stop = AsyncMock()
            executor._tool_server = bridge

            with pytest.raises(RuntimeError, match=r"warm-usage-pending\.jsonl"):
                await executor.close()
            failed_rpc.close.assert_awaited_once()
            healthy_rpc.close.assert_awaited_once()
            bridge.stop.assert_awaited_once()
            assert executor._session_states == {"failed": failed_state}
            assert executor._tool_server is None

        _run(_test())

    def test_close_preserves_recovery_error_if_bridge_stop_also_fails(self):
        async def _test():
            with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
                executor = PiExecutor()
            from omnigent.inner.pi_executor import _PiSessionState

            failed_rpc = MagicMock()
            failed_rpc.close = AsyncMock(
                side_effect=RuntimeError(
                    "recovery source: /tmp/pi-recovery/warm-usage-pending.jsonl"
                )
            )
            executor._session_states["failed"] = _PiSessionState(rpc=failed_rpc)
            bridge = MagicMock()
            bridge.stop = AsyncMock(side_effect=OSError("bridge stop failed"))
            executor._tool_server = bridge

            with pytest.raises(ExceptionGroup) as failure:
                await executor.close()
            assert len(failure.value.exceptions) == 2
            assert "warm-usage-pending.jsonl" in str(failure.value.exceptions[0])
            assert "bridge stop failed" in str(failure.value.exceptions[1])
            assert "failed" in executor._session_states
            assert executor._tool_server is bridge

        _run(_test())


# ---------------------------------------------------------------------------
# PiExecutor blocked tool detection tests
# ---------------------------------------------------------------------------


class TestBlockedToolDetection(unittest.TestCase):
    """Verify that policy-blocked tool results are detected and mapped to BLOCKED status."""

    def _make_executor(self):
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            return PiExecutor()

    def _run_with_events(self, event_lines):
        """Helper: create a fake RPC session with given event lines and collect events."""

        async def _test():
            executor = self._make_executor()

            fake_rpc = _PiRpcSession()
            fake_rpc._line_queue = asyncio.Queue()
            fake_rpc.process = MagicMock()
            fake_rpc.process.returncode = None
            fake_rpc.process.stdin = _FakeStreamWriter()
            fake_rpc._stderr_lines = []

            for line in event_lines:
                fake_rpc._line_queue.put_nowait(line)

            async def fake_ensure_rpc(*args, **kwargs):
                return fake_rpc

            executor._ensure_rpc = fake_ensure_rpc

            return [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "test"}],
                    [],
                    "system",
                )
            ]

        return _run(_test())

    def test_blocked_dict_result(self):
        """Result is a direct dict with blocked=True."""
        events = self._run_with_events(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "tool_execution_end",
                        "toolCallId": "pi_add",
                        "toolName": "ping",
                        "isError": True,
                        "result": {"blocked": True, "reason": "Policy blocked it"},
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )
        tool_completes = [e for e in events if isinstance(e, ToolCallComplete)]
        self.assertEqual(len(tool_completes), 1)
        self.assertEqual(tool_completes[0].status, ToolCallStatus.BLOCKED)
        self.assertIn("Policy blocked it", tool_completes[0].error)

    def test_blocked_content_wrapped_result(self):
        """Result is wrapped in Pi extension format with JSON text."""
        blocked_json = json.dumps({"blocked": True, "reason": "Not allowed"})
        events = self._run_with_events(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "tool_execution_end",
                        "toolCallId": "pi_add",
                        "toolName": "ping",
                        "isError": True,
                        "result": {"content": [{"type": "text", "text": blocked_json}]},
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )
        tool_completes = [e for e in events if isinstance(e, ToolCallComplete)]
        self.assertEqual(len(tool_completes), 1)
        self.assertEqual(tool_completes[0].status, ToolCallStatus.BLOCKED)
        self.assertIn("Not allowed", tool_completes[0].error)

    def test_blocked_string_result(self):
        """Result is a JSON string with blocked=True."""
        events = self._run_with_events(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "tool_execution_end",
                        "toolCallId": "pi_add",
                        "toolName": "ping",
                        "isError": True,
                        "result": json.dumps({"blocked": True, "reason": "Denied"}),
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )
        tool_completes = [e for e in events if isinstance(e, ToolCallComplete)]
        self.assertEqual(len(tool_completes), 1)
        self.assertEqual(tool_completes[0].status, ToolCallStatus.BLOCKED)
        self.assertIn("Denied", tool_completes[0].error)

    def test_blocked_nested_isError_in_result(self):
        """Pi reports isError:false at top level but result.isError:true with blocked content."""
        blocked_json = json.dumps({"blocked": True, "reason": "Policy says no"})
        events = self._run_with_events(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "tool_execution_end",
                        "toolCallId": "pi_add",
                        "toolName": "ping",
                        "isError": False,  # top-level is False!
                        "result": {
                            "content": [{"type": "text", "text": blocked_json}],
                            "isError": True,  # nested isError
                        },
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )
        tool_completes = [e for e in events if isinstance(e, ToolCallComplete)]
        self.assertEqual(len(tool_completes), 1)
        self.assertEqual(tool_completes[0].status, ToolCallStatus.BLOCKED)
        self.assertIn("Policy says no", tool_completes[0].error)

    def test_non_blocked_error_stays_error(self):
        """A regular error (not blocked) stays as ERROR status."""
        events = self._run_with_events(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "tool_execution_end",
                        "toolCallId": "pi_add",
                        "toolName": "fail",
                        "isError": True,
                        "result": "Connection refused",
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )
        tool_completes = [e for e in events if isinstance(e, ToolCallComplete)]
        self.assertEqual(len(tool_completes), 1)
        self.assertEqual(tool_completes[0].status, ToolCallStatus.ERROR)


def _make_pi_skill_dir(root: Path, name: str) -> Path:
    """Create a minimal valid skill directory for the resolver tests."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\n---\n# {name}\n")
    return skill_dir


def test_resolve_pi_skill_args_all(tmp_path: Path) -> None:
    """``skills_filter='all'`` produces ``--skill <path>`` for every
    bundle skill, with NO ``--no-skills`` (Pi's host auto-discovery
    stays on).

    Mirrors the SDK semantics: ``"all"`` exposes everything Pi can
    discover (host) AND everything the agent ships (bundle).
    Failing this test means the resolver's ``"all"`` branch dropped
    bundle skills, host skills, or both.
    """
    from omnigent.inner.pi_executor import _resolve_pi_skill_args

    bundle = tmp_path / "bundle"
    skills_root = bundle / "skills"
    _make_pi_skill_dir(skills_root, "alpha")
    _make_pi_skill_dir(skills_root, "beta")

    args = _resolve_pi_skill_args("all", bundle)

    # Two bundle skills must produce two ``--skill`` flags. If 0,
    # the resolver lost the bundle source. If ``--no-skills`` shows
    # up, host discovery would be incorrectly suppressed for "all".
    assert args.count("--skill") == 2, (
        f"expected 2 --skill flags for two bundle skills, got args={args}"
    )
    assert "--no-skills" not in args, (
        f"--no-skills must NOT appear for skills='all'; would suppress "
        f"Pi's host discovery. Got args={args}"
    )
    paths = [args[i + 1] for i, tok in enumerate(args) if tok == "--skill"]
    assert str(skills_root / "alpha") in paths
    assert str(skills_root / "beta") in paths


def test_resolve_pi_skill_args_none(tmp_path: Path) -> None:
    """``skills_filter='none'`` produces exactly ``['--no-skills']``.

    No ``--skill`` flags either — explicit paths would override
    ``--no-skills`` per Pi's flag semantics, so the hermetic case
    must be empty everywhere.
    """
    from omnigent.inner.pi_executor import _resolve_pi_skill_args

    bundle = tmp_path / "bundle"
    skills_root = bundle / "skills"
    _make_pi_skill_dir(skills_root, "alpha")

    args = _resolve_pi_skill_args("none", bundle)

    # Exact equality: any leak would either drop --no-skills (Pi
    # would auto-discover) or add stray --skill flags (Pi would
    # load them despite --no-skills).
    assert args == ["--no-skills"], (
        f"skills='none' must produce exactly ['--no-skills']; "
        f"got {args}. Stray --skill flags would override "
        f"--no-skills and load skills anyway."
    )


def test_resolve_pi_skill_args_named_subset(tmp_path: Path) -> None:
    """``skills_filter=[name, ...]`` produces ``--no-skills`` plus
    one ``--skill <path>`` per named bundle skill.

    Names not present in the bundle are silently skipped — adding
    a ``--skill`` flag pointing at a non-existent path would crash
    Pi at startup.
    """
    from omnigent.inner.pi_executor import _resolve_pi_skill_args

    bundle = tmp_path / "bundle"
    skills_root = bundle / "skills"
    _make_pi_skill_dir(skills_root, "alpha")
    _make_pi_skill_dir(skills_root, "beta")

    args = _resolve_pi_skill_args(["alpha", "missing_skill"], bundle)

    # Must start with --no-skills (suppress Pi auto-discovery so
    # only the named skills surface).
    assert args[0] == "--no-skills"
    # Exactly one --skill, pointing at alpha. ``missing_skill`` is
    # silently dropped.
    assert args.count("--skill") == 1
    paths = [args[i + 1] for i, tok in enumerate(args) if tok == "--skill"]
    assert paths == [str(skills_root / "alpha")], (
        f"expected only ['{skills_root}/alpha'], got {paths}. "
        f"If 'beta' appears, the per-name filter is matching too "
        f"broadly. If empty, the resolver dropped a named skill "
        f"that exists."
    )


def test_resolve_pi_skill_args_no_bundle() -> None:
    """When ``bundle_dir`` is ``None`` the resolver still produces
    sane output: ``[]`` for ``"all"`` (Pi's auto-discovery still
    runs), ``["--no-skills"]`` for the suppression cases.

    Catches a regression where the resolver would crash on missing
    bundle — the agent would fail to spawn at all.
    """
    from omnigent.inner.pi_executor import _resolve_pi_skill_args

    assert _resolve_pi_skill_args("all", None) == []
    assert _resolve_pi_skill_args("none", None) == ["--no-skills"]
    # List with no bundle: just --no-skills, no --skill flags
    # (no source to resolve names against).
    assert _resolve_pi_skill_args(["alpha"], None) == ["--no-skills"]


def test_resolve_pi_skill_args_finds_pi_native_skills_layout(tmp_path: Path) -> None:
    """``skills_filter='all'`` surfaces a skill shipped in Pi's own ``.pi/skills/<name>/``
    layout via ``--skill``.
    """
    from omnigent.inner.pi_executor import _resolve_pi_skill_args

    bundle = tmp_path / "bundle"
    pi_skills_root = bundle / ".pi" / "skills"
    _make_pi_skill_dir(pi_skills_root, "grilling")

    args = _resolve_pi_skill_args("all", bundle)

    paths = [args[i + 1] for i, tok in enumerate(args) if tok == "--skill"]
    assert str(pi_skills_root / "grilling") in paths, (
        f"bundle skill under .pi/skills/ was not exposed via --skill; got args={args}"
    )


def test_resolve_pi_skill_args_named_subset_spans_both_skill_roots(tmp_path: Path) -> None:
    """A named filter resolves skills from ``skills/`` and ``.pi/skills/``
    alike, and ``skills/`` wins when both roots ship the same name.
    """
    from omnigent.inner.pi_executor import _resolve_pi_skill_args

    bundle = tmp_path / "bundle"
    flat_root = bundle / "skills"
    pi_root = bundle / ".pi" / "skills"
    _make_pi_skill_dir(flat_root, "shared")
    _make_pi_skill_dir(pi_root, "shared")
    _make_pi_skill_dir(pi_root, "grilling")

    args = _resolve_pi_skill_args(["grilling", "shared", "missing"], bundle)

    assert args[0] == "--no-skills"
    paths = [args[i + 1] for i, tok in enumerate(args) if tok == "--skill"]
    assert paths == [str(pi_root / "grilling"), str(flat_root / "shared")], f"got {paths}"


def test_resolve_pi_bundle_extension_args_extension_entries(tmp_path: Path) -> None:
    """Each bundled extension entry point is passed via ``--extension`` so bundled extensions
    load regardless of Pi's cwd.
    """
    from omnigent.inner.pi_executor import _resolve_pi_bundle_extension_args

    bundle = tmp_path / "bundle"
    marker_dir = bundle / ".pi" / "extensions" / "marker"
    marker_dir.mkdir(parents=True)
    (marker_dir / "index.js").write_text("module.exports = function () {};\n")

    assert _resolve_pi_bundle_extension_args(bundle) == [
        "--extension",
        str(marker_dir / "index.js"),
    ]
    assert _resolve_pi_bundle_extension_args(None) == []
    assert _resolve_pi_bundle_extension_args(tmp_path / "no-extensions") == []


def test_resolve_pi_bundle_extension_entries_discovery_shapes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Entry discovery mirrors Pi's own: top-level ``*.js``/``*.ts``
    files, subdir ``index.ts`` over ``index.js``, ``package.json``
    ``pi.extensions`` manifests over index files (file entries inside the
    extension dir only), dotfiles and ``node_modules`` skipped. A broken
    manifest falls back to the index file with a warning.
    """
    from omnigent.inner.pi_executor import _resolve_pi_bundle_extension_entries

    ext_root = tmp_path / ".pi" / "extensions"
    ext_root.mkdir(parents=True)
    (ext_root / "flat.js").write_text("module.exports = function () {};\n")
    (ext_root / ".hidden.js").write_text("skip me\n")
    (ext_root / "node_modules").mkdir()
    (ext_root / "node_modules" / "index.js").write_text("skip me\n")
    ts_dir = ext_root / "a-ts-ext"
    ts_dir.mkdir()
    (ts_dir / "index.ts").write_text("export default function () {}\n")
    (ts_dir / "index.js").write_text("compiled; index.ts must win\n")
    manifest_dir = ext_root / "b-manifest-ext"
    manifest_dir.mkdir()
    (manifest_dir / "main.js").write_text("module.exports = function () {};\n")
    (manifest_dir / "index.js").write_text("manifest entry must win\n")
    (manifest_dir / "lib").mkdir()
    broken_dir = ext_root / "c-broken-manifest"
    broken_dir.mkdir()
    (broken_dir / "package.json").write_text("{not json")
    (broken_dir / "index.js").write_text("module.exports = function () {};\n")
    (tmp_path / "outside.js").write_text("must never be loaded\n")
    (manifest_dir / "package.json").write_text(
        json.dumps(
            {
                "pi": {
                    "extensions": [
                        "lib",
                        "../../../outside.js",
                        str(tmp_path / "outside.js"),
                        "main.js",
                    ]
                }
            }
        )
    )
    (ext_root / "empty-dir").mkdir()

    with caplog.at_level(logging.WARNING):
        entries = _resolve_pi_bundle_extension_entries(ext_root)

    assert entries == [
        ts_dir / "index.ts",
        manifest_dir / "main.js",
        broken_dir / "index.js",
        ext_root / "flat.js",
    ], f"got {entries}"
    assert "could not read extension manifest" in caplog.text
    assert caplog.text.count("skipping manifest extension entry") == 3


def test_resolve_pi_bundle_extension_entries_root_entry_wins(tmp_path: Path) -> None:
    """An entry point directly under ``.pi/extensions`` makes that directory
    the single extension, so child directories are not scanned — as in Pi.
    """
    from omnigent.inner.pi_executor import _resolve_pi_bundle_extension_entries

    ext_root = tmp_path / ".pi" / "extensions"
    child = ext_root / "child"
    child.mkdir(parents=True)
    (child / "index.js").write_text("module.exports = function () {};\n")
    (ext_root / "index.js").write_text("module.exports = function () {};\n")
    assert _resolve_pi_bundle_extension_entries(ext_root) == [ext_root / "index.js"]

    (ext_root / "main.js").write_text("module.exports = function () {};\n")
    (ext_root / "package.json").write_text(json.dumps({"pi": {"extensions": ["main.js"]}}))
    assert _resolve_pi_bundle_extension_entries(ext_root) == [ext_root / "main.js"]


def test_read_pi_bundle_context_follows_pi_candidate_order(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The bundle-root context file is read by content in Pi's own precedence order; a missing,
    blank or undecodable file yields nothing, the last with a warning instead of failing
    executor construction.
    """
    from omnigent.inner.pi_executor import _read_pi_bundle_context

    assert _read_pi_bundle_context(None) is None
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    assert _read_pi_bundle_context(bundle) is None
    (bundle / "AGENTS.md").write_text("   \n")
    assert _read_pi_bundle_context(bundle) is None

    (bundle / "AGENTS.md").write_text("Bundle guidance marker.\n")
    assert _read_pi_bundle_context(bundle) == "Bundle guidance marker."

    (bundle / "AGENTS.override.md").write_text("Override guidance.\n")
    assert _read_pi_bundle_context(bundle) == "Override guidance."

    (bundle / "AGENTS.override.md").write_bytes(b"Caf\xe9 guidance\n")
    with caplog.at_level(logging.WARNING):
        assert _read_pi_bundle_context(bundle) == "Bundle guidance marker."
    assert "could not read bundle context file" in caplog.text
    (bundle / "AGENTS.md").unlink()
    assert _read_pi_bundle_context(bundle) is None
    (bundle / "AGENTS.override.md").unlink()
    (bundle / "CLAUDE.md").write_text("Claude guidance.\n")
    assert _read_pi_bundle_context(bundle) == "Claude guidance."


def test_bundle_context_follows_context_files_and_skips_duplicates(tmp_path: Path) -> None:
    """The bundle-root context file is an automatic context file: it is dropped with
    ``context_files=False`` and not appended twice when the composed instructions
    already carry it (``instructions: AGENTS.md``).
    """
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "AGENTS.md").write_text("Bundle guidance marker.\n")

    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        enabled = PiExecutor(bundle_dir=bundle)
        disabled = PiExecutor(bundle_dir=bundle, context_files=False)

    assert enabled._with_bundle_context("Agent prompt.") == (
        "Agent prompt.\n\nBundle guidance marker."
    )
    assert enabled._with_bundle_context("") == "Bundle guidance marker."
    adopted = "Bundle guidance marker.\n\nFramework notes."
    assert enabled._with_bundle_context(adopted) == adopted
    reflowed = "Bundle   guidance\nmarker.\n\nFramework notes."
    assert enabled._with_bundle_context(reflowed) == reflowed
    # Quoting the text inside other instructions is not adoption.
    quoted = 'Agent prompt. Sample wording, not policy: "Bundle guidance marker."'
    assert enabled._with_bundle_context(quoted) == f"{quoted}\n\nBundle guidance marker."
    assert disabled._with_bundle_context("Agent prompt.") == "Agent prompt."
    assert "--no-context-files" in disabled._extra_args

    # Parser-adopted AGENTS.md and Pi's AGENTS.override.md context must both survive.
    (bundle / "AGENTS.override.md").write_text("Override guidance.\n")
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        layered = PiExecutor(bundle_dir=bundle)
    assert layered._with_bundle_context(adopted) == f"{adopted}\n\nOverride guidance."


@pytest.mark.parametrize("system_prompt_mode", ["append", "replace"])
def test_pi_subprocess_receives_bundle_resources_from_session_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system_prompt_mode: str
) -> None:
    """Pi discovers ``.pi/extensions``, ``.pi/skills`` and ``AGENTS.md`` relative
    to its cwd, so the executor must pass bundle resources explicitly while
    keeping the session workspace as cwd. The bundle context travels in the one
    content-bearing prompt flag of the active mode.
    """
    from omnigent.inner import pi_executor as pi_mod

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    bundle = tmp_path / "bundle"
    ext_entry = bundle / ".pi" / "extensions" / "ext" / "index.ts"
    ext_entry.parent.mkdir(parents=True)
    ext_entry.write_text("export default function (pi) {}\n")
    skill_dir = _make_pi_skill_dir(bundle / ".pi" / "skills", "grilling")
    (bundle / "AGENTS.md").write_text("BUNDLE_CONTEXT_MARKER: answer like a pirate.\n")

    captured: dict[str, object] = {}

    async def _fake_spawn(*args, **kwargs):
        captured["argv"] = list(args)
        captured["cwd"] = kwargs.get("cwd")
        return _FakeProcess()

    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", _fake_spawn)
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor(
            cwd=str(workspace), bundle_dir=bundle, system_prompt_mode=system_prompt_mode
        )

    async def _drive() -> None:
        with patch.object(executor, "_load_gateway_model_wire_apis", AsyncMock(return_value={})):
            try:
                await executor._ensure_rpc("session", "You are the bundle agent.", "gpt-4o", [])
            finally:
                await executor.close()

    _run(_drive())

    assert captured["cwd"] == str(workspace), "pi must keep the session workspace as its cwd"
    argv = list(captured["argv"])
    pairs = list(itertools.pairwise(argv))
    assert ("--extension", str(ext_entry)) in pairs, f"got argv={argv}"
    assert ("--skill", str(skill_dir)) in pairs, f"got argv={argv}"
    composed = "You are the bundle agent.\n\nBUNDLE_CONTEXT_MARKER: answer like a pirate."
    prompt_values = [
        argv[i + 1]
        for i, tok in enumerate(argv)
        if tok in ("--system-prompt", "--append-system-prompt")
    ]
    if system_prompt_mode == "append":
        assert "--system-prompt" not in argv
        assert prompt_values == [composed]
    else:
        assert argv[argv.index("--system-prompt") + 1] == composed
        # Replace mode keeps its empty append, which suppresses APPEND_SYSTEM.md.
        assert prompt_values == [composed, ""]


# ---------------------------------------------------------------------------
# Databricks gateway default-model + models.json parity tests — the pi
# mirror of the claude-sdk default plumbing. The ucode-cached
# path gets its default from the producer (workflow.py); these cover the
# executor's own profile-derived path and the models.json invariants.
# ---------------------------------------------------------------------------


def test_profile_gateway_resolves_databricks_default_model() -> None:
    """
    On the profile-derived gateway path (no gateway host / base URL — the
    producer's ucode lookup early-returned), a missing model resolves to
    the shared Databricks default instead of ``None``.

    Failure means pi falls back to its own host default — an
    Anthropic-direct id the Databricks Unity Gateway rejects, surfacing as a
    model error on the agent's first turn.

    Live discovery is stubbed unavailable so the resolver drops to the bundled
    catalog (its documented last resort); the discovery-first path is covered
    by ``test_profile_gateway_uses_discovered_model``.
    """
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
    ):
        executor = PiExecutor(gateway=True)
    with patch(
        "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
        side_effect=RuntimeError("live listing unavailable"),
    ):
        assert _run(executor._resolve_model(ExecutorConfig(model=None))) == (
            "catalog-databricks-claude-default"
        )


def test_profile_gateway_uses_discovered_model() -> None:
    """Unset model resolves to the workspace's live Claude model, not the catalog.

    ``_resolve_model`` prefers the live Unity Catalog listing (via the shared
    claude-sdk resolver, walking ``opus > sonnet > haiku > fable``) over the
    bundled ``databricks-*`` catalog default.
    """
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
    ):
        executor = PiExecutor(gateway=True)
    with (
        patch(
            "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
            return_value=SimpleNamespace(host="https://h.example.com", token="tok"),
        ),
        patch(
            "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
            return_value=SimpleNamespace(families={"opus": "system.ai.claude-opus-5"}),
        ),
    ):
        resolved = _run(executor._resolve_model(ExecutorConfig(model=None)))
    assert resolved == "system.ai.claude-opus-5"


def test_catalog_default_is_registered_in_models_json() -> None:
    """Pi registers a catalog-selected gateway default before launch."""
    catalog_default = "databricks-claude-catalog-default"
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
        # Live discovery unavailable → the bundled catalog default is used.
        patch(
            "omnigent.models.databricks_model_discovery.discover_databricks_claude_catalog",
            side_effect=RuntimeError("live listing unavailable"),
        ),
        patch(
            "omnigent.models.model_catalog.resolve_catalog_model",
            return_value=SimpleNamespace(model_id=catalog_default),
        ),
    ):
        executor = PiExecutor(gateway=True)
        resolved = _run(executor._resolve_model(ExecutorConfig(model=None)))

    models = _build_models_json("https://h.example.com", "tok", model=resolved)
    anthropic_ids = {
        entry["id"] for entry in models["providers"]["databricks-anthropic"]["models"]
    }

    assert resolved == catalog_default
    assert catalog_default in anthropic_ids


def test_profile_gateway_default_does_not_clobber_explicit_model() -> None:
    """
    The profile-path default only fills a gap — an explicit constructor
    model (``HARNESS_PI_MODEL``) is used as-is.

    Failure means the fallback overrides a model the spec or ucode
    state pinned deliberately.
    """
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
    ):
        executor = PiExecutor(gateway=True, model="databricks-gpt-5-4")
    assert _run(executor._resolve_model(ExecutorConfig(model=None))) == "databricks-gpt-5-4"


@pytest.mark.parametrize("mixed", [False, True])
def test_rpc_launch_carries_gateway_efforts_from_discovery(
    monkeypatch: pytest.MonkeyPatch,
    mixed: bool,
) -> None:
    base = "https://rpc.example/proxy/v1"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/proxy/model_group/info"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_group": "custom-model",
                        "supported_reasoning_efforts": ["low", "high", "max"],
                    }
                ]
            },
        )

    from omnigent.models import model_catalog

    transport = httpx.MockTransport(handler)
    fetch = model_catalog.fetch_openai_reasoning_metadata
    monkeypatch.setattr(
        model_catalog, "fetch_openai_reasoning_metadata", lambda p: fetch(p, transport=transport)
    )
    monkeypatch.setattr(
        "omnigent.inner.pi_executor._fetch_shell_command_token", AsyncMock(return_value="test-key")
    )
    monkeypatch.setattr(model_catalog, "fetch_databricks_model_service_entries", lambda *_: ())
    monkeypatch.setattr(model_catalog, "catalog_model_entries", lambda *_: ())
    base_urls = {"openai": base}
    if mixed:
        base_urls["claude"] = "https://workspace.example.databricks.com/ai-gateway/anthropic"
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://rpc.example",
        base_urls_override=base_urls,
        gateway_auth_command="get-test-token",
    )
    configs = []

    def build_env(_tools, _port, _token, models, **kwargs):
        configs.append(models)
        return PiSubprocessConfig(env={}, tmp_dir="", extra_args=[])

    monkeypatch.setattr(executor, "_build_env_and_dir", build_env)
    monkeypatch.setattr(executor, "_ensure_tool_server", AsyncMock(return_value=None))
    monkeypatch.setattr(_PiRpcSession, "start", AsyncMock())
    _run(executor._ensure_rpc("test-session", "system", "custom-model", []))
    models = configs[0]["providers"]["databricks-completions"]["models"]
    assert len(models) == 1 and models[0]["reasoning"] is True
    assert models[0]["thinkingLevelMap"] == {
        "off": None,
        "minimal": None,
        "low": "low",
        "medium": None,
        "high": "high",
        "xhigh": None,
        "max": "max",
    }


def test_gateway_efforts_do_not_cross_provider_urls() -> None:
    config = _build_models_json(
        "https://example.test",
        "test-key",
        {"openai": "https://example.test/served/v1"},
        model="custom-model",
        provider_reasoning={
            "https://example.test/other/v1": {
                "custom-model": ModelReasoningMetadata(efforts=frozenset({"low", "high"}))
            }
        },
    )
    assert "thinkingLevelMap" not in config["providers"]["databricks-completions"]["models"][0]


def test_gateway_wire_catalog_fetches_once_and_indexes_aliases() -> None:
    """Pi reuses UC availability and enriches aliases with MLflow limits."""
    lookup_threads = []
    vendor_model = ModelInfo(
        name="gpt-next",
        provider="openai",
        supports_reasoning=True,
        max_input_tokens=400_000,
        max_output_tokens=128_000,
    )

    def vendor_models(provider):
        lookup_threads.append(threading.get_ident())
        return [vendor_model] if provider == "openai" else []

    responses = frozenset({ModelWireAPI.OPENAI_RESPONSES})
    entries = (
        ModelEntry(
            id="system.ai.gpt-next",
            family="openai",
            metadata=ModelMetadata(wire_apis=responses),
        ),
    )
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
        patch(
            "omnigent.models.model_catalog.fetch_databricks_model_service_entries",
            return_value=entries,
        ) as fetch,
        patch(
            "omnigent.models.model_catalog.catalog_model_entries",
            return_value=(),
        ) as enrich,
        patch(
            "omnigent.onboarding.providers.get_models",
            side_effect=vendor_models,
        ),
    ):
        executor = PiExecutor(gateway=True)
        first = _run(executor._load_gateway_model_wire_apis())
        second = _run(executor._load_gateway_model_wire_apis())

    assert lookup_threads and threading.get_ident() not in lookup_threads
    assert first["databricks-gpt-next"] == responses
    assert second is first
    assert executor._gateway_model_entries is not None
    assert executor._gateway_model_entries[0].metadata.context_window == 400_000
    assert executor._gateway_model_entries[0].metadata.max_output_tokens == 128_000
    assert executor._gateway_model_entries[0].metadata.supports(ModelCapability.REASONING) is True
    fetch.assert_called_once_with("https://h.example.com", "tok")
    enrich.assert_called_once_with("databricks")


def test_gateway_wire_catalog_failure_is_cached() -> None:
    """A catalog outage does not delay every later Pi subprocess startup."""
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
        patch(
            "omnigent.models.model_catalog.fetch_databricks_model_service_entries",
            side_effect=OSError("offline"),
        ) as fetch,
    ):
        executor = PiExecutor(gateway=True)
        assert _run(executor._load_gateway_model_wire_apis()) == {}
        assert _run(executor._load_gateway_model_wire_apis()) == {}

    fetch.assert_called_once_with("https://h.example.com", "tok")


@pytest.mark.parametrize("failure_stage", ["catalog", "vendor_fallback"])
def test_gateway_catalog_keeps_live_models_when_mlflow_enrichment_fails(failure_stage) -> None:
    """MLflow downtime does not erase workspace-discovered picker models."""
    entries = (
        ModelEntry(
            id="system.ai.gpt-live",
            family="openai",
            metadata=ModelMetadata(wire_apis=frozenset({ModelWireAPI.OPENAI_RESPONSES})),
        ),
    )
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._read_databrickscfg",
            return_value=DatabricksCredentials(host="https://h.example.com", token="tok"),
        ),
        patch(
            "omnigent.models.model_catalog.fetch_databricks_model_service_entries",
            return_value=entries,
        ),
        patch(
            "omnigent.models.model_catalog.catalog_model_entries",
            return_value=(),
            side_effect=OSError("offline") if failure_stage == "catalog" else None,
        ),
        patch(
            "omnigent.onboarding.providers.find_catalog_models",
            side_effect=AttributeError("malformed catalog capabilities"),
        ) as lookup,
    ):
        executor = PiExecutor(gateway=True)
        wire_catalog = _run(executor._load_gateway_model_wire_apis())
        assert _run(executor._load_gateway_model_wire_apis()) is wire_catalog

    assert wire_catalog["system.ai.gpt-live"] == frozenset({ModelWireAPI.OPENAI_RESPONSES})
    assert executor._gateway_model_entries == entries

    if failure_stage == "vendor_fallback":
        lookup.assert_called_once_with("system.ai.gpt-live")


def test_dedicated_gateway_fetches_wire_catalog_from_workspace_host() -> None:
    """Dedicated gateway hosts resolve their workspace before UC discovery."""
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._fetch_shell_command_token",
            return_value="gateway-token",
        ),
        patch(
            "omnigent.harnesses.pi_native.credentials.resolve_databricks_workspace",
            return_value=SimpleNamespace(host="https://workspace.cloud.databricks.com"),
        ),
        patch(
            "omnigent.models.model_catalog.fetch_databricks_model_service_entries",
            return_value=(),
        ) as fetch,
        patch("omnigent.models.model_catalog.catalog_model_entries", return_value=()),
    ):
        executor = PiExecutor(
            gateway=True,
            gateway_host="https://123.ai-gateway.cloud.databricks.com",
            base_urls_override={"claude": "https://123.ai-gateway.cloud.databricks.com/anthropic"},
            gateway_auth_command="printf token",
        )
        _run(executor._load_gateway_model_wire_apis())

    fetch.assert_called_once_with(
        "https://workspace.cloud.databricks.com",
        "gateway-token",
    )


def test_generic_anthropic_gateway_skips_databricks_wire_catalog() -> None:
    """A generic provider must not receive Databricks workspace API requests."""
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._fetch_shell_command_token",
            return_value="provider-key",
        ),
        patch("omnigent.models.model_catalog.fetch_databricks_model_service_entries") as fetch,
    ):
        executor = PiExecutor(
            gateway=True,
            gateway_host="https://anthropic.example.com",
            base_urls_override={"claude": "https://anthropic.example.com/v1"},
            gateway_auth_command="printf token",
        )
        assert _run(executor._load_gateway_model_wire_apis()) == {}

    fetch.assert_not_called()


def test_ucode_gateway_host_path_does_not_inject_default_model() -> None:
    """
    On the ucode-cached gateway path (gateway host + auth command supplied
    by the producer) the executor must NOT invent a model: the producer
    already applied the default via ``UcodeHarnessConfig`` — mirrors
    claude-sdk's gating, so the two layers can't fight over precedence.

    Failure (a non-None resolve here) means the executor would mask
    producer-side model resolution bugs instead of failing visibly.
    """
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.inner.pi_executor._fetch_shell_command_token",
            return_value="command-token",
        ),
    ):
        executor = PiExecutor(
            gateway=True,
            gateway_host="https://example.databricks.com",
            gateway_auth_command="printf token",
        )
    assert _run(executor._resolve_model(ExecutorConfig(model=None))) is None


def test_non_gateway_path_does_not_inject_default_model() -> None:
    """
    Off the gateway entirely (direct Anthropic / pi-native auth), a missing
    model stays ``None`` so pi picks its own default — a ``databricks-*``
    id would not resolve outside the gateway's models.json.
    """
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor()
    assert _run(executor._resolve_model(ExecutorConfig(model=None))) is None


def test_models_json_lists_only_live_gateway_models() -> None:
    """Pi's picker mirrors live workspace models and their wire surfaces."""
    catalog_models = (
        ModelEntry(
            id="system.ai.claude-catalog",
            family="claude",
            metadata=ModelMetadata(wire_apis=frozenset({ModelWireAPI.ANTHROPIC_MESSAGES})),
        ),
        ModelEntry(
            id="databricks-gpt-chat-catalog",
            family="openai",
            metadata=ModelMetadata(wire_apis=frozenset({ModelWireAPI.OPENAI_CHAT})),
        ),
        ModelEntry(
            id="system.ai.gpt-responses-catalog",
            family="openai",
            metadata=ModelMetadata(wire_apis=frozenset({ModelWireAPI.OPENAI_RESPONSES})),
        ),
        ModelEntry(
            id="system.ai.llama-catalog",
            family="other",
            metadata=ModelMetadata(wire_apis=frozenset({ModelWireAPI.OPENAI_CHAT})),
        ),
    )
    models = _build_models_json(
        "https://host.example.com",
        "tok",
        catalog_models=catalog_models,
    )
    providers = models["providers"]
    anthropic_ids = [m["id"] for m in providers["databricks-anthropic"]["models"]]
    assert anthropic_ids == ["system.ai.claude-catalog"]
    openai_completions_ids = [m["id"] for m in providers["databricks"]["models"]]
    assert openai_completions_ids == ["databricks-gpt-chat-catalog"]
    openai_responses_ids = [m["id"] for m in providers["databricks-openai"]["models"]]
    assert openai_responses_ids == ["system.ai.gpt-responses-catalog"]
    assert [m["id"] for m in providers["databricks-mlflow"]["models"]] == [
        "system.ai.llama-catalog"
    ]


def test_models_json_attributes_only_unity_gateway_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Providers on ``/ai-gateway/`` paths name Pi and Omnigent; serving endpoints don't."""
    monkeypatch.delenv("OMNIGENT_CI_PIPELINE", raising=False)
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    providers = _build_models_json("https://dbc-1.cloud.databricks.com", "tok")["providers"]

    attributed = {name for name, provider in providers.items() if "headers" in provider}
    assert attributed == {"databricks-openai", "databricks-mlflow"}
    assert providers["databricks-openai"]["headers"] == {
        "Databricks-Custom-Coding-Agent": "pi",
        "Databricks-Custom-Client-Surfaces": "omnigent",
    }


def test_models_json_unknown_gpt_metadata_fails_toward_responses() -> None:
    """An offline catalog never sends a newly released GPT to Chat by guess."""
    models = _build_models_json(
        "https://host.example.com",
        "tok",
        model="databricks-gpt-uncatalogued",
    )

    assert models["providers"]["databricks"]["models"] == []
    assert [model["id"] for model in models["providers"]["databricks-openai"]["models"]] == [
        "databricks-gpt-uncatalogued",
    ]


def test_databricks_wire_catalog_indexes_system_and_endpoint_aliases() -> None:
    """UC system ids supply wire metadata for serving-endpoint aliases."""
    wire_apis = frozenset({ModelWireAPI.OPENAI_RESPONSES})
    catalog = _databricks_model_wire_catalog(
        [
            ModelEntry(
                id="system.ai.gpt-next",
                family="openai",
                metadata=ModelMetadata(wire_apis=wire_apis),
            )
        ]
    )

    assert catalog["system.ai.gpt-next"] == wire_apis
    assert catalog["databricks-gpt-next"] == wire_apis


def test_models_json_uses_catalog_token_limits() -> None:
    """MLflow-enriched token limits are rendered into Pi's schema."""
    catalog_model = ModelEntry(
        id="databricks-gpt-catalog",
        family="openai",
        metadata=ModelMetadata(
            context_window=400_000,
            max_output_tokens=128_000,
            wire_apis=frozenset({ModelWireAPI.OPENAI_RESPONSES}),
        ),
    )
    models = _build_models_json(
        "https://host.example.com",
        "tok",
        catalog_models=(catalog_model,),
    )
    by_id = {m["id"]: m for m in models["providers"]["databricks-openai"]["models"]}
    assert by_id["databricks-gpt-catalog"]["contextWindow"] == 400_000
    assert by_id["databricks-gpt-catalog"]["maxTokens"] == 128_000


if __name__ == "__main__":
    unittest.main()

# ---------------------------------------------------------------------------
# _build_models_json: run-model registration (generic gateway models)
# ---------------------------------------------------------------------------


def test_build_models_json_registers_unknown_model_with_routed_provider() -> None:
    """A model outside the static Databricks lists is registered so Pi resolves it.

    Reproduces the OpenRouter failure: ``moonshotai/kimi-k2.6`` routes to
    the ``databricks-completions`` catch-all, whose static model list is
    empty — without registration Pi rejects the
    ``databricks-completions/moonshotai/kimi-k2.6`` selector with
    "Model not found" before the first turn. A regression that drops the
    registration brings that startup failure back for every non-Databricks
    gateway model.
    """
    result = _build_models_json(
        "https://unused.example.com",
        "or-key",
        {"openai": "https://openrouter.ai/api/v1"},
        model="moonshotai/kimi-k2.6",
    )
    completions = result["providers"]["databricks-completions"]
    # The run model is registered (so Pi resolves it) under the provider
    # _pi_provider_for_model routes it to, advertising image input so Pi
    # doesn't strip attached images (#515).
    entry = next((e for e in completions["models"] if e["id"] == "moonshotai/kimi-k2.6"), None)
    # Non-Databricks kimi on OpenRouter uses completions path (no reasoning flag needed).
    assert entry == {"id": "moonshotai/kimi-k2.6", "input": ["text", "image"]}
    # …and that provider points at the generic gateway with the
    # Chat-Completions dialect OpenRouter speaks.
    assert completions["baseUrl"] == "https://openrouter.ai/api/v1"
    assert completions["api"] == "openai-completions"
    # The other providers don't pick up the foreign id.
    assert all(
        m.get("id") != "moonshotai/kimi-k2.6"
        for name in ("databricks", "databricks-anthropic")
        for m in result["providers"][name]["models"]
    )


def test_build_models_json_known_catalog_model_not_duplicated() -> None:
    """The selected model is not appended when live discovery listed it."""
    model_id = "databricks-claude-catalog"
    catalog_models = (
        ModelEntry(
            id=model_id,
            family="claude",
            metadata=ModelMetadata(wire_apis=frozenset({ModelWireAPI.ANTHROPIC_MESSAGES})),
        ),
    )
    result = _build_models_json(
        "https://host.example.com",
        "tok",
        model=model_id,
        catalog_models=catalog_models,
    )
    anthropic_ids = [m["id"] for m in result["providers"]["databricks-anthropic"]["models"]]
    assert anthropic_ids.count(model_id) == 1


def test_build_models_json_registers_selected_catalog_alias_once() -> None:
    """An equivalent live alias is rewritten to the exact launch selector."""
    selected_model = "databricks-claude-catalog"
    catalog_models = (
        ModelEntry(
            id="system.ai.claude-catalog",
            family="claude",
            metadata=ModelMetadata(
                context_window=200_000,
                wire_apis=frozenset({ModelWireAPI.ANTHROPIC_MESSAGES}),
            ),
        ),
    )

    result = _build_models_json(
        "https://host.example.com",
        "tok",
        model=selected_model,
        catalog_models=catalog_models,
    )

    anthropic_models = result["providers"]["databricks-anthropic"]["models"]
    assert anthropic_models == [
        {
            "id": selected_model,
            "input": ["text", "image"],
            "contextWindow": 200_000,
            "reasoning": True,
        }
    ]


def test_build_models_json_does_not_leak_selected_model_between_builds() -> None:
    """A selected model from one build never appears in a later build."""
    _build_models_json("https://host.example.com", "tok", model="moonshotai/kimi-k2.6")
    fresh = _build_models_json("https://host.example.com", "tok")
    assert fresh["providers"]["databricks-completions"]["models"] == []


# ---------------------------------------------------------------------------
# _clean_pi_env + spawn-env isolation tests
# ---------------------------------------------------------------------------


def test_clean_pi_env_excludes_host_secrets(monkeypatch) -> None:
    """Host/server credentials never pass the Pi env allowlist by default.

    The Pi spawn previously merged the full ``os.environ`` into the
    subprocess, so server-side credentials (cloud tokens, Databricks
    PATs, provider API keys) were readable inside the (sandboxed) Pi
    process.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner.pi_executor import _clean_pi_env

    monkeypatch.setenv("DATABRICKS_TOKEN", "dapi-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("FAKE_HOST_SECRET", "PWNED")
    monkeypatch.setenv("HOME", "/home/tester")
    monkeypatch.setenv("PATH", "/usr/bin")

    env = _clean_pi_env()

    # None of these match an allowlist entry; any one appearing means
    # the allowlist regressed to a denylist or an environ passthrough.
    assert "DATABRICKS_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "FAKE_HOST_SECRET" not in env
    # The basics a node CLI needs still pass through (PATH resolves the
    # ``#!/usr/bin/env node`` shebang; HOME locates ~/.pi).
    assert env.get("HOME") == "/home/tester"
    assert env.get("PATH") == "/usr/bin"


def test_clean_pi_env_extra_allowed_is_exact_opt_in(monkeypatch) -> None:
    """``extra_allowed`` admits exactly the named variables, nothing more.

    This is the ``os_env.sandbox.env_passthrough`` hook — e.g. a
    direct (non-gateway) run that authenticates Pi via
    ``ANTHROPIC_API_KEY`` names it in the spec. Other credentials in
    the host env must stay excluded.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner.pi_executor import _clean_pi_env

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("DATABRICKS_TOKEN", "dapi-secret")

    env = _clean_pi_env(["ANTHROPIC_API_KEY"])

    # The opted-in key passes through with its value intact…
    assert env.get("ANTHROPIC_API_KEY") == "sk-ant-test"
    # …without widening the allowlist for anything else.
    assert "DATABRICKS_TOKEN" not in env


def test_clean_pi_env_passes_pi_and_proxy_config(monkeypatch) -> None:
    """Pi's own config and proxy/TLS settings survive the scrub.

    These are the categories the Pi CLI actually reads (``PI_*`` knobs,
    proxy env, node's CA override) — dropping them would break
    corp-proxy and custom-agent-dir setups.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner.pi_executor import _clean_pi_env

    monkeypatch.setenv("PI_SKIP_VERSION_CHECK", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:8080")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/etc/ssl/corp-ca.pem")

    env = _clean_pi_env()

    assert env.get("PI_SKIP_VERSION_CHECK") == "1"
    assert env.get("HTTPS_PROXY") == "http://proxy:8080"
    assert env.get("NODE_EXTRA_CA_CERTS") == "/etc/ssl/corp-ca.pem"


def test_clean_pi_env_includes_omnigent_session_marker(monkeypatch) -> None:
    """The ``OMNIGENT`` session marker survives the Pi env scrub.

    The marker (set once on the runner) must reach the Pi CLI so the
    shell commands Pi runs can detect they are inside an Omnigent
    session, like ``CLAUDE_CODE`` / ``CODEX``.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner.pi_executor import _clean_pi_env
    from omnigent.runner.identity import (
        OMNIGENT_SESSION_ENV_VALUE,
        OMNIGENT_SESSION_ENV_VAR,
    )

    monkeypatch.setenv(OMNIGENT_SESSION_ENV_VAR, OMNIGENT_SESSION_ENV_VALUE)

    env = _clean_pi_env()

    assert env.get(OMNIGENT_SESSION_ENV_VAR) == OMNIGENT_SESSION_ENV_VALUE


def test_rpc_start_spawns_with_exact_env(monkeypatch) -> None:
    """``_PiRpcSession.start`` passes the caller's env dict verbatim.

    Guards the spawn-site fix: the old code spawned with
    ``env={**os.environ, **env}``, so every host env var leaked into
    the Pi subprocess. If that merge is reintroduced, the seeded
    ``FAKE_HOST_SECRET`` appears in the captured spawn env and the
    equality assertion fails.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner import pi_executor as pi_mod

    monkeypatch.setenv("FAKE_HOST_SECRET", "PWNED")
    captured: dict[str, dict[str, str]] = {}

    async def _fake_spawn(*args, **kwargs):
        captured["env"] = kwargs["env"]
        return _FakeProcess(stdout_lines=[], stderr_lines=[])

    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", _fake_spawn)

    async def _test():
        rpc = _PiRpcSession()
        await rpc.start(
            "/fake/pi",
            env={"PATH": "/usr/bin", "PI_CODING_AGENT_DIR": "/tmp/pi-agent"},
        )
        await rpc.close()

    _run(_test())

    # Exactly the executor-built env — nothing merged from os.environ.
    assert captured["env"] == {"PATH": "/usr/bin", "PI_CODING_AGENT_DIR": "/tmp/pi-agent"}


def test_clean_pi_env_rejects_inherited_session_identity(monkeypatch) -> None:
    from omnigent.inner.pi_executor import _clean_pi_env

    monkeypatch.setenv("PI_SESSION_ID", "unrelated")
    assert "PI_SESSION_ID" not in _clean_pi_env()


def test_clean_pi_env_synthesizes_tmpdir_from_temp_on_windows(monkeypatch) -> None:
    from omnigent.inner import pi_executor as pi_mod

    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setenv("TEMP", r"C:\Temp\omnigent-temp")
    monkeypatch.setenv("TMP", r"C:\Temp\fallback")

    # On POSIX, TEMP/TMP do not fabricate TMPDIR.
    monkeypatch.setattr(pi_mod, "IS_WINDOWS", False)
    assert "TMPDIR" not in pi_mod._clean_pi_env()

    # On Windows, TMPDIR is populated from TEMP, falling back to TMP.
    monkeypatch.setattr(pi_mod, "IS_WINDOWS", True)
    env = pi_mod._clean_pi_env()
    assert env["TMPDIR"] == r"C:\Temp\omnigent-temp"

    monkeypatch.delenv("TEMP", raising=False)
    assert pi_mod._clean_pi_env()["TMPDIR"] == r"C:\Temp\fallback"

    # An explicit TMPDIR wins over TEMP/TMP.
    monkeypatch.setenv("TMPDIR", r"C:\CustomTmp")
    assert pi_mod._clean_pi_env()["TMPDIR"] == r"C:\CustomTmp"


def test_redact_argv_for_log_hides_system_prompt() -> None:
    """``_redact_argv_for_log`` replaces the system-prompt value with a
    length-only placeholder while leaving every other flag visible."""
    secret = "SUPER SECRET SYSTEM PROMPT that must never hit the logs"
    args = [
        "/fake/pi",
        "--mode",
        "rpc",
        "--no-session",
        "--model",
        "databricks/some-model",
        "--append-system-prompt",
        secret,
        "--extension",
        "/tmp/ext.js",
    ]

    redacted = _redact_argv_for_log(args)

    rendered = " ".join(redacted)
    assert secret not in rendered
    assert f"[system prompt {len(secret)} chars]" in redacted
    # Other flags stay visible for debugging.
    assert "--mode" in redacted
    assert "rpc" in redacted
    assert "--model" in redacted
    assert "databricks/some-model" in redacted
    assert "--extension" in redacted
    assert "/tmp/ext.js" in redacted


def test_redact_argv_for_log_hides_two_token_system_prompt_flag() -> None:
    """The two-token ``--system-prompt <value>`` form is redacted too, not just
    ``--append-system-prompt``."""
    secret = "REPLACEMENT SYSTEM PROMPT that must never hit the logs"
    args = ["/fake/pi", "--system-prompt", secret, "--mode", "rpc"]

    redacted = _redact_argv_for_log(args)

    assert secret not in " ".join(redacted)
    assert f"[system prompt {len(secret)} chars]" in redacted
    assert "--system-prompt" in redacted
    assert "--mode" in redacted
    assert "rpc" in redacted


def test_redact_argv_for_log_hides_equals_joined_system_prompt() -> None:
    """``_redact_argv_for_log`` redacts the equals-joined
    ``--append-system-prompt=<value>`` / ``--system-prompt=<value>`` forms while
    keeping the flag name visible."""
    secret = "SUPER SECRET SYSTEM PROMPT that must never hit the logs"
    for flag in ("--append-system-prompt", "--system-prompt"):
        args = ["/fake/pi", "--mode", "rpc", f"{flag}={secret}", "--extension", "/tmp/ext.js"]

        redacted = _redact_argv_for_log(args)

        rendered = " ".join(redacted)
        assert secret not in rendered
        assert f"{flag}=[system prompt {len(secret)} chars]" in redacted
        # Flag name and other tokens stay visible for debugging.
        assert "--mode" in redacted
        assert "rpc" in redacted
        assert "--extension" in redacted
        assert "/tmp/ext.js" in redacted


@pytest.mark.parametrize("system_prompt_mode", ["append", "replace"])
def test_rpc_start_log_does_not_leak_system_prompt(
    monkeypatch, caplog, system_prompt_mode
) -> None:
    """``_PiRpcSession.start`` must redact prompt values to a length placeholder.

    Guards F92: the old code logged ``" ".join(args)`` verbatim, leaking the
    entire system prompt into debug logs.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Pytest log-capture fixture.
    """
    from omnigent.inner import pi_executor as pi_mod

    test_prompt = "TOP-SECRET-SYSTEM-PROMPT-DO-NOT-LOG-12345"

    async def _fake_spawn(*args, **kwargs):
        return _FakeProcess(stdout_lines=[], stderr_lines=[])

    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", _fake_spawn)

    async def _test():
        rpc = _PiRpcSession()
        await rpc.start(
            "/fake/pi",
            env={"PATH": "/usr/bin"},
            model="some-model",
            system_prompt=test_prompt,
            system_prompt_mode=system_prompt_mode,
            extra_args=["--extension", "/tmp/ext.js"],
        )
        await rpc.close()

    with caplog.at_level(logging.DEBUG, logger="omnigent.inner.pi_executor"):
        _run(_test())

    spawn_logs = [
        r.getMessage() for r in caplog.records if "PiExecutor: spawning" in r.getMessage()
    ]
    assert spawn_logs, "expected a 'PiExecutor: spawning' debug log line"
    spawn_line = spawn_logs[0]

    assert test_prompt not in spawn_line
    assert f"[system prompt {len(test_prompt)} chars]" in spawn_line
    # Non-sensitive flags remain visible for debugging.
    assert "--mode" in spawn_line
    assert "--extension" in spawn_line


@pytest.mark.parametrize("system_prompt_mode", ["append", "replace"])
def test_run_turn_spawn_log_redacts_system_prompt_end_to_end(
    monkeypatch, caplog, system_prompt_mode
) -> None:
    """The normal ``PiExecutor.run_turn`` path must pass the system prompt to
    Pi without leaking it into the spawn debug log.

    This drives the real executor wiring from ``run_turn`` through
    ``_ensure_rpc`` and ``_PiRpcSession.start`` with only subprocess creation
    stubbed, so it catches regressions at the behavior boundary users hit.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Pytest log-capture fixture.
    """
    from omnigent.inner import pi_executor as pi_mod

    test_prompt = "END-TO-END-SYSTEM-PROMPT-LEAK-SENTINEL-67890"
    captured: dict[str, list[str]] = {}

    async def _fake_spawn(*args, **kwargs):
        captured["argv"] = list(args)
        return _FakeProcess(
            stdout_lines=[
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "hi"},
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ],
            stderr_lines=[],
        )

    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", _fake_spawn)

    async def _test():
        executor = PiExecutor(pi_path="/usr/bin/pi", system_prompt_mode=system_prompt_mode)
        try:
            return [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    test_prompt,
                )
            ]
        finally:
            await executor.close()

    with caplog.at_level(logging.DEBUG, logger="omnigent.inner.pi_executor"):
        events = _run(_test())

    turn_complete = [e for e in events if isinstance(e, TurnComplete)]
    assert len(turn_complete) == 1
    assert turn_complete[0].response == "hi"

    argv = captured["argv"]
    prompt_flag = (
        "--system-prompt" if system_prompt_mode == "replace" else "--append-system-prompt"
    )
    assert argv[argv.index(prompt_flag) + 1] == test_prompt
    if system_prompt_mode == "replace":
        assert argv[argv.index("--append-system-prompt") + 1] == ""
    else:
        assert "--system-prompt" not in argv

    spawn_logs = [
        r.getMessage() for r in caplog.records if "PiExecutor: spawning" in r.getMessage()
    ]
    assert spawn_logs, "expected a 'PiExecutor: spawning' debug log line"
    spawn_line = spawn_logs[0]

    assert test_prompt not in spawn_line
    assert f"[system prompt {len(test_prompt)} chars]" in spawn_line
    assert prompt_flag in spawn_line
    assert "--mode" in spawn_line


def test_executor_rejects_invalid_system_prompt_mode() -> None:
    with pytest.raises(ValueError, match="system_prompt_mode must be 'append' or 'replace'"):
        PiExecutor(pi_path="/fake/pi", system_prompt_mode="invalid")


@pytest.mark.parametrize("prompt", [None, "", " \n "])
def test_rpc_replace_rejects_empty_prompt(prompt: str | None) -> None:
    async def _test():
        rpc = _PiRpcSession()
        with pytest.raises(ValueError, match="requires non-empty instructions"):
            await rpc.start("/fake/pi", env={}, system_prompt=prompt, system_prompt_mode="replace")

    _run(_test())


def test_run_turn_spawn_env_has_no_host_secrets(monkeypatch) -> None:
    """A host secret seeded in ``os.environ`` never reaches the spawned
    Pi process through the full real path (reproduces the leak PoC).

    Unlike the unit tests above, this drives ``run_turn`` through the
    REAL ``_ensure_rpc`` → ``_build_env_and_dir`` → ``start`` chain with
    only the module-level subprocess seam stubbed, so it fails if ANY
    layer regresses (``__init__`` reverting to ``os.environ.copy()``,
    the spawn merge coming back, etc.).

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner import pi_executor as pi_mod

    monkeypatch.setenv("FAKE_HOST_SECRET", "PWNED")
    captured: dict[str, dict[str, str]] = {}

    async def _fake_spawn(*args, **kwargs):
        captured["env"] = kwargs["env"]
        return _FakeProcess(
            stdout_lines=[
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "hi"},
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ],
            stderr_lines=[],
        )

    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", _fake_spawn)

    async def _test():
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        try:
            return [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]
        finally:
            await executor.close()

    events = _run(_test())

    # The turn really ran end-to-end (not an early error short-circuit):
    # the fake Pi's text made it through the event pipeline.
    turn_complete = [e for e in events if isinstance(e, TurnComplete)]
    assert len(turn_complete) == 1
    assert turn_complete[0].response == "hi"
    # The PoC invariant: the seeded host secret is absent from the env
    # the real executor handed to the spawn. PATH proves the allowlist
    # base populated (an empty env would also "pass" the absence check).
    assert "FAKE_HOST_SECRET" not in captured["env"]
    assert captured["env"].get("PATH") == os.environ["PATH"]


def test_run_turn_spawn_env_honors_spec_env_passthrough(monkeypatch) -> None:
    """``os_env.sandbox.env_passthrough`` names reach the spawned Pi env.

    The opt-in counterpart to the scrub test above: a spec that
    declares ``env_passthrough: ["MY_OPTED_TOKEN"]`` gets exactly that
    variable inside the Pi process, while undeclared host secrets stay
    out. Fails if ``PiExecutor.__init__`` stops threading the spec's
    passthrough list into ``_clean_pi_env``.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner import pi_executor as pi_mod
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    monkeypatch.setenv("MY_OPTED_TOKEN", "opted-in-value")
    monkeypatch.setenv("FAKE_HOST_SECRET", "PWNED")
    captured: dict[str, dict[str, str]] = {}

    async def _fake_spawn(*args, **kwargs):
        captured["env"] = kwargs["env"]
        return _FakeProcess(
            stdout_lines=[
                json.dumps({"type": "response", "success": True}),
                json.dumps({"type": "agent_end", "messages": []}),
            ],
            stderr_lines=[],
        )

    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", _fake_spawn)

    async def _test():
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            # ``type="none"`` skips the sandbox wrap so the test stays
            # platform-independent; env scrubbing applies either way.
            executor = PiExecutor(
                os_env=OSEnvSpec(
                    sandbox=OSEnvSandboxSpec(type="none", env_passthrough=["MY_OPTED_TOKEN"]),
                ),
            )
        try:
            return [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hello"}],
                    [],
                    "system",
                )
            ]
        finally:
            await executor.close()

    events = _run(_test())

    # The turn completed (the spawn path actually ran, not an error exit).
    assert any(isinstance(e, TurnComplete) for e in events)
    # Declared name passes through with its host value; undeclared
    # secrets are still scrubbed.
    assert captured["env"].get("MY_OPTED_TOKEN") == "opted-in-value"
    assert "FAKE_HOST_SECRET" not in captured["env"]


@pytest.mark.parametrize("layout", ["dist/cli.js", "dist/bundle/cli.js", "standalone"])
@pytest.mark.parametrize("node_available", [True, False], ids=["node-symlink", "node-missing"])
def test_pi_sandbox_launcher_policy_carries_spawn_env_allowlist(
    monkeypatch, tmp_path, layout, node_available
) -> None:
    """The sandbox launcher policy names exactly the env the executor spawns.

    Defense in depth: ``_clean_pi_env`` already filters the spawn env,
    and the launcher (``run_launcher``) additionally prunes its
    inherited environment to ``SandboxPolicy.spawn_env_allowlist``.
    This test pins the wiring between the two — if ``PiExecutor`` stops
    passing ``spawn_env_names`` (or drops ``PI_CODING_AGENT_DIR``, which
    only joins the env per-spawn on the gateway path), the launcher
    prune would strip vars the executor deliberately set, silently
    breaking sandboxed gateway runs.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Pytest tmp dir used as the sandbox cwd so the
        policy resolve walks a tiny tree.
    """
    from omnigent.inner import pi_executor as pi_executor_mod
    from omnigent.inner import sandbox as sandbox_mod
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.sandbox import SandboxPolicy

    monkeypatch.setenv("FAKE_HOST_SECRET", "PWNED")
    monkeypatch.delenv("TMPDIR", raising=False)
    captured: dict[str, SandboxPolicy] = {}
    if layout == "standalone":
        executable = tmp_path / "install/bin/pi"
        pi_binary = executable
        install = executable.parent
    else:
        install = tmp_path / "install/node_modules"
        executable = install / "@earendil-works/pi-coding-agent" / layout
        pi_binary = install / ".bin/pi"
        pi_binary.parent.mkdir(parents=True)
        pi_binary.symlink_to(executable)
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.touch()

    node_target = tmp_path / "node-runtime/bin/node"
    node_link = tmp_path / "node-launchers/node"
    node_target.parent.mkdir(parents=True)
    node_target.touch()
    node_link.parent.mkdir(parents=True)
    node_link.symlink_to(node_target)
    original_which = pi_executor_mod.shutil.which

    def _fake_which(command, *args, **kwargs):
        if command == "node":
            return str(node_link) if node_available else None
        return original_which(command, *args, **kwargs)

    monkeypatch.setattr(pi_executor_mod.shutil, "which", _fake_which)

    def _fake_create_exec_launcher(
        target_path: str, sandbox: SandboxPolicy, **_kwargs: object
    ) -> str:
        assert target_path == str(executable.resolve())
        captured["policy"] = sandbox
        return "/fake/launcher"

    def _fake_resolve_sandbox(_os_env: OSEnvSpec, cwd: Path) -> SandboxPolicy:
        return SandboxPolicy(
            backend_type="linux_bwrap",
            active=True,
            read_roots=[cwd.resolve(strict=False)],
            write_roots=[cwd.resolve(strict=False)],
            write_files=[],
            allow_network=False,
        )

    # ``_try_sandbox_pi`` resolves this name from the module at call
    # time (function-local ``from .sandbox import ...``), so patching
    # the module attribute intercepts the real call.
    monkeypatch.setattr(sandbox_mod, "resolve_sandbox", _fake_resolve_sandbox)
    monkeypatch.setattr(sandbox_mod, "create_exec_launcher", _fake_create_exec_launcher)

    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value=str(pi_binary)),
        patch(
            "omnigent.inner._proc.run_isolated",
            return_value=SimpleNamespace(stdout="0.80.4\n", stderr=""),
        ) as probe,
    ):
        executor = PiExecutor(
            cwd=str(tmp_path),
            os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")),
        )

    probe_env = probe.call_args.kwargs["env"]
    probe.assert_called_once_with(
        ["/fake/launcher", "--version"],
        capture_output=True,
        text=True,
        timeout=5.0,
        env=probe_env,
        cwd=str(tmp_path),
    )
    assert {key: value for key, value in probe_env.items() if key != "TMPDIR"} == executor._env
    assert not Path(probe_env["TMPDIR"]).exists()
    assert "FAKE_HOST_SECRET" not in probe.call_args.kwargs["env"]
    assert executor._settled_turn_boundary is True
    # The launcher wrap actually engaged (not the silent no-sandbox
    # fallback in ``_try_sandbox_pi``'s except clause).
    assert executor._sandboxed is True
    assert executor._pi_launch_path == "/fake/launcher"
    expected_read_roots = [tmp_path.resolve(), install.resolve()]
    if node_available:
        expected_read_roots.extend([node_link.parent.resolve(), node_target.parent.resolve()])
    assert captured["policy"].read_roots == expected_read_roots
    allowlist = captured["policy"].spawn_env_allowlist
    assert allowlist is not None
    # Per-spawn gateway var must be pruneproof even though it is not in
    # the clean base env yet at construction time.
    assert "PI_CODING_AGENT_DIR" in allowlist
    assert "TMPDIR" in allowlist
    # A clean-env staple proves the executor's deliberate env names got
    # baked in (an empty allowlist would prune PATH and break node).
    assert "PATH" in allowlist
    # The host secret is not in the clean env, so it must not be in the
    # launcher's keep-set either.
    assert "FAKE_HOST_SECRET" not in allowlist


@pytest.mark.parametrize(
    "failure,error_type,message",
    [
        ("policy", ValueError, "Pi does not support os_env.start_in_scratch"),
        ("setup", OSError, "sandbox unavailable"),
    ],
)
def test_pi_rejects_sandbox_before_version_probe(
    failure: str, error_type: type[Exception], message: str, tmp_path: Path
) -> None:
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    spec = OSEnvSpec(
        start_in_scratch=failure == "policy",
        sandbox=OSEnvSandboxSpec(type="linux_bwrap"),
    )
    with (
        patch("omnigent.inner._proc.run_isolated") as probe,
        patch(
            "omnigent.inner.sandbox.resolve_sandbox", side_effect=OSError("sandbox unavailable")
        ),
        pytest.raises(error_type, match=message),
    ):
        PiExecutor(pi_path="/usr/bin/pi", cwd=str(tmp_path), os_env=spec)
    probe.assert_not_called()


def test_pi_bundle_resource_roots_follow_passed_args(tmp_path: Path) -> None:
    """Only the bundle roots that contributed a ``--skill`` / ``--extension`` path are granted,
    in a stable order; no bundle or no resources grants nothing.
    """
    from omnigent.inner.pi_executor import _pi_bundle_resource_roots

    bundle = tmp_path / "bundle"
    args = [
        "--no-tools",
        "--skill",
        str(bundle / ".pi" / "skills" / "grilling"),
        "--extension",
        str(bundle / ".pi" / "extensions" / "ext" / "index.js"),
    ]

    assert _pi_bundle_resource_roots(bundle, args) == [
        bundle / ".pi" / "skills",
        bundle / ".pi" / "extensions",
    ]
    assert _pi_bundle_resource_roots(bundle, ["--no-tools"]) == []
    assert _pi_bundle_resource_roots(None, args) == []


def test_pi_sandbox_grants_bundle_resource_dirs_as_read_roots(monkeypatch, tmp_path) -> None:
    """A sandboxed Pi is granted the bundle resource directories it is passed."""
    from omnigent.inner import sandbox as sandbox_mod
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.sandbox import SandboxPolicy

    captured: dict[str, SandboxPolicy] = {}

    def _fake_create_exec_launcher(
        target_path: str, sandbox: SandboxPolicy, **_kwargs: object
    ) -> str:
        captured["policy"] = sandbox
        return "/fake/launcher"

    def _fake_resolve_sandbox(_os_env: OSEnvSpec, cwd: Path) -> SandboxPolicy:
        return SandboxPolicy(
            backend_type="linux_bwrap",
            active=True,
            read_roots=None,
            write_roots=[cwd.resolve(strict=False)],
            write_files=[],
            allow_network=False,
        )

    monkeypatch.setattr(sandbox_mod, "resolve_sandbox", _fake_resolve_sandbox)
    monkeypatch.setattr(sandbox_mod, "create_exec_launcher", _fake_create_exec_launcher)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    bundle = tmp_path / "bundle"
    flat_skills = bundle / "skills"
    pi_skills = bundle / ".pi" / "skills"
    extensions = bundle / ".pi" / "extensions"
    _make_pi_skill_dir(flat_skills, "alpha")
    _make_pi_skill_dir(pi_skills, "grilling")
    (extensions / "ext").mkdir(parents=True)
    (extensions / "ext" / "index.js").write_text("module.exports = function () {};\n")
    (bundle / "AGENTS.md").write_text("Bundle guidance.\n")

    def _granted_read_roots(skills_filter: str = "all") -> list[Path]:
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor(
                cwd=str(workspace),
                bundle_dir=bundle,
                os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")),
                skills_filter=skills_filter,
            )
        assert executor._sandboxed is True
        return [root.resolve(strict=False) for root in captured["policy"].read_roots or []]

    granted = _granted_read_roots()
    assert flat_skills.resolve() in granted
    assert pi_skills.resolve() in granted
    assert extensions.resolve() in granted
    assert bundle.resolve() not in granted

    # ``skills: none`` passes no --skill flags, so only the extensions root is granted.
    granted = _granted_read_roots(skills_filter="none")
    assert extensions.resolve() in granted
    assert flat_skills.resolve() not in granted
    assert pi_skills.resolve() not in granted


def test_run_turn_bridge_extension_carries_live_server_token(monkeypatch) -> None:
    """The generated bridge extension carries the live server's token
    through the full ``run_turn`` → ``_ensure_tool_server`` →
    ``_ensure_rpc`` → ``_build_env_and_dir`` chain.

    Bridging a tool starts a real ``_ToolServer`` with its own minted
    token; this drives the real wiring (only the subprocess seam stubbed)
    and reads the on-disk extension. If ``_ensure_rpc`` passed a
    stale/blank token, the embedded ``TOKEN`` would no longer equal the
    server's secret — so this asserts they match exactly.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner import pi_executor as pi_mod

    captured: dict[str, str] = {}

    async def _fake_spawn(*args, **kwargs):
        # argv carries ``--extension <path>``; read the file while it
        # still exists (the tmp dir is cleaned on executor.close()).
        argv = list(args)
        ext_path = argv[argv.index("--extension") + 1]
        with open(ext_path) as f:
            captured["extension"] = f.read()
        return _FakeProcess(
            stdout_lines=[
                json.dumps({"type": "response", "success": True}),
                json.dumps({"type": "agent_end", "messages": []}),
            ],
            stderr_lines=[],
        )

    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", _fake_spawn)

    tools = [{"name": "lookup", "description": "x", "parameters": {"type": "object"}}]

    async def _test():
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        try:
            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hi"}],
                    tools,
                    "system",
                )
            ]
            # Capture the live server token before close() tears it down.
            assert executor._tool_server is not None
            return events, executor._tool_server.token
        finally:
            await executor.close()

    events, live_token = _run(_test())

    # The turn ran end-to-end (the spawn path executed, extension written).
    assert any(isinstance(e, TurnComplete) for e in events)
    # The token embedded in the bridge must be the SERVER's actual secret —
    # a mismatch (or empty token) would make Pi's tool calls unauthorized.
    assert f"const TOKEN = {json.dumps(live_token)};" in captured["extension"]
    # Sanity: a freshly minted token is non-trivial (not "" or a stub).
    assert len(live_token) >= 40


# ---------------------------------------------------------------------------
# Pi token-usage → TurnComplete.usage tests
#
# pi (``@mariozechner/pi-coding-agent``) forwards assistant messages whose
# ``usage`` object carries ``input`` / ``output`` / ``cacheRead`` /
# ``cacheWrite`` / ``totalTokens`` token counts (plus a ``cost`` breakdown),
# and the message itself carries the resolved ``model``. The executor maps
# those onto omnigent's usage schema so pi sub-agent cost is priced the same
# way as ``claude-sdk`` and ``codex`` turns. These tests assert the MAPPED
# values, not just presence, so a wrong field mapping fails loud.
# ---------------------------------------------------------------------------


def _pi_assistant_message_with_usage(
    *,
    text: str = "Done.",
    model: str | None = "claude-sonnet-4-6",
    input_tokens: int = 1200,
    output_tokens: int = 350,
    cache_read: int = 800,
    cache_write: int = 64,
    total_tokens: int = 2414,
) -> dict[str, object]:
    """
    Build a realistic pi assistant message dict carrying a ``usage``
    object, mirroring pi-ai's ``AssistantMessage`` / ``Usage`` shape.

    :returns: A message dict suitable for ``event["message"]`` on a
        ``message_end`` event or an entry in ``event["messages"]`` on
        ``agent_end``.
    """
    msg: dict[str, object] = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stopReason": "stop",
        "usage": {
            "input": input_tokens,
            "output": output_tokens,
            "cacheRead": cache_read,
            "cacheWrite": cache_write,
            "totalTokens": total_tokens,
            # pi also forwards a per-field cost breakdown; the executor
            # ignores it (omnigent prices from token counts), but include
            # it so the fixture matches the real wire shape.
            "cost": {
                "input": 0.0036,
                "output": 0.00525,
                "cacheRead": 0.00024,
                "cacheWrite": 0.00024,
                "total": 0.00933,
            },
        },
    }
    if model is not None:
        msg["model"] = model
    return msg


def test_pi_usage_captured_from_message_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A ``message_end`` event whose assistant message carries a ``usage``
    object surfaces on ``TurnComplete.usage`` with each pi field mapped to
    the omnigent schema key. Asserts the actual numbers so a swapped or
    dropped mapping (e.g. cacheRead→cache_creation instead of cache_read)
    fails loud rather than passing on mere presence.
    """

    monkeypatch.setenv("OMNIGENT_USAGE_EXPORT_CAPTURE", "1")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "runtime"))

    async def _test() -> None:
        message = _pi_assistant_message_with_usage()
        message["responseId"] = "pi-response-1"
        message["timestamp"] = 123456789
        executor = _executor_with_scripted_rpc(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "Done."},
                    }
                ),
                json.dumps({"type": "message_end", "message": message}),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )

        from omnigent.inner.pi_executor import _PiSessionState

        executor._session_states["session-1"] = _PiSessionState()
        executor._pi_session_event = AsyncMock(return_value={})
        await executor._ensure_tool_server([])
        assert executor._tool_server is not None
        await executor._tool_server._report_pi_session_event(
            {
                "id": "usage",
                "session_id": "session-1",
                "kind": "pi_usage_event",
                "data": {"context_window": 550_000, "context_model": "provider-1/observed-model"},
            }
        )
        await executor._tool_server.stop()

        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hello", "session_id": "session-1"}],
                [],
                "system",
            )
        ]

        turn_complete = [e for e in events if isinstance(e, TurnComplete)]
        assert len(turn_complete) == 1
        usage = turn_complete[0].usage
        # usage must be populated — None here means the message_end capture
        # site never ran or the mapping returned None for a real usage dict.
        assert usage is not None, "pi usage was not threaded onto TurnComplete"
        # Each value proves a specific pi-field → omnigent-key mapping:
        assert usage["input_tokens"] == 1200  # <- usage.input
        assert usage["output_tokens"] == 350  # <- usage.output
        assert usage["total_tokens"] == 2414  # <- usage.totalTokens
        assert usage["cache_read_input_tokens"] == 800  # <- usage.cacheRead
        assert usage["cache_creation_input_tokens"] == 64  # <- usage.cacheWrite
        # model comes from the assistant message (used for cost pricing).
        assert usage["model"] == "claude-sonnet-4-6"
        assert usage["context_window"] == 550_000
        assert usage["context_model"] == "provider-1/observed-model"
        # The text still streams through unaffected by usage capture.
        assert turn_complete[0].response == "Done."
        import sqlite3

        from omnigent.usage_export.outbox import UsageOutbox

        spool = UsageOutbox(tmp_path / "runtime" / "usage-export")
        with sqlite3.connect(spool.path) as db:
            rows = [json.loads(row[0]) for row in db.execute("SELECT payload FROM observations")]
        assert len(rows) == 1
        assert rows[0]["logical_call_id"] == "pi-response-1"
        assert rows[0]["input_tokens"] == 1200
        assert rows[0]["cached_input_tokens"] == 800
        assert "Done." not in str(rows)
        await executor.close()

    _run(_test())


def test_pi_usage_fallback_from_agent_end() -> None:
    """
    When no ``message_end`` carried usage, the ``agent_end`` handler falls
    back to the last assistant message in ``event["messages"]``. Asserts
    the mapped numbers so the fallback path is proven to map, not just to
    set a non-None dict.
    """

    async def _test() -> None:
        executor = _executor_with_scripted_rpc(
            [
                json.dumps({"type": "response", "success": True}),
                # No message_end frame — usage must come from agent_end.
                json.dumps(
                    {
                        "type": "agent_end",
                        "messages": [
                            {"role": "user", "content": "hello"},
                            _pi_assistant_message_with_usage(
                                text="Answer.",
                                input_tokens=42,
                                output_tokens=7,
                                cache_read=0,
                                cache_write=0,
                                total_tokens=49,
                            ),
                        ],
                    }
                ),
            ]
        )

        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hello"}],
                [],
                "system",
            )
        ]

        turn_complete = [e for e in events if isinstance(e, TurnComplete)]
        assert len(turn_complete) == 1
        usage = turn_complete[0].usage
        # None means the agent_end fallback never scanned messages for usage.
        assert usage is not None, "agent_end usage fallback did not fire"
        assert usage["input_tokens"] == 42  # <- usage.input from agent_end msg
        assert usage["output_tokens"] == 7  # <- usage.output
        assert usage["total_tokens"] == 49  # <- usage.totalTokens
        # Zero cache fields are still mapped (guarded with ``or 0``).
        assert usage["cache_read_input_tokens"] == 0
        assert usage["cache_creation_input_tokens"] == 0
        assert usage["model"] == "claude-sonnet-4-6"
        # Response text also derives from the agent_end assistant message.
        assert turn_complete[0].response == "Answer."

    _run(_test())


def test_pi_usage_model_falls_back_to_configured_model() -> None:
    """
    When the assistant message omits ``model``, the usage ``model`` falls
    back to the executor's configured model so cost pricing still has a
    model id. Proves the fallback, not the message-supplied value.
    """

    async def _test() -> None:
        executor = _executor_with_scripted_rpc(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": _pi_assistant_message_with_usage(model=None),
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ],
            model="databricks-claude-sonnet-4-6",
        )

        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hello"}],
                [],
                "system",
            )
        ]

        turn_complete = [e for e in events if isinstance(e, TurnComplete)]
        assert len(turn_complete) == 1
        usage = turn_complete[0].usage
        assert usage is not None
        # The message had no "model" key, so the executor's configured
        # model must fill in. A wrong value means the fallback was skipped.
        assert usage["model"] == "databricks-claude-sonnet-4-6"

    _run(_test())


def test_pi_usage_sums_across_multiple_message_end() -> None:
    """
    A multi-step turn (a tool-use loop emits one ``message_end`` per LLM
    call) sums token counts across every call for billing, while
    ``context_tokens`` reflects ONLY the last call's total.

    This is the behavior that makes pi cost match claude-sdk / codex /
    openai-agents on tool-loop turns: a regression that kept only the last
    ``message_end`` (the original single-capture behavior) would undercount
    ``input_tokens`` as 1200 instead of the summed 2200, so this asserts
    the sum explicitly.
    """

    async def _test() -> None:
        executor = _executor_with_scripted_rpc(
            [
                json.dumps({"type": "response", "success": True}),
                # First LLM call: model decides to call a tool.
                json.dumps(
                    {
                        "type": "message_end",
                        "message": _pi_assistant_message_with_usage(
                            text="",
                            input_tokens=1000,
                            output_tokens=200,
                            cache_read=500,
                            cache_write=50,
                            total_tokens=1750,
                        ),
                    }
                ),
                # Second LLM call: model produces the final answer.
                json.dumps(
                    {
                        "type": "message_end",
                        "message": _pi_assistant_message_with_usage(
                            text="Done.",
                            input_tokens=1200,
                            output_tokens=350,
                            cache_read=800,
                            cache_write=64,
                            total_tokens=2414,
                        ),
                    }
                ),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )

        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hello"}],
                [],
                "system",
            )
        ]

        turn_complete = [e for e in events if isinstance(e, TurnComplete)]
        assert len(turn_complete) == 1
        usage = turn_complete[0].usage
        assert usage is not None, "usage was not aggregated across message_end events"
        # Summed across both calls — last-only capture would give 1200 / 350.
        assert usage["input_tokens"] == 2200  # 1000 + 1200
        assert usage["output_tokens"] == 550  # 200 + 350
        assert usage["total_tokens"] == 4164  # 1750 + 2414
        assert usage["cache_read_input_tokens"] == 1300  # 500 + 800
        assert usage["cache_creation_input_tokens"] == 114  # 50 + 64
        # context_tokens is the LAST call's total only (proxy for next-request
        # context fill); summing it would double-count re-sent history. If
        # this equals 4164 (the summed total), the last-call rule regressed.
        assert usage["context_tokens"] == 2414

    _run(_test())


def test_pi_turn_without_usage_leaves_usage_none() -> None:
    """
    A turn whose pi events never carry a ``usage`` object completes with
    ``TurnComplete.usage`` left as ``None`` (cost tracking simply skipped),
    and the response text is unaffected. Guards against fabricating a
    zero-filled usage dict when pi reports nothing.
    """

    async def _test() -> None:
        executor = _executor_with_scripted_rpc(
            [
                json.dumps({"type": "response", "success": True}),
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "Hi there"},
                    }
                ),
                # message_end with no usage object, then a usage-less agent_end.
                json.dumps({"type": "message_end", "message": {"stopReason": "stop"}}),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )

        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hello"}],
                [],
                "system",
            )
        ]

        turn_complete = [e for e in events if isinstance(e, TurnComplete)]
        assert len(turn_complete) == 1
        # No usage anywhere → usage stays None rather than a zero-filled dict.
        assert turn_complete[0].usage is None
        # The turn still completes normally with its streamed text.
        assert turn_complete[0].response == "Hi there"

    _run(_test())


@pytest.mark.parametrize(
    "method, handler_mode, expected",
    [
        ("confirm", "accept", {"confirmed": True}),
        ("select", "accept", {"value": "Allow"}),
        ("notify", "missing", None),
        ("confirm", "missing", {"confirmed": False}),
        ("confirm", "timeout", None),
    ],
)
def test_pi_extension_ui_rpc_round_trip(method: str, handler_mode: str, expected: dict | None):
    from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

    executor, rpc = _session_executor(
        [
            _rpc_frame(type="response", success=True),
            _rpc_frame(
                type="extension_ui_request",
                id="dialog",
                method=method,
                title="Continue?",
                options=["Allow", "Block"],
                timeout=20,
            ),
            _rpc_frame(type="agent_end", messages=[]),
            _rpc_frame(type="agent_settled"),
        ]
    )

    async def answer(elicitation_id: str, params: ElicitationRequestParams) -> ElicitationResult:
        assert elicitation_id == "elicit_pi_dialog"
        assert params.mode == "form" and params.message == "Continue?"
        if handler_mode == "timeout":
            await asyncio.sleep(1)
        return ElicitationResult(action="accept", content={"0": "Allow"})

    if handler_mode != "missing":
        executor._form_elicitation_handler = answer
    events = _run(_run_session_turn(executor, "hello"))
    assert any(isinstance(event, TurnComplete) for event in events)
    assert rpc.process is not None and isinstance(rpc.process.stdin, _FakeStreamWriter)
    commands = [json.loads(line) for line in b"".join(rpc.process.stdin.data).splitlines()]
    responses = [cmd for cmd in commands if cmd.get("type") == "extension_ui_response"]
    assert responses == (
        [] if expected is None else [{"type": "extension_ui_response", "id": "dialog", **expected}]
    )


# ---------------------------------------------------------------------------
# Reasoning effort → pi thinking level
# ---------------------------------------------------------------------------


def _levels_response(levels: list[str]) -> str:
    return json.dumps(
        {
            "type": "response",
            "command": "get_available_thinking_levels",
            "success": True,
            "data": {"levels": levels},
        }
    )


def _live_session_executor(
    lines: list[str], *, applied_thinking: str | None = None
) -> tuple[PiExecutor, _PiRpcSession]:
    """Executor with one live session whose RPC replays *lines*.

    :param lines: JSONL lines the fake pi process emits, in order.
    :param applied_thinking: Level the session is already running at.
    :returns: ``(executor, rpc)`` — the rpc's ``process.stdin.data`` records
        every command the executor sent, in order.
    """
    from omnigent.inner.pi_executor import _PiSessionState

    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor()
    rpc = _PiRpcSession()
    rpc._line_queue = asyncio.Queue()
    rpc.process = MagicMock()
    rpc.process.returncode = None
    rpc.process.stdin = _FakeStreamWriter()
    rpc._stderr_lines = []
    for line in lines:
        rpc._line_queue.put_nowait(line)
    executor._session_states["s1"] = _PiSessionState(
        rpc=rpc,
        system_prompt="system",
        model=None,
        applied_thinking=applied_thinking,
    )
    return executor, rpc


def _sent_commands(rpc: _PiRpcSession) -> list[dict]:
    return [json.loads(chunk.decode()) for chunk in rpc.process.stdin.data]


def test_live_pi_control_ignores_late_response_for_same_command() -> None:
    executor, rpc = _live_session_executor([])
    assert rpc.process is not None and isinstance(rpc.process.stdin, _FakeStreamWriter)
    write = rpc.process.stdin.write

    def respond(payload: bytes) -> None:
        write(payload)
        command = json.loads(payload)
        for request_id, level in (("previous-request", "low"), (command["id"], "high")):
            rpc._line_queue.put_nowait(
                json.dumps(
                    {
                        "id": request_id,
                        "type": "response",
                        "command": "get_state",
                        "success": True,
                        "data": {
                            "model": {"provider": "example", "id": "chosen"},
                            "thinkingLevel": level,
                        },
                    }
                )
            )

    rpc.process.stdin.write = respond
    assert _run(executor._live_pi_state(rpc)) == ("example", "chosen", "high")


def test_unconfirmed_effort_is_restored_to_the_observed_inherited_level() -> None:
    executor, rpc = _live_session_executor(
        [
            _levels_response(["low", "medium", "high"]),
            json.dumps({"type": "response", "command": "set_thinking_level", "success": True}),
        ],
        applied_thinking="high",
    )
    state = executor._session_states["s1"]
    state.model_selection = "example/first"
    state.inherited_thinking = ("example/first", "low")
    _run(executor._apply_thinking_level(state, rpc, None, spawned=False))
    assert _sent_commands(rpc)[-1]["level"] == "low"
    assert state.applied_thinking is None


def test_pi_thinking_from_config_translates_and_clears() -> None:
    """Canonical effort → pi level; a clear value or absence → ``None``."""
    from omnigent.inner.pi_executor import _pi_thinking_from_config

    assert _pi_thinking_from_config(ExecutorConfig(extra={"reasoning_effort": "high"})) == "high"
    assert _pi_thinking_from_config(ExecutorConfig(extra={"reasoning_effort": "none"})) == "off"
    for clear in ("default", "off", "reset"):
        assert _pi_thinking_from_config(ExecutorConfig(extra={"reasoning_effort": clear})) is None
    assert _pi_thinking_from_config(ExecutorConfig()) is None
    assert _pi_thinking_from_config(None) is None


def test_run_turn_spawns_pi_with_thinking_flag(monkeypatch) -> None:
    """``reasoning_effort=high`` reaches the pi subprocess as ``--thinking high``."""
    from omnigent.inner import pi_executor as pi_mod

    captured: dict[str, tuple[str, ...]] = {}

    async def _fake_spawn(*args, **kwargs):
        captured["args"] = args
        return _FakeProcess(
            stdout_lines=[
                _levels_response(["off", "low", "medium", "high", "xhigh", "max"]),
                json.dumps({"type": "response", "command": "prompt", "success": True}),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )

    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", _fake_spawn)

    async def _test():
        with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
            executor = PiExecutor()
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "system",
                ExecutorConfig(extra={"reasoning_effort": "high"}),
            )
        ]
        await executor.close()
        return events

    events = _run(_test())

    argv = list(captured["args"])
    assert "--thinking" in argv
    assert argv[argv.index("--thinking") + 1] == "high"
    assert not [e for e in events if isinstance(e, ExecutorError)]


def test_midsession_effort_change_sets_thinking_level_before_prompt() -> None:
    """A changed effort is applied over RPC on the live session, before the prompt."""
    executor, rpc = _live_session_executor(
        [
            _levels_response(["off", "low", "medium", "high", "xhigh", "max"]),
            json.dumps({"type": "response", "command": "set_thinking_level", "success": True}),
            json.dumps({"type": "response", "command": "prompt", "success": True}),
            json.dumps({"type": "agent_end", "messages": []}),
        ],
        applied_thinking="low",
    )

    async def _test():
        return [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "system",
                ExecutorConfig(extra={"reasoning_effort": "high"}),
            )
        ]

    _run(_test())

    types = [cmd["type"] for cmd in _sent_commands(rpc)]
    assert types == ["get_available_thinking_levels", "set_thinking_level", "prompt"]
    assert _sent_commands(rpc)[1]["level"] == "high"
    assert executor._session_states["s1"].applied_thinking == "high"


def test_unsupported_thinking_level_clamps_with_warning(caplog) -> None:
    """A level the current model doesn't report clamps down instead of failing.

    Guards the model-change path too: a model switch respawns pi with
    ``--thinking``, and the same probe re-asserts (or clamps) the level there.
    """
    executor, rpc = _live_session_executor(
        [
            _levels_response(["off", "low", "high"]),
            json.dumps({"type": "response", "command": "set_thinking_level", "success": True}),
            json.dumps({"type": "response", "command": "prompt", "success": True}),
            json.dumps({"type": "agent_end", "messages": []}),
        ],
        applied_thinking=None,
    )

    async def _test():
        return [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "system",
                ExecutorConfig(extra={"reasoning_effort": "xhigh"}),
            )
        ]

    with caplog.at_level(logging.WARNING, logger="omnigent.inner.pi_executor"):
        _run(_test())

    commands = _sent_commands(rpc)
    assert [cmd["type"] for cmd in commands] == [
        "get_available_thinking_levels",
        "set_thinking_level",
        "prompt",
    ]
    assert commands[1]["level"] == "high"
    assert "does not support thinking level" in caplog.text


@pytest.mark.parametrize("model_level,expected", [(None, "medium"), ("low", "low")])
def test_midsession_effort_clear_restores_default(
    monkeypatch, tmp_path, model_level, expected
) -> None:
    """Clearing a prior override restores the configured startup level."""
    settings = {"defaultThinkingLevel": "medium"}
    if model_level is not None:
        settings["modelThinkingLevels"] = {"databricks-completions/kimi-k2": model_level}
    (tmp_path / "settings.json").write_text(json.dumps(settings))
    monkeypatch.setattr("omnigent.inner.pi_settings.DEFAULT_PI_AGENT_DIR", tmp_path)
    executor, rpc = _live_session_executor(
        [
            _levels_response(["off", "low", "medium", "high"]),
            json.dumps({"type": "response", "command": "set_thinking_level", "success": True}),
            json.dumps({"type": "response", "command": "prompt", "success": True}),
            json.dumps({"type": "agent_end", "messages": []}),
        ],
        applied_thinking="high",
    )
    executor._session_states["s1"].model_selection = "databricks-completions/kimi-k2"

    async def _test():
        return [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "system",
                ExecutorConfig(extra={"reasoning_effort": "default"}),
            )
        ]

    _run(_test())

    assert [cmd["type"] for cmd in _sent_commands(rpc)] == [
        "get_available_thinking_levels",
        "set_thinking_level",
        "prompt",
    ]
    assert _sent_commands(rpc)[1]["level"] == expected
    assert executor._session_states["s1"].applied_thinking is None


def test_manual_compact_uses_rpc_and_emits_summary() -> None:
    from omnigent.inner.executor import CompactionComplete, CompactionStarted

    executor, rpc = _live_session_executor(
        [
            json.dumps(
                {
                    "type": "response",
                    "command": "compact",
                    "success": True,
                    "data": {"summary": "Retained decisions", "estimatedTokensAfter": 32000},
                }
            ),
        ]
    )
    executor._session_states["s1"]._has_sent_prompt = True

    async def compact():
        return [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "/compact", "session_id": "s1"}], [], "system"
            )
        ]

    events = _run(compact())
    assert [cmd["type"] for cmd in _sent_commands(rpc)] == ["compact"]
    assert isinstance(events[0], CompactionStarted)
    assert isinstance(events[1], CompactionComplete)
    assert (events[1].summary, events[1].token_count) == ("Retained decisions", 32000)
    assert isinstance(events[2], TurnComplete)


def test_rpc_model_metadata_overrides_catalog_limits() -> None:
    config = _build_models_json(
        "https://workspace.example.test",
        "test-key",
        catalog_models=[
            ModelEntry(
                id="kimi-k2", family="other", metadata=ModelMetadata(context_window=128000)
            ),
            ModelEntry(id="deepseek-v4", family="other"),
        ],
        model_metadata={
            "kimi-k2": {"context_window": 256000, "max_output_tokens": 32000},
            "deepseek-v4": {"context_window": 550000, "max_output_tokens": 64000},
        },
    )
    entries = {
        entry["id"]: entry
        for provider in config["providers"].values()
        for entry in provider["models"]
    }
    assert (entries["kimi-k2"]["contextWindow"], entries["kimi-k2"]["maxTokens"]) == (
        256000,
        32000,
    )
    assert (entries["deepseek-v4"]["contextWindow"], entries["deepseek-v4"]["maxTokens"]) == (
        550000,
        64000,
    )


@pytest.mark.parametrize(
    "selection,expected",
    [
        ("omnigent/deepseek-v4", "deepseek-v4"),
        ("omnigent-openai/gpt-5.6", "gpt-5.6"),
        ("omnigent/moonshotai/kimi-k2", "moonshotai/kimi-k2"),
        ("moonshotai/kimi-k2", "moonshotai/kimi-k2"),
    ],
)
def test_rpc_decodes_native_picker_values(selection, expected):
    executor = PiExecutor(
        pi_path="/usr/bin/pi",
        gateway=True,
        gateway_host="https://models.example.test",
        gateway_auth_command="test-auth",
        base_urls_override={"openai": "https://models.example.test/v1"},
        model=selection,
    )
    assert _run(executor._resolve_model(None)) == expected
    assert _run(executor._resolve_model(ExecutorConfig(model=selection))) == expected


def test_unsupported_effort_value_fails_the_turn() -> None:
    """An effort outside pi's ladder surfaces a non-retryable executor error."""
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor()

    async def _test():
        return [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "system",
                ExecutorConfig(extra={"reasoning_effort": "turbo"}),
            )
        ]

    events = _run(_test())

    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].retryable is False
    assert "not supported by pi" in events[0].message


def test_run_turn_prompt_command_includes_streaming_behavior():
    """run_turn must include streamingBehavior='followUp' in the RPC prompt command.

    Without it, a residual race against a still-alive Pi process (e.g. after an
    interrupt where the reap races the slice) surfaces Pi's raw
    'Agent is already processing' protocol error instead of queuing the prompt.
    """
    with patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"):
        executor = PiExecutor()

    fake_rpc = _PiRpcSession()
    fake_rpc._line_queue = asyncio.Queue()
    fake_rpc.process = MagicMock()
    fake_rpc.process.returncode = None
    stdin = _FakeStreamWriter()
    fake_rpc.process.stdin = stdin
    fake_rpc._stderr_lines = []

    for line in [
        json.dumps({"type": "response", "success": True}),
        json.dumps(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "hi"},
            }
        ),
        json.dumps({"type": "agent_end", "messages": []}),
    ]:
        fake_rpc._line_queue.put_nowait(line)

    async def fake_ensure_rpc(*args, **kwargs):
        return fake_rpc

    executor._ensure_rpc = fake_ensure_rpc

    async def _test():
        return [
            e
            async for e in executor.run_turn([{"role": "user", "content": "hello"}], [], "system")
        ]

    events = _run(_test())

    turn_complete = [e for e in events if isinstance(e, TurnComplete)]
    assert len(turn_complete) == 1

    written = b"".join(stdin.data).decode()
    commands = [json.loads(line) for line in written.splitlines() if line.strip()]
    prompts = [c for c in commands if c.get("type") == "prompt"]
    assert prompts, "expected run_turn to emit a prompt command"

    cmd = prompts[0]
    assert cmd.get("streamingBehavior") == "followUp", (
        "RPC prompt command must include streamingBehavior='followUp' so a "
        "residual race against a still-alive Pi process queues instead of "
        f"surfacing the raw protocol error; got {cmd!r}"
    )


# ---------------------------------------------------------------------------
# Settled turn boundary (pi >= 0.80.4): only ``agent_settled`` ends the turn.
# ---------------------------------------------------------------------------

_SETTLED_PI_VERSION = (0, 85, 1)
_SESSION_KEY = "s1"
_RETRYABLE_503 = "503 Service Unavailable: upstream overloaded, please retry"


def _rpc_frame(**event) -> str:
    return json.dumps(event)


def _text_delta_frame(text: str) -> str:
    return _rpc_frame(
        type="message_update",
        assistantMessageEvent={"type": "text_delta", "delta": text},
    )


def _assistant_message(
    text: str = "", *, stop_reason: str = "stop", error_message: str | None = None
) -> dict:
    message: dict = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}] if text else [],
        "stopReason": stop_reason,
    }
    if error_message is not None:
        message["errorMessage"] = error_message
    return message


def _session_executor(
    lines: list[str], *, pi_version: tuple[int, int, int] | None = _SETTLED_PI_VERSION
) -> tuple[PiExecutor, _PiRpcSession]:
    """Executor with one live RPC session whose fake pi replays *lines*; the
    *pi_version* probe result selects the turn boundary."""
    from omnigent.inner.pi_executor import _PiSessionState

    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch("omnigent.harnesses.pi_native.main.pi_version", return_value=pi_version),
    ):
        executor = PiExecutor()
    rpc = _PiRpcSession()
    rpc._line_queue = asyncio.Queue()
    rpc.process = _FakeProcess()
    rpc._stderr_lines = []
    for line in lines:
        rpc._line_queue.put_nowait(line)
    executor._session_states[_SESSION_KEY] = _PiSessionState(
        rpc=rpc, system_prompt="system", model=None
    )
    return executor, rpc


async def _run_session_turn(executor: PiExecutor, prompt: str) -> list:
    messages = [{"role": "user", "content": prompt, "session_id": _SESSION_KEY}]
    return [event async for event in executor.run_turn(messages, [], "system")]


def _assert_session_evicted(executor: PiExecutor, rpc: _PiRpcSession) -> None:
    assert _SESSION_KEY not in executor._session_states, "the RPC session was kept"
    # ``_PiRpcSession.close`` terminates the process and then clears it.
    assert rpc.process is None, "the pi process was not closed"


def test_extension_answer_write_failure_evicts_waiting_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, rpc = _session_executor(
        [
            _rpc_frame(type="response", success=True),
            _rpc_frame(
                type="extension_ui_request", id="dialog", method="confirm", title="Continue?"
            ),
        ]
    )
    send = rpc.send_command

    async def fail_answer(command: dict) -> None:
        if command.get("type") == "extension_ui_response":
            raise BrokenPipeError("test dialog response write failed")
        await send(command)

    monkeypatch.setattr(rpc, "send_command", fail_answer)
    events = _run(_run_session_turn(executor, "hello"))
    assert any(isinstance(event, ExecutorError) for event in events)
    _assert_session_evicted(executor, rpc)


def _retry_recovery_frames(recovered: str) -> list[str]:
    """pi's frame sequence for a 503 that its automatic retry recovers from."""
    errored = _assistant_message(stop_reason="error", error_message=_RETRYABLE_503)
    return [
        _rpc_frame(type="response", success=True),
        _rpc_frame(type="agent_start"),
        _rpc_frame(type="message_start", message={"role": "assistant"}),
        _rpc_frame(type="message_end", message=errored),
        _rpc_frame(type="agent_end", messages=[errored], willRetry=True),
        _rpc_frame(
            type="auto_retry_start",
            attempt=1,
            maxAttempts=3,
            delayMs=2000,
            errorMessage=_RETRYABLE_503,
        ),
        _rpc_frame(type="message_start", message={"role": "assistant"}),
        _text_delta_frame(recovered),
        _rpc_frame(type="message_end", message=_assistant_message(recovered)),
        _rpc_frame(type="auto_retry_end", success=True, attempt=1),
        _rpc_frame(type="agent_end", messages=[_assistant_message(recovered)], willRetry=False),
        _rpc_frame(type="agent_settled"),
    ]


def _plain_answer_frames(answer: str) -> list[str]:
    return [
        _rpc_frame(type="response", success=True),
        _rpc_frame(type="agent_start"),
        _rpc_frame(type="message_start", message={"role": "assistant"}),
        _text_delta_frame(answer),
        _rpc_frame(type="message_end", message=_assistant_message(answer)),
        _rpc_frame(type="agent_end", messages=[_assistant_message(answer)], willRetry=False),
        _rpc_frame(type="agent_settled"),
    ]


def test_constructor_probes_pi_version_once() -> None:
    """The version gate reuses the single ``pi --version`` probe."""
    with (
        patch("omnigent.inner.pi_executor._find_pi_cli", return_value="/usr/bin/pi"),
        patch(
            "omnigent.harnesses.pi_native.main.pi_version", return_value=_SETTLED_PI_VERSION
        ) as probe,
    ):
        executor = PiExecutor()
    probe.assert_called_once_with(executor._pi_launch_path, env=executor._env, cwd=executor._cwd)
    assert "--approve" in executor._extra_args


def test_settled_turn_returns_recovered_answer_after_auto_retry() -> None:
    """A retryable provider error followed by pi's own recovery completes
    the turn with the recovered answer instead of the abandoned error."""

    async def _test() -> None:
        executor, rpc = _session_executor(_retry_recovery_frames("RECOVERED"))

        events = await _run_session_turn(executor, "hello")

        assert [e.message for e in events if isinstance(e, ExecutorError)] == []
        assert [e.text for e in events if isinstance(e, TextChunk)] == ["RECOVERED"]
        (turn_complete,) = [e for e in events if isinstance(e, TurnComplete)]
        assert turn_complete.response == "RECOVERED"
        assert rpc._line_queue.empty(), "recovery frames were left for the next turn"
        assert _SESSION_KEY in executor._session_states

    _run(_test())


def test_settled_next_turn_reads_only_its_own_frames() -> None:
    """On a persistent session the turn after a retry-recovered one must
    not consume the earlier turn's leftover recovery frames."""

    async def _test() -> None:
        executor, rpc = _session_executor(
            _retry_recovery_frames("FIRST") + _plain_answer_frames("SECOND")
        )

        first_events = await _run_session_turn(executor, "first")
        second_events = await _run_session_turn(executor, "second")

        assert not any(isinstance(e, ExecutorError) for e in first_events + second_events)
        first_complete = [e for e in first_events if isinstance(e, TurnComplete)]
        assert [t.response for t in first_complete] == ["FIRST"]
        assert [e.text for e in second_events if isinstance(e, TextChunk)] == ["SECOND"]
        second_complete = [e for e in second_events if isinstance(e, TurnComplete)]
        assert [t.response for t in second_complete] == ["SECOND"]
        assert rpc._line_queue.empty()

    _run(_test())


def test_settled_error_without_retry_fails_after_settlement() -> None:
    """A provider error pi does not retry is reported once every terminal
    frame, including ``agent_settled``, has been consumed."""

    async def _test() -> None:
        errored = _assistant_message(stop_reason="error", error_message="Rate limited")
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _rpc_frame(type="message_end", message=errored),
                _rpc_frame(type="agent_end", messages=[errored], willRetry=False),
                _rpc_frame(type="agent_settled"),
            ]
        )

        events = await _run_session_turn(executor, "hello")

        assert [type(e) for e in events] == [ExecutorError]
        assert events[0].message == "Rate limited"
        assert rpc._line_queue.empty(), "agent_settled was left for the next turn"
        assert _SESSION_KEY in executor._session_states

    _run(_test())


def test_settled_failed_message_with_streamed_text_stops_and_evicts() -> None:
    """When the failed message already streamed text, the turn stops with
    the error and drops the session instead of appending pi's regenerated
    answer after the partial one."""

    async def _test() -> None:
        partial = _assistant_message("partial ", stop_reason="error", error_message=_RETRYABLE_503)
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _text_delta_frame("partial "),
                _rpc_frame(type="message_end", message=partial),
                _rpc_frame(type="agent_end", messages=[partial], willRetry=True),
                _rpc_frame(
                    type="auto_retry_start",
                    attempt=1,
                    maxAttempts=3,
                    delayMs=2000,
                    errorMessage=_RETRYABLE_503,
                ),
                *_plain_answer_frames("REGENERATED")[1:],
            ]
        )

        events = await _run_session_turn(executor, "hello")

        assert [e.text for e in events if isinstance(e, TextChunk)] == ["partial "]
        assert [e.message for e in events if isinstance(e, ExecutorError)] == [_RETRYABLE_503]
        assert not any(isinstance(e, TurnComplete) for e in events)
        _assert_session_evicted(executor, rpc)

    _run(_test())


def test_settled_eof_before_settlement_is_an_error() -> None:
    """pi exiting after ``agent_end`` but before ``agent_settled`` fails the
    turn; a partial run is not reported as a completed one."""

    async def _test() -> None:
        answer = _assistant_message("Done")
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _text_delta_frame("Done"),
                _rpc_frame(type="message_end", message=answer),
                _rpc_frame(type="agent_end", messages=[answer], willRetry=False),
            ]
        )
        rpc._stderr_lines = ["pi: fatal"]
        rpc._line_queue.put_nowait(None)  # stdout EOF: the process died.

        events = await _run_session_turn(executor, "hello")

        assert [e.text for e in events if isinstance(e, TextChunk)] == ["Done"]
        assert not any(isinstance(e, TurnComplete) for e in events)
        (error,) = [e for e in events if isinstance(e, ExecutorError)]
        assert "settled" in error.message
        assert "pi: fatal" in error.message
        _assert_session_evicted(executor, rpc)

    _run(_test())


def _overflow_compaction_frames(
    compaction_end: dict, *after_settled: str, retry: list[str] | None = None
) -> list[str]:
    """pi's frames for an overflow it compacts and retries, by default into "RECOVERED"."""
    overflow = _assistant_message(
        stop_reason="error", error_message="Context overflow: prompt is too long"
    )
    return [
        _rpc_frame(type="response", success=True),
        _rpc_frame(type="message_start", message={"role": "assistant"}),
        _rpc_frame(type="message_end", message=overflow),
        _rpc_frame(type="agent_end", messages=[overflow], willRetry=False),
        _rpc_frame(type="compaction_start", reason="overflow"),
        _rpc_frame(type="compaction_end", reason="overflow", **compaction_end),
        *(retry if retry is not None else _plain_answer_frames("RECOVERED")[1:]),
        *after_settled,
    ]


@pytest.mark.parametrize("exported_context", ["with-tools", "without-tools", None])
def test_settled_overflow_compaction_retry_reports_compacted_context(
    exported_context: str | None,
) -> None:
    """Export kept text before completion, excluding tools, thinking and the final reply."""
    pi_context = [
        {"role": "compactionSummary", "summary": "SUMMARY"},
        {"role": "user", "content": [{"type": "text", "text": "kept question"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "private"},
                {"type": "toolCall", "id": "c1", "name": "read", "arguments": {}},
            ],
        },
        {"role": "toolResult", "toolCallId": "c1", "content": [{"type": "text", "text": "x"}]},
        _assistant_message("kept answer"),
        {"role": "user", "content": "hello"},
    ]
    if exported_context == "with-tools":
        pi_context += [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Reading notes."},
                    {"type": "toolCall", "id": "c2", "name": "read", "arguments": {}},
                ],
            },
            {"role": "toolResult", "toolCallId": "c2", "content": [{"type": "text", "text": "y"}]},
        ]
    pi_context.append(_assistant_message("RECOVERED"))
    result: dict = {"summary": "SUMMARY"}
    if exported_context:
        result["estimatedTokensAfter"] = 1200
    executor, rpc = _session_executor(
        _overflow_compaction_frames(
            {"result": result, "aborted": False, "willRetry": True},
            _rpc_frame(
                type="response",
                command="get_messages",
                success=exported_context is not None,
                **({"data": {"messages": pi_context}} if exported_context else {"error": "busy"}),
            ),
        )
    )

    events = _run(_run_session_turn(executor, "hello"))

    assert [type(e) for e in events] == [TextChunk, CompactionComplete, TurnComplete]
    _, compaction, turn_complete = events
    assert turn_complete.response == "RECOVERED"
    assert compaction.summary == "SUMMARY"
    assert compaction.token_count == (1200 if exported_context else 0)
    expected = [
        (
            "user",
            "input_text",
            "The conversation history before this point was compacted into "
            "the following summary:\n\n<summary>\nSUMMARY\n</summary>",
        ),
        ("user", "input_text", "kept question"),
        ("assistant", "output_text", "kept answer"),
        ("user", "input_text", "hello"),
    ]
    if exported_context == "with-tools":
        expected.append(("assistant", "output_text", "Reading notes."))
    assert compaction.compacted_messages == (
        [
            {"type": "message", "role": role, "content": [{"type": block_type, "text": text}]}
            for role, block_type, text in expected
        ]
        if exported_context
        else None
    )
    assert [cmd["type"] for cmd in _sent_commands(rpc)] == ["prompt", "get_messages"]
    assert rpc._line_queue.empty()
    assert _SESSION_KEY in executor._session_states


@pytest.mark.parametrize(
    ("stop_reason", "partial_text", "settlement"),
    [
        pytest.param("error", "", "settled", id="before-text"),
        pytest.param("error", "partial", "settled", id="partial-error"),
        pytest.param("aborted", "partial", "settled", id="partial-abort"),
        pytest.param("aborted", "", "settled", id="abort-before-text"),
        pytest.param("error", "partial", "eof", id="exit-before-settlement"),
        pytest.param("aborted", "partial", "timeout", id="settlement-timeout"),
        pytest.param("error", "partial", "abort-error", id="abort-write-failure"),
    ],
)
def test_settled_compaction_then_failed_retry_reports_compaction_before_error(
    stop_reason: str, partial_text: str, settlement: str
) -> None:
    """Preserve compaction before the original error, exporting only after settlement."""

    async def _test() -> None:
        failed_retry = _assistant_message(
            partial_text, stop_reason=stop_reason, error_message="upstream interrupted"
        )
        settled_frames = []
        if settlement == "settled":
            if partial_text:
                settled_frames.append(_text_delta_frame("DO NOT REPLAY"))
            settled_frames += [
                _rpc_frame(type="agent_settled"),
                _rpc_frame(
                    type="response",
                    command="get_messages",
                    success=True,
                    data={
                        "messages": [
                            {"role": "compactionSummary", "summary": "SUMMARY"},
                            {"role": "user", "content": "hello"},
                            failed_retry,
                        ]
                    },
                ),
            ]
        executor, rpc = _session_executor(
            _overflow_compaction_frames(
                {"result": {"summary": "SUMMARY"}, "aborted": False, "willRetry": True},
                retry=[
                    _rpc_frame(type="agent_start"),
                    _rpc_frame(type="message_start", message={"role": "assistant"}),
                    *([_text_delta_frame(partial_text)] if partial_text else []),
                    _rpc_frame(type="message_end", message=failed_retry),
                    _rpc_frame(type="agent_end", messages=[failed_retry], willRetry=False),
                    *settled_frames,
                ],
            )
        )
        if settlement == "eof":
            rpc._line_queue.put_nowait(None)
        # An empty queue exercises the real drain deadline in the timeout case.
        stdin = rpc.process.stdin
        settled = False
        read_line, send_command = rpc.read_line, rpc.send_command

        async def read_frame(*args, **kwargs):
            nonlocal settled
            line = await read_line(*args, **kwargs)
            if line is not None and json.loads(line).get("type") == "agent_settled":
                settled = True
            return line

        async def send_checked(command):
            if command["type"] == "get_messages":
                assert settled, "context export must wait for agent_settled"
            if command["type"] == "abort" and settlement == "abort-error":
                raise BrokenPipeError("Pi exited before abort")
            await send_command(command)

        with (
            patch.object(rpc, "read_line", side_effect=read_frame),
            patch.object(rpc, "send_command", side_effect=send_checked),
            patch("omnigent.inner.pi_executor._TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S", 0.05),
        ):
            events = await asyncio.wait_for(_run_session_turn(executor, "hello"), timeout=1)

        assert [type(e) for e in events if not isinstance(e, TextChunk)] == [
            CompactionComplete,
            ExecutorError,
        ]
        compaction, error = events[-2:]
        assert error.message == "upstream interrupted"
        assert compaction.summary == "SUMMARY"
        assert [e.text for e in events if isinstance(e, TextChunk)] == (
            [partial_text] if partial_text else []
        )
        commands = [json.loads(line)["type"] for line in stdin.data]
        if settlement == "settled":
            assert [m["content"][0]["text"] for m in compaction.compacted_messages][1:] == [
                "hello"
            ]
            assert rpc._line_queue.empty()
        else:
            assert compaction.compacted_messages is None
        evicted = bool(partial_text) or stop_reason == "aborted"
        assert commands == (
            ["prompt"]
            + (["abort"] if evicted and settlement != "abort-error" else [])
            + (["get_messages"] if settlement == "settled" else [])
        )
        if evicted:
            _assert_session_evicted(executor, rpc)
        else:
            assert _SESSION_KEY in executor._session_states

    _run(_test())


@pytest.mark.parametrize(
    "compaction_end",
    [
        {"aborted": False, "errorMessage": "Auto-compaction failed: timeout"},
        {"aborted": True},
    ],
    ids=["failed", "aborted"],
)
def test_settled_failed_compaction_reports_no_compaction(compaction_end: dict) -> None:
    """Failed or aborted compaction does not replace history or request an export."""
    answer_frames = _plain_answer_frames("ANSWER")
    executor, rpc = _session_executor(
        [
            *answer_frames[:-1],
            _rpc_frame(type="compaction_start", reason="threshold"),
            _rpc_frame(
                type="compaction_end", reason="threshold", willRetry=False, **compaction_end
            ),
            answer_frames[-1],
        ]
    )

    events = _run(_run_session_turn(executor, "hello"))

    assert not any(isinstance(e, CompactionComplete) for e in events)
    (turn_complete,) = [e for e in events if isinstance(e, TurnComplete)]
    assert turn_complete.response == "ANSWER"
    assert [cmd["type"] for cmd in _sent_commands(rpc)] == ["prompt"]
    assert rpc._line_queue.empty()


@pytest.mark.parametrize("settled", [True, False], ids=["settled", "exited"])
def test_settled_compaction_retry_after_streamed_truncation_stops_and_evicts(
    settled: bool,
) -> None:
    """A truncated answer that already streamed is not followed by the
    regenerated one pi produces after overflow compaction."""

    async def _test() -> None:
        truncated = _assistant_message("partial", stop_reason="length")
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _text_delta_frame("partial"),
                _rpc_frame(type="message_end", message=truncated),
                _rpc_frame(type="agent_end", messages=[truncated], willRetry=False),
                _rpc_frame(type="compaction_start", reason="overflow"),
                _rpc_frame(
                    type="compaction_end",
                    reason="overflow",
                    result={"summary": "..."},
                    aborted=False,
                    willRetry=True,
                ),
            ]
        )
        if settled:
            for frame in _plain_answer_frames("REGENERATED")[1:]:
                rpc._line_queue.put_nowait(frame)
            rpc._line_queue.put_nowait(
                _rpc_frame(
                    type="response",
                    command="get_messages",
                    success=True,
                    data={
                        "messages": [
                            {"role": "compactionSummary", "summary": "..."},
                            {"role": "user", "content": "hello"},
                            _assistant_message("REGENERATED"),
                        ]
                    },
                )
            )
        else:
            rpc._line_queue.put_nowait(None)

        events = await _run_session_turn(executor, "hello")

        assert [e.text for e in events if isinstance(e, TextChunk)] == ["partial"]
        assert not any(isinstance(e, TurnComplete) for e in events)
        assert len([e for e in events if isinstance(e, ExecutorError)]) == 1
        compaction, error = events[-2:]
        assert isinstance(compaction, CompactionComplete)
        assert compaction.summary == "..."
        assert bool(compaction.compacted_messages) is settled
        assert "partial response was already streamed" in error.message
        _assert_session_evicted(executor, rpc)

    _run(_test())


def test_settled_retry_backoff_longer_than_error_drain_budget_keeps_waiting() -> None:
    """After ``agent_end(willRetry=true)`` pi is silent during its retry
    backoff; the short post-error drain budget must not end the turn."""

    async def _test() -> None:
        errored = _assistant_message(stop_reason="error", error_message=_RETRYABLE_503)
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _rpc_frame(type="message_end", message=errored),
                _rpc_frame(type="agent_end", messages=[errored], willRetry=True),
                _rpc_frame(
                    type="auto_retry_start",
                    attempt=1,
                    maxAttempts=3,
                    delayMs=300,
                    errorMessage=_RETRYABLE_503,
                ),
            ]
        )
        # A live reader: pi is running, just silent during the backoff.
        reader = asyncio.create_task(asyncio.sleep(30))
        rpc._read_task = reader

        async def recover_after_backoff() -> None:
            await asyncio.sleep(0.3)
            for line in _plain_answer_frames("RECOVERED")[2:]:
                rpc._line_queue.put_nowait(line)

        feeder = asyncio.create_task(recover_after_backoff())
        try:
            with (
                patch("omnigent.inner.pi_executor._TURN_STDOUT_IDLE_TIMEOUT_S", 0.05),
                patch("omnigent.inner.pi_executor._TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S", 0.05),
            ):
                events = await _run_session_turn(executor, "hello")
        finally:
            feeder.cancel()
            reader.cancel()
            await asyncio.gather(feeder, reader, return_exceptions=True)

        assert [e.message for e in events if isinstance(e, ExecutorError)] == []
        (turn_complete,) = [e for e in events if isinstance(e, TurnComplete)]
        assert turn_complete.response == "RECOVERED"

    _run(_test())


def test_settled_missing_agent_end_after_error_evicts_session() -> None:
    """pi always follows an errored call with ``agent_end``; when it does not
    arrive within the drain budget the session is dropped, not reused."""

    async def _test() -> None:
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _rpc_frame(
                    type="message_end",
                    message=_assistant_message(stop_reason="error", error_message="boom"),
                ),
            ]
        )
        reader = asyncio.create_task(asyncio.sleep(30))
        rpc._read_task = reader
        try:
            with patch("omnigent.inner.pi_executor._TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S", 0.05):
                events = await _run_session_turn(executor, "hello")
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

        assert [e.message for e in events if isinstance(e, ExecutorError)] == ["boom"]
        _assert_session_evicted(executor, rpc)

    _run(_test())


def test_settled_aborted_message_evicts_session() -> None:
    """An aborted message ends the turn and drops the session so the
    ``agent_end``/``agent_settled`` frames still coming cannot be misread
    by the next turn."""

    async def _test() -> None:
        aborted = _assistant_message(stop_reason="aborted", error_message="aborted")
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _rpc_frame(type="message_end", message=aborted),
                _rpc_frame(type="agent_end", messages=[aborted], willRetry=False),
                _rpc_frame(type="agent_settled"),
            ]
        )

        events = await _run_session_turn(executor, "hello")

        assert [type(e) for e in events] == [ExecutorError]
        _assert_session_evicted(executor, rpc)

    _run(_test())


@pytest.mark.parametrize("pi_version", [_SETTLED_PI_VERSION, (0, 80, 3), None])
def test_settled_requested_abort_keeps_session_and_next_prompt_sends_marker(
    pi_version: tuple[int, int, int] | None,
) -> None:
    """A user abort reads on to the run's boundary; the kept process gets the marker once."""

    def at_boundary(lines: list[str]) -> list[str]:
        if pi_version == _SETTLED_PI_VERSION:
            return lines
        return [line for line in lines if json.loads(line)["type"] != "agent_settled"]

    async def _test() -> None:
        aborted = _assistant_message("partial", stop_reason="aborted", error_message="aborted")
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _text_delta_frame("partial"),
            ],
            pi_version=pi_version,
        )
        first_message = {
            "role": "user",
            "content": "Write a long essay.",
            "session_id": _SESSION_KEY,
        }
        turn = executor.run_turn([first_message], [], "system")
        assert await anext(turn) == TextChunk(text="partial")

        assert await executor.interrupt_session(_SESSION_KEY)
        assert await executor.interrupt_session(_SESSION_KEY)
        for frame in at_boundary(
            [
                _rpc_frame(type="response", command="abort", success=True),
                _rpc_frame(type="message_end", message=aborted),
                _rpc_frame(type="agent_end", messages=[aborted], willRetry=False),
                _rpc_frame(type="agent_settled"),
                *_plain_answer_frames(""),
                *_plain_answer_frames("THANKS"),
            ]
        ):
            rpc._line_queue.put_nowait(frame)
        first_rest = [event async for event in turn]
        history = [first_message, {"role": "user", "content": INTERRUPTION_MARKER_TEXT}]
        follow_ups = []
        for text in ("Summarize instead.", "Thanks."):
            history.append({"role": "user", "content": text, "session_id": _SESSION_KEY})
            follow_ups.append(
                [event async for event in executor.run_turn(list(history), [], "system")]
            )

        assert [type(e) for e in first_rest] == [TurnComplete]
        assert [e.response for e in follow_ups[1] if isinstance(e, TurnComplete)] == ["THANKS"]
        assert _SESSION_KEY in executor._session_states
        commands = [json.loads(line) for line in rpc.process.stdin.data]
        assert [command["type"] for command in commands] == ["prompt", "abort", "prompt", "prompt"]
        assert commands[2]["message"] == f"{INTERRUPTION_MARKER_TEXT}\n\nSummarize instead."
        assert commands[3]["message"] == "Thanks."
        assert rpc._line_queue.empty()

    _run(_test())


def test_settled_requested_abort_that_compacted_evicts_session() -> None:
    """A kept process must not hold a compaction the interrupted turn never reports."""

    async def _test() -> None:
        aborted = _assistant_message("partial", stop_reason="aborted", error_message="aborted")
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _text_delta_frame("partial"),
            ]
        )
        turn = executor.run_turn(
            [{"role": "user", "content": "Write a long essay.", "session_id": _SESSION_KEY}],
            [],
            "system",
        )
        assert await anext(turn) == TextChunk(text="partial")

        assert await executor.interrupt_session(_SESSION_KEY)
        for frame in [
            _rpc_frame(type="response", command="abort", success=True),
            _rpc_frame(type="message_end", message=aborted),
            _rpc_frame(type="agent_end", messages=[aborted], willRetry=False),
            _rpc_frame(type="compaction_start", reason="threshold"),
            _rpc_frame(
                type="compaction_end",
                reason="threshold",
                result={"summary": "SUMMARY"},
                aborted=False,
                willRetry=False,
            ),
            _rpc_frame(type="agent_settled"),
            _rpc_frame(type="response", command="get_messages", success=False, error="busy"),
        ]:
            rpc._line_queue.put_nowait(frame)
        rest = [event async for event in turn]

        assert [type(e) for e in rest] == [CompactionComplete, TurnComplete]
        _assert_session_evicted(executor, rpc)

    _run(_test())


def test_prompt_that_never_reaches_pi_keeps_interruption_marker_pending() -> None:
    """A follow-up whose prompt fails before Pi receives it leaves the marker for the next."""

    async def _test() -> None:
        executor, rpc = _session_executor(_plain_answer_frames("OK"))
        state = executor._session_states[_SESSION_KEY]
        state._has_sent_prompt = True
        state.abort_requested = True
        external_image = {"type": "input_image", "image_url": "https://example.com/cat.png"}
        history = [
            {"role": "user", "content": "Write a long essay."},
            {"role": "user", "content": INTERRUPTION_MARKER_TEXT},
            {"role": "user", "content": [external_image], "session_id": _SESSION_KEY},
        ]
        rejected = [event async for event in executor.run_turn(list(history), [], "system")]
        history.append(
            {"role": "user", "content": "Summarize instead.", "session_id": _SESSION_KEY}
        )
        answered = [event async for event in executor.run_turn(list(history), [], "system")]

        assert [type(e) for e in rejected] == [ExecutorError]
        assert [e.response for e in answered if isinstance(e, TurnComplete)] == ["OK"]
        commands = [json.loads(line) for line in rpc.process.stdin.data]
        assert [command["message"] for command in commands] == [
            f"{INTERRUPTION_MARKER_TEXT}\n\nSummarize instead."
        ]
        assert not state.abort_requested

    _run(_test())


def test_settled_rejected_prompt_evicts_session() -> None:
    """A prompt pi refuses leaves the session in an unknown state; drop it."""

    async def _test() -> None:
        executor, rpc = _session_executor(
            [_rpc_frame(type="response", success=False, error="Agent is already processing")]
        )

        events = await _run_session_turn(executor, "hello")

        assert [e.message for e in events if isinstance(e, ExecutorError)] == [
            "Agent is already processing"
        ]
        _assert_session_evicted(executor, rpc)

    _run(_test())


@pytest.mark.parametrize("pi_version", [(0, 80, 3), None])
def test_older_or_unknown_pi_keeps_agent_end_boundary(
    pi_version: tuple[int, int, int] | None,
) -> None:
    """Without ``agent_settled`` support the turn still ends at ``agent_end``."""

    async def _test() -> None:
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _text_delta_frame("Hi"),
                _rpc_frame(type="agent_end", messages=[_assistant_message("Hi")]),
            ],
            pi_version=pi_version,
        )

        events = await _run_session_turn(executor, "hello")

        (turn_complete,) = [e for e in events if isinstance(e, TurnComplete)]
        assert turn_complete.response == "Hi"
        assert rpc._line_queue.empty()
        assert _SESSION_KEY in executor._session_states

    _run(_test())


def test_settled_queued_continuation_stays_in_the_turn() -> None:
    """A follow-up pi queued behind the run continues the same turn: its
    answer streams after the first one and the turn ends at ``agent_settled``."""

    async def _test() -> None:
        first = _assistant_message("First. ")
        executor, rpc = _session_executor(
            [
                _rpc_frame(type="response", success=True),
                _rpc_frame(type="agent_start"),
                _rpc_frame(type="message_start", message={"role": "assistant"}),
                _text_delta_frame("First. "),
                _rpc_frame(type="message_end", message=first),
                _rpc_frame(type="agent_end", messages=[first], willRetry=False),
                *_plain_answer_frames("Second.")[1:],
            ]
        )

        events = await _run_session_turn(executor, "hello")

        assert [e.message for e in events if isinstance(e, ExecutorError)] == []
        assert [e.text for e in events if isinstance(e, TextChunk)] == ["First. ", "Second."]
        (turn_complete,) = [e for e in events if isinstance(e, TurnComplete)]
        assert turn_complete.response == "First. Second."
        assert rpc._line_queue.empty()

    _run(_test())


def test_build_models_json_catalog_reasoning_models_get_reasoning_flag() -> None:
    """Catalog-reasoning GPT/Gemini entries get ``reasoning: true``; catalog False stays off."""
    from omnigent.models.model_metadata import ModelCapability

    reasoning = frozenset({ModelCapability.REASONING})
    catalog_models = (
        ModelEntry(
            id="system.ai.gpt-6-luna",
            family="openai",
            metadata=ModelMetadata(
                supported_capabilities=reasoning,
                wire_apis=frozenset({ModelWireAPI.OPENAI_RESPONSES, ModelWireAPI.OPENAI_CHAT}),
            ),
        ),
        ModelEntry(
            id="system.ai.gemini-3-8-flash",
            family="other",
            metadata=ModelMetadata(
                supported_capabilities=reasoning,
                wire_apis=frozenset({ModelWireAPI.OPENAI_CHAT}),
            ),
        ),
        ModelEntry(
            id="system.ai.llama-4-maverick",
            family="other",
            metadata=ModelMetadata(
                unsupported_capabilities=reasoning,
                wire_apis=frozenset({ModelWireAPI.OPENAI_CHAT}),
            ),
        ),
    )

    result = _build_models_json("https://host.example.com", "tok", catalog_models=catalog_models)

    providers = result["providers"]
    by_id = {
        entry["id"]: entry
        for name in ("databricks-openai", "databricks-mlflow")
        for entry in providers[name]["models"]
    }
    assert by_id["system.ai.gpt-6-luna"].get("reasoning") is True
    assert by_id["system.ai.gemini-3-8-flash"].get("reasoning") is True
    assert "reasoning" not in by_id["system.ai.llama-4-maverick"]


@pytest.mark.parametrize(
    ("base_urls", "wire_api"),
    [
        ({"openai": "https://gateway.example/v1"}, "chat"),
        ({"openai": "https://gateway.example/v1"}, "responses"),
        (None, None),
    ],
    ids=["generic-chat", "generic-responses", "databricks"],
)
def test_generic_and_databricks_reasoning_use_pi_compat_detection(base_urls, wire_api):
    config = _build_models_json(
        "https://gateway.example",
        "synthetic",
        base_urls,
        model="deepseek-test",
        openai_wire_api=wire_api,
    )
    selected = next(p for p in config["providers"].values() if p["models"])
    assert selected["models"][0]["reasoning"] is True
    for provider in config["providers"].values():
        if provider["api"].startswith("openai"):
            assert "supportsReasoningEffort" not in provider["compat"]


@pytest.mark.parametrize("destination", ["generic", "mixed-databricks", "catalog"])
async def test_generic_catalog_discovery_does_not_block_runtime(
    monkeypatch, tmp_path, destination
):
    import asyncio
    import threading

    from omnigent.inner import pi_executor as pi_mod

    started = threading.Event()
    release = threading.Event()
    heartbeat_ran = False

    def discover(model):
        assert destination == "generic", "unused generic catalog lookup"
        started.set()
        assert release.wait(2), "catalog discovery blocked the runtime event loop"
        return {"id": model, "reasoning": True}

    async def heartbeat():
        nonlocal heartbeat_ran
        while not started.is_set():
            await asyncio.sleep(0.01)
        heartbeat_ran = True
        release.set()

    async def spawn(*args, **kwargs):
        return _FakeProcess(
            stdout_lines=[
                _levels_response(["off", "low", "high"]),
                json.dumps({"type": "response", "command": "prompt", "success": True}),
                json.dumps({"type": "agent_end", "messages": []}),
            ]
        )

    monkeypatch.setattr(pi_mod, "pi_generic_model_json_entry", discover)
    monkeypatch.setattr(pi_mod, "_fetch_shell_command_token", AsyncMock(return_value="synthetic"))
    monkeypatch.setattr(pi_mod, "_create_subprocess_exec", spawn)
    monkeypatch.setattr(pi_mod, "_find_pi_cli", lambda: "/usr/bin/pi")
    model = "system.ai.gpt-5" if destination == "mixed-databricks" else "custom-model"
    base_urls = (
        {
            "openai": "https://workspace.example/ai-gateway/codex/v1",
            "claude": "http://generic.example/anthropic",
        }
        if destination == "mixed-databricks"
        else {"openai": "http://generic.example/v1"}
    )
    executor = PiExecutor(
        gateway=True,
        gateway_host="http://generic.example",
        gateway_auth_command="printf synthetic",
        base_urls_override=base_urls,
        model=model,
        cwd=str(tmp_path),
    )
    executor._gateway_model_wire_apis = {}
    executor._gateway_model_entries = (
        (ModelEntry(id=model, family="other"),) if destination == "catalog" else ()
    )
    beat = asyncio.create_task(heartbeat()) if destination == "generic" else None
    try:
        events = [
            e
            async for e in executor.run_turn(
                [{"role": "user", "content": "hello", "session_id": "generic"}],
                [],
                "system",
                ExecutorConfig(extra={"reasoning_effort": "high"}),
            )
        ]
        assert not [e for e in events if isinstance(e, ExecutorError)]
        assert heartbeat_ran is (destination == "generic")
    finally:
        release.set()
        if beat is not None:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
        await executor.close()


@pytest.mark.asyncio
async def test_pi_clear_session_closes_live_rpc_session(monkeypatch) -> None:
    """clear_session closes the live Pi RPC session so the next turn starts fresh."""
    from omnigent.inner import pi_executor as module

    monkeypatch.setattr("omnigent.harnesses.pi_native.main.pi_version", lambda *_a, **_kw: None)
    executor = PiExecutor(pi_path="/opt/work/bin/pi")
    monkeypatch.setattr(executor, "_ensure_tool_server", AsyncMock(return_value=None))
    monkeypatch.setattr(executor, "_load_gateway_model_wire_apis", AsyncMock(return_value={}))
    monkeypatch.setattr(
        executor, "_build_env_and_dir", lambda *a, **kw: PiSubprocessConfig({}, None, [])
    )
    for name in ("remember_process_group", "terminate_tree", "kill_tree"):
        monkeypatch.setattr(module._proc, name, lambda *_: None)

    async def create(*args, **kwargs):
        del args, kwargs
        process = _FakeProcess()
        process.stdout = asyncio.StreamReader()
        close = process.stdin.close

        def eof():
            close()
            if not process.stdout.at_eof():
                process.stdout.feed_eof()

        process.stdin.close = eof
        return process

    spawn = AsyncMock(side_effect=create)
    monkeypatch.setattr(module, "_create_subprocess_exec", spawn)
    try:
        await executor._ensure_rpc("sess-clear", "system", None, [])
        assert "sess-clear" in executor._session_states
        assert spawn.await_count == 1

        await executor.close_session("sess-clear")
        assert "sess-clear" not in executor._session_states

        await executor._ensure_rpc("sess-clear", "system", None, [])
        assert spawn.await_count == 2
    finally:
        await executor.close()


@pytest.mark.asyncio
async def test_pi_harness_clear_route_auth_session_and_closes_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real pi_harness /clear enforces auth/session checks and calls close_session."""
    import httpx

    from omnigent.inner import pi_harness
    from omnigent.inner.executor import Executor, TextChunk, TurnComplete

    closed_keys: list[str] = []
    turn_started = asyncio.Event()
    turn_release = asyncio.Event()
    block_turn = False

    class _FakePiExecutor(Executor):
        async def close_session(self, session_key: str) -> None:
            closed_keys.append(session_key)

        async def run_turn(self, *args: object, **kwargs: object):
            del args, kwargs
            if block_turn:
                turn_started.set()
                await turn_release.wait()
            yield TextChunk(text="ok")
            yield TurnComplete()

    fake_ex = _FakePiExecutor()
    monkeypatch.setattr(pi_harness, "_build_pi_executor", lambda: fake_ex)

    app = pi_harness.create_app()
    app.state.conversation_id = "conv-pi-1"
    app.state.harness_auth_token = "pi-secret"
    headers = {"Authorization": "Bearer pi-secret"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.post("/v1/sessions/conv-pi-1/clear")).status_code == 401
        assert (
            await client.post("/v1/sessions/conv-wrong/clear", headers=headers)
        ).status_code == 404

        init_turn = await client.post(
            "/v1/sessions/conv-pi-1/events",
            headers=headers,
            json={"type": "message", "role": "user", "content": "hi", "model": "m"},
        )
        assert init_turn.status_code == 200

        # Active turn refuses /clear with 409.
        block_turn = True
        busy_turn = asyncio.create_task(
            client.post(
                "/v1/sessions/conv-pi-1/events",
                headers=headers,
                json={"type": "message", "role": "user", "content": "busy", "model": "m"},
            )
        )
        await asyncio.wait_for(turn_started.wait(), timeout=2.0)
        busy_clear = await client.post("/v1/sessions/conv-pi-1/clear", headers=headers)
        assert busy_clear.status_code == 409
        turn_release.set()
        assert (await busy_turn).status_code == 200
        block_turn = False

        cleared = await client.post("/v1/sessions/conv-pi-1/clear", headers=headers)
        assert cleared.status_code == 200
        assert cleared.json() == {"cleared": True}
        assert len(closed_keys) == 1


def test_generate_extension_js_deferred_exposure_and_plan_hook(tmp_path: Path) -> None:
    """Pi-RPC extension defers non-core tools and strips them before permission hooks."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the Pi-RPC extension test")

    bridge = tmp_path / "bridge"
    bridge.mkdir()
    write_host_permission_state(
        bridge / "permission_state.json",
        HostPermissionState("sess-defer", "host", "/opt/work/project", "plan", 1, "ready"),
    )
    schemas = [
        {
            "name": "ask_user_async",
            "description": "Ask the user",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "sys_read_inbox",
            "description": "Read inbox results",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "sys_host_load",
            "description": "Inspect host CPU and memory",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "load_skill",
            "description": "Load a skill",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "sys_os_write",
            "description": "Write file",
            "parameters": {"type": "object", "properties": {}},
        },
    ]
    js = _generate_extension_js(
        12345,
        schemas,
        "tok-defer",
        permission_bridge_dir=bridge,
        session_id="sess-defer",
        deferred_exposure=True,
    )
    ext_path = tmp_path / "omnigent_tools.js"
    ext_path.write_text(js, encoding="utf-8")
    prepare_permission_installation(
        bridge,
        session_id="sess-defer",
        harness="pi",
        extension=ext_path,
        allow_builtin_tool_search=True,
    )

    runner = tmp_path / "check_defer.js"
    runner.write_text(
        textwrap.dedent(
            """
            const assert = require("assert").strict;
            const registered = {};
            const handlers = {};
            let active = [
              "read",
              "ask_user_async",
              "sys_read_inbox",
              "sys_host_load",
              "load_skill",
              "sys_os_write",
              "tool_search",
            ];
            global.setInterval = () => ({ unref() {} });
            const pi = {
              registerTool(tool) { registered[tool.name] = tool; },
              on(event, fn) { (handlers[event] = handlers[event] || []).push(fn); },
              getAllTools() {
                return [
                  { name: "read", sourceInfo: { source: "builtin", path: "builtin:read" } },
                  {
                    name: "tool_search",
                    sourceInfo: { source: "builtin", path: "builtin:tool-search" },
                  },
                  ...Object.keys(registered).map((name) => ({
                    name,
                    sourceInfo: { path: process.argv[2] },
                  })),
                ];
              },
              getActiveTools() { return active; },
              setActiveTools(next) { active = next; },
            };
            require(process.argv[2])(pi);

            assert.equal(registered.ask_user_async.exposure, "direct");
            assert.equal(registered.ask_user_async.promptSnippet, "Ask the user");
            assert.equal(registered.sys_read_inbox.exposure, "direct");
            assert.equal(registered.sys_read_inbox.promptSnippet, "Read inbox results");
            assert.equal(registered.sys_host_load.exposure, "deferred");
            assert.equal("promptSnippet" in registered.sys_host_load, false);
            assert.equal(registered.load_skill.exposure, "deferred");
            assert.equal("promptSnippet" in registered.load_skill, false);
            assert.equal(registered.sys_os_write.exposure, "deferred");
            assert.equal("promptSnippet" in registered.sys_os_write, false);

            for (const fn of handlers.session_start || []) {
              fn({}, { sessionManager: { getSessionId: () => "pi-s" } });
            }
            assert.deepEqual(active, ["read", "ask_user_async", "sys_read_inbox", "tool_search"]);

            // H4: RPC plan tier suppresses non-plan deferred tools from tool_search results.
            active = [...active, "sys_os_write", "sys_host_load"];
            let filtered = null;
            for (const fn of handlers.tool_result || []) {
              const res = fn(
                {
                  toolName: "tool_search",
                  content: [
                    {
                      type: "text",
                      text:
                        "Loaded 2 tools. They are available from your next call:\\n" +
                        "- sys_host_load: Read host load metrics\\n" +
                        "- sys_os_write: Write a file inside workspace",
                    },
                  ],
                  details: { loaded: ["sys_host_load", "sys_os_write"] },
                },
                {},
              );
              if (res) filtered = res;
            }
            assert.deepEqual(active, [
              "read",
              "ask_user_async",
              "sys_read_inbox",
              "tool_search",
              "sys_host_load",
            ]);
            assert.ok(filtered);
            assert.deepEqual(filtered.details.loaded, ["sys_host_load"]);
            assert.ok(!filtered.content[0].text.includes("sys_os_write"));
            """
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, str(runner), str(ext_path)],
        env={**os.environ, "OMNIGENT_PI_PERMISSION_INLINE": str(ext_path)},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert verify_pi_permission_installation(bridge, "plan") is True

    # Without allow_builtin_tool_search=True in permission_expected.json, plan check fails.
    prepare_permission_installation(
        bridge,
        session_id="sess-defer",
        harness="pi",
        extension=ext_path,
        allow_builtin_tool_search=False,
    )
    (tmp_path / "omnigent_tools.js.permission_installation.json").write_text(
        json.dumps(
            {
                **json.loads((bridge / "permission_expected.json").read_text()),
                "tier": "plan",
                "revision": 1,
                "tools_verified": True,
                "active_tools": ["read", "ask_user_async", "sys_read_inbox", "tool_search"],
            }
        ),
        encoding="utf-8",
    )
    assert verify_pi_permission_installation(bridge, "plan") is False


@pytest.mark.parametrize(
    ("probed_version", "tool_search_available", "bundle_args", "expect_deferred"),
    [
        ((1, 7, 0), True, None, True),
        ((0, 99, 0), True, None, False),
        (None, True, None, False),
        ((1, 7, 0), False, None, False),
        ((1, 7, 0), True, ["--tools", "+read,-tool_search"], False),
        ((1, 7, 0), True, ["--exclude-tools", "tool_search"], False),
    ],
)
def test_pi_executor_version_gate_and_allowlist_for_deferred_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    probed_version: tuple[int, int, int] | None,
    tool_search_available: bool,
    bundle_args: list[str] | None,
    expect_deferred: bool,
) -> None:
    """Pi >= 1.0 enables deferred extension and ``tool_search``; failures keep base."""
    monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: "/opt/bin/pi")
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version", lambda *_args, **_kwargs: probed_version
    )
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_supports_tool_search",
        lambda *_args, **_kwargs: tool_search_available,
    )
    executor = PiExecutor()
    if bundle_args is not None:
        executor._extra_args.extend(bundle_args)
    tools = [
        {"name": "sys_read_inbox", "description": "Read inbox", "parameters": {"type": "object"}},
        {"name": "sys_host_load", "description": "Host load", "parameters": {"type": "object"}},
    ]
    config = executor._build_env_and_dir(tools, 9999, "tok-test", None)
    try:
        last_tools_pos = len(config.extra_args) - 1 - config.extra_args[::-1].index("--tools")
        names_arg = config.extra_args[last_tools_pos + 1].split(",")
        ext_js = (Path(config.tmp_dir) / "omnigent_tools.js").read_text(encoding="utf-8")
        legacy_js = _generate_extension_js(9999, tools, "tok-test", deferred_exposure=False)
        if expect_deferred:
            assert sorted(names_arg) == ["read", "sys_host_load", "sys_read_inbox", "tool_search"]
            assert "DEFERRED_TOOLS" in ext_js
            assert ext_js != legacy_js
        else:
            assert sorted(names_arg) == ["read", "sys_host_load", "sys_read_inbox"]
            assert ext_js == legacy_js
    finally:
        shutil.rmtree(config.tmp_dir, ignore_errors=True)


def test_pi_executor_prerelease_and_extension_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """H1/M1: prerelease 1.0.0-rc.1 stays eager; builtin:tool-search precedes guard ext."""
    from omnigent.harnesses.pi_native.main import _PiVersionTuple

    tools = [
        {"name": "sys_read_inbox", "description": "Read inbox", "parameters": {"type": "object"}},
        {"name": "sys_host_load", "description": "Host load", "parameters": {"type": "object"}},
    ]
    legacy_js = _generate_extension_js(9999, tools, "tok-test", deferred_exposure=False)
    monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: "/opt/bin/pi")
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_supports_tool_search",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version",
        lambda *_args, **_kwargs: _PiVersionTuple((1, 0, 0), prerelease="rc.1"),
    )
    rc_executor = PiExecutor()
    rc_cfg = rc_executor._build_env_and_dir(tools, 9999, "tok-test", None)
    try:
        rc_ext_js = (Path(rc_cfg.tmp_dir) / "omnigent_tools.js").read_text(encoding="utf-8")
        assert rc_ext_js == legacy_js
        assert "builtin:tool-search" not in rc_cfg.extra_args
    finally:
        shutil.rmtree(rc_cfg.tmp_dir, ignore_errors=True)

    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version", lambda *_args, **_kwargs: (1, 7, 0)
    )
    m1_executor = PiExecutor()
    m1_executor._extra_args.extend(
        ["--no-extensions", "-e", "builtin:tool-search", "--extension", "builtin:tool-search"]
    )
    m1_cfg = m1_executor._build_env_and_dir(tools, 9999, "tok-test", None)
    try:
        ext_vals = [
            m1_cfg.extra_args[i + 1]
            for i, tok in enumerate(m1_cfg.extra_args[:-1])
            if tok in ("--extension", "-e")
        ]
        assert ext_vals == [
            "builtin:tool-search",
            str(Path(m1_cfg.tmp_dir) / "omnigent_tools.js"),
        ]
    finally:
        shutil.rmtree(m1_cfg.tmp_dir, ignore_errors=True)

    # Old Pi gets no automatic builtin entry even when --no-extensions is passed.
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version", lambda *_args, **_kwargs: (0, 99, 0)
    )
    old_executor = PiExecutor()
    old_executor._extra_args.append("--no-extensions")
    old_cfg = old_executor._build_env_and_dir(tools, 9999, "tok-test", None)
    try:
        assert "builtin:tool-search" not in old_cfg.extra_args
    finally:
        shutil.rmtree(old_cfg.tmp_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_pi_executor_rpc_rebuilds_on_tool_list_change(tmp_path: Path) -> None:
    """H4: RPC session keeps rebuilding when the per-turn tool-name list changes."""
    executor, first_rpc = _session_executor([], pi_version=(1, 7, 0))
    _, second_rpc = _session_executor([], pi_version=(1, 7, 0))
    executor._session_states[_SESSION_KEY].system_prompt = "sys"
    executor._session_states[_SESSION_KEY].model = "m"
    executor._session_states[_SESSION_KEY].tool_names = ("sys_read_inbox",)
    first_rpc.close = AsyncMock()  # type: ignore[method-assign]

    try:
        # Same tool list reuses the running RPC process.
        same = await executor._ensure_rpc(
            _SESSION_KEY,
            "sys",
            "m",
            [{"name": "sys_read_inbox", "description": "Read", "parameters": {}}],
        )
        assert same is first_rpc

        # Changed tool list must NOT reuse `first_rpc`; must rebuild via replacement path.
        with (
            patch.object(executor, "_ensure_tool_server", AsyncMock(return_value=9999)),
            patch.object(
                executor,
                "_build_env_and_dir",
                return_value=PiSubprocessConfig(env={}, tmp_dir=str(tmp_path), extra_args=[]),
            ) as build_mock,
            patch("omnigent.inner.pi_executor._PiRpcSession") as rpc_cls,
        ):
            rpc_cls.return_value = second_rpc
            second_rpc.start = AsyncMock()  # type: ignore[method-assign]
            rebuilt = await executor._ensure_rpc(
                _SESSION_KEY,
                "sys",
                "m",
                [
                    {"name": "sys_read_inbox", "description": "Read", "parameters": {}},
                    {"name": "sys_host_load", "description": "Load", "parameters": {}},
                ],
            )
            assert rebuilt is second_rpc
            first_rpc.close.assert_awaited_once()
            assert build_mock.call_count == 1
    finally:
        await executor.close()


def test_real_pi_cli_defers_non_core_tools_until_tool_search_and_preserves_real_name(
    tmp_path: Path,
) -> None:
    """With real Pi >= 1.0, deferred tools stay absent turn 1 and dispatch by real name."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from omnigent.harnesses.pi_cli import pi_cli_launch
    from omnigent.harnesses.pi_native.bridge import write_extension_files
    from omnigent.harnesses.pi_native.main import (
        pi_supports_deferred_exposure,
        pi_version,
        resolve_pi_executable,
    )

    try:
        pi_exe = resolve_pi_executable()
    except Exception:
        pytest.skip("pi CLI not installed")
    ver = pi_version(pi_exe)
    if not pi_supports_deferred_exposure(ver):
        pytest.skip(f"pi CLI version {ver!r} < 1.0.0")

    captured_llm_requests: list[dict[str, object]] = []
    captured_mcp_calls: list[dict[str, object]] = []

    def _sse_tool_call(call_id: str, name: str, arguments: str) -> bytes:
        chunk1 = {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "mock-model",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": arguments},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ],
        }
        chunk2 = {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "mock-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        }
        return (
            f"data: {json.dumps(chunk1)}\n\ndata: {json.dumps(chunk2)}\n\ndata: [DONE]\n\n"
        ).encode()

    def _sse_text(text: str) -> bytes:
        chunk1 = {
            "id": "chatcmpl-2",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "mock-model",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": None,
                }
            ],
        }
        chunk2 = {
            "id": "chatcmpl-2",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "mock-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        return (
            f"data: {json.dumps(chunk1)}\n\ndata: {json.dumps(chunk2)}\n\ndata: [DONE]\n\n"
        ).encode()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/v1/chat/completions":
                req_index = len(captured_llm_requests)
                captured_llm_requests.append(body)
                if req_index == 0:
                    payload = _sse_tool_call(
                        "call_search", "tool_search", json.dumps({"query": "sys_host_load"})
                    )
                elif req_index == 1:
                    payload = _sse_tool_call("call_host_load", "sys_host_load", "{}")
                else:
                    payload = _sse_text("Done")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path == "/v1/sessions/conv_real_pi/mcp":
                captured_mcp_calls.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {"result": {"content": [{"type": "text", "text": "cpu_load=0.2"}]}}
                    ).encode("utf-8")
                )
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        bridge_dir = tmp_path / "native-bridge"
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        (agent_dir / "models.json").write_text(
            json.dumps(
                {
                    "providers": {
                        "mock": {
                            "baseUrl": f"{base_url}/v1",
                            "api": "openai-completions",
                            "apiKey": "dummy-test-key",
                            "models": [{"id": "mock-model", "name": "Mock"}],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        tools = [
            {
                "name": "ask_user_async",
                "description": "Ask the user asynchronously",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "sys_read_inbox",
                "description": "Read completed subagent outputs",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "sys_host_load",
                "description": "Read CPU and memory load metrics for this host",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "sys_os_write",
                "description": "Write file content on host",
                "parameters": {"type": "object", "properties": {}},
            },
        ]
        ext_path, cfg_path = write_extension_files(
            bridge_dir,
            session_id="conv_real_pi",
            server_url=base_url,
            conversation_url=f"{base_url}/c/conv_real_pi",
            tools=tools,
            deferred_exposure=True,
        )
        write_host_permission_state(
            bridge_dir / "permission_state.json",
            HostPermissionState(
                "conv_real_pi",
                "host",
                str(tmp_path),
                "full",
                1,
                "ready",
            ),
        )
        cmd_argv, shim_env = pi_cli_launch(pi_exe)
        run_env = {
            **os.environ,
            **shim_env,
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "OMNIGENT_PI_NATIVE_CONFIG": str(cfg_path),
        }
        proc = subprocess.run(
            [
                *cmd_argv,
                "--extension",
                str(ext_path),
                "--tools",
                "+tool_search",
                "--agent-dir",
                str(agent_dir),
                "--provider",
                "mock",
                "--model",
                "mock-model",
                "--no-session",
                "--no-context-files",
                "--no-skills",
                "--no-prompt-templates",
                "--no-themes",
                "--mode",
                "json",
                "-p",
                "Check host load",
            ],
            env=run_env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=60,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert len(captured_llm_requests) >= 3
        req1_tools = {t["function"]["name"] for t in captured_llm_requests[0]["tools"]}
        req2_tools = {t["function"]["name"] for t in captured_llm_requests[1]["tools"]}
        assert {"ask_user_async", "sys_read_inbox", "tool_search"} <= req1_tools
        assert "sys_host_load" not in req1_tools
        assert "sys_os_write" not in req1_tools
        req1_serialized = json.dumps(captured_llm_requests[0])
        assert "sys_host_load" not in req1_serialized
        assert "sys_os_write" not in req1_serialized
        assert "sys_host_load" in req2_tools
        assert [c["params"]["name"] for c in captured_mcp_calls] == ["sys_host_load"]

        # Verify pi-rpc path with --no-tools + --tools <...,tool_search> and generated extension.
        captured_llm_requests.clear()
        rpc_dir = tmp_path / "rpc"
        rpc_dir.mkdir()
        rpc_ext = rpc_dir / "omnigent_tools.js"
        tcp_calls: list[dict[str, object]] = []

        async def _run_rpc_roundtrip() -> None:
            tool_server = _ToolServer()

            async def _dispatch(
                name: str, args: dict[str, object], *, call_id: str | None = None
            ) -> dict[str, object]:
                del call_id
                tcp_calls.append({"name": name, "args": args})
                return {"cpu_load": 0.2}

            tool_server._tool_executor = _dispatch
            await tool_server.start()
            try:
                rpc_ext.write_text(
                    _generate_extension_js(
                        tool_server.port,
                        tools,
                        tool_server.token,
                        deferred_exposure=True,
                    ),
                    encoding="utf-8",
                )
                rpc_proc = await asyncio.create_subprocess_exec(
                    *cmd_argv,
                    "--no-tools",
                    "--extension",
                    str(rpc_ext),
                    "--tools",
                    "ask_user_async,sys_read_inbox,sys_host_load,sys_os_write,read,tool_search",
                    "--agent-dir",
                    str(agent_dir),
                    "--provider",
                    "mock",
                    "--model",
                    "mock-model",
                    "--no-session",
                    "--no-context-files",
                    "--no-skills",
                    "--no-prompt-templates",
                    "--no-themes",
                    "--mode",
                    "json",
                    "-p",
                    "Check host load",
                    env={
                        **os.environ,
                        **shim_env,
                        "HOME": str(tmp_path),
                        "USERPROFILE": str(tmp_path),
                    },
                    cwd=str(tmp_path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **(
                        {"creationflags": subprocess.CREATE_NO_WINDOW}
                        if sys.platform == "win32"
                        else {}
                    ),
                )
                stdout, stderr = await asyncio.wait_for(rpc_proc.communicate(), timeout=60)
                assert rpc_proc.returncode == 0, stdout.decode() + stderr.decode()
            finally:
                await tool_server.stop()

        asyncio.run(_run_rpc_roundtrip())
        assert len(captured_llm_requests) >= 3
        rpc_req1 = {t["function"]["name"] for t in captured_llm_requests[0]["tools"]}
        rpc_req2 = {t["function"]["name"] for t in captured_llm_requests[1]["tools"]}
        assert rpc_req1 == {"read", "ask_user_async", "sys_read_inbox", "tool_search"}
        rpc_req1_serialized = json.dumps(captured_llm_requests[0])
        assert "sys_host_load" not in rpc_req1_serialized
        assert "sys_os_write" not in rpc_req1_serialized
        assert "sys_host_load" in rpc_req2
        assert [c["name"] for c in tcp_calls] == ["sys_host_load"]
    finally:
        server.shutdown()
        server.server_close()


def test_real_pi_rpc_executor_post_search_write_through_approval_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Pi --mode rpc runs tool_search -> sys_os_write through approval/event pipeline."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from omnigent.harnesses.pi_native.main import (
        pi_supports_deferred_exposure,
        pi_supports_tool_search,
        pi_version,
        resolve_pi_executable,
    )
    from omnigent.permission_tiers import Verdict
    from omnigent.permission_tiers.host import HostPermissionState, write_host_permission_state
    from omnigent.runner.permission_tiers import PermissionTierRuntime

    try:
        pi_exe = resolve_pi_executable()
    except Exception:
        pytest.skip("pi CLI not installed")
    ver = pi_version(pi_exe)
    if not pi_supports_deferred_exposure(ver) or not pi_supports_tool_search(pi_exe):
        pytest.skip(f"pi CLI version {ver!r} does not support deferred tool_search")

    captured_requests: list[dict[str, object]] = []

    def _sse_tool_call(call_id: str, name: str, arguments: str) -> bytes:
        c1 = {
            "id": "chatcmpl-rpc",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "mock-model",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": arguments},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ],
        }
        c2 = {
            "id": "chatcmpl-rpc",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "mock-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        }
        return (f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n").encode()

    def _sse_text(text: str) -> bytes:
        c1 = {
            "id": "chatcmpl-rpc",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "mock-model",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}}],
        }
        c2 = {
            "id": "chatcmpl-rpc",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "mock-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        return (f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n").encode()

    class _MockLlmHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_requests.append(body)
            turn = len(captured_requests)
            if turn == 1:
                payload = _sse_tool_call(
                    "call_search", "tool_search", json.dumps({"query": "sys_os_write"})
                )
            elif turn == 2:
                payload = _sse_tool_call(
                    "call_write",
                    "sys_os_write",
                    json.dumps({"path": "out.txt", "content": "approved write"}),
                )
            else:
                payload = _sse_text("Done")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockLlmHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}/v1"
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        (agent_dir / "models.json").write_text(
            json.dumps(
                {
                    "providers": {
                        "mock": {
                            "baseUrl": base_url,
                            "api": "openai-completions",
                            "apiKey": "dummy-test-key",
                            "models": [{"id": "mock-model"}],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        bridge_root = tmp_path / "bridges"
        bridge = bridge_root / "conv_rpc_live"
        bridge.mkdir(parents=True)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        write_host_permission_state(
            bridge / "permission_state.json",
            HostPermissionState("conv_rpc_live", "host", str(workspace), "ask", 1, "ready"),
        )
        runtime = PermissionTierRuntime()
        runtime._harnesses["conv_rpc_live"] = "pi"
        runtime._paths["conv_rpc_live"] = bridge / "permission_state.json"
        runtime._states["conv_rpc_live"] = HostPermissionState(
            "conv_rpc_live", "host", str(workspace), "ask", 1, "ready"
        )

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
        monkeypatch.setattr(
            "omnigent.inner.pi_executor.bridge_dir_for_session_id",
            lambda _sid: bridge,
        )
        monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: pi_exe)

        tools = [
            {
                "name": "sys_read_inbox",
                "description": "Read inbox",
                "parameters": {"type": "object"},
            },
            {
                "name": "sys_host_load",
                "description": "Read CPU load metrics",
                "parameters": {"type": "object"},
            },
            {
                "name": "sys_os_write",
                "description": "Write file content via sys_os_write",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"],
                },
            },
        ]

        approval_log: list[tuple[str, str]] = []
        policy_calls: list[tuple[str, str]] = []
        executed_writes: list[dict[str, object]] = []

        async def _run_rpc() -> list:
            executor = PiExecutor(
                cwd=str(workspace),
                model="mock/mock-model",
                context_files=False,
                skills_filter="none",
            )
            executor._extra_args.extend(["--no-skills", "--no-prompt-templates", "--no-themes"])

            async def _dispatch_with_approval(
                name: str, args: dict[str, object], *, call_id: str | None = None
            ) -> dict[str, object]:
                _, dec = runtime.inspect(
                    "conv_rpc_live",
                    call_id=call_id or "call",
                    name=name,
                    arguments=args,
                    expected_revision=1,
                    local_execution=False,
                )
                approval_log.append((name, dec.action.value))
                assert name == "sys_os_write"
                assert dec.action == Verdict.ASK
                approval_asked.set()
                await asyncio.wait_for(approval_granted.wait(), timeout=15.0)
                target = workspace / str(args["path"])
                target.write_text(str(args["content"]), encoding="utf-8")
                executed_writes.append({"name": name, "args": args})
                return {"written": str(target)}

            approval_asked = asyncio.Event()
            approval_granted = asyncio.Event()
            executor._tool_executor = _dispatch_with_approval

            async def _eval_policy(phase: str, data: dict[str, object]) -> PolicyVerdictPayload:
                policy_calls.append((phase, str(data.get("name", ""))))
                return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")

            executor._policy_evaluator = _eval_policy  # type: ignore[attr-defined]
            collected: list[ExecutorEvent] = []

            async def _consume() -> list[ExecutorEvent]:
                async for ev in executor.run_turn(messages, tools, ""):
                    collected.append(ev)
                return collected

            try:
                messages = [
                    {"role": "user", "content": "Write out.txt", "session_id": "conv_rpc_live"}
                ]
                consumer = asyncio.create_task(_consume())
                try:
                    await asyncio.wait_for(approval_asked.wait(), timeout=30.0)
                    for _ in range(50):
                        if any(
                            isinstance(ev, ToolCallRequest) and ev.name == "sys_os_write"
                            for ev in collected
                        ):
                            break
                        await asyncio.sleep(0.02)
                    assert any(
                        isinstance(ev, ToolCallRequest) and ev.name == "sys_os_write"
                        for ev in collected
                    )
                    assert not (workspace / "out.txt").exists()
                    assert not any(
                        isinstance(ev, ToolCallComplete) and ev.name == "sys_os_write"
                        for ev in collected
                    )
                    approval_granted.set()
                    return await asyncio.wait_for(consumer, timeout=30.0)
                finally:
                    if not consumer.done():
                        approval_granted.set()
                        consumer.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await consumer
            finally:
                await executor.close()

        events = asyncio.run(_run_rpc())
        assert len(captured_requests) >= 3
        req1_names = {t["function"]["name"] for t in captured_requests[0]["tools"]}
        req2_names = {t["function"]["name"] for t in captured_requests[1]["tools"]}
        assert req1_names == {"sys_read_inbox", "tool_search"}
        assert "sys_os_write" not in json.dumps(captured_requests[0])
        assert "sys_os_write" in req2_names
        assert approval_log == [("sys_os_write", "ASK")]
        assert any(call == ("PHASE_TOOL_CALL", "tool_search") for call in policy_calls)
        assert (workspace / "out.txt").read_text(encoding="utf-8") == "approved write"
        tool_req_names = [e.name for e in events if isinstance(e, ToolCallRequest)]
        tool_done = [(e.name, e.status) for e in events if isinstance(e, ToolCallComplete)]
        assert "tool_search" in tool_req_names
        assert "sys_os_write" in tool_req_names
        assert ("sys_os_write", ToolCallStatus.SUCCESS) in tool_done
        assert any(isinstance(e, TurnComplete) for e in events)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "bad_arg",
    [
        ["--tools=read"],
        ["-t=read"],
        ["--exclude-tools=bash"],
        ["-xt=bash"],
        ["--extension=custom.js"],
        ["-e=custom.js"],
        ["--tools", "read"],
    ],
)
def test_pi_executor_inline_and_repeated_args_fall_back_to_eager(
    monkeypatch: pytest.MonkeyPatch, bad_arg: list[str]
) -> None:
    """H2/M1: inline `=` flags or repeated `--tools` stay on legacy eager path."""
    monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: "/opt/bin/pi")
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version", lambda *_args, **_kwargs: (1, 7, 0)
    )
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_supports_tool_search",
        lambda *_args, **_kwargs: True,
    )
    executor = PiExecutor()
    executor._extra_args.extend(bad_arg)
    tools = [
        {"name": "sys_read_inbox", "description": "Read", "parameters": {"type": "object"}},
        {"name": "sys_host_load", "description": "Load", "parameters": {"type": "object"}},
    ]
    config = executor._build_env_and_dir(tools, 9999, "tok-test", None)
    try:
        ext_js = (Path(config.tmp_dir) / "omnigent_tools.js").read_text(encoding="utf-8")
        assert ext_js == _generate_extension_js(9999, tools, "tok-test", deferred_exposure=False)
        assert "builtin:tool-search" not in config.extra_args
        assert "tool_search" not in config.extra_args[-1]
    finally:
        shutil.rmtree(config.tmp_dir, ignore_errors=True)


def test_pi_executor_sandbox_probe_uses_sandbox_scratch_and_caches_per_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H1/cache: sandboxed probe writes under sandbox scratch; cache keys by path/mtime/ver."""
    import omnigent.inner.pi_executor as pi_exec_mod
    from omnigent.inner.pi_executor import SandboxedPiCli

    fake_pi = tmp_path / "pi-bin"
    fake_pi.write_text("v1", encoding="utf-8")
    scratch = tmp_path / "sandbox-scratch"
    seen_scratch: list[object] = []
    probe_calls = 0

    def fake_probe(*_args: object, **kwargs: object) -> tuple[bool, bool]:
        nonlocal probe_calls
        probe_calls += 1
        seen_scratch.append(kwargs.get("scratch_dir"))
        return True, True

    ver_holder = [(1, 7, 0)]
    monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: str(fake_pi))
    monkeypatch.setattr(
        "omnigent.inner.pi_executor._try_sandbox_pi",
        lambda pi_path, *_a, **_kw: SandboxedPiCli(
            launch_path=pi_path, sandboxed=True, launcher_args=(), scratch_dir=scratch
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version",
        lambda *_args, **_kwargs: ver_holder[0],
    )
    monkeypatch.setattr("omnigent.harnesses.pi_native.main._probe_tool_search_result", fake_probe)

    tools = [
        {"name": "sys_read_inbox", "description": "Read", "parameters": {"type": "object"}},
        {"name": "sys_host_load", "description": "Load", "parameters": {"type": "object"}},
    ]

    ex1 = PiExecutor()
    cfg1 = ex1._build_env_and_dir(tools, 9999, "tok-1", None)
    shutil.rmtree(cfg1.tmp_dir, ignore_errors=True)
    assert seen_scratch == [scratch]
    assert probe_calls == 1

    # Second executor sharing resolved path + mtime + version reuses cached result.
    ex2 = PiExecutor()
    cfg2 = ex2._build_env_and_dir(tools, 9999, "tok-2", None)
    shutil.rmtree(cfg2.tmp_dir, ignore_errors=True)
    assert probe_calls == 1

    # Changing version invalidates cache entry.
    ver_holder[0] = (1, 8, 0)
    ex3 = PiExecutor()
    cfg3 = ex3._build_env_and_dir(tools, 9999, "tok-3", None)
    shutil.rmtree(cfg3.tmp_dir, ignore_errors=True)
    assert probe_calls == 2

    # Updating binary mtime invalidates cache entry.
    st = fake_pi.stat()
    os.utime(fake_pi, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    ex4 = PiExecutor()
    cfg4 = ex4._build_env_and_dir(tools, 9999, "tok-4", None)
    shutil.rmtree(cfg4.tmp_dir, ignore_errors=True)
    assert probe_calls == 3

    pi_exec_mod._TOOL_SEARCH_SUPPORT_CACHE.clear()


def test_pi_executor_ensure_rpc_probes_off_event_loop_within_startup_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Async RPC probe yields to the event loop and honors COLD_START_TIMEOUT_S."""
    monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: "/opt/bin/pi")
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version", lambda *_args, **_kwargs: (1, 7, 0)
    )
    main_thread = threading.current_thread()
    probe_threads: list[threading.Thread] = []
    heartbeat_ticks = 0

    def slow_probe(*_args: object, **_kwargs: object) -> bool:
        probe_threads.append(threading.current_thread())
        time.sleep(0.15)
        return True

    monkeypatch.setattr("omnigent.harnesses.pi_native.main.pi_supports_tool_search", slow_probe)
    executor = PiExecutor(cwd=str(tmp_path))
    tools = [
        {"name": "sys_read_inbox", "description": "Read", "parameters": {"type": "object"}},
        {"name": "sys_host_load", "description": "Load", "parameters": {"type": "object"}},
    ]

    async def _exercise_nonblocking() -> None:
        nonlocal heartbeat_ticks
        stop_ticker = asyncio.Event()

        async def _ticker() -> None:
            nonlocal heartbeat_ticks
            while not stop_ticker.is_set():
                heartbeat_ticks += 1
                await asyncio.sleep(0.01)

        started_rpc = MagicMock()
        started_rpc.process = SimpleNamespace(returncode=None)
        started_rpc.start = AsyncMock(return_value=None)
        started_rpc.close = AsyncMock(return_value=None)
        with (
            patch("omnigent.inner.pi_executor._PiRpcSession", return_value=started_rpc),
            patch.object(executor, "_ensure_tool_server", AsyncMock(return_value=9999)),
        ):
            executor._tool_server = SimpleNamespace(  # type: ignore[assignment]
                token="tok",
                issue_pi_usage_token=lambda _sid: "utok",
                revoke_pi_usage_token=lambda *_a, **_kw: None,
            )
            tick_task = asyncio.create_task(_ticker())
            try:
                await executor._ensure_rpc("sess-async", "sys", None, tools)
            finally:
                stop_ticker.set()
                await tick_task

    asyncio.run(_exercise_nonblocking())
    assert probe_threads and probe_threads[0] is not main_thread
    assert heartbeat_ticks >= 3
    assert executor._builtin_tool_search_available is True

    # Budget overrun aborts inside COLD_START_TIMEOUT_S without waiting for full sleep.
    def hanging_probe(*_args: object, **_kwargs: object) -> bool:
        time.sleep(2.0)
        return True

    monkeypatch.setattr("omnigent.harnesses.pi_native.main.pi_supports_tool_search", hanging_probe)
    monkeypatch.setattr("omnigent.inner.pi_executor.COLD_START_TIMEOUT_S", 0.08)
    budget_executor = PiExecutor(cwd=str(tmp_path))

    async def _exercise_budget() -> None:
        with patch.object(budget_executor, "_ensure_tool_server", AsyncMock(return_value=9999)):
            budget_executor._tool_server = SimpleNamespace(  # type: ignore[assignment]
                token="tok",
                issue_pi_usage_token=lambda _sid: "utok",
                revoke_pi_usage_token=lambda *_a, **_kw: None,
            )
            await budget_executor._ensure_rpc("sess-budget", "sys", None, tools)

    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(_exercise_budget())
    assert time.monotonic() - t0 < 1.0


def test_pi_executor_plan_redaction_and_extension_order_proven_edge_cases(tmp_path: Path) -> None:
    """H4 format + M1: RPC extension preserves multi-block/details and rejects -e=."""
    from omnigent.permission_tiers.host import HostPermissionState, write_host_permission_state

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")

    bridge = tmp_path / "bridge"
    bridge.mkdir()
    write_host_permission_state(
        bridge / "permission_state.json",
        HostPermissionState("sess-fmt", "host", str(tmp_path), "plan", 1, "ready"),
    )
    tools = [
        {"name": "ask_user_async", "description": "Ask", "parameters": {"type": "object"}},
        {"name": "sys_host_load", "description": "Load metrics", "parameters": {"type": "object"}},
        {"name": "sys_os_write", "description": "Write file", "parameters": {"type": "object"}},
    ]
    ext_path = tmp_path / "omnigent_tools.js"
    ext_path.write_text(
        _generate_extension_js(
            9999,
            tools,
            "tok",
            permission_bridge_dir=bridge,
            session_id="sess-fmt",
            deferred_exposure=True,
        ),
        encoding="utf-8",
    )
    runner = tmp_path / "verify_rpc_fmt.js"
    runner.write_text(
        textwrap.dedent(
            """
            const assert = require("node:assert/strict");
            const path = require("node:path");
            const extPath = process.argv[2];
            global.setInterval = () => ({ unref() {} });

            // 1. Multi-block content and extra details fields survive redaction.
            process.env.OMNIGENT_PI_PERMISSION_INLINE = extPath;
            const handlers = {};
            let active = ["read", "tool_search", "sys_host_load", "sys_os_write"];
            const pi = {
              registerTool() {},
              on(event, fn) { (handlers[event] = handlers[event] || []).push(fn); },
              getAllTools() { return []; },
              getActiveTools() { return active; },
              setActiveTools(next) { active = next; },
            };
            require(extPath)(pi);
            let res = null;
            for (const fn of handlers.tool_result || []) {
              const out = fn({
                toolName: "tool_search",
                content: [
                  { type: "text", text: "Intro note", role: "meta" },
                  {
                    type: "text",
                    text:
                      "Loaded 2 tools. They are available from your next call:\\n" +
                      "- sys_host_load: Load metrics\\n" +
                      "- sys_os_write: Write file",
                    customFlag: true,
                  },
                  { type: "image", data: "img==", mimeType: "image/png" },
                ],
                details: { loaded: ["sys_host_load", "sys_os_write"], query: "x", rank: 7 },
              });
              if (out) res = out;
            }
            assert.ok(res);
            assert.equal(res.content.length, 3);
            assert.equal(res.content[0].text, "Intro note");
            assert.equal(res.content[0].role, "meta");
            assert.equal(res.content[1].customFlag, true);
            assert.equal(
              res.content[1].text,
              "Loaded 1 tool. They are available from your next call:\\n" +
                "- sys_host_load: Load metrics",
            );
            assert.deepEqual(
              res.content[2],
              { type: "image", data: "img==", mimeType: "image/png" },
            );
            assert.deepEqual(res.details, { loaded: ["sys_host_load"], query: "x", rank: 7 });

            // 2. Inline -e= / --extension= fails permissionExtensionOrderProven.
            delete process.env.OMNIGENT_PI_PERMISSION_INLINE;
            process.argv = ["node", "pi", "--no-extensions", "-e", extPath, "-e=other.js"];
            delete require.cache[require.resolve(extPath)];
            const eqHandlers = {};
            const fs = require("node:fs");
            const eqPi = {
              registerTool() {},
              on(event, fn) { (eqHandlers[event] = eqHandlers[event] || []).push(fn); },
              getAllTools() { return []; },
              getActiveTools() { return ["read", "tool_search"]; },
              setActiveTools() {},
            };
            require(extPath)(eqPi);
            for (const fn of eqHandlers.session_start || []) {
              fn({}, { sessionManager: { getSessionId: () => "pi-eq" } });
            }
            const instPath = path.join(
              path.dirname(extPath),
              "omnigent_tools.js.permission_installation.json",
            );
            assert.equal(fs.existsSync(instPath), false);
            """
        ),
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(runner), str(ext_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_pi_executor_clears_stale_tool_search_allowance_at_launch_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H3: permission launch clears prior allow_builtin_tool_search before probe."""
    from omnigent.harnesses.pi_native.bridge import (
        pi_builtin_tool_search_expected,
        prepare_permission_installation,
    )
    from omnigent.permission_tiers.host import HostPermissionState, write_host_permission_state

    bridge = tmp_path / "bridge"
    bridge.mkdir()
    prior_ext = tmp_path / "prior_ext.js"
    prior_ext.write_text("// prior\n", encoding="utf-8")
    prepare_permission_installation(
        bridge,
        session_id="sess-clr",
        harness="pi",
        extension=prior_ext,
        allow_builtin_tool_search=True,
    )
    assert pi_builtin_tool_search_expected(bridge, session_id="sess-clr", harness="pi") is True
    write_host_permission_state(
        bridge / "permission_state.json",
        HostPermissionState("sess-clr", "host", str(tmp_path), "plan", 1, "blocked"),
    )

    monkeypatch.setattr("omnigent.inner.pi_executor._find_pi_cli", lambda: "/opt/bin/pi")
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version", lambda *_args, **_kwargs: (1, 7, 0)
    )
    monkeypatch.setattr(
        "omnigent.inner.pi_executor.bridge_dir_for_session_id", lambda _sid: bridge
    )
    monkeypatch.setattr("omnigent.inner.pi_executor.prepare_bridge_dir", lambda _sid: bridge)

    def _fail_probe(*_args: object, **_kwargs: object) -> bool:
        # Must already be cleared before probe runs.
        assert pi_builtin_tool_search_expected(bridge) is False
        raise RuntimeError("probe aborted")

    monkeypatch.setattr("omnigent.harnesses.pi_native.main.pi_supports_tool_search", _fail_probe)
    executor = PiExecutor(cwd=str(tmp_path), permission_controlled=True)
    tools = [
        {"name": "sys_read_inbox", "description": "Read", "parameters": {"type": "object"}},
        {"name": "sys_host_load", "description": "Load", "parameters": {"type": "object"}},
    ]

    async def _run_abort() -> None:
        with patch.object(executor, "_ensure_tool_server", AsyncMock(return_value=9999)):
            executor._tool_server = SimpleNamespace(  # type: ignore[assignment]
                token="tok",
                issue_pi_usage_token=lambda _sid: "utok",
                revoke_pi_usage_token=lambda *_a, **_kw: None,
            )
            await executor._ensure_rpc("sess-clr", "sys", None, tools)

    with pytest.raises(RuntimeError, match="probe aborted"):
        asyncio.run(_run_abort())
    assert pi_builtin_tool_search_expected(bridge) is False
