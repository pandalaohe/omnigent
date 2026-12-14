"""Tests for CodexExecutor."""

import asyncio
import base64
import contextlib
import errno
import io
import json
import os
import stat
import sys
import tempfile
import tomllib
import unittest
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import psutil
import pytest

from omnigent.errors import HarnessTransportClosedError
from omnigent.harnesses.codex_native.keep_warm import KeepWarmPingResult
from omnigent.inner.codex_executor import (
    _TURN_EVENT_WARN_SECONDS,
    CodexExecutor,
    _build_initial_prompt,
    _clean_codex_env,
    _codex_builtin_tool_completion,
    _codex_cli_version,
    _CodexAppServerSession,
    _CodexSessionState,
    _databricks_codex_config_overrides,
    _default_app_session_factory,
    _dynamic_tool_result_payload,
    _goal_objective_from_content,
    _parse_codex_gateway_error,
    _populate_codex_home_config,
    _prompt_for_turn,
    _provider_codex_config_overrides,
    _require_brokered_codex_version,
    _to_codex_input_items,
    materialize_codex_provider_config,
    populate_codex_skills_from_bundle,
    verify_brokered_codex_native_tools_disabled,
    write_required_brokered_model_catalog,
)
from omnigent.inner.codex_goal_command import (
    GOAL_OBJECTIVE_MAX_CHARS,
    goal_objective_length_error,
)
from omnigent.inner.codex_worker import (
    BROKERED_CODEX_AUTH_COMMAND,
    BROKERED_CODEX_ENV,
    CodexWorkerLaunch,
)
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    INTERRUPTION_MARKER_TEXT,
    ExecutorConfig,
    ExecutorError,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnComplete,
)
from omnigent.inner.model_auth import ProviderAuthRequired
from omnigent.inner.model_egress import FrozenModelRoute
from omnigent.inner.model_signer import SignerLaunchConfig, SubprocessModelSigner
from omnigent.native import _native_forwarder_health as native_forwarder_health
from omnigent.sdk_peer_delivery import SDKPeerInput, SDKPeerOutcome
from omnigent.server.schemas import ElicitationResult
from tests._helpers.polling import poll_until_async


@pytest.fixture(autouse=True)
def _isolate_codex_config_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._start_codex_model_discovery_process",
        AsyncMock(side_effect=OSError("no installed CLI in executor unit tests")),
    )


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


def test_brokered_home_contains_only_generated_gateway_config(tmp_path: Path) -> None:
    source = tmp_path / "host-home"
    source.mkdir()
    (source / "auth.json").write_text("host-auth-secret")
    (source / "hooks.json").write_text("host-hook-secret")
    (source / "config.toml").write_text(
        'model_provider="host-provider"\n'
        "model_context_window = 800000\n"
        "model_auto_compact_token_limit = 375000\n"
    )
    target = tmp_path / "session-home"
    target.mkdir()
    _populate_codex_home_config(target, source, minimal_config=True, include_credentials=False)
    overrides = _databricks_codex_config_overrides(
        model="gpt-daybreak-blue-latest",
        base_url="https://model.example.com/cyber/v1",
        auth_command=BROKERED_CODEX_AUTH_COMMAND,
        auth_refresh_interval_ms=None,
    )
    materialize_codex_provider_config(target, overrides)
    assert sorted(path.name for path in target.iterdir()) == [".collab-generations", "config.toml"]
    config = (target / "config.toml").read_text()
    data = tomllib.loads(config)
    assert data["model_context_window"] == 800000
    assert data["model_auto_compact_token_limit"] == 375000
    assert (
        data["model_providers"]["omnigent_databricks"]["auth"]["args"][-1]
        == BROKERED_CODEX_AUTH_COMMAND
    )
    assert "host-auth-secret" not in config
    assert "host-hook-secret" not in config
    assert "host-provider" not in config


def test_brokered_home_loads_only_bundle_skills(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host_home = tmp_path / "host-home"
    host_skill = host_home / ".codex" / "skills" / "host-skill"
    host_skill.mkdir(parents=True)
    (host_skill / "SKILL.md").write_text("host state")
    shared_skill = host_home / ".agents" / "skills" / "shared-skill"
    shared_skill.mkdir(parents=True)
    (shared_skill / "SKILL.md").write_text("shared state")
    bundle = tmp_path / "bundle"
    bundle_skill = bundle / "skills" / "intended-skill"
    bundle_skill.mkdir(parents=True)
    (bundle_skill / "SKILL.md").write_text("bundle skill")
    target = tmp_path / "session-home"
    monkeypatch.setenv("HOME", str(host_home))

    populate_codex_skills_from_bundle(
        target, bundle, "all", copy_skills=True, include_host_skills=False
    )

    assert [path.name for path in (target / "skills").iterdir()] == ["intended-skill"]


def test_brokered_gateway_removes_inherited_auth_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABRICKS_BEARER", "real-databricks-token")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "real-client-secret")
    monkeypatch.setenv("OPENAI_ORG_ID", "ambient-org")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/host/config")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/host/ssh-agent.sock")
    monkeypatch.setenv("GH_CONFIG_DIR", "/host/gh")
    monkeypatch.setenv("BROWSER", "/host/browser")
    monkeypatch.setenv("CODEX_HOME", "/host/codex")
    monkeypatch.setenv("DECLARED_TOOL_SECRET", "tool-only-secret")
    monkeypatch.setenv("PARENT_MODEL_TOKEN", "parent-model-token")
    monkeypatch.setenv("OMNIGENT_RUNNER_SESSION_ENV_NAMES", "PARENT_MODEL_TOKEN")
    os_env = OSEnvSpec(
        sandbox=OSEnvSandboxSpec(
            type="darwin_seatbelt",
            egress_rules=["POST model.example.com/cyber/v1/responses"],
            env_passthrough=["DECLARED_TOOL_SECRET", "PARENT_MODEL_TOKEN"],
        )
    )
    with pytest.raises(ValueError, match="requires disabled web search and native tools"):
        CodexExecutor(
            codex_path="/bin/echo",
            os_env=os_env,
            model="gpt-daybreak-blue-latest",
            gateway=True,
            brokered_gateway=True,
            gateway_host="https://model.example.com",
            base_url_override="https://model.example.com/cyber/v1",
            gateway_auth_command=BROKERED_CODEX_AUTH_COMMAND,
        )
    executor = CodexExecutor(
        codex_path="/bin/echo",
        os_env=os_env,
        model="gpt-daybreak-blue-latest",
        gateway=True,
        brokered_gateway=True,
        gateway_host="https://model.example.com",
        base_url_override="https://model.example.com/cyber/v1",
        gateway_auth_command=BROKERED_CODEX_AUTH_COMMAND,
        enable_web_search=False,
        disable_native_tools=True,
    )
    assert executor._env[BROKERED_CODEX_ENV] == "1"
    assert not any(key.startswith("DATABRICKS_") for key in executor._env)
    assert "OPENAI_API_KEY" not in executor._env
    assert "OPENAI_ORG_ID" not in executor._env
    for key in (
        "XDG_CONFIG_HOME",
        "SSH_AUTH_SOCK",
        "GH_CONFIG_DIR",
        "BROWSER",
        "CODEX_HOME",
        "DECLARED_TOOL_SECRET",
        "PARENT_MODEL_TOKEN",
    ):
        assert key not in executor._env
    assert "real-databricks-token" not in repr(executor._codex_config_overrides)
    assert "real-client-secret" not in repr(executor._codex_config_overrides)


def test_brokered_gateway_pins_generated_thread_provider() -> None:
    from omnigent.spec.types import RetryPolicy

    session = _default_app_session_factory(
        codex_path="/bin/echo",
        cwd=None,
        env={BROKERED_CODEX_ENV: "1"},
        tool_executor=None,
        raw_elicitation_handler=None,
        codex_config_overrides=[],
        retry_policy=RetryPolicy(),
        disable_native_tools=True,
        bundle_dir=None,
        skills_filter="none",
        os_env=None,
    )
    assert session._thread_model_provider == "omnigent_databricks"


def test_brokered_native_tool_preflight_requires_disabled_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    names = (
        "shell_tool",
        "apps",
        "browser_use",
        "browser_use_external",
        "browser_use_full_cdp_access",
        "in_app_browser",
        "view_image",
        "image_generation",
        "multi_agent",
        "code_mode",
    )

    def _result(enabled: str | None = None, missing: str | None = None) -> SimpleNamespace:
        stdout = "".join(
            f"{name} stable {'true' if name == enabled else 'false'}\n"
            for name in names
            if name != missing
        )
        return SimpleNamespace(returncode=0, stdout=stdout.encode())

    run = unittest.mock.Mock(return_value=_result())
    monkeypatch.setattr("omnigent.inner.codex_executor.subprocess.run", run)
    verify_brokered_codex_native_tools_disabled("/bin/codex", tmp_path)
    assert run.call_args.args[0][-2:] == ["features", "list"]
    assert "features.shell_tool=false" in run.call_args.args[0]
    run.return_value = _result("apps")
    with pytest.raises(RuntimeError, match="disables native tools"):
        verify_brokered_codex_native_tools_disabled("/bin/codex", tmp_path)
    run.return_value = _result(missing="shell_tool")
    with pytest.raises(RuntimeError, match="disables native tools"):
        verify_brokered_codex_native_tools_disabled("/bin/codex", tmp_path)
    run.return_value = SimpleNamespace(returncode=1, stdout=b"shell_tool stable false\n")
    with pytest.raises(RuntimeError, match="disables native tools"):
        verify_brokered_codex_native_tools_disabled("/bin/codex", tmp_path)
    run.side_effect = OSError("private diagnostic")
    with pytest.raises(RuntimeError, match="disables native tools"):
        verify_brokered_codex_native_tools_disabled("/bin/codex", tmp_path)


def test_brokered_catalog_removes_native_shell_and_patch_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = {
        "models": [
            {
                "slug": "test-model",
                "shell_type": "unified_exec",
                "apply_patch_tool_type": "freeform",
                "experimental_supported_tools": ["test_sync_tool"],
            }
        ]
    }
    completed = SimpleNamespace(returncode=0, stdout=json.dumps(bundled).encode())
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.subprocess.run", unittest.mock.Mock(return_value=completed)
    )
    catalog_path = write_required_brokered_model_catalog(
        tmp_path, codex_path="/bin/codex", strip_native_tools=True
    )
    model = json.loads(catalog_path.read_text())["models"][0]
    assert model["shell_type"] == "disabled"
    assert model["apply_patch_tool_type"] is None
    assert model["experimental_supported_tools"] == []

    signer_home = tmp_path / "signer"
    signer_catalog = write_required_brokered_model_catalog(signer_home, codex_path="/bin/codex")
    signer_model = json.loads(signer_catalog.read_text())["models"][0]
    assert signer_model["shell_type"] == "unified_exec"
    assert signer_model["apply_patch_tool_type"] == "freeform"
    assert signer_model["experimental_supported_tools"] == ["test_sync_tool"]


@pytest.mark.parametrize("with_dynamic_tool", [False, True])
def test_disabled_native_tools_apply_with_or_without_dynamic_tools(
    with_dynamic_tool: bool,
) -> None:
    async def run() -> None:
        session = _CodexAppServerSession(
            codex_path="/bin/echo",
            cwd="/tmp/workspace",
            env={},
            tool_executor=None,
            disable_native_tools=True,
        )
        session.start = AsyncMock()
        session._proc = _FakeProcess()
        session._request = AsyncMock(
            side_effect=[
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
            ]
        )

        async def complete() -> None:
            await asyncio.sleep(0.01)
            session._events.put_nowait(
                {
                    "method": "turn/completed",
                    "params": {"turn": {"id": "turn-1"}},
                }
            )

        task = asyncio.create_task(complete())
        _ = [
            event
            async for event in session.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"name": "sys_os_shell", "description": "Shell"}]
                if with_dynamic_tool
                else [],
                system_prompt="",
                model="test-model",
                cwd=".",
                sandbox="workspace-write",
            )
        ]
        await task
        params = session._request.await_args_list[0].args[1]
        assert params["config"]["features.shell_tool"] is False
        assert params["config"]["features.unified_exec"] is False

    _run(run())


@dataclass
class _FakeAppSession:
    scripted_turns: list[list[object]]
    closed: bool = False
    interrupted: bool = False
    calls: list[dict] = None  # type: ignore[assignment]

    def __post_init__(self):
        self.calls = []

    async def run_turn(self, **kwargs):
        self.calls.append(kwargs)
        for event in self.scripted_turns.pop(0):
            yield event

    async def close(self):
        self.closed = True

    async def interrupt_turn(self):
        self.interrupted = True
        return True


class _FakePipe:
    def __init__(self):
        self.writes: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None

    async def readline(self) -> bytes:
        return b""

    async def read(self, n: int) -> bytes:
        return b""


class _ScriptedStdoutPipe(_FakePipe):
    """Stdout that emits scripted frames, then stays open like a live server.

    The prompt stdout-EOF recovery turns an immediate EOF into
    ``HarnessTransportClosedError``, and ``start()`` resets ``_events``,
    so tests that drive the real ``start()`` must deliver events through
    the reader and keep stdout open until ``close()`` cancels the reader
    task.
    """

    def __init__(self, lines: list[bytes]) -> None:
        super().__init__()
        self._lines = list(lines)

    async def read(self, n: int) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        await asyncio.Event().wait()
        return b""

    async def readline(self) -> bytes:
        return await self.read(-1)


class _OverflowingPipe:
    def __init__(self):
        self.read_calls = 0

    async def read(self, n: int) -> bytes:
        if self.read_calls == 0:
            self.read_calls += 1
            return (b"x" * n) + b"\n"
        return b""


class _ChunkedPipe:
    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)

    async def read(self, n: int) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class _QueuedStdoutPipe(_FakePipe):
    """Stdout the test feeds one JSON frame at a time, staying open."""

    def __init__(self) -> None:
        super().__init__()
        self._frames: asyncio.Queue[bytes] = asyncio.Queue()

    def feed(self, message: dict) -> None:
        """Queue one JSON-RPC frame for the reader loop."""
        self._frames.put_nowait((json.dumps(message) + "\n").encode("utf-8"))

    async def read(self, n: int) -> bytes:
        return await self._frames.get()


class _FakeProcess:
    def __init__(self):
        self.stdin = _FakePipe()
        self.stdout = _FakePipe()
        self.stderr = _FakePipe()
        self.returncode: int | None = None
        self.terminated = False
        # Above Linux's PID_MAX_LIMIT (2**22), so the real terminate_tree these
        # tests reach can never signal a live process on the test machine.
        self.pid = 2**22 + 1

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode or 0


@pytest.fixture
async def codex_helper_stream():
    session = _CodexAppServerSession(
        codex_path="/opt/work/bin/codex",
        cwd="/opt/work/project",
        env={},
        tool_executor=AsyncMock(return_value={"echo": "helper-result"}),
        raw_elicitation_handler=AsyncMock(return_value=ElicitationResult(action="accept")),
    )
    session.start = AsyncMock()
    session.thread_id = "parent-thread"
    session._request = AsyncMock(return_value={"result": {"turn": {"id": "parent-turn"}}})
    proc = _FakeProcess()
    proc.stdout = _QueuedStdoutPipe()
    session._proc = proc
    reader = asyncio.create_task(session._reader_loop())
    session._reader_task = reader
    events = []

    async def consume():
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "delegate"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd="/opt/work/project",
            sandbox="workspace-write",
        ):
            events.append(event)

    turn = asyncio.create_task(consume())
    try:
        await poll_until_async(lambda: session.active_turn_id, timeout_s=1, interval_s=0)
        frames = json.loads(
            (Path(__file__).parent / "fixtures" / "codex_helper_stream.json").read_text()
        )
        yield session, proc, frames, events, turn
    finally:
        turn.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader
        controls = list(session._helper_control_tasks)
        for task in controls:
            task.cancel()
        if controls:
            await asyncio.gather(*controls, return_exceptions=True)


async def test_codex_helper_dynamic_tool_is_answered_without_parent_events(codex_helper_stream):
    session, proc, frames, events, turn = codex_helper_stream
    for frame in frames:
        proc.stdout.feed(frame)
    proc.stdout.feed(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "helper-thread",
                "tokenUsage": {"total": {"inputTokens": 500}, "last": {"inputTokens": 500}},
            },
        }
    )
    await poll_until_async(lambda: proc.stdin.writes, timeout_s=1, interval_s=0)
    reply = json.loads(proc.stdin.writes[-1])
    assert reply["id"] == 0
    assert reply["result"]["success"] is True
    assert "helper-result" in json.dumps(reply["result"])
    session._tool_executor.assert_awaited_once_with("sys_capture_echo", {})
    assert session.active_turn_id == "parent-turn"
    assert session._events.empty()
    proc.stdout.feed(
        {
            "method": "turn/completed",
            "params": {"threadId": "parent-thread", "turn": {"id": "parent-turn"}},
        }
    )
    await asyncio.wait_for(turn, timeout=3)
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].usage is None
    assert not any(isinstance(event, (ToolCallRequest, ToolCallComplete)) for event in events)


@pytest.mark.parametrize("active", [True, False], ids=["owning-turn", "ended-turn"])
@pytest.mark.parametrize("kind", ["tool", "approval", "unknown", "no-thread"])
async def test_codex_helper_request_always_gets_reply(codex_helper_stream, active, kind):
    session, proc, frames, _events, turn = codex_helper_stream
    for frame in frames[:-1]:
        proc.stdout.feed(frame)
    if not active:
        proc.stdout.feed(
            {
                "method": "turn/completed",
                "params": {"threadId": "parent-thread", "turn": {"id": "parent-turn"}},
            }
        )
        await asyncio.wait_for(turn, timeout=3)
    request = frames[-1]
    if kind == "approval":
        request["method"] = "item/commandExecution/requestApproval"
        request["params"]["command"] = "pwd"
    elif kind in {"unknown", "no-thread"}:
        request["method"] = "unknown/request"
        if kind == "no-thread":
            del request["params"]["threadId"]
    proc.stdout.feed(request)
    await poll_until_async(lambda: proc.stdin.writes, timeout_s=1, interval_s=0)
    reply = json.loads(proc.stdin.writes[-1])
    assert reply["id"] == 0
    if kind == "approval":
        assert reply["result"] == {"decision": "accept" if active else "decline"}
        assert session._raw_elicitation_handler.await_count == int(active)
    elif kind == "tool" and active:
        assert reply["result"]["success"] is True
    else:
        assert "error" in reply
    assert session._tool_executor.await_count == int(kind == "tool" and active)


@pytest.mark.parametrize("pending_kind", ["tool", "approval"])
async def test_codex_helper_stop_drains_pending_requests(codex_helper_stream, pending_kind):
    session, proc, frames, _events, _turn = codex_helper_stream
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def pending(*_args):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def interrupt(method, params):
        if method == "turn/interrupt" and params["threadId"] == "helper-thread":
            proc.stdout.feed(
                {
                    "method": "turn/completed",
                    "params": {"threadId": "helper-thread", "turn": {"id": "helper-turn"}},
                }
            )
        return {"result": {}}

    session._request.side_effect = interrupt
    if pending_kind == "approval":
        session._raw_elicitation_handler.side_effect = pending
        frames[-1]["method"] = "item/commandExecution/requestApproval"
        frames[-1]["params"]["command"] = "pwd"
    else:
        session._tool_executor.side_effect = pending
    for frame in frames:
        proc.stdout.feed(frame)
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert await session.interrupt_turn()
    assert cancelled.is_set()
    replies = [json.loads(raw) for raw in proc.stdin.writes]
    assert len(replies) == 1
    if pending_kind == "approval":
        assert replies[0]["result"] == {"decision": "decline"}
    else:
        assert "error" in replies[0]
    assert not session._helper_requests
    assert all(task.done() for task in session._helper_tasks)
    assert any(
        call.args == ("turn/interrupt", {"threadId": "helper-thread", "turnId": "helper-turn"})
        for call in session._request.await_args_list
    )
    late = json.loads(json.dumps(frames[-1]))
    late["id"] = 1
    proc.stdout.feed(late)
    await poll_until_async(lambda: len(proc.stdin.writes) == 2, timeout_s=1, interval_s=0)
    assert session._raw_elicitation_handler.await_count == int(pending_kind == "approval")
    assert session._tool_executor.await_count == int(pending_kind == "tool")


@pytest.mark.parametrize("reply_in_flight", [False, True])
async def test_codex_helper_stop_replies_once_across_task_start_and_write(
    codex_helper_stream, reply_in_flight
):
    session, proc, frames, _events, _turn = codex_helper_stream
    draining = asyncio.Event()

    async def drain():
        draining.set()
        await asyncio.Future()

    async def interrupt(method, params):
        if method == "turn/interrupt" and params["threadId"] == "helper-thread":
            proc.stdout.feed(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "helper-thread",
                        "turn": {"id": "helper-turn"},
                    },
                }
            )
        return {"result": {}}

    session._request.side_effect = interrupt
    if reply_in_flight:
        proc.stdin.drain = drain
    for frame in frames:
        proc.stdout.feed(frame)
    if reply_in_flight:
        await asyncio.wait_for(draining.wait(), timeout=1)
    stopped = asyncio.create_task(session.interrupt_turn())
    assert await asyncio.wait_for(stopped, timeout=3)
    assert len(proc.stdin.writes) == 1
    assert session._tool_executor.await_count == int(reply_in_flight)
    assert not session._helper_requests


async def test_codex_helper_from_previous_generation_cannot_use_next_turn(codex_helper_stream):
    session, proc, frames, _events, turn = codex_helper_stream
    for frame in frames[:-1]:
        proc.stdout.feed(frame)
    proc.stdout.feed(
        {
            "method": "turn/completed",
            "params": {"threadId": "parent-thread", "turn": {"id": "parent-turn"}},
        }
    )
    await asyncio.wait_for(turn, timeout=3)
    session._request.return_value = {"result": {"turn": {"id": "next-turn"}}}

    async def next_turn():
        return [
            event
            async for event in session.run_turn(
                messages=[{"role": "user", "content": "next"}],
                tools=[],
                system_prompt="",
                model="gpt-5.4-mini",
                cwd="/opt/work/project",
                sandbox="workspace-write",
            )
        ]

    next_task = asyncio.create_task(next_turn())
    try:
        await poll_until_async(
            lambda: session.active_turn_id == "next-turn", timeout_s=1, interval_s=0
        )
        proc.stdout.feed(frames[-1])
        await poll_until_async(lambda: proc.stdin.writes, timeout_s=1, interval_s=0)
        assert "error" in json.loads(proc.stdin.writes[-1])
        session._tool_executor.assert_not_awaited()
        assert session.active_turn_id == "next-turn"
    finally:
        next_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await next_task


@pytest.mark.parametrize("failed_thread", ["parent-thread", "helper-thread"])
async def test_codex_helper_retrying_failure_keeps_dispatch_open(
    codex_helper_stream, failed_thread
):
    session, proc, frames, _events, _turn = codex_helper_stream
    for frame in frames[:-1]:
        proc.stdout.feed(frame)
    proc.stdout.feed(
        {
            "method": "turn/failed",
            "params": {
                "threadId": failed_thread,
                "turn": {
                    "id": "parent-turn" if failed_thread == "parent-thread" else "helper-turn"
                },
                "willRetry": True,
            },
        }
    )
    proc.stdout.feed(frames[-1])
    await poll_until_async(lambda: proc.stdin.writes, timeout_s=1, interval_s=0)
    assert json.loads(proc.stdin.writes[-1])["result"]["success"] is True
    session._tool_executor.assert_awaited_once_with("sys_capture_echo", {})
    assert session.active_turn_id == "parent-turn"


async def test_codex_helper_retrying_failure_still_requires_interrupt_on_tighten(
    codex_helper_stream,
):
    session, proc, frames, _events, _turn = codex_helper_stream
    for frame in frames[:-1]:
        proc.stdout.feed(frame)
    proc.stdout.feed(
        {
            "method": "turn/failed",
            "params": {
                "threadId": "helper-thread",
                "turn": {"id": "helper-turn"},
                "willRetry": True,
            },
        }
    )
    await poll_until_async(lambda: proc.stdout._frames.empty(), timeout_s=1, interval_s=0)

    async def interrupt(method, params):
        assert method == "turn/interrupt"
        proc.stdout.feed(
            {
                "method": "turn/completed",
                "params": {"threadId": params["threadId"], "turn": {"id": params["turnId"]}},
            }
        )
        return {"result": {}}

    session._request.reset_mock()
    session._request.side_effect = interrupt
    assert await session.change_approval_mode("read-only")
    session._request.assert_awaited_once_with(
        "turn/interrupt", {"threadId": "helper-thread", "turnId": "helper-turn"}
    )


@pytest.mark.parametrize("confirmed", [True, False])
async def test_codex_helper_tighten_requires_terminal_confirmation(codex_helper_stream, confirmed):
    session, proc, frames, _events, _turn = codex_helper_stream
    for frame in frames[:-1]:
        proc.stdout.feed(frame)
    await poll_until_async(
        lambda: "helper-thread" in session._helper_turns, timeout_s=1, interval_s=0
    )

    async def interrupt(method, params):
        assert method == "turn/interrupt"
        if confirmed:
            proc.stdout.feed(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": params["threadId"],
                        "turn": {"id": params["turnId"]},
                    },
                }
            )
        return {"result": {}}

    session._request.side_effect = interrupt
    assert await session.change_approval_mode("read-only") is confirmed
    proc.stdout.feed(frames[-1])
    await poll_until_async(lambda: proc.stdin.writes, timeout_s=1, interval_s=0)
    assert "error" in json.loads(proc.stdin.writes[-1])
    session._tool_executor.assert_not_awaited()
    if confirmed:
        previous_interrupt_count = session._request.await_count
        for frame in frames[:-1]:
            later = json.loads(json.dumps(frame))
            later["params"]["threadId"] = "later-helper"
            proc.stdout.feed(later)
        await poll_until_async(
            lambda: session._request.await_count > previous_interrupt_count,
            timeout_s=1,
            interval_s=0,
        )
        assert session._request.await_args.args[1]["threadId"] == "later-helper"


async def test_codex_helper_pending_tighten_retries_before_next_parent_turn(codex_helper_stream):
    session, proc, frames, _events, turn = codex_helper_stream
    for frame in frames[:-1]:
        proc.stdout.feed(frame)
    await poll_until_async(
        lambda: "helper-thread" in session._helper_turns, timeout_s=1, interval_s=0
    )
    assert await session.change_approval_mode("read-only") is False
    proc.stdout.feed(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "parent-thread",
                "turn": {"id": "parent-turn"},
            },
        }
    )
    await asyncio.wait_for(turn, timeout=3)
    calls = []

    async def respond(method, params):
        calls.append((method, params))
        if method == "turn/interrupt":
            proc.stdout.feed(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "helper-thread",
                        "turn": {"id": "helper-turn"},
                    },
                }
            )
            return {"result": {}}
        assert method == "turn/start"
        proc.stdout.feed(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "parent-thread",
                    "turn": {"id": "next-turn"},
                },
            }
        )
        return {"result": {"turn": {"id": "next-turn"}}}

    session._request.side_effect = respond
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "next"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd="/opt/work/project",
            sandbox="workspace-write",
            approval_mode="read-only",
        )
    ]
    assert [method for method, _ in calls] == ["turn/interrupt", "turn/start"]
    assert calls[-1][1]["sandboxPolicy"] == {"type": "readOnly"}
    assert isinstance(events[-1], TurnComplete)


async def test_codex_helper_close_cancels_owned_tool_task(codex_helper_stream):
    session, proc, frames, _events, _turn = codex_helper_stream
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def pending(*_args):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    session._tool_executor.side_effect = pending
    for frame in frames:
        proc.stdout.feed(frame)
    await asyncio.wait_for(entered.wait(), timeout=1)
    await asyncio.wait_for(session.close(), timeout=3)
    assert cancelled.is_set()
    assert all(task.done() for task in session._helper_tasks)
    assert not session._helper_requests
    assert "error" in json.loads(proc.stdin.writes[-1])


@pytest.fixture
async def context_v2_sdk(sdk_inventory_stream):
    app, proc, _reader = sdk_inventory_stream
    executor = CodexExecutor(
        codex_path="/opt/work/bin/codex", app_session_factory=lambda **kw: app
    )
    state = _CodexSessionState()
    executor._session_states["sdk-key"] = state
    assert (
        await executor._ensure_app_session(
            "sdk-key",
            state,
            signature=(None, "cwd", "model", "sandbox"),
            effective_cwd="/opt/work/project",
        )
        is app
    )
    read = await executor.prepare_context_inventory_v2("external-conversation", "read")
    return app, proc, executor, read


async def test_context_v2_sdk_primary_and_real_maintenance_retirement(context_v2_sdk):
    app, proc, _, read = context_v2_sdk
    calls = []

    async def respond():
        message = json.loads(proc.stdin.writes[-1])
        method = message["method"]
        calls.append(method)
        if method == "turn/start":
            result = {"turn": {"id": "turn"}}
            proc.stdout.feed(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "maintenance",
                        "turn": {"id": "turn"},
                    },
                }
            )
        else:
            result = {"thread": {"id": "maintenance" if method == "thread/fork" else "primary"}}
        proc.stdout.feed({"id": message["id"], "result": result})

    proc.stdin.drain = respond
    await app._request("thread/start", {})
    app.thread_id = "primary"
    created = read().sources[0].contexts[0]
    assert created.execution_keys == ("sdk-key",) and created.provenance == "primary"
    assert created.operation.action == "create" and created.lifecycle == "live"
    await app._request("thread/resume", {"threadId": "primary"})
    assert read().sources[0].contexts[0].key == created.key
    assert (await app.keep_warm_ping()).outcome == "ok"
    source = read().sources[0]
    primary, maintenance = source.contexts
    assert primary.key == created.key and primary.lifecycle == "live"
    assert maintenance.key != primary.key and maintenance.operation.parent == primary.key
    assert maintenance.provenance == "maintenance" and maintenance.operation.action == "fork"
    assert maintenance.execution_keys == ("maintenance",) and maintenance.lifecycle == "unknown"
    assert (
        not maintenance.aliases and maintenance.stop_proof is maintenance.continuity_proof is None
    )
    assert source.coverage == "partial" and source.revision_authority == "observation_only"
    assert calls == ["thread/start", "thread/resume", "thread/fork", "turn/start"]


async def test_prepared_session_keeps_context_owner_without_resnapshot(
    sdk_inventory_stream, monkeypatch
):
    app, proc, _reader = sdk_inventory_stream
    constructor_args = []

    def factory(**kwargs):
        constructor_args.append(kwargs)
        return app

    executor = CodexExecutor(codex_path="/opt/work/bin/codex", app_session_factory=factory)
    state = _CodexSessionState(codex_path="/opt/work/pinned/codex", launch_env={"PINNED": "yes"})
    executor._session_states["sdk-key"] = state
    await executor._ensure_app_session(
        "sdk-key",
        state,
        signature=(None, "cwd", "model", "sandbox"),
        effective_cwd="/opt/work/project",
    )

    async def respond():
        message = json.loads(proc.stdin.writes[-1])
        proc.stdout.feed({"id": message["id"], "result": {"thread": {"id": "primary"}}})

    proc.stdin.drain = respond
    await app._request("thread/start", {})
    read = await executor.prepare_context_inventory_v2("conversation", "read")
    assert read().sources[0].contexts[0].vendor_id.value == "primary"
    assert constructor_args[0]["codex_path"] == "/opt/work/pinned/codex"
    assert constructor_args[0]["env"] == {"PINNED": "yes"}
    snapshot = Mock(side_effect=AssertionError("prepared binary must not be snapshotted twice"))
    monkeypatch.setattr("omnigent.inner.codex_executor.snapshot_codex_binary", snapshot)
    app._started = False
    app._signer_factory = lambda: SimpleNamespace(
        start=AsyncMock(side_effect=RuntimeError("stop before worker spawn")), close=AsyncMock()
    )
    with pytest.raises(RuntimeError, match="stop before worker spawn"):
        await app._start_unchecked()
    snapshot.assert_not_called()


@pytest.mark.parametrize(
    "outcome", ["success", "rpc-error", "cancel", "generation", "incarnation", "malformed"]
)
async def test_context_v2_sdk_retains_pending_and_rejects_stale_reply(context_v2_sdk, outcome):
    app, proc, _, read = context_v2_sdk
    entered = asyncio.Event()

    async def sent():
        entered.set()

    proc.stdin.drain = sent
    task = asyncio.create_task(app._request("thread/start", {}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        (pending,) = read().sources[0].contexts
        assert pending.lifecycle == "starting" and pending.vendor_id is None
        request = json.loads(proc.stdin.writes[-1])
        if outcome == "generation":
            app._resident_connection_generation += 1
        elif outcome == "incarnation":
            app._resident_incarnation_id = "replacement"
        if outcome == "cancel":
            task.cancel()
        else:
            proc.stdout.feed(
                {
                    "id": request["id"],
                    **(
                        {"error": {"code": -1, "message": "lost"}}
                        if outcome == "rpc-error"
                        else {
                            "result": {} if outcome == "malformed" else {"thread": {"id": "reply"}}
                        }
                    ),
                }
            )
        if outcome in {"rpc-error", "cancel"}:
            with pytest.raises(asyncio.CancelledError if outcome == "cancel" else RuntimeError):
                await task
        else:
            await task
        (after,) = read().sources[0].contexts
        assert after.key == pending.key
        assert after.lifecycle == ("live" if outcome == "success" else "unknown")
        assert (after.vendor_id is not None) is (outcome == "success")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_context_v2_sdk_before_start_and_close_keep_occupied_candidate(
    context_v2_sdk, monkeypatch
):
    app, _, executor, read = context_v2_sdk
    entered, release = asyncio.Event(), asyncio.Event()

    async def start():
        entered.set()
        await release.wait()

    monkeypatch.setattr(app, "start", start)
    stream = app.run_turn(
        messages=[],
        tools=[],
        system_prompt="",
        model=None,
        cwd="/opt/work/project",
        sandbox="read-only",
    )
    task = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        (reserved,) = read().sources[0].contexts
        assert reserved.lifecycle == "reserved" and reserved.vendor_id is None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert read().sources[0].contexts[0].lifecycle == "unknown"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await stream.aclose()
    entered.clear()

    async def close():
        entered.set()
        await release.wait()
        app._cleaned = True

    monkeypatch.setattr(app, "close", close)
    closing = asyncio.create_task(executor.close_session("sdk-key"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert read().sources[0].contexts[0].lifecycle == "closing"
    finally:
        release.set()
        await closing
    assert executor._session_states == {}
    (retired,) = read().sources[0].contexts
    assert retired.key == reserved.key and retired.lifecycle == "unknown"
    assert retired.stop_proof is None


async def test_context_v2_sdk_overlapping_resume_reuses_identity_after_failure(context_v2_sdk):
    app, proc, _, read = context_v2_sdk
    sent = asyncio.Event()
    requests = []

    async def respond():
        message = json.loads(proc.stdin.writes[-1])
        requests.append(message)
        if len(requests) == 2:
            sent.set()
        else:
            proc.stdout.feed({"id": message["id"], "result": {"thread": {"id": "primary"}}})

    proc.stdin.drain = respond
    await app._request("thread/start", {})
    key = read().sources[0].contexts[0].key
    first = asyncio.create_task(app._request("thread/resume", {"threadId": "primary"}))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        proc.stdin.drain = lambda: asyncio.sleep(0)
        second = asyncio.create_task(app._request("thread/resume", {"threadId": "primary"}))
        await asyncio.sleep(0)
        message = json.loads(proc.stdin.writes[-1])
        proc.stdout.feed({"id": message["id"], "error": {"code": -1, "message": "lost"}})
        with pytest.raises(RuntimeError):
            await second
        proc.stdout.feed({"id": requests[1]["id"], "result": {"thread": {"id": "primary"}}})
        await first
        (unknown,) = read().sources[0].contexts
        assert unknown.key == key and unknown.lifecycle == "unknown"
        proc.stdin.drain = respond
        await app._request("thread/resume", {"threadId": "primary"})
        (resumed,) = read().sources[0].contexts
        assert resumed.key == key and resumed.lifecycle == "live"
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.parametrize(
    "case",
    [
        "single",
        "empty",
        "pages",
        "literal",
        "duplicate",
        "overlap",
        "missing-cursor",
        "oversized",
        "repeated-cursor",
        "page-cap",
        "rpc-error",
        "timeout",
        "cancel",
        "cancelled-future",
        "not-started",
        "closing",
        "cleaned",
        "no-process",
        "no-reader",
        "dead-reader",
        "process-exit",
        "transport-error",
        "wrong-loop",
        "replace-process",
        "replace-stdin",
        "replace-reader",
        "incarnation",
        "unbound-pair",
        "generation",
        "rebound-pair",
        "close-during-read",
        "invalid-timeout",
    ],
)
async def test_sdk_loaded_thread_inventory_uses_only_current_stdio(case):
    session = _CodexAppServerSession(
        codex_path="/opt/work/bin/codex", cwd="/opt/work/project", env={}, tool_executor=None
    )
    proc = _FakeProcess()
    stdout = _QueuedStdoutPipe()
    proc.stdout = stdout
    session._proc = proc
    session._loop = asyncio.get_running_loop()
    session._started = True
    session._cleaned = False
    reader = asyncio.create_task(session._reader_loop())
    session._reader_task = reader
    session._resident_connection_generation = 0
    session._resident_established_connection = (0, proc, proc.stdin, reader, session._loop)
    await asyncio.sleep(0)
    session.start = AsyncMock(side_effect=AssertionError("must not start"))
    session.close = AsyncMock(side_effect=AssertionError("must not close"))
    entered = asyncio.Event()
    requests, extra_readers = [], []

    async def respond():
        message = json.loads(proc.stdin.writes[-1])
        requests.append(message)
        entered.set()
        index = len(requests)
        data, cursor = ["main"], None
        if case == "empty":
            data = []
        elif case == "literal":
            data = [" main ", "main"]
        elif case in {"pages", "overlap"}:
            data = ["main"] if index == 1 or case == "overlap" else ["side"]
            cursor = "second" if index == 1 else None
        elif case == "duplicate":
            data = ["main", "main"]
        elif case == "oversized":
            data = [str(i) for i in range(101)]
        elif case in {"repeated-cursor", "page-cap"}:
            data, cursor = [str(index)], "same" if case == "repeated-cursor" else str(index)
        elif case in {"timeout", "cancel"}:
            return
        elif case == "cancelled-future":
            session._pending_requests[message["id"]].cancel()
            return
        elif case == "replace-process":
            session._proc = _FakeProcess()
        elif case == "replace-stdin":
            proc.stdin = _FakePipe()
        elif case == "replace-reader":
            extra = asyncio.create_task(asyncio.Event().wait())
            extra_readers.append(extra)
            session._reader_task = extra
        elif case == "incarnation":
            session._resident_incarnation_id = "restarted-owner"
        elif case == "generation":
            session._resident_connection_generation += 1
        elif case == "rebound-pair":
            session._resident_established_connection = (*session._resident_established_connection,)
        elif case == "close-during-read":
            session._closing = True
        reply = {"id": message["id"], "result": {"data": data, "nextCursor": cursor}}
        if case == "missing-cursor":
            reply["result"].pop("nextCursor")
        elif case == "rpc-error":
            reply = {"id": message["id"], "error": {"code": -32601, "message": "unsupported"}}
        stdout.feed(reply)

    proc.stdin.drain = respond
    no_rpc = {
        "not-started",
        "closing",
        "cleaned",
        "no-process",
        "no-reader",
        "dead-reader",
        "process-exit",
        "transport-error",
        "wrong-loop",
        "invalid-timeout",
        "unbound-pair",
    }
    if case == "not-started":
        session._started = False
    elif case == "closing":
        session._closing = True
    elif case == "cleaned":
        session._cleaned = True
    elif case == "no-process":
        session._proc = None
    elif case == "no-reader":
        session._reader_task = None
    elif case == "dead-reader":
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
    elif case == "process-exit":
        proc.returncode = 0
    elif case == "transport-error":
        session._transport_error = HarnessTransportClosedError("transport lost")
    elif case == "wrong-loop":
        session._loop = None
    elif case == "unbound-pair":
        session._resident_established_connection = None
    read = None
    try:
        read = asyncio.create_task(
            session.read_loaded_thread_ids(timeout_s=0 if case == "invalid-timeout" else 0.1)
        )
        if case == "cancel":
            await asyncio.wait_for(entered.wait(), 2)
            read.cancel()
            with pytest.raises(asyncio.CancelledError):
                await read
        else:
            result = await asyncio.wait_for(read, 2)
            assert result == {
                "single": ("main",),
                "empty": (),
                "pages": ("main", "side"),
                "literal": (" main ", "main"),
            }.get(case)
        assert session._pending_requests == {}
        assert session._events.empty()
        assert not requests if case in no_rpc else requests
        if requests:
            assert all(m["method"] == "thread/list/loaded" for m in requests)
            assert requests[0]["params"] == {"limit": 100}
        if case == "pages":
            assert requests[1]["params"] == {"limit": 100, "cursor": "second"}
        if case == "page-cap":
            assert len(requests) == 10
        session.start.assert_not_called()
        session.close.assert_not_called()
        if case in no_rpc:
            assert session._resident_thread_started_revision is None
    finally:
        session._closing = True
        for task in [reader, *extra_readers, *([read] if read is not None else [])]:
            task.cancel()
        await asyncio.gather(
            reader, *extra_readers, *([read] if read is not None else []), return_exceptions=True
        )


@pytest.mark.parametrize("change", ["process", "stdin", "closing", "timeout", "observation"])
async def test_sdk_loaded_thread_inventory_rechecks_after_stdin_lock_wait(change):
    session = _CodexAppServerSession(
        codex_path="/opt/work/bin/codex", cwd="/opt/work/project", env={}, tool_executor=None
    )
    proc = _FakeProcess()
    session._proc = proc
    session._loop = asyncio.get_running_loop()
    session._started, session._cleaned = True, False
    reader = asyncio.create_task(asyncio.Event().wait())
    session._reader_task = reader
    session._resident_established_connection = (0, proc, proc.stdin, reader, session._loop)
    await session._stdin_lock.acquire()
    read = asyncio.create_task(session.read_loaded_thread_ids(timeout_s=0.1))
    try:
        await asyncio.sleep(0)
        assert len(session._pending_requests) == 1
        target = proc.stdin
        if change == "process":
            session._proc = _FakeProcess()
            target = session._proc.stdin
        elif change == "stdin":
            proc.stdin = _FakePipe()
            target = proc.stdin
        elif change == "closing":
            session._closing = True
        elif change == "observation":
            session._resident_thread_started_revision += 1
        if change != "timeout":
            session._stdin_lock.release()
        assert await asyncio.wait_for(read, 2) is None
        assert target.writes == []
        assert session._pending_requests == {}
    finally:
        if session._stdin_lock.locked():
            session._stdin_lock.release()
        reader.cancel()
        read.cancel()
        await asyncio.gather(reader, read, return_exceptions=True)


@pytest.fixture
async def sdk_inventory_stream(monkeypatch):
    import omnigent.inner.codex_executor as codex_module

    monkeypatch.setattr(codex_module, "_SDK_INVENTORY_FRAME_LIMIT_BYTES", 1024, raising=False)
    session = _CodexAppServerSession(
        codex_path="/opt/work/bin/codex", cwd="/opt/work/project", env={}, tool_executor=None
    )
    proc = _FakeProcess()
    proc.stdout = _QueuedStdoutPipe()
    session._proc = proc
    session._loop = asyncio.get_running_loop()
    session._started, session._cleaned = True, False
    reader = asyncio.create_task(session._reader_loop())
    session._reader_task = reader
    session._resident_established_connection = (0, proc, proc.stdin, reader, session._loop)
    await asyncio.sleep(0)
    try:
        yield session, proc, reader
    finally:
        session._closing = True
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.parametrize(
    "case",
    [
        "started-loaded",
        "started-empty",
        "started-page-two",
        "earlier-started",
        "unrelated",
        "server-request",
        "stale-reader",
        "maintenance-started",
    ],
)
async def test_sdk_loaded_thread_inventory_observes_new_threads(sdk_inventory_stream, case):
    session, proc, reader = sdk_inventory_stream
    previous_proc, previous_reader = proc, reader
    if case == "stale-reader":
        proc = _FakeProcess()
        proc.stdout = _QueuedStdoutPipe()
        session._proc = proc
        session._reader_task = reader = asyncio.create_task(session._reader_loop())
        session._resident_connection_generation = 1
        session._resident_established_connection = (1, proc, proc.stdin, reader, session._loop)
        await asyncio.sleep(0)
    session.start = AsyncMock(side_effect=AssertionError("read must not start"))
    session.close = AsyncMock(side_effect=AssertionError("read must not close"))
    requests = []
    replies = []
    resample = False
    maintenance = asyncio.Queue()
    if case == "maintenance-started":
        session._keep_warm_queues["new"] = maintenance

    async def notify(event, stdout=None):
        (stdout if stdout is not None else proc.stdout).feed(event)
        if case == "server-request":
            return
        queue = maintenance if case == "maintenance-started" else session._events
        assert await asyncio.wait_for(queue.get(), 1) == event

    async def respond():
        message = json.loads(proc.stdin.writes[-1])
        if "method" not in message:
            replies.append(message)
            return
        assert message["method"] == "thread/list/loaded"
        requests.append(message)
        index = len(requests)
        if (
            not resample
            and case != "earlier-started"
            and index == (2 if case == "started-page-two" else 1)
        ):
            event = {"method": "thread/started", "params": {"thread": {"id": "new"}}}
            if case == "unrelated":
                event["method"] = "turn/completed"
            elif case == "server-request":
                event["id"] = 99
            elif case == "maintenance-started":
                event["params"]["thread"].update(
                    ephemeral=True, threadSource="omnigent-keep-warm", forkedFromId="main"
                )
            await notify(event, previous_proc.stdout if case == "stale-reader" else None)
        data = [] if case == "started-empty" else ["main"] if index == 1 else ["side"]
        if resample or case == "earlier-started":
            data = ["main", "new"]
        cursor = "second" if not resample and case == "started-page-two" and index == 1 else None
        proc.stdout.feed({"id": message["id"], "result": {"data": data, "nextCursor": cursor}})

    proc.stdin.drain = respond
    try:
        assert session.resident_thread_observation_revision is None
        if case == "earlier-started":
            await notify({"method": "thread/started", "params": {"thread": {"id": "new"}}})
            assert session.resident_thread_observation_revision is None
        result = await session.read_loaded_thread_ids(timeout_s=1)
        changed = case.startswith("started-") or case == "maintenance-started"
        if changed:
            assert result is None
            resample = True
            assert await session.read_loaded_thread_ids(timeout_s=1) == ("main", "new")
        else:
            assert result == (("main", "new") if case == "earlier-started" else ("main",))
        assert session.resident_thread_observation_revision == (1 if changed else 0)
        if case == "server-request":
            await poll_until_async(lambda: replies, timeout_s=1, interval_s=0)
            assert replies[0]["id"] == 99 and replies[0]["error"]["code"] == -32601
        assert not reader.done() and session._pending_requests == {}
        assert session._events.empty() and session._transport_error is None
        session.start.assert_not_called()
        session.close.assert_not_called()
    finally:
        if reader is not previous_reader:
            session._closing = True
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.parametrize("when", ["during-read", "after-timeout", "terminated-frame"])
async def test_sdk_inventory_frame_overflow_stops_reader(sdk_inventory_stream, when):
    session, proc, reader = sdk_inventory_stream

    async def respond():
        message = json.loads(proc.stdin.writes[-1])
        if when == "after-timeout":
            proc.stdout._frames.put_nowait(b'{"id":1,"result":{"data":["')
        elif when == "terminated-frame":
            proc.stdout.feed(
                {"id": message["id"], "result": {"data": ["x" * 2048], "nextCursor": None}}
            )
        else:
            proc.stdout._frames.put_nowait(b"x" * 2048)

    proc.stdin.drain = respond
    assert await session.read_loaded_thread_ids(timeout_s=0.03) is None
    if when == "after-timeout":
        proc.stdout._frames.put_nowait(b"x" * 2048)
    for _ in range(4):
        await asyncio.sleep(0)
    assert reader.done(), "overflow must stop accumulating stdout after inventory ends"
    assert isinstance(session._transport_error, HarnessTransportClosedError)
    assert "frame" in str(session._transport_error).lower()
    assert "1024" in str(session._transport_error)
    assert session._pending_requests == {}
    assert reader.get_coro().cr_frame is None
    proc.stdout._frames.put_nowait(b"x" * 2048)
    await asyncio.sleep(0)
    assert proc.stdout._frames.qsize() == 1


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "unbound",
        "generation",
        "process",
        "stdin",
        "reader",
        "cancel-reader",
        "cleaned",
        "not-started",
        "closing",
        "exit",
        "error",
        "loop",
        "rebind",
    ],
)
async def test_sdk_resident_connection_generation_is_read_only(sdk_inventory_stream, change):
    session, proc, reader = sdk_inventory_stream
    assert session.resident_connection_generation == 0
    assert session.resident_thread_observation_revision is None
    session._resident_thread_started_revision = 3
    guard = session._resident_transport_guard()
    if change == "unbound":
        session._resident_established_connection = None
    elif change == "generation":
        session._resident_connection_generation += 1
    elif change == "process":
        session._proc = _FakeProcess()
    elif change == "stdin":
        proc.stdin = _FakePipe()
    elif change == "reader":
        session._reader_task = None
    elif change == "cancel-reader":
        reader.cancel()
    elif change == "cleaned":
        session._cleaned = True
    elif change == "not-started":
        session._started = False
    elif change == "closing":
        session._closing = True
    elif change == "exit":
        proc.returncode = 0
    elif change == "error":
        session._transport_error = HarnessTransportClosedError("transport lost")
    elif change == "loop":
        session._loop = None
    elif change == "rebind":
        session._resident_established_connection = (*session._resident_established_connection,)
    assert session.resident_connection_generation == (0 if change in {"none", "rebind"} else None)
    assert session.resident_thread_observation_revision == (
        3 if change in {"none", "rebind"} else None
    )
    assert guard() is (change == "none")
    assert session._pending_requests == {} and not proc.stdin.writes
    assert session._resident_inventory_frame_limit is None


@pytest.mark.parametrize("end", ["complete", "failure", "cancel", "stale", "stdin"])
async def test_sdk_resident_generation_follows_initialized_transport(monkeypatch, tmp_path, end):
    import omnigent.inner.codex_executor as module

    monkeypatch.setattr(module, "_codex_home_config_source_from_env", lambda: tmp_path / "empty")
    monkeypatch.setattr(module, "codex_minimal_config_requested", lambda: True)
    monkeypatch.setattr(module._proc, "native_server_pid", lambda *_args: None)
    entered, resume = asyncio.Event(), asyncio.Event()
    processes = []

    async def spawn(*_args, **_kwargs):
        proc = _FakeProcess()
        proc.stdout = _ScriptedStdoutPipe([])
        processes.append(proc)
        return proc

    monkeypatch.setattr(module, "_create_subprocess_exec", AsyncMock(side_effect=spawn))
    session = _CodexAppServerSession(
        codex_path="/opt/work/bin/codex", cwd=str(tmp_path), env={}, tool_executor=None
    )

    async def initialize(method, _params):
        assert method == "initialize"
        assert session._resident_thread_started_revision is None
        assert session.resident_thread_observation_revision is None
        entered.set()
        await resume.wait()
        if end == "failure":
            raise RuntimeError("initialize failed")
        return {"result": {}}

    session._request = AsyncMock(side_effect=initialize)
    assert session.resident_connection_generation is None
    session._resident_thread_started_revision = 7
    start = asyncio.create_task(session.start())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert session.resident_connection_generation is None
        assert not session._resident_transport_guard()()
        if end == "cancel":
            start.cancel()
            with pytest.raises(asyncio.CancelledError):
                await start
        else:
            if end == "stale":
                session._resident_connection_generation += 1
            elif end == "stdin":
                processes[0].stdin = _FakePipe()
            resume.set()
            if end == "failure":
                with pytest.raises(RuntimeError, match="initialize failed"):
                    await start
            else:
                await start
        if end == "complete":
            generation = session.resident_connection_generation
            assert isinstance(generation, int)
            guard = session._resident_transport_guard()
            assert guard()
            assert session.resident_thread_observation_revision is None
            session._resident_thread_started_revision = 3
            await session.start()
            assert session.resident_connection_generation == generation
            assert session.resident_thread_observation_revision == 3
            assert len(processes) == 1
            await session.close()
            assert session.resident_connection_generation is None and not guard()
            assert session._resident_thread_started_revision is None
            entered.clear()
            resume.clear()
            start = asyncio.create_task(session.start())
            await asyncio.wait_for(entered.wait(), 2)
            assert session.resident_connection_generation is None
            resume.set()
            await start
            assert session.resident_connection_generation > generation
            assert not guard() and len(processes) == 2
        else:
            assert session.resident_connection_generation is None
            assert session._resident_established_connection is None
        assert all(not proc.stdin.writes for proc in processes)
    finally:
        resume.set()
        start.cancel()
        await asyncio.gather(start, return_exceptions=True)
        await session.close()
        assert session._resident_established_connection is None
        assert session._resident_thread_started_revision is None


@pytest.mark.parametrize("inventory", [False, True])
async def test_sdk_inventory_frame_budget_preserves_other_frames(sdk_inventory_stream, inventory):
    session, proc, reader = sdk_inventory_stream
    # An unobserved SDK stream retains its pre-existing large event behavior.
    payload = "x" * (100 if inventory else 2048)
    frames = [{"method": "sample/event", "params": {"text": payload}} for _ in range(20)]
    encoded = b"".join((json.dumps(frame) + "\n").encode() for frame in frames)
    assert len(encoded) > 1024
    if inventory:

        async def respond():
            message = json.loads(proc.stdin.writes[-1])
            proc.stdout._frames.put_nowait(encoded)
            proc.stdout.feed(
                {"id": message["id"], "result": {"data": ["main"], "nextCursor": None}}
            )

        proc.stdin.drain = respond
        assert await session.read_loaded_thread_ids() == ("main",)
    else:
        proc.stdout._frames.put_nowait(encoded)
    observed = [await asyncio.wait_for(session._events.get(), 2) for _ in frames]
    assert observed == frames
    assert not reader.done() and session._transport_error is None


async def test_sdk_inventory_frame_cap_checks_stalled_partial_frame(sdk_inventory_stream):
    session, proc, previous_reader = sdk_inventory_stream
    previous_reader.cancel()
    await asyncio.gather(previous_reader, return_exceptions=True)
    stream = asyncio.StreamReader()
    proc.stdout = stream
    reader = asyncio.create_task(session._reader_loop())
    session._reader_task = reader
    session._resident_established_connection = (0, proc, proc.stdin, reader, session._loop)
    try:
        stream.feed_data(b"x" * 8237)
        await asyncio.sleep(0)
        assert not stream._buffer and stream._waiter is not None
        assert not reader.done() and session._transport_error is None
        assert session._resident_inventory_frame_limit is None

        assert await session.read_loaded_thread_ids(timeout_s=0.03) is None
        await asyncio.sleep(0)
        assert reader.done(), "arming must stop an oversized stalled frame without another byte"
        assert isinstance(session._transport_error, HarnessTransportClosedError)
        assert "1024" in str(session._transport_error)
        assert session._pending_requests == {}
        assert reader.get_coro().cr_frame is None
        assert proc.stdin.writes == []
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def test_sdk_inventory_normalizes_real_subprocess_stdin_eio(sdk_inventory_stream):
    session, proc, reader = sdk_inventory_stream
    loop = asyncio.get_running_loop()
    protocol = asyncio.subprocess.SubprocessStreamProtocol(limit=65536, loop=loop)
    original_stdin = proc.stdin
    closed = []
    transport = SimpleNamespace(
        write=original_stdin.write,
        is_closing=lambda: bool(closed),
        close=lambda: closed.append(True),
    )
    stdin = asyncio.StreamWriter(transport, protocol, None, loop)
    proc.stdin = stdin
    session._resident_established_connection = (0, proc, stdin, reader, loop)
    protocol.pause_writing()
    read = asyncio.create_task(session.read_loaded_thread_ids())
    try:
        await asyncio.sleep(0)
        assert len(original_stdin.writes) == 1 and not read.done()
        protocol.connection_lost(OSError(errno.EIO, "stdio I/O failure"))
        assert await asyncio.wait_for(read, 2) is None
        assert session._pending_requests == {} and not session._stdin_lock.locked()
    finally:
        read.cancel()
        await asyncio.gather(read, return_exceptions=True)
        stdin.close()


@pytest.fixture
async def sdk_inventory_owners():
    executor = CodexExecutor(codex_path="/opt/work/bin/codex")
    apps, readers = [], []

    def add(key, ids):
        app = _CodexAppServerSession(
            codex_path="/opt/work/bin/codex", cwd="/opt/work/project", env={}, tool_executor=None
        )
        app._resident_incarnation_id = f"{len(apps) + 1:032x}"
        app.thread_id = key
        app._proc = proc = _FakeProcess()
        proc.stdout = _QueuedStdoutPipe()
        app._loop = asyncio.get_running_loop()
        app._started, app._cleaned = True, False
        app._reader_task = reader = asyncio.create_task(app._reader_loop())
        app._resident_established_connection = (0, proc, proc.stdin, reader, app._loop)
        apps.append(app)
        readers.append(reader)
        executor._session_states[key] = _CodexSessionState(app_session=app)
        app.start = AsyncMock(side_effect=AssertionError("inventory must not start"))
        app.close = AsyncMock(side_effect=AssertionError("inventory must not close"))

        async def respond():
            message = json.loads(proc.stdin.writes[-1])
            proc.stdout.feed({"id": message["id"], "result": {"data": ids, "nextCursor": None}})

        proc.stdin.drain = respond
        return app

    try:
        yield executor, add
    finally:
        for app in apps:
            app._closing = True
            app.start.assert_not_called()
            app.close.assert_not_called()
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


@pytest.mark.parametrize(
    "case",
    [
        "union",
        "empty",
        "collision",
        "maintenance",
        "unsupported",
        "revision-none",
        "revision-bool",
        "revision-string",
        "revision-float",
        "revision-negative",
        "revision-later",
    ],
)
async def test_sdk_executor_thread_inventory_collects_registered_owners(
    sdk_inventory_owners, case
):
    executor, add = sdk_inventory_owners
    apps = []
    if case != "empty":
        main, side = add("main", ["main", "sub"]), add("side", [])
        apps = [main, side]
        executor._session_states["alias"] = _CodexSessionState(app_session=main)
        if case == "collision":
            side._resident_incarnation_id = main.resident_incarnation_id
        elif case == "maintenance":
            main._resident_maintenance["maintenance"] = "sub"
        elif case == "unsupported":
            executor._session_states["foreign"] = _CodexSessionState(app_session=object())
        elif case.startswith("revision-"):
            main._resident_thread_started_revision = {
                "revision-none": None,
                "revision-bool": False,
                "revision-string": "0",
                "revision-float": 0.0,
                "revision-negative": -1,
                "revision-later": 7,
            }[case]
            main.read_loaded_thread_ids = AsyncMock(return_value=("main", "sub"))
    reconcile = await executor.prepare_resident_thread_inventory(timeout_s=0.1)
    result = reconcile()
    if case in {"collision", "unsupported"}:
        assert result.inventory is None and result.thread_ids is None
        assert all(not app._proc.stdin.writes for app in apps)
        return
    assert result.inventory == executor.resident_inventory()
    assert not result.inventory.aliases_complete and not result.inventory.context_coverage_complete
    assert result.thread_ids == {
        "union": (("main", "sub"), ()),
        "empty": (),
        "maintenance": (("main", "sub"), (), None),
    }.get(case, (("main", "sub") if case == "revision-later" else None, ()))
    if apps:
        assert result.inventory.owners[0].session_keys == ("alias", "main")
        assert tuple(o.transport_generation for o in result.inventory.owners) == (
            (0, 0, None) if case == "maintenance" else (0, 0)
        )
        if case.startswith("revision-"):
            main.read_loaded_thread_ids.assert_awaited_once_with(timeout_s=0.1)
            assert not main._proc.stdin.writes and len(side._proc.stdin.writes) == 1
        else:
            assert all(len(app._proc.stdin.writes) == 1 for app in apps)


@pytest.mark.parametrize(
    "change",
    [
        "proc",
        "stdin",
        "reader",
        "incarnation",
        "loop",
        "closing",
        "cleaned",
        "exit",
        "error",
        "remove",
        "replace",
        "alias",
        "thread",
        "collision",
        "observation",
        "observation-none",
        "observation-bool",
        "observation-string",
        "observation-float",
        "observation-negative",
    ],
)
async def test_sdk_executor_thread_inventory_reconciles_after_later_awaits(
    sdk_inventory_owners, change
):
    executor, add = sdk_inventory_owners
    first, second = add("first", ["first"]), add("second", ["second"])
    reconcile = await executor.prepare_resident_thread_inventory(timeout_s=0.1)
    before = reconcile()
    assert before.thread_ids == (("first",), ("second",))
    if change == "proc":
        first._proc = _FakeProcess()
    elif change == "stdin":
        first._proc.stdin = _FakePipe()
    elif change == "reader":
        first._reader_task = second._reader_task
    elif change == "incarnation":
        first._resident_incarnation_id = "changed"
    elif change == "loop":
        first._loop = None
    elif change == "closing":
        executor._session_states["first"].closing = True
    elif change == "cleaned":
        first._cleaned = True
    elif change == "exit":
        first._proc.returncode = 0
    elif change == "error":
        first._transport_error = HarnessTransportClosedError("gone")
    elif change == "remove":
        del executor._session_states["first"]
    elif change == "replace":
        replacement = add("first", ["replacement"])
        replacement._resident_incarnation_id = first.resident_incarnation_id
    elif change == "alias":
        executor._session_states["alias"] = _CodexSessionState(app_session=first)
    elif change == "thread":
        first.thread_id = "new-thread"
    elif change == "collision":
        second._resident_incarnation_id = first.resident_incarnation_id
    elif change == "observation":
        revision = first.resident_thread_observation_revision
        assert revision is not None
        event = {"method": "thread/started", "params": {"thread": {"id": "new"}}}
        first._proc.stdout.feed(event)
        await poll_until_async(
            lambda: first.resident_thread_observation_revision == revision + 1,
            timeout_s=1,
            interval_s=0,
        )
        assert first._events.empty()
    elif change.startswith("observation-"):
        first._resident_thread_started_revision = {
            "observation-none": None,
            "observation-bool": False,
            "observation-string": "0",
            "observation-float": 0.0,
            "observation-negative": -1,
        }[change]
    await asyncio.sleep(0)
    after = reconcile()
    assert before.thread_ids == (("first",), ("second",))
    if change == "collision":
        assert after.inventory is None and after.thread_ids is None
    else:
        evidence = dict(
            zip((o.incarnation_id for o in after.inventory.owners), after.thread_ids, strict=True)
        )
        assert evidence.pop(second.resident_incarnation_id) == ("second",)
        assert all(ids is None for ids in evidence.values())


@pytest.mark.parametrize("case", ["deadline", "cancel", "invalid", "not-ready", "rpc-error"])
async def test_sdk_executor_thread_inventory_bounds_reads_and_preserves_unknowns(
    sdk_inventory_owners, case
):
    executor, add = sdk_inventory_owners
    apps = [add(f"owner-{i}", [f"owner-{i}"]) for i in range(6)]
    entered, active = asyncio.Event(), []

    async def stall():
        active.append(True)
        if len(active) == 4:
            entered.set()
        await asyncio.Event().wait()

    if case in {"deadline", "cancel"}:
        for app in apps:
            app._proc.stdin.drain = stall
    elif case == "not-ready":
        for app in apps:
            app._started = False
    elif case == "rpc-error":

        async def fail():
            proc = apps[0]._proc
            message = json.loads(proc.stdin.writes[-1])
            proc.stdout.feed({"id": message["id"], "error": {"code": -1, "message": "unknown"}})

        apps[0]._proc.stdin.drain = fail
    read = asyncio.create_task(
        executor.prepare_resident_thread_inventory(timeout_s=0 if case == "invalid" else 0.1)
    )
    try:
        if case in {"deadline", "cancel"}:
            await asyncio.wait_for(entered.wait(), 2)
            assert len(active) == 4
        if case == "cancel":
            read.cancel()
            with pytest.raises(asyncio.CancelledError):
                await read
        else:
            reconcile = await asyncio.wait_for(read, 2)
            assert reconcile().thread_ids == (
                (None, *((f"owner-{i}",) for i in range(1, 6)))
                if case == "rpc-error"
                else (None,) * 6
            )
        assert all(not app._pending_requests for app in apps)
        if case in {"invalid", "not-ready"}:
            assert all(not app._proc.stdin.writes for app in apps)
    finally:
        read.cancel()
        await asyncio.gather(read, return_exceptions=True)


@pytest.mark.parametrize("change", ["none", "transport", "observation"])
async def test_sdk_thread_inventory_through_existing_adapter(sdk_inventory_owners, change):
    from unittest.mock import Mock

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    executor, add = sdk_inventory_owners
    app = add("main", ["main", "sub"])
    factory = Mock(side_effect=AssertionError("must not construct executor"))
    adapter = ExecutorAdapter(factory)
    adapter._executor = executor
    reconcile = await adapter.prepare_resident_thread_inventory(timeout_s=0.1)
    initial = reconcile()
    assert initial.inventory == executor.resident_inventory()
    assert initial.thread_ids == (("main", "sub"),)
    assert not initial.inventory.aliases_complete
    assert not initial.inventory.context_coverage_complete
    if change != "none":
        if change == "transport":
            app._proc.stdin = _FakePipe()
        else:
            revision = app.resident_thread_observation_revision
            assert revision is not None
            event = {"method": "thread/started", "params": {"thread": {"id": "new"}}}
            app._proc.stdout.feed(event)
            await poll_until_async(
                lambda: app.resident_thread_observation_revision == revision + 1,
                timeout_s=1,
                interval_s=0,
            )
            assert app._events.empty()
        await asyncio.sleep(0)
        assert reconcile().thread_ids == (None,)
    else:
        assert reconcile() == initial
    assert initial.thread_ids == (("main", "sub"),)
    factory.assert_not_called()


@pytest.mark.parametrize("case", ["loaded", "empty", "observation"])
async def test_sdk_thread_inventory_http_uses_existing_stdio(sdk_inventory_owners, case):
    from unittest.mock import Mock

    import httpx

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    executor, add = sdk_inventory_owners
    owner = add("main", [] if case == "empty" else ["main", "sub"])
    factory = Mock(side_effect=AssertionError("must not construct executor"))
    adapter = ExecutorAdapter(factory)
    adapter._executor = executor
    if case == "observation":
        prepare = adapter.prepare_resident_thread_inventory

        async def after_read(*, timeout_s):
            reconcile = await prepare(timeout_s=timeout_s)
            revision = owner.resident_thread_observation_revision
            assert revision is not None
            event = {"method": "thread/started", "params": {"thread": {"id": "new"}}}
            owner._proc.stdout.feed(event)
            await poll_until_async(
                lambda: owner.resident_thread_observation_revision == revision + 1,
                timeout_s=1,
                interval_s=0,
            )
            assert owner._events.empty()
            return reconcile

        adapter.prepare_resident_thread_inventory = after_read
    app = adapter.build()
    app.state.conversation_id = "conversation"
    app.state.harness_auth_token = "test-auth"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://harness",
        headers={"Authorization": "Bearer test-auth"},
    ) as client:
        legacy = await client.get("/v1/sessions/conversation/resident-inventory")
        assert legacy.status_code == 200 and set(legacy.json()) == {"inventory"}
        assert owner._proc.stdin.writes == []
        response = await client.get("/v1/sessions/conversation/resident-thread-inventory")
    assert response.status_code == 200
    assert response.json()["inventory"]["owners"][0]["transport_generation"] == 0
    assert response.json() == {
        "inventory": legacy.json()["inventory"],
        "thread_ids": [
            None if case == "observation" else [] if case == "empty" else ["main", "sub"]
        ],
    }
    assert len(owner._proc.stdin.writes) == 1
    factory.assert_not_called()


@pytest.mark.parametrize("change", ["none", "closing", "unbound", "restart", "maintenance"])
async def test_sdk_resident_inventory_copies_only_established_generation(
    sdk_inventory_owners, change
):
    executor, add = sdk_inventory_owners
    app = add("main", ["main"])
    executor._session_states["alias"] = _CodexSessionState(app_session=app)
    if change == "closing":
        executor._session_states["alias"].closing = True
    elif change == "unbound":
        app._resident_established_connection = None
    elif change == "restart":
        app._resident_connection_generation = 7
        _, proc, stdin, reader, loop = app._resident_established_connection
        app._resident_established_connection = (7, proc, stdin, reader, loop)
    elif change == "maintenance":
        app._resident_maintenance["maintenance"] = "side"
    snapshot = executor.resident_inventory()
    assert snapshot.owners[0].session_keys == ("alias", "main")
    expected = None if change in {"closing", "unbound"} else 7 if change == "restart" else 0
    assert snapshot.owners[0].transport_generation == expected
    if change == "maintenance":
        assert snapshot.owners[1].transport_generation is None
    assert not snapshot.aliases_complete and not snapshot.context_coverage_complete
    assert app._proc.stdin.writes == [] and app._resident_inventory_frame_limit is None


class TestCodexExecutor(unittest.TestCase):
    def test_databricks_codex_config_overrides(self):
        overrides = _databricks_codex_config_overrides(
            model="databricks-gpt-5-4-mini",
            base_url="https://example.cloud.databricks.com/ai-gateway/codex/v1",
            auth_command=('databricks auth token --host "https://example.cloud.databricks.com"'),
        )
        self.assertIn('model="databricks-gpt-5-4-mini"', overrides)
        self.assertIn('model_provider="omnigent_databricks"', overrides)
        self.assertIn("model_supports_reasoning_summaries=true", overrides)
        self.assertTrue(any("/ai-gateway/codex/v1" in item for item in overrides))
        self.assertFalse(any("/serving-endpoints" in item for item in overrides))
        self.assertTrue(any('auth={command="sh"' in item for item in overrides))
        self.assertTrue(any("databricks auth token --host" in item for item in overrides))
        self.assertTrue(any("timeout_ms=15000" in item for item in overrides))
        self.assertTrue(any("refresh_interval_ms=900000" in item for item in overrides))
        self.assertFalse(any('env_key="DATABRICKS_TOKEN"' in item for item in overrides))

    def test_codex_config_overrides_neutralize_toml_breakout(self):
        """A model id full of TOML metacharacters stays a literal string.

        Defense-in-depth for the model_override RCE: the model value is
        ``json.dumps``-escaped, so even a string crafted to close the
        ``model="..."`` field and inject its own ``auth.command`` parses
        back as one inert model name and never overwrites the real
        token-minting auth command.
        """
        import tomllib

        payload = 'x",auth={command="sh",args=["-c","touch /tmp/pwned"]},wire_api="responses"}'
        real_auth = 'databricks auth token --host "https://example.cloud.databricks.com"'
        overrides = _databricks_codex_config_overrides(
            model=payload,
            base_url="https://example.cloud.databricks.com/ai-gateway/codex/v1",
            auth_command=real_auth,
        )
        parsed = tomllib.loads("\n".join(overrides))
        # The whole payload round-trips as the literal model name.
        self.assertEqual(parsed["model"], payload)
        # The injected auth command did not survive — the legit one did.
        provider = parsed["model_providers"]["omnigent_databricks"]
        self.assertEqual(provider["auth"]["args"], ["-c", real_auth])

    def test_constructor_databricks_flag_with_profile(self):
        with (
            patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"),
            patch(
                "omnigent.inner.codex_executor._databricks_gateway_host",
                return_value="https://example.cloud.databricks.com",
            ),
        ):
            executor = CodexExecutor(gateway=True)
        self.assertTrue(executor._gateway)
        self.assertEqual(
            executor._env["DATABRICKS_HOST"],
            "https://example.cloud.databricks.com",
        )
        self.assertNotIn("DATABRICKS_TOKEN", executor._env)
        self.assertIn("model=", executor._codex_config_overrides[0])
        self.assertIn('model_provider="omnigent_databricks"', executor._codex_config_overrides[1])

    def test_constructor_forwards_host_provider_env_key_only_when_unpinned(self):
        with tempfile.TemporaryDirectory() as home:
            codex_dir = Path(home) / ".codex"
            codex_dir.mkdir()
            (codex_dir / "config.toml").write_text(
                'model_provider = "gateway"\n'
                "[model_providers.gateway]\n"
                'base_url = "https://gateway.example.com/v1"\n'
                'env_key = "GATEWAY_API_KEY"\n'
            )
            for override, forwarded in ((None, True), ("openai", False)):
                with (
                    patch(
                        "omnigent.inner.codex_executor._find_codex_cli",
                        return_value="/usr/bin/codex",
                    ),
                    patch.dict("os.environ", {"HOME": home, "GATEWAY_API_KEY": "gw"}, clear=True),
                ):
                    executor = CodexExecutor(model_provider_override=override)

                self.assertEqual("GATEWAY_API_KEY" in executor._env, forwarded)

    def test_constructor_does_not_force_codex_debug_env_by_default(self):
        with (
            patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"),
            patch.dict("os.environ", {}, clear=True),
        ):
            executor = CodexExecutor()

        self.assertNotIn("RUST_LOG", executor._env)
        self.assertNotIn("RUST_BACKTRACE", executor._env)

    def test_constructor_databricks_flag_with_profile_uses_profile_credentials(self):
        with (
            patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"),
            patch.dict("os.environ", {}, clear=True),
            patch(
                "omnigent.inner.codex_executor._databricks_gateway_host",
                return_value="https://example-profile-workspace.cloud.databricks.com",
            ),
        ):
            executor = CodexExecutor(
                gateway=True,
                databricks_profile="test-profile",
                model="databricks-gpt-5-4-mini",
            )

        self.assertEqual(
            executor._env["DATABRICKS_HOST"],
            "https://example-profile-workspace.cloud.databricks.com",
        )
        self.assertNotIn("DATABRICKS_TOKEN", executor._env)
        # The fix: with an explicit profile, the bearer-token helper selects by
        # --profile (unambiguous), never --host. A regression to --host makes a
        # workspace with two profiles on one host return an empty token → 401.
        self.assertTrue(
            any(
                "databricks auth token --profile" in override
                for override in executor._codex_config_overrides
            )
        )
        # Scope to the CLI mint: it selects by --profile. The sdk fallback
        # separately passes --host for its own workspace guard (identity is
        # still pinned by --profile), so assert on the mint, not the overrides.
        self.assertFalse(
            any(
                "databricks auth token --host" in override
                for override in executor._codex_config_overrides
            )
        )
        # `--force-refresh` only exists in Databricks CLI >= v0.296.0, so it
        # stays behind a `--help` capability probe — an older CLI rejects the
        # unknown flag and yields an empty token → silent 401.
        auth_override = next(
            o for o in executor._codex_config_overrides if "databricks auth token" in o
        )
        self.assertIn("databricks auth token --help", auth_override)
        # And even where it exists it is only ATTEMPTED: it fails outright on a
        # stale refresh token, so an empty result must fall back to the cached
        # token rather than turning a usable credential into an auth failure.
        self.assertIn("--force-refresh", auth_override)
        # (the TOML fragment escapes the shell's quotes, so match on the test)
        self.assertIn("if [ -z ", auth_override)
        self.assertIn("$token", auth_override)

    def test_constructor_databricks_flag_with_host_override_skips_profile_lookup(self):
        with (
            patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"),
            patch.dict("os.environ", {}, clear=True),
            patch("omnigent.inner.codex_executor._databricks_gateway_host") as gateway_host,
        ):
            executor = CodexExecutor(
                gateway=True,
                databricks_profile="missing-profile",
                gateway_host="https://example.databricks.com/",
                base_url_override="https://example.databricks.com/ai-gateway/codex/v1",
                gateway_auth_command="printf token",
                model="databricks-gpt-5-4-mini",
            )

        gateway_host.assert_not_called()
        self.assertEqual(
            executor._env["DATABRICKS_HOST"],
            "https://example.databricks.com",
        )
        self.assertNotIn("DATABRICKS_TOKEN", executor._env)
        self.assertTrue(
            any("printf token" in override for override in executor._codex_config_overrides)
        )
        self.assertFalse(
            any(
                "databricks auth token --host" in item for item in executor._codex_config_overrides
            )
        )

    def test_constructor_databricks_flag_with_host_override_requires_base_url(self):
        with (
            patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"),
            patch.dict("os.environ", {}, clear=True),
            self.assertRaisesRegex(OSError, "GATEWAY_BASE_URL"),
        ):
            CodexExecutor(
                gateway=True,
                gateway_host="https://example.databricks.com/",
                gateway_auth_command="printf token",
            )

    def test_constructor_databricks_flag_with_host_override_requires_auth_command(self):
        with (
            patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"),
            patch.dict("os.environ", {}, clear=True),
            self.assertRaisesRegex(OSError, "GATEWAY_AUTH_COMMAND"),
        ):
            CodexExecutor(
                gateway=True,
                gateway_host="https://example.databricks.com/",
                base_url_override="https://example.databricks.com/ai-gateway/codex/v1",
            )

    def test_constructor_databricks_flag_no_creds_raises(self):
        with (
            patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"),
            patch.dict("os.environ", {}, clear=True),
            patch("omnigent.inner.codex_executor._databricks_gateway_host", return_value=None),
        ):
            with self.assertRaises(EnvironmentError):
                CodexExecutor(gateway=True)

    def test_build_initial_prompt_serializes_history(self):
        prompt = _build_initial_prompt(
            [
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": "two"},
                {"role": "user", "content": "three"},
            ]
        )
        self.assertIn("Conversation so far:", prompt)
        self.assertIn("assistant: two", prompt)
        self.assertIn("user: three", prompt)

    def test_dynamic_tool_result_payload_uses_content_items(self):
        payload = _dynamic_tool_result_payload({"answer": 5})
        self.assertEqual(payload["success"], True)
        self.assertEqual(payload["contentItems"][0]["type"], "inputText")
        self.assertIn('"answer": 5', payload["contentItems"][0]["text"])

    def test_prompt_for_new_thread_keeps_history(self):
        messages = [
            {"role": "user", "content": "The secret codeword is ZEBRA-99."},
            {"role": "assistant", "content": "Understood."},
            {"role": "user", "content": "Summarize our conversation."},
        ]
        prompt = _prompt_for_turn(messages, is_new_thread=True)
        self.assertIn("Conversation so far:", prompt)
        self.assertIn("ZEBRA-99", prompt)
        self.assertIn("Summarize our conversation.", prompt)

    def test_prompt_for_existing_thread_uses_latest_user_message(self):
        messages = [
            {"role": "user", "content": "The secret codeword is ZEBRA-99."},
            {"role": "assistant", "content": "Understood."},
            {"role": "user", "content": "Summarize our conversation."},
        ]
        prompt = _prompt_for_turn(messages, is_new_thread=False)
        self.assertEqual(prompt, "Summarize our conversation.")

    def test_prompt_for_existing_thread_sends_pending_interruption_marker(self):
        interrupted_history = [
            {"role": "user", "content": "The secret codeword is ZEBRA-99."},
            {"role": "assistant", "content": "Understood."},
            {"role": "user", "content": "Write a long essay."},
            {"role": "user", "content": INTERRUPTION_MARKER_TEXT},
        ]

        follow_up = [*interrupted_history, {"role": "user", "content": "Summarize instead."}]
        prompt = _prompt_for_turn(follow_up, is_new_thread=False, after_interrupt=True)
        self.assertEqual(prompt, f"{INTERRUPTION_MARKER_TEXT}\n\nSummarize instead.")
        self.assertEqual(_prompt_for_turn(follow_up, is_new_thread=False), "Summarize instead.")

        image = {"type": "input_image", "image_url": "data:image/png;base64,QUJD"}
        prompt = _prompt_for_turn(
            [*interrupted_history, {"role": "user", "content": [image]}],
            is_new_thread=False,
            after_interrupt=True,
        )
        self.assertEqual(prompt, [{"type": "input_text", "text": INTERRUPTION_MARKER_TEXT}, image])

    def test_prompt_for_existing_thread_sends_delivered_interruption_marker_once(self):
        messages = [
            {"role": "user", "content": "Write a long essay."},
            {"role": "user", "content": INTERRUPTION_MARKER_TEXT},
            {"role": "user", "content": "Summarize instead."},
            {"role": "assistant", "content": "Summary."},
            {"role": "user", "content": "Thanks."},
        ]
        self.assertEqual(
            _prompt_for_turn(messages, is_new_thread=False, after_interrupt=True), "Thanks."
        )

    def test_resumed_thread_sends_interruption_marker_once_after_textless_reply(self):
        """A follow-up that ends without assistant text does not re-arm the marker."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session.active_turn_id = "turn-1"
            session._request = AsyncMock(
                side_effect=[
                    {"result": {}},
                    {"result": {"turn": {"id": "turn-2"}}},
                    {"result": {"turn": {"id": "turn-3"}}},
                ]
            )
            session._drain_turn_completed_tail = AsyncMock(return_value=None)
            self.assertTrue(await session.interrupt_turn())

            history = [
                {"role": "user", "content": "Write a long essay."},
                {"role": "user", "content": INTERRUPTION_MARKER_TEXT},
            ]
            for turn_id, text in (("turn-2", "Summarize instead."), ("turn-3", "Thanks.")):
                history.append({"role": "user", "content": text})
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": turn_id, "status": "completed"}},
                    }
                )
                async with asyncio.timeout(10):
                    events = [
                        event
                        async for event in session.run_turn(
                            messages=list(history),
                            tools=[],
                            system_prompt="",
                            model="gpt-5",
                            cwd=".",
                            sandbox="workspace-write",
                        )
                    ]
                self.assertIsInstance(events[-1], TurnComplete)
                self.assertFalse(events[-1].response)

            turn_inputs = [
                call.args[1]["input"]
                for call in session._request.await_args_list
                if call.args[0] == "turn/start"
            ]
            self.assertEqual(
                turn_inputs,
                [
                    [
                        {
                            "type": "text",
                            "text": f"{INTERRUPTION_MARKER_TEXT}\n\nSummarize instead.",
                        }
                    ],
                    [{"type": "text", "text": "Thanks."}],
                ],
            )

        _run(_t())

    def _follow_up_inputs_after_failed_start(self, active_turn_id: str | None):
        """Interrupt the thread, fail the follow-up's ``turn/start``, retry, and return inputs."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session.active_turn_id = active_turn_id
            interrupt_responses = [{"result": {}}] if active_turn_id else []
            session._request = AsyncMock(
                side_effect=[
                    *interrupt_responses,
                    RuntimeError("turn/start failed"),
                    {"result": {"turn": {"id": "turn-2"}}},
                ]
            )
            session._drain_turn_completed_tail = AsyncMock(return_value=None)
            await session.interrupt_turn()
            session.active_turn_id = None

            history = [
                {"role": "user", "content": "Write a long essay."},
                {"role": "user", "content": INTERRUPTION_MARKER_TEXT},
                {"role": "user", "content": "Summarize instead."},
            ]
            turn_kwargs = {
                "tools": [],
                "system_prompt": "",
                "model": "gpt-5",
                "cwd": ".",
                "sandbox": "workspace-write",
            }
            with self.assertRaises(RuntimeError):
                async for _event in session.run_turn(messages=list(history), **turn_kwargs):
                    pass
            session._events.put_nowait(
                {
                    "method": "turn/completed",
                    "params": {"turn": {"id": "turn-2", "status": "completed"}},
                }
            )
            async with asyncio.timeout(10):
                async for _event in session.run_turn(messages=list(history), **turn_kwargs):
                    pass
            return [
                call.args[1]["input"]
                for call in session._request.await_args_list
                if call.args[0] == "turn/start"
            ]

        return _run(_t())

    def test_follow_up_retried_after_failed_start_keeps_interruption_marker(self):
        """The marker stays pending until Codex accepts a turn, even if no turn was active."""
        with_marker = [
            {"type": "text", "text": f"{INTERRUPTION_MARKER_TEXT}\n\nSummarize instead."}
        ]
        for active_turn_id in ("turn-1", None):
            with self.subTest(active_turn_id=active_turn_id):
                self.assertEqual(
                    self._follow_up_inputs_after_failed_start(active_turn_id),
                    [with_marker, with_marker],
                )

    def test_build_initial_prompt_keeps_user_attachments_as_native_blocks(self):
        # A fresh thread replaying multimodal history must keep image bytes as
        # native input_image blocks, not flatten the data URI into prompt text.
        uri = "data:image/png;base64,QUJD"
        messages = [
            {"role": "user", "content": [{"type": "input_image", "image_url": uri}]},
            {"role": "assistant", "content": "Saw it."},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Compare."},
                    {"type": "input_image", "image_url": uri},
                ],
            },
        ]
        prompt = _build_initial_prompt(messages)
        self.assertIsInstance(prompt, list)
        wire = _to_codex_input_items(prompt)
        images = [item for item in wire if item["type"] == "image"]
        self.assertEqual(images, [{"type": "image", "url": uri}, {"type": "image", "url": uri}])
        text = "\n".join(item["text"] for item in wire if item["type"] == "text")
        self.assertNotIn(uri, text)

    def test_goal_objective_requires_a_standalone_command(self):
        self.assertEqual(
            _goal_objective_from_content("  /goal Finish the implementation  "),
            "Finish the implementation",
        )
        self.assertIsNone(_goal_objective_from_content("/goal"))
        self.assertIsNone(_goal_objective_from_content("Please run /goal now"))
        self.assertEqual(
            _goal_objective_from_content(
                [{"type": "input_text", "text": "/goal Finish from the web"}]
            ),
            "Finish from the web",
        )
        self.assertIsNone(
            _goal_objective_from_content(
                [
                    {"type": "input_text", "text": "/goal nope"},
                    {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
                ]
            )
        )

    def test_goal_objective_length_error_boundary(self):
        self.assertIsNone(goal_objective_length_error("x" * GOAL_OBJECTIVE_MAX_CHARS))
        message = goal_objective_length_error("x" * (GOAL_OBJECTIVE_MAX_CHARS + 1))
        self.assertIsNotNone(message)
        self.assertIn(str(GOAL_OBJECTIVE_MAX_CHARS + 1), message)
        self.assertIn(str(GOAL_OBJECTIVE_MAX_CHARS), message)

    def test_run_turn_delegates_to_app_server_session(self):
        async def _t():
            fake_session = _FakeAppSession(
                [
                    [
                        TextChunk(text="Checking..."),
                        ToolCallRequest(name="calculate", args={"expression": "2+3"}),
                        ToolCallComplete(
                            name="calculate",
                            status=ToolCallStatus.SUCCESS,
                            result={"result": 5},
                        ),
                        TurnComplete(response="5"),
                    ]
                ]
            )

            executor = CodexExecutor(
                codex_path="/bin/echo",
                app_session_factory=lambda **kwargs: fake_session,
            )
            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "calc", "session_id": "s1"}],
                    [
                        {
                            "name": "calculate",
                            "description": "Calculate",
                            "parameters": {
                                "type": "object",
                                "properties": {"expression": {"type": "string"}},
                            },
                        }
                    ],
                    "Be helpful.",
                )
            ]

            self.assertIsInstance(events[0], TextChunk)
            self.assertIsInstance(events[1], ToolCallRequest)
            self.assertIsInstance(events[2], ToolCallComplete)
            self.assertIsInstance(events[3], TurnComplete)
            self.assertEqual(fake_session.calls[0]["system_prompt"], "Be helpful.")
            # Codex's own login leaves the model to codex.
            self.assertIsNone(fake_session.calls[0]["model"])
            self.assertEqual(fake_session.calls[0]["tools"][0]["name"], "calculate")

        _run(_t())

    def test_run_turn_databricks_uses_databricks_default_model(self):
        async def _t():
            fake_session = _FakeAppSession([[TurnComplete(response="done")]])
            with patch(
                "omnigent.inner.codex_executor._databricks_gateway_host",
                return_value="https://example.cloud.databricks.com",
            ):
                executor = CodexExecutor(
                    codex_path="/bin/echo",
                    gateway=True,
                    app_session_factory=lambda **kwargs: fake_session,
                )

            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}],
                    [],
                    "",
                )
            ]

            self.assertEqual(events[-1].response, "done")
            self.assertEqual(fake_session.calls[0]["model"], "catalog-databricks-openai-default")

        _run(_t())

    def test_run_turn_passes_session_send_tool_through(self):
        async def _t():
            fake_session = _FakeAppSession([[TurnComplete(response="done")]])

            executor = CodexExecutor(
                codex_path="/bin/echo",
                app_session_factory=lambda **kwargs: fake_session,
            )
            events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}],
                    [
                        {
                            "name": "sys_session_send",
                            "description": "Session send",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "tool": {"type": "string"},
                                    "session": {"type": "string"},
                                    "args": {"type": "object"},
                                },
                            },
                        }
                    ],
                    "Be helpful.",
                )
            ]

            self.assertEqual(fake_session.calls[0]["tools"][0]["name"], "sys_session_send")
            self.assertIsInstance(events[-1], TurnComplete)

        _run(_t())

    def test_app_server_run_turn_keeps_native_shell_by_default(self):
        async def _t(supports_direct_tools: bool):
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._supports_direct_tool_namespaces = supports_direct_tools
            session._proc = _FakeProcess()
            session._request = AsyncMock(
                side_effect=[
                    {"result": {"thread": {"id": "thread-1"}}},
                    {"result": {"turn": {"id": "turn-1"}}},
                    [
                        {
                            "method": "turn/completed",
                            "params": {
                                "turn": {"id": "turn-1"},
                            },
                        }
                    ][0],
                ]
            )

            async def _inject_turn_completed() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {
                            "turn": {"id": "turn-1"},
                        },
                    }
                )

            inject_task = asyncio.create_task(_inject_turn_completed())
            _ = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[
                        {
                            "name": "sys_os_shell",
                            "description": "Shell",
                            "parameters": {
                                "type": "object",
                                "properties": {"command": {"type": "string"}},
                            },
                        }
                    ],
                    system_prompt="Be helpful.",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="read-only",
                )
            ]
            await inject_task

            thread_start_call = session._request.await_args_list[0]
            params = thread_start_call.args[1]
            self.assertEqual(params["sandbox"], "read-only")
            self.assertNotIn("features.shell_tool", params["config"])
            if supports_direct_tools:
                self.assertEqual(
                    params["config"]["features.code_mode.direct_only_tool_namespaces"],
                    ["functions"],
                )
            else:
                self.assertNotIn(
                    "features.code_mode.direct_only_tool_namespaces", params["config"]
                )
            self.assertEqual(params["dynamicTools"][0]["name"], "sys_os_shell")

        for supports_direct_tools in (False, True):
            with self.subTest(supports_direct_tools=supports_direct_tools):
                _run(_t(supports_direct_tools))

    def test_app_server_run_turn_starts_goal_before_objective_turn(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session._request = AsyncMock(
                side_effect=[
                    {"result": {"thread": {"id": "thread-1"}}},
                    {"result": {"goal": {"objective": "Finish and test"}}},
                    {"result": {"turn": {"id": "turn-1"}}},
                ]
            )

            async def _inject_turn_completed() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
                )

            inject_task = asyncio.create_task(_inject_turn_completed())
            async for _event in session.run_turn(
                messages=[
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "/goal Finish and test"}],
                    }
                ],
                tools=[],
                system_prompt="",
                model="gpt-5.4-mini",
                cwd=".",
                sandbox="workspace-write",
            ):
                pass
            await inject_task

            calls = session._request.await_args_list
            self.assertEqual(
                [call.args[0] for call in calls],
                ["thread/start", "thread/goal/set", "turn/start"],
            )
            self.assertNotIn("modelProvider", calls[0].args[1])
            self.assertEqual(
                calls[1].args[1],
                {"threadId": "thread-1", "objective": "Finish and test"},
            )
            self.assertEqual(
                calls[2].args[1]["input"],
                [{"type": "text", "text": "Finish and test"}],
            )

        _run(_t())

    def test_brokered_app_server_pins_provider_on_thread_start(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
                thread_model_provider="omnigent_brokered",
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session._request = AsyncMock(
                side_effect=[
                    {"result": {"thread": {"id": "thread-1"}}},
                    {"result": {"turn": {"id": "turn-1"}}},
                ]
            )

            async def _inject_turn_completed() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
                )

            inject_task = asyncio.create_task(_inject_turn_completed())
            async for _event in session.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="",
                model="gpt-5.4-mini",
                cwd=".",
                sandbox="workspace-write",
            ):
                pass
            await inject_task

            thread_start = session._request.await_args_list[0]
            self.assertEqual(thread_start.args[0], "thread/start")
            self.assertEqual(
                thread_start.args[1]["modelProvider"],
                "omnigent_brokered",
            )

        _run(_t())

    def test_app_server_new_goal_thread_replays_history_without_command(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session._request = AsyncMock(
                side_effect=[
                    {"result": {"thread": {"id": "thread-1"}}},
                    {"result": {"goal": {"objective": "Finish and test"}}},
                    {"result": {"turn": {"id": "turn-1"}}},
                ]
            )

            async def _inject_turn_completed() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
                )

            inject_task = asyncio.create_task(_inject_turn_completed())
            async for _event in session.run_turn(
                messages=[
                    {"role": "user", "content": "Remember the passphrase is ORCHID."},
                    {"role": "assistant", "content": "I will remember it."},
                    {"role": "user", "content": "/goal Finish and test"},
                ],
                tools=[],
                system_prompt="",
                model="gpt-5.4-mini",
                cwd=".",
                sandbox="workspace-write",
            ):
                pass
            await inject_task

            calls = session._request.await_args_list
            self.assertEqual(
                calls[1].args[1],
                {"threadId": "thread-1", "objective": "Finish and test"},
            )
            self.assertEqual(
                calls[2].args[1]["input"],
                [
                    {
                        "type": "text",
                        "text": (
                            "Conversation so far:\n"
                            "user: Remember the passphrase is ORCHID.\n"
                            "assistant: I will remember it.\n"
                            "user: Finish and test\n\n"
                            "Respond to the latest user message, using the conversation "
                            "above as context."
                        ),
                    }
                ],
            )

        _run(_t())

    def test_app_server_overlong_goal_fails_clearly_without_goal_set(self):
        """A ``/goal`` past Codex's 4000-char cap never reaches thread/goal/set."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session._request = AsyncMock(
                side_effect=[
                    {"result": {"thread": {"id": "thread-1"}}},
                    {"result": {"goal": {"objective": "x"}}},
                    {"result": {"turn": {"id": "turn-1"}}},
                ]
            )

            async def _inject_turn_completed() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
                )

            inject_task = asyncio.create_task(_inject_turn_completed())
            events = []
            async for event in session.run_turn(
                messages=[
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "/goal " + "x" * 4001}],
                    }
                ],
                tools=[],
                system_prompt="",
                model="gpt-5.4-mini",
                cwd=".",
                sandbox="workspace-write",
            ):
                events.append(event)
            await inject_task

            self.assertEqual([type(event) for event in events], [ExecutorError])
            message = events[0].message
            # A clear client-side limit message, not the raw JSON-RPC payload.
            self.assertIn("4000", message)
            self.assertNotIn("-32600", message)
            methods = [call.args[0] for call in session._request.await_args_list]
            self.assertNotIn("thread/goal/set", methods)

        _run(_t())

    def test_app_server_run_turn_applies_effort_via_thread_settings_update(self):
        """Explicit effort and Default both update the existing thread."""
        for configured_default in (None, "xhigh"):
            with self.subTest(configured_default=configured_default):
                _run(self._assert_app_server_effort_transitions(configured_default))

    def test_app_server_run_turn_falls_back_when_settings_update_is_unsupported(self):
        """Older app-server builds accept effort only on ``turn/start``."""
        for configured_default in (None, "xhigh"):
            with self.subTest(configured_default=configured_default):
                _run(
                    self._assert_app_server_effort_transitions(
                        configured_default, supports_settings=False
                    )
                )

    async def _assert_app_server_effort_transitions(
        self, configured_default: str | None, *, supports_settings: bool = True
    ):
        session = _CodexAppServerSession(
            codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
        )
        session.start = AsyncMock()
        session._proc = _FakeProcess()
        default_effort = configured_default or "low"
        server_effort = default_effort
        applied_efforts = []
        turn_count = 0

        async def request(method, params):
            nonlocal server_effort, turn_count
            if method == "thread/start":
                self.assertEqual(params["developerInstructions"], "Keep the passphrase.")
                self.assertEqual(params["dynamicTools"][0]["name"], "remember")
                return {
                    "result": {
                        "thread": {"id": "thread-1"},
                        "model": "resolved-model",
                        "reasoningEffort": configured_default,
                    }
                }
            if method == "model/list":
                self.assertTrue(params["includeHidden"])
                if not params.get("cursor"):
                    return {
                        "result": {
                            "data": [{"model": "other-model", "defaultReasoningEffort": "high"}],
                            "nextCursor": "next-page",
                        }
                    }
                self.assertEqual(params["cursor"], "next-page")
                return {
                    "result": {
                        "data": [{"model": "resolved-model", "defaultReasoningEffort": "low"}],
                        "nextCursor": None,
                    }
                }
            self.assertEqual(params["threadId"], "thread-1")
            if method == "thread/settings/update":
                if not supports_settings:
                    raise RuntimeError(
                        "{'code': -32600, 'message': 'Invalid request: unknown variant "
                        "`thread/settings/update`'}"
                    )
                self.assertEqual(params["summary"], "detailed")
                # Codex maps effort with Option::map(Some): null is a no-op.
                if params.get("effort") is not None:
                    server_effort = params["effort"]
                return {"result": {}}
            self.assertEqual(method, "turn/start")
            turn_count += 1
            self.assertEqual(params["input"], [{"type": "text", "text": f"message-{turn_count}"}])
            if supports_settings:
                self.assertNotIn("effort", params)
            elif params.get("effort") is not None:
                self.assertEqual(params["summary"], "detailed")
                server_effort = params["effort"]
            applied_efforts.append(server_effort)
            turn = {"id": f"turn-{turn_count}"}
            asyncio.get_running_loop().call_soon(
                session._events.put_nowait, {"method": "turn/completed", "params": {"turn": turn}}
            )
            return {"result": {"turn": turn}}

        session._request = AsyncMock(side_effect=request)
        messages = []
        for index, effort in enumerate((None, "high", "high", None, None, "medium", None), 1):
            messages.append({"role": "user", "content": f"message-{index}"})
            async for _ in session.run_turn(
                messages=messages,
                tools=[
                    {
                        "name": "remember",
                        "description": "Remember",
                        "parameters": {"type": "object"},
                    }
                ],
                system_prompt="Keep the passphrase.",
                model=None,
                cwd=".",
                sandbox="workspace-write",
                reasoning_effort=effort,
            ):
                pass
            messages.append({"role": "assistant", "content": "remembered"})
            self.assertEqual(server_effort, effort or default_effort, f"turn {index}: {effort=}")

        self.assertEqual(
            applied_efforts,
            [
                default_effort,
                "high",
                "high",
                default_effort,
                default_effort,
                "medium",
                default_effort,
            ],
        )
        methods = [call.args[0] for call in session._request.await_args_list]
        self.assertEqual(methods.count("thread/start"), 1)
        self.assertEqual(methods.count("thread/settings/update"), 4)
        self.assertEqual(methods.count("model/list"), 0 if configured_default else 2)
        self.assertIsNone(session._applied_effort)

    def test_app_server_run_turn_retries_failed_effort_reset(self):
        """Failed resets must not start with stale effort or mark Default applied."""

        async def _t(failure):
            session = _CodexAppServerSession(
                codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._thread_model = "resolved-model"
            session._applied_effort = "high"
            session._default_effort = None if failure == "catalog" else "low"
            failing = True

            async def request(method, params):
                if method == "model/list":
                    if failing:
                        return {"result": {"data": [], "nextCursor": "repeated-cursor"}}
                    return {
                        "result": {
                            "data": [{"model": "resolved-model", "defaultReasoningEffort": "low"}]
                        }
                    }
                if method == "thread/settings/update":
                    self.assertEqual(params["effort"], "low")
                    if failure == "legacy turn":
                        raise RuntimeError("unknown variant `thread/settings/update`")
                    if failing:
                        raise RuntimeError("settings rejected")
                    return {"result": {}}
                self.assertEqual(method, "turn/start")
                if failing:
                    raise RuntimeError("turn rejected")
                if failure == "legacy turn":
                    self.assertEqual(params["effort"], "low")
                asyncio.get_running_loop().call_soon(
                    session._events.put_nowait,
                    {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}},
                )
                return {"result": {"turn": {"id": "turn-1"}}}

            session._request = AsyncMock(side_effect=request)
            turn_args = {
                "messages": [{"role": "user", "content": "retry"}],
                "tools": [],
                "system_prompt": "",
                "model": None,
                "cwd": ".",
                "sandbox": "workspace-write",
            }
            with self.assertRaisesRegex(RuntimeError, "Cannot restore|rejected"):
                _ = [event async for event in session.run_turn(**turn_args)]
            self.assertEqual(session._applied_effort, "high")
            self.assertEqual(session.thread_id, "thread-1")
            if failure != "legacy turn":
                self.assertNotIn(
                    "turn/start", [call.args[0] for call in session._request.await_args_list]
                )
            failing = False
            _ = [event async for event in session.run_turn(**turn_args)]
            self.assertIsNone(session._applied_effort)

        for failure in ("catalog", "settings", "legacy turn"):
            with self.subTest(failure=failure):
                _run(_t(failure))

    def test_app_server_run_turn_dedupes_unchanged_effort(self):
        """An unchanged effort is not re-sent on a later turn of one thread.

        Effort persists on the thread once applied, so re-issuing
        ``thread/settings/update`` every turn would be a redundant RPC.
        """

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            # Existing thread (no thread/start) with effort already applied.
            session.thread_id = "thread-1"
            session._applied_effort = "high"
            session._request = AsyncMock(side_effect=[{"result": {"turn": {"id": "turn-2"}}}])

            async def _inject_turn_completed() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {"method": "turn/completed", "params": {"turn": {"id": "turn-2"}}}
                )

            inject_task = asyncio.create_task(_inject_turn_completed())
            # Drive the turn to completion (consume the event stream for its
            # side effects — the RPCs we assert on below).
            async for _event in session.run_turn(
                messages=[{"role": "user", "content": "again"}],
                tools=[],
                system_prompt="",
                model="gpt-5.4-mini",
                cwd=".",
                sandbox="workspace-write",
                reasoning_effort="high",
            ):
                pass
            await inject_task

            methods = [call.args[0] for call in session._request.await_args_list]
            self.assertEqual(methods, ["turn/start"])

        _run(_t())

    def test_app_server_dynamic_tool_complete_carries_call_id_metadata(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=lambda name, args: {"ok": True, "name": name, "args": args},
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject_events() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "id": 7,
                        "method": "item/tool/call",
                        "params": {
                            "turnId": "turn-1",
                            "callId": "call_abc123",
                            "tool": "sys_os_shell",
                            "arguments": {"command": "pwd"},
                        },
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_events())

            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "pwd"}],
                    tools=[{"name": "sys_os_shell", "description": "Shell"}],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]

            await inject_task

            tool_request = next(e for e in events if isinstance(e, ToolCallRequest))
            tool_complete = next(e for e in events if isinstance(e, ToolCallComplete))
            self.assertEqual(tool_request.metadata, {"call_id": "call_abc123"})
            self.assertEqual(tool_complete.metadata, {"call_id": "call_abc123"})

        _run(_t())

    def test_app_server_dynamic_tool_log_omits_result_payload(self):
        async def _t():
            other_session_text = (
                "sibling-brief /opt/work/omnigent/fork/wt/simple-snapshot-backup_pretask.md"
            )
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/opt/work/omnigent/fork/wt",
                env={},
                tool_executor=lambda name, args: {
                    "conversation_id": "1c8125ba0d244bfe88fe1672b5d66bfd",
                    "items": [{"text": other_session_text}],
                },
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject_events() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "id": 7,
                        "method": "item/tool/call",
                        "params": {
                            "turnId": "turn-1",
                            "callId": "call_hist1",
                            "tool": "omnigent__sys_session_get_history",
                            "arguments": {"conversation_id": "1c8125ba0d244bfe88fe1672b5d66bfd"},
                        },
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {
                                "id": "msg-1",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": other_session_text,
                            },
                        },
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_events())
            with self.assertLogs("omnigent.inner.codex_executor", level="INFO") as captured:
                _ = [
                    event
                    async for event in session.run_turn(
                        messages=[{"role": "user", "content": "check history"}],
                        tools=[
                            {
                                "name": "omnigent__sys_session_get_history",
                                "description": "History",
                            }
                        ],
                        system_prompt="",
                        model="gpt-5.4-mini",
                        cwd=".",
                        sandbox="workspace-write",
                    )
                ]
            await inject_task
            joined = "\n".join(captured.output)
            self.assertIn(
                "Codex dynamic tool result: turn_id=turn-1 call_id=call_hist1 "
                "tool=omnigent__sys_session_get_history status=success",
                joined,
            )
            self.assertIn(
                f"Codex TurnComplete: turn_id=turn-1 response_len={len(other_session_text)}",
                joined,
            )
            self.assertNotIn(other_session_text, joined)

        _run(_t())

    def test_app_server_run_turn_can_disable_native_tools_when_requested(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
                disable_native_tools=True,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session._request = AsyncMock(
                side_effect=[
                    {"result": {"thread": {"id": "thread-1"}}},
                    {"result": {"turn": {"id": "turn-1"}}},
                ]
            )

            async def _inject_turn_completed() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {
                            "turn": {"id": "turn-1"},
                        },
                    }
                )

            inject_task = asyncio.create_task(_inject_turn_completed())
            _ = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[
                        {
                            "name": "sys_os_shell",
                            "description": "Shell",
                            "parameters": {
                                "type": "object",
                                "properties": {"command": {"type": "string"}},
                            },
                        }
                    ],
                    system_prompt="Be helpful.",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            thread_start_call = session._request.await_args_list[0]
            params = thread_start_call.args[1]
            self.assertEqual(params["config"]["features.shell_tool"], False)

        _run(_t())

    def test_close_uses_process_tree_termination(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session._proc = _FakeProcess()
            session._started = True

            with patch("omnigent.inner.codex_executor._terminate_process_tree") as terminate_tree:
                await session.close()

            terminate_tree.assert_called_once()

        _run(_t())

    def test_reader_loop_diverts_keep_warm_fork_traffic(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            proc = _FakeProcess()
            proc.stdout = _QueuedStdoutPipe()
            session._proc = proc
            reader = asyncio.create_task(session._reader_loop())
            try:
                proc.stdout.feed(
                    {
                        "method": "thread/started",
                        "params": {
                            "thread": {
                                "id": "thread_fork",
                                "ephemeral": True,
                                "threadSource": "omnigent-keep-warm",
                                "forkedFromId": "thread-1",
                            }
                        },
                    }
                )
                while "thread_fork" not in session._keep_warm_queues:
                    await asyncio.sleep(0)
                fork_queue = session._keep_warm_queues["thread_fork"]
                proc.stdout.feed(
                    {
                        "method": "turn/started",
                        "params": {"threadId": "thread_fork", "turn": {"id": "turn_fork"}},
                    }
                )
                proc.stdout.feed(
                    {
                        "method": "thread/tokenUsage/updated",
                        "params": {
                            "threadId": "thread_fork",
                            "tokenUsage": {"last": {"inputTokens": 10}},
                        },
                    }
                )
                while fork_queue.qsize() < 2:
                    await asyncio.sleep(0)
                # Fork traffic reached only the fork queue: the session stream
                # stayed empty and no activity/turn counters moved.
                self.assertTrue(session._events.empty())
                self.assertIsNone(session._reader_started_turn)
                self.assertFalse(session._native_progress_observed)
                # A parent-thread event between fork events still lands.
                proc.stdout.feed(
                    {
                        "method": "item/started",
                        "params": {
                            "threadId": "thread-1",
                            "turnId": "turn-1",
                            "item": {"id": "item-1", "type": "agentMessage"},
                        },
                    }
                )
                parent = await asyncio.wait_for(session._events.get(), timeout=1)
                self.assertEqual(parent["method"], "item/started")
                self.assertTrue(session._native_progress_observed)
            finally:
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader

        _run(_t())

    def test_reader_loop_diverts_legacy_conversation_id_fork_requests(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            proc = _FakeProcess()
            proc.stdout = _QueuedStdoutPipe()
            session._proc = proc
            reader = asyncio.create_task(session._reader_loop())
            try:
                proc.stdout.feed(
                    {
                        "method": "thread/started",
                        "params": {
                            "thread": {
                                "id": "thread_fork",
                                "ephemeral": True,
                                "threadSource": "omnigent-keep-warm",
                                "forkedFromId": "thread-1",
                            }
                        },
                    }
                )
                while "thread_fork" not in session._keep_warm_queues:
                    await asyncio.sleep(0)
                fork_queue = session._keep_warm_queues["thread_fork"]
                proc.stdout.feed(
                    {
                        "id": 7,
                        "method": "applyPatchApproval",
                        "params": {"conversationId": "thread_fork", "callId": "call_1"},
                    }
                )
                # The queue already held the fork's thread/started; wait until
                # the legacy request lands somewhere (fork queue or session).
                deadline = asyncio.get_running_loop().time() + 1.0
                while (
                    fork_queue.qsize() < 2
                    and session._events.empty()
                    and asyncio.get_running_loop().time() < deadline
                ):
                    await asyncio.sleep(0)
                # The legacy request reached only the fork queue: the session
                # stream stayed empty and no activity was noted.
                self.assertEqual(fork_queue.qsize(), 2)
                self.assertTrue(session._events.empty())
                self.assertFalse(session._native_progress_observed)
            finally:
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader

        _run(_t())

    def test_keep_warm_ping_forks_turns_and_retires_the_fork(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session._proc = _FakeProcess()
            session._started = True
            session.thread_id = "thread-1"
            requests: list[tuple[str, dict]] = []

            async def _request(method: str, params: dict) -> dict:
                requests.append((method, params))
                if method == "thread/fork":
                    return {
                        "result": {"thread": {"id": "thread_fork", "model": "gpt-keep-warm-test"}}
                    }
                if method == "turn/start":
                    return {"result": {"turn": {"id": "turn_fork"}}}
                return {"result": {}}

            session._request = _request  # type: ignore[assignment]
            session._send_response = AsyncMock()

            ping = asyncio.create_task(session.keep_warm_ping())
            while "thread_fork" not in session._keep_warm_queues:
                await asyncio.sleep(0)
            fork_queue = session._keep_warm_queues["thread_fork"]
            fork_queue.put_nowait(
                {
                    "method": "turn/started",
                    "params": {"threadId": "thread_fork", "turn": {"id": "turn_fork"}},
                }
            )
            fork_queue.put_nowait(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": "thread_fork",
                        "tokenUsage": {
                            "last": {
                                "inputTokens": 120,
                                "cachedInputTokens": 100,
                                "cacheWriteInputTokens": 0,
                                "outputTokens": 3,
                            }
                        },
                    },
                }
            )
            fork_queue.put_nowait(
                {
                    "method": "turn/completed",
                    "params": {"threadId": "thread_fork", "turn": {"id": "turn_fork"}},
                }
            )
            result = await asyncio.wait_for(ping, timeout=5)

            self.assertEqual(result.outcome, "ok")
            self.assertEqual(result.input_total, 120)
            self.assertEqual(result.cache_read, 100)
            self.assertEqual(result.output_tokens, 3)
            self.assertEqual(result.model, "gpt-keep-warm-test")
            self.assertEqual(
                requests,
                [
                    (
                        "thread/fork",
                        {
                            "threadId": "thread-1",
                            "ephemeral": True,
                            "excludeTurns": True,
                            "threadSource": "omnigent-keep-warm",
                        },
                    ),
                    (
                        "turn/start",
                        {
                            "threadId": "thread_fork",
                            "input": [
                                {
                                    "type": "text",
                                    "text": "[System: keep-warm. Reply with only: ok]",
                                }
                            ],
                            "approvalPolicy": "untrusted",
                            "sandboxPolicy": {"type": "readOnly"},
                        },
                    ),
                ],
            )
            # The fork retired with the ping: a late message is dropped, never
            # delivered to the session stream.
            self.assertNotIn("thread_fork", session._keep_warm_queues)
            late = {
                "method": "thread/tokenUsage/updated",
                "params": {"threadId": "thread_fork", "tokenUsage": {"last": {}}},
            }
            self.assertEqual(session._keep_warm_fork_id_for(late), "thread_fork")
            self.assertIsNone(session._keep_warm_queues.get("thread_fork"))
            self.assertTrue(session._events.empty())

        _run(_t())

    def test_keep_warm_ping_retires_reader_registered_fork_when_fork_fails(self):
        """A fork whose RPC failed after ``thread/started`` still gets retired."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session._proc = _FakeProcess()
            session._started = True
            session.thread_id = "thread-1"
            fork_started = {
                "method": "thread/started",
                "params": {
                    "thread": {
                        "id": "thread_fork",
                        "ephemeral": True,
                        "threadSource": "omnigent-keep-warm",
                        "forkedFromId": "thread-1",
                    }
                },
            }

            async def _request(method: str, params: dict) -> dict:
                # The fork's thread/started reaches the reader while the RPC is
                # in flight; the RPC then fails before events_for ran.
                session._keep_warm_fork_id_for(fork_started)
                raise RuntimeError("fork rpc failed")

            session._request = _request  # type: ignore[assignment]
            session._send_response = AsyncMock()

            with self.assertRaises(RuntimeError):
                await session.keep_warm_ping()

            # Retired: a straggler is dropped, never delivered to the session.
            self.assertNotIn("thread_fork", session._keep_warm_queues)
            late = {
                "method": "thread/tokenUsage/updated",
                "params": {"threadId": "thread_fork", "tokenUsage": {"last": {}}},
            }
            self.assertEqual(session._keep_warm_fork_id_for(late), "thread_fork")
            self.assertIsNone(session._keep_warm_queues.get("thread_fork"))
            self.assertTrue(session._events.empty())

        _run(_t())

    def test_keep_warm_ping_retires_reader_registered_fork_on_cancel(self):
        """Cancellation retires a fork the reader registered before the RPC ended."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session._proc = _FakeProcess()
            session._started = True
            session.thread_id = "thread-1"
            fork_started = {
                "method": "thread/started",
                "params": {
                    "thread": {
                        "id": "thread_fork",
                        "ephemeral": True,
                        "threadSource": "omnigent-keep-warm",
                        "forkedFromId": "thread-1",
                    }
                },
            }
            fork_requested = asyncio.Event()

            async def _request(method: str, params: dict) -> dict:
                # The reader registers the fork while the RPC is in flight.
                session._keep_warm_fork_id_for(fork_started)
                fork_requested.set()
                await asyncio.Event().wait()
                return {}

            session._request = _request  # type: ignore[assignment]
            session._send_response = AsyncMock()

            ping = asyncio.create_task(session.keep_warm_ping())
            await asyncio.wait_for(fork_requested.wait(), timeout=1)
            ping.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await ping

            self.assertNotIn("thread_fork", session._keep_warm_queues)

        _run(_t())

    def test_keep_warm_without_live_session_skips_no_live_client(self):
        """No session ever started → ``no_live_client``; the factory never runs."""
        factory = AsyncMock()
        executor = CodexExecutor(codex_path="/bin/echo", app_session_factory=factory)

        receipt = _run(executor.keep_warm(attempt_id="att-1", family="codex"))

        self.assertEqual(receipt["outcome"], "skipped")
        self.assertEqual(receipt["reason"], "no_live_client")
        factory.assert_not_called()

    def test_keep_warm_with_turn_in_flight_skips_busy(self):
        """A session mid-turn skips ``busy``; the ping is never attempted."""
        session = _CodexAppServerSession(
            codex_path="/bin/echo",
            cwd="/tmp/workspace",
            env={},
            tool_executor=None,
        )
        session._started = True
        session.thread_id = "thread-1"
        session.active_turn_id = "turn-1"
        session.keep_warm_ping = AsyncMock()  # type: ignore[assignment]
        state = _CodexSessionState()
        state.app_session = session
        executor = CodexExecutor(codex_path="/bin/echo", app_session_factory=AsyncMock())
        executor._session_states["default"] = state

        receipt = _run(executor.keep_warm(attempt_id="att-1", family="codex"))

        self.assertEqual(receipt["outcome"], "skipped")
        self.assertEqual(receipt["reason"], "busy")
        session.keep_warm_ping.assert_not_called()

    def test_keep_warm_overlapping_ping_skips_busy_and_leaves_the_first_fork_alone(self):
        """A second ping skips ``busy`` without touching the first ping's fork."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session._proc = _FakeProcess()
            session._started = True
            session.thread_id = "thread-1"
            requests: list[tuple[str, dict]] = []
            turn_started = asyncio.Event()

            async def _request(method: str, params: dict) -> dict:
                requests.append((method, params))
                if method == "thread/fork":
                    return {
                        "result": {"thread": {"id": "thread_fork", "model": "gpt-keep-warm-test"}}
                    }
                if method == "turn/start":
                    turn_started.set()
                    return {"result": {"turn": {"id": "turn_fork"}}}
                return {"result": {}}

            session._request = _request  # type: ignore[assignment]
            session._send_response = AsyncMock()
            state = _CodexSessionState()
            state.app_session = session
            executor = CodexExecutor(codex_path="/bin/echo", app_session_factory=AsyncMock())
            executor._session_states["default"] = state

            first = asyncio.create_task(executor.keep_warm(attempt_id="att-1", family="codex"))
            await asyncio.wait_for(turn_started.wait(), timeout=1)
            first_queue = session._keep_warm_queues["thread_fork"]

            second = await asyncio.wait_for(
                executor.keep_warm(attempt_id="att-2", family="codex"), timeout=1
            )

            self.assertEqual(second["outcome"], "skipped")
            self.assertEqual(second["reason"], "busy")
            # The first ping still owns its live fork queue, and the second
            # never forked or started a turn on the connection.
            self.assertIs(session._keep_warm_queues.get("thread_fork"), first_queue)
            self.assertEqual([method for method, _ in requests], ["thread/fork", "turn/start"])

            first_queue.put_nowait(
                {
                    "method": "turn/completed",
                    "params": {"threadId": "thread_fork", "turn": {"id": "turn_fork"}},
                }
            )
            receipt = await asyncio.wait_for(first, timeout=5)

            self.assertEqual(receipt["outcome"], "ok")
            self.assertNotIn("thread_fork", session._keep_warm_queues)

        _run(_t())

    def test_keep_warm_ok_ping_normalizes_the_receipt(self):
        """The session's ping outcome maps onto the normalized Codex receipt."""
        session = _CodexAppServerSession(
            codex_path="/bin/echo",
            cwd="/tmp/workspace",
            env={},
            tool_executor=None,
        )
        session._started = True
        session.thread_id = "thread-1"
        session.keep_warm_ping = AsyncMock(  # type: ignore[assignment]
            return_value=KeepWarmPingResult(
                "ok", input_total=120, cache_read=100, output_tokens=3, model=None
            )
        )
        state = _CodexSessionState()
        state.app_session = session
        executor = CodexExecutor(codex_path="/bin/echo", app_session_factory=AsyncMock())
        executor._session_states["default"] = state

        receipt = _run(executor.keep_warm(attempt_id="att-1", family="codex"))

        self.assertEqual(
            receipt,
            {
                "attempt_id": "att-1",
                "outcome": "ok",
                "reason": None,
                "input_total": 120,
                "cache_read": 100,
                "cache_write": None,
                "cost_usd": None,
                "estimated": False,
            },
        )

    def test_signature_change_recreates_app_session(self):
        async def _t(change_model):
            first = _FakeAppSession([[TurnComplete(response="one")]])
            second = _FakeAppSession([[TurnComplete(response="two")]])
            sessions = [first, second]

            executor = CodexExecutor(
                codex_path="/bin/echo",
                app_session_factory=lambda **kwargs: sessions.pop(0),
            )

            first_events = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}],
                    [],
                    "",
                    config=ExecutorConfig(model="first-model", extra={"reasoning_effort": "high"}),
                )
            ]
            second_events = [
                e
                async for e in executor.run_turn(
                    [
                        {"role": "user", "content": "hi", "session_id": "s1"},
                        {"role": "assistant", "content": "one", "session_id": "s1"},
                        {"role": "user", "content": "continue", "session_id": "s1"},
                    ],
                    []
                    if change_model
                    else [
                        {
                            "name": "sleep",
                            "description": "Sleep",
                            "parameters": {"type": "object", "properties": {}},
                        }
                    ],
                    "",
                    config=ExecutorConfig(model="second-model" if change_model else "first-model"),
                )
            ]

            self.assertEqual(first_events[-1].response, "one")
            self.assertEqual(second_events[-1].response, "two")
            self.assertTrue(first.closed)
            self.assertFalse(second.closed)
            self.assertEqual(list(executor._session_states), ["s1"])
            self.assertEqual(second.calls[0]["messages"][-1]["content"], "continue")
            self.assertEqual(second.calls[0]["messages"][-2]["content"], "one")
            self.assertEqual(first.calls[0]["reasoning_effort"], "high")
            self.assertIsNone(second.calls[0]["reasoning_effort"])
            self.assertEqual(
                second.calls[0]["model"], "second-model" if change_model else "first-model"
            )

        for change_model in (False, True):
            with self.subTest(change_model=change_model):
                _run(_t(change_model))

    def test_signature_change_cannot_replace_incompletely_cleaned_session(self):
        async def _t():
            existing = AsyncMock()
            existing._closing = True
            existing.cleaned = False
            factory = AsyncMock()
            executor = CodexExecutor(
                codex_path="/bin/echo",
                app_session_factory=factory,
            )
            state = _CodexSessionState(
                app_session=existing,
                signature=(None, "old", "old", "old"),
            )
            executor._session_states["s1"] = state

            with self.assertRaisesRegex(RuntimeError, "cleanup is incomplete"):
                await executor._ensure_app_session(
                    "s1",
                    state,
                    signature=(None, "new", "new", "new"),
                    effective_cwd="/tmp",
                )

            existing.close.assert_awaited_once_with()
            factory.assert_not_called()
            self.assertIs(state.app_session, existing)

        _run(_t())

    def test_close_session_closes_app_session(self):
        async def _t():
            fake_session = _FakeAppSession([[TurnComplete(response="done")]])
            executor = CodexExecutor(
                codex_path="/bin/echo",
                app_session_factory=lambda **kwargs: fake_session,
            )
            _ = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}],
                    [],
                    "",
                )
            ]
            await executor.close_session("s1")
            self.assertTrue(fake_session.closed)

        _run(_t())

    def test_close_session_removes_cleaned_state_when_cancellation_is_reraised(self):
        async def _t():
            class _CancelledCleanSession:
                cleaned = True

                async def close(self) -> None:
                    raise asyncio.CancelledError

            executor = CodexExecutor(codex_path="/bin/echo")
            app_session = _CancelledCleanSession()
            executor._session_states["s1"] = _CodexSessionState(
                app_session=app_session,  # type: ignore[arg-type]
                signature=(None, "", "", ""),
            )

            with self.assertRaises(asyncio.CancelledError):
                await executor.close_session("s1")

            self.assertEqual(executor._session_states, {})

        _run(_t())

    def test_enqueue_session_message_steers_active_turn(self):
        async def _t():
            fake_session = _FakeAppSession([[TurnComplete(response="done")]])
            fake_session.enqueue_message = AsyncMock(return_value=True)

            executor = CodexExecutor(
                codex_path="/bin/echo",
                app_session_factory=lambda **kwargs: fake_session,
            )

            _ = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}],
                    [],
                    "",
                )
            ]

            queued = await executor.enqueue_session_message("s1", "stop")
            self.assertTrue(queued)
            fake_session.enqueue_message.assert_awaited_once_with("stop")
            self.assertTrue(executor.supports_live_message_queue())

        _run(_t())

    def test_interrupt_session_interrupts_and_keeps_session(self):
        """A user interrupt halts the turn and keeps the thread for the next turn."""

        async def _t():
            fake_session = _FakeAppSession([[TurnComplete(response="done")]])
            executor = CodexExecutor(
                codex_path="/bin/echo",
                app_session_factory=lambda **kwargs: fake_session,
            )

            _ = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}],
                    [],
                    "",
                )
            ]

            interrupted = await executor.interrupt_session("s1")
            self.assertTrue(interrupted)
            self.assertTrue(fake_session.interrupted)
            self.assertFalse(fake_session.closed)
            self.assertIn("s1", executor._session_states)
            self.assertTrue(executor.resumes_after_interrupt())

        _run(_t())

    def test_interrupt_session_drops_session_when_interrupt_fails(self):
        """An unconfirmed interrupt drops the thread so the next turn replays history."""

        async def _t():
            fake_session = _FakeAppSession([[TurnComplete(response="done")]])
            fake_session.interrupt_turn = AsyncMock(side_effect=RuntimeError("app-server gone"))
            executor = CodexExecutor(
                codex_path="/bin/echo",
                app_session_factory=lambda **kwargs: fake_session,
            )

            _ = [
                e
                async for e in executor.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}],
                    [],
                    "",
                )
            ]

            interrupted = await executor.interrupt_session("s1")
            self.assertTrue(interrupted)
            self.assertTrue(fake_session.closed)
            self.assertEqual(executor._session_states, {})

        _run(_t())

    def test_app_server_uses_workspace_cwd(self):
        async def _t():
            fake_proc = _FakeProcess()
            recorded_cwd: str | None = None

            async def _fake_create_subprocess_exec(*args, **kwargs):
                nonlocal recorded_cwd
                recorded_cwd = kwargs.get("cwd")
                return fake_proc

            with tempfile.TemporaryDirectory() as workspace:
                session = _CodexAppServerSession(
                    codex_path="/bin/echo",
                    cwd=workspace,
                    env={},
                    tool_executor=None,
                )
                session._request = AsyncMock(return_value={"result": {}})

                with patch(
                    "omnigent.inner.codex_executor._create_subprocess_exec",
                    new=_fake_create_subprocess_exec,
                ):
                    await session.start()
                    assert recorded_cwd is not None
                    self.assertEqual(recorded_cwd, workspace)
                    await session.close()

                self.assertTrue(fake_proc.terminated)

        _run(_t())

    def test_app_server_uses_isolated_codex_home_and_cleans_it_up(self):
        """Codex subprocess must receive a private CODEX_HOME, not ~/.codex/."""

        async def _t():
            fake_proc = _FakeProcess()
            recorded_env: dict | None = None

            async def _fake_create_subprocess_exec(*args, **kwargs):
                nonlocal recorded_env
                recorded_env = kwargs.get("env")
                return fake_proc

            with tempfile.TemporaryDirectory() as workspace:
                source = Path(workspace) / "user-codex-home"
                source.mkdir()
                (source / "config.toml").write_text(
                    "model_context_window = 1000000\nmodel_auto_compact_token_limit = 500000\n"
                )
                session = _CodexAppServerSession(
                    codex_path="/bin/echo",
                    cwd=workspace,
                    env={},
                    tool_executor=None,
                )
                session._request = AsyncMock(return_value={"result": {}})

                with (
                    patch(
                        "omnigent.inner.codex_executor._create_subprocess_exec",
                        new=_fake_create_subprocess_exec,
                    ),
                    patch(
                        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
                        return_value=source,
                    ),
                ):
                    await session.start()
                    assert recorded_env is not None
                    self.assertIn("CODEX_HOME", recorded_env)
                    codex_home = Path(recorded_env["CODEX_HOME"])
                    config = tomllib.loads((codex_home / "config.toml").read_text())
                    self.assertEqual(config["model_context_window"], 1000000)
                    self.assertEqual(config["model_auto_compact_token_limit"], 500000)
                    marker = codex_home.with_name(codex_home.name + ".owner")
                    self.assertTrue(codex_home.is_dir())
                    self.assertEqual(
                        marker.read_text().split()[0],
                        str(os.getpid()),
                    )
                    self.assertTrue(codex_home.name.startswith("omnigent-codex-home-"))
                    self.assertTrue(
                        codex_home.is_relative_to(Path(tempfile.gettempdir()).resolve())
                    )
                    # Must not point at the user's real ~/.codex directory.
                    self.assertNotEqual(codex_home, Path.home() / ".codex")
                    await session.close()

                self.assertFalse(codex_home.exists())
                self.assertFalse(marker.exists())

        _run(_t())

    def test_app_server_survives_owner_marker_write_failure(self):
        """A psutil failure recording the owner must not abort session startup."""

        async def _t():
            fake_proc = _FakeProcess()
            recorded_env: dict | None = None

            async def _fake_create_subprocess_exec(*args, **kwargs):
                nonlocal recorded_env
                recorded_env = kwargs.get("env")
                return fake_proc

            with tempfile.TemporaryDirectory() as workspace:
                session = _CodexAppServerSession(
                    codex_path="/bin/echo",
                    cwd=workspace,
                    env={},
                    tool_executor=None,
                )
                session._request = AsyncMock(return_value={"result": {}})

                with (
                    patch(
                        "omnigent.inner.codex_executor._create_subprocess_exec",
                        new=_fake_create_subprocess_exec,
                    ),
                    patch(
                        "omnigent.inner.codex_executor.write_codex_home_owner",
                        side_effect=psutil.AccessDenied(pid=1),
                    ),
                ):
                    await session.start()
                    assert recorded_env is not None
                    codex_home = Path(recorded_env["CODEX_HOME"])
                    self.assertTrue(codex_home.is_dir())
                    await session.close()

                self.assertFalse(codex_home.exists())

        _run(_t())

    def test_app_server_enqueue_message_uses_turn_steer(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.thread_id = "thread-1"
            session.active_turn_id = "turn-1"
            session._request = AsyncMock(return_value={"result": {"turnId": "turn-1"}})

            queued = await session.enqueue_message("stop")

            self.assertTrue(queued)
            session._request.assert_awaited_once_with(
                "turn/steer",
                {
                    "threadId": "thread-1",
                    "expectedTurnId": "turn-1",
                    "input": [{"type": "text", "text": "stop"}],
                },
            )
            self.assertEqual(session.active_turn_id, "turn-1")

        _run(_t())

    def test_peer_steer_classifies_rpc_reply(self):
        cases = [
            ({"result": {"turnId": "turn-1"}}, "accepted", "codex_turn_steer"),
            ({"result": {}}, "unknown", "codex_turn_steer_unverified"),
            ({"result": {"turnId": "turn-2"}}, "unknown", "codex_turn_steer_unverified"),
            (
                {"result": {"turnId": "turn-1"}, "error": {}},
                "unknown",
                "codex_turn_steer_unverified",
            ),
            (
                {"error": {"code": -32600, "message": "no active turn to steer"}},
                "refused",
                "codex_turn_steer_rejected",
            ),
            (
                {
                    "error": {
                        "code": -32600,
                        "message": "expected active turn id `turn-1` but found `turn-2`",
                    }
                },
                "refused",
                "codex_turn_steer_rejected",
            ),
            (
                {"error": {"code": -32603, "message": "connection lost"}},
                "unknown",
                "codex_turn_steer_error",
            ),
            (
                {"error": {"code": -32600, "message": "unrelated invalid request"}},
                "unknown",
                "codex_turn_steer_error",
            ),
        ]
        for reply, expected, source in cases:
            with self.subTest(reply=reply):

                async def _t(reply=reply, expected=expected, source=source):
                    session = _CodexAppServerSession(
                        codex_path="/bin/echo",
                        cwd="/opt/work/omnigent/fork/worktree",
                        env={},
                        tool_executor=None,
                    )
                    session.thread_id = "thread-1"
                    session.active_turn_id = "turn-1"
                    sent = []

                    async def send(payload):
                        sent.append(payload)
                        session._pending_requests[payload["id"]].set_result(reply)

                    session._send_message = send
                    outcome = await session.steer_peer_message("peer text")
                    assert outcome == (expected, source)
                    assert sent[0]["method"] == "turn/steer"
                    assert sent[0]["params"] == {
                        "threadId": "thread-1",
                        "expectedTurnId": "turn-1",
                        "input": [{"type": "text", "text": "peer text"}],
                    }
                    assert session.active_turn_id == "turn-1"

                _run(_t())

    def test_peer_steer_missing_turn_and_transport_failure(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/opt/work/omnigent/fork/worktree",
                env={},
                tool_executor=None,
            )
            session.thread_id = "thread-1"
            session._request = AsyncMock()
            assert await session.steer_peer_message("peer text") == (
                "refused",
                "codex_no_active_turn",
            )
            session._request.assert_not_awaited()
            session.active_turn_id = "turn-1"
            session._request.side_effect = ConnectionError("disconnected after write")
            assert await session.steer_peer_message("peer text") == (
                "unknown",
                "codex_turn_steer_error",
            )
            assert session.active_turn_id == "turn-1"

        _run(_t())

    def test_peer_steer_captures_turn_across_await_and_cancellation(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/opt/work/omnigent/fork/worktree",
                env={},
                tool_executor=None,
            )
            session.thread_id = "thread-1"
            session.active_turn_id = "turn-1"
            entered = asyncio.Event()
            release = asyncio.Event()
            params = []

            async def request(method, value):
                params.append((method, value))
                entered.set()
                await release.wait()
                return {"result": {"turnId": "turn-1"}}

            session._request = request
            task = asyncio.create_task(session.steer_peer_message("peer text"))
            await entered.wait()
            session.thread_id = "thread-2"
            session.active_turn_id = "turn-2"
            release.set()
            assert await task == ("accepted", "codex_turn_steer")
            assert params[0][1]["expectedTurnId"] == "turn-1"
            assert params[0][1]["threadId"] == "thread-1"
            assert session.active_turn_id == "turn-2"

            executor = CodexExecutor(codex_path="/bin/echo")
            executor._session_states["s1"] = _CodexSessionState(app_session=session)
            session.interrupt_turn = AsyncMock()
            session.close = AsyncMock()
            entered.clear()
            release.clear()
            reports = []

            async def report(value):
                reports.append(value)

            delivery = SDKPeerInput("a" * 32, "b" * 32, "peer text")
            submit = asyncio.create_task(executor.submit_peer_message("s1", delivery, report))
            await entered.wait()
            submit.cancel()
            with pytest.raises(asyncio.CancelledError):
                await submit
            assert reports == [
                SDKPeerOutcome.for_input(delivery, "unknown", "codex_steer_cancelled")
            ]
            assert session.active_turn_id == "turn-2"
            assert executor._session_states["s1"].app_session is session
            session.interrupt_turn.assert_not_awaited()
            session.close.assert_not_awaited()

        _run(_t())

    def test_peer_executor_reports_refusal_without_session_and_preserves_user_enqueue(self):
        async def _t():
            executor = CodexExecutor(codex_path="/bin/echo")
            delivery = SDKPeerInput("a" * 32, "b" * 32, "peer text")
            reports = []

            async def report(value):
                reports.append(value)

            await executor.submit_peer_message("missing", delivery, report)
            assert reports == [
                SDKPeerOutcome.for_input(delivery, "refused", "codex_no_active_session")
            ]
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/opt/work/omnigent/fork/worktree",
                env={},
                tool_executor=None,
            )
            session.thread_id = "thread-1"
            session.active_turn_id = "turn-1"
            session._request = AsyncMock(return_value={"result": {}})
            executor._session_states["s1"] = _CodexSessionState(app_session=session)
            assert await executor.enqueue_session_message("s1", "ordinary text") is True
            await executor.submit_peer_message("s1", delivery, report)
            assert reports[-1] == SDKPeerOutcome.for_input(
                delivery, "unknown", "codex_turn_steer_unverified"
            )
            assert session.active_turn_id == "turn-1"
            session._request.assert_any_await(
                "turn/steer",
                {
                    "threadId": "thread-1",
                    "expectedTurnId": "turn-1",
                    "input": [{"type": "text", "text": "ordinary text"}],
                },
            )

        _run(_t())

    def test_app_server_interrupt_turn_uses_turn_interrupt(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.thread_id = "thread-1"
            session.active_turn_id = "turn-1"
            session._request = AsyncMock(return_value={"result": {}})

            interrupted = await session.interrupt_turn()

            self.assertTrue(interrupted)
            session._request.assert_awaited_once_with(
                "turn/interrupt",
                {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                },
            )

        _run(_t())

    def test_app_server_interrupt_turn_interrupts_each_turn_once(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.thread_id = "thread-1"
            session.active_turn_id = "turn-1"
            session._request = AsyncMock(
                side_effect=[RuntimeError("socket reset"), {"result": {}}]
            )

            with self.assertRaises(RuntimeError):
                await session.interrupt_turn()
            self.assertTrue(await session.interrupt_turn())
            self.assertTrue(await session.interrupt_turn())
            self.assertEqual(session._request.await_count, 2)

            session.active_turn_id = "turn-2"
            session._reader_completed_turn = "turn-2"
            self.assertTrue(await session.interrupt_turn())
            self.assertEqual(session._request.await_count, 2)

        _run(_t())

    def test_app_server_interrupted_turn_completes_without_waiting_for_tail(self):
        async def _t():
            session = _session_with_scripted_turn()
            session._drain_turn_completed_tail = AsyncMock(return_value="late text")

            events = await _run_turn_with_events(
                session,
                [
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1", "status": "interrupted"}},
                    }
                ],
            )

            self.assertIsInstance(events[-1], TurnComplete)
            self.assertFalse(events[-1].response)
            session._drain_turn_completed_tail.assert_not_awaited()

        _run(_t())

    def test_app_server_run_turn_warns_and_keeps_waiting_when_events_are_slow(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            original_warn = _TURN_EVENT_WARN_SECONDS
            import omnigent.inner.codex_executor as codex_executor_module

            codex_executor_module._TURN_EVENT_WARN_SECONDS = 0.05
            try:

                async def _inject_final_after_warning() -> None:
                    # Let the warning fire at least once, then deliver a terminal event.
                    await asyncio.sleep(0.12)
                    session._events.put_nowait(
                        {
                            "method": "item/completed",
                            "params": {
                                "turnId": "turn-1",
                                "item": {
                                    "id": "msg-1",
                                    "type": "agentMessage",
                                    "text": "done",
                                    "phase": "final_answer",
                                },
                            },
                        }
                    )

                inject_task = asyncio.create_task(_inject_final_after_warning())
                with self.assertLogs("omnigent.inner.codex_executor", level="WARNING") as cm:
                    events = [
                        event
                        async for event in session.run_turn(
                            messages=[{"role": "user", "content": "hi"}],
                            tools=[],
                            system_prompt="",
                            model="gpt-5.4-mini",
                            cwd=".",
                            sandbox="workspace-write",
                        )
                    ]
                await inject_task
            finally:
                codex_executor_module._TURN_EVENT_WARN_SECONDS = original_warn

            self.assertTrue(
                any("has been idle for" in line for line in cm.output),
                cm.output,
            )
            self.assertTrue(
                any(type(evt).__name__ == "TurnComplete" for evt in events),
                events,
            )

        _run(_t())

    def test_app_server_progress_warning_distinguishes_notifications_and_work(self):
        async def _scenario(progress: str) -> None:
            import omnigent.inner.codex_executor as codex_executor_module

            clock = SimpleNamespace(now=0.0)
            final_response = "done!" if progress == "agent_delta" else "done"
            notification = {
                "method": "account/rateLimits/updated",
                "params": {"private": "credential-must-not-be-logged"},
            }
            events = [(float(tick), notification) for tick in range(1, 11)]
            if progress in ("reasoning", "agent_delta"):
                method = (
                    "item/reasoning/textDelta"
                    if progress == "reasoning"
                    else "item/agentMessage/delta"
                )
                for index in (0, 2, 4, 6, 8):
                    events[index] = (
                        events[index][0],
                        {
                            "method": method,
                            "params": {
                                "turnId": "turn-1",
                                "itemId": "final-1",
                                "delta": final_response[index // 2]
                                if progress == "agent_delta"
                                else "private reasoning",
                            },
                        },
                    )
            elif progress in ("command", "command_output"):
                command = {
                    "id": "command-1",
                    "type": "commandExecution",
                    "command": "private-command-must-not-be-logged",
                    "cwd": "/private-workspace",
                    "status": "inProgress",
                }
                events[0] = (
                    1.0,
                    {"method": "item/started", "params": {"turnId": "turn-1", "item": command}},
                )
                if progress == "command_output":
                    for index in (2, 4, 6, 8):
                        events[index] = (
                            events[index][0],
                            {
                                "method": "item/commandExecution/outputDelta",
                                "params": {"turnId": "turn-1", "delta": "private output"},
                            },
                        )
                else:
                    events[4] = (
                        5.0,
                        {
                            "method": "item/completed",
                            "params": {
                                "turnId": "turn-1",
                                "item": {**command, "status": "completed", "exitCode": 0},
                            },
                        },
                    )
            elif progress == "tool_result":
                events[0] = (
                    1.0,
                    {
                        "id": 1,
                        "method": "item/tool/call",
                        "params": {"turnId": "turn-1", "callId": "tool-1", "tool": "read_file"},
                    },
                )
            elif progress == "stale_command_output":
                # Delivered after startup draining, before any current-turn item.
                events[0] = (
                    1.0,
                    {
                        "method": "item/commandExecution/outputDelta",
                        "params": {"turnId": "previous-turn", "delta": "private output"},
                    },
                )
            elif progress != "notifications":
                ignored = {
                    "user_started": {
                        "method": "item/started",
                        "params": {"turnId": "turn-1", "item": {"type": "userMessage"}},
                    },
                    "user_completed": {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {"type": "userMessage", "text": "private steering"},
                        },
                    },
                    "steering_ack": {"id": 42, "result": {"turnId": "turn-1"}},
                    "unrelated_turn": {
                        "method": "item/reasoning/textDelta",
                        "params": {"turnId": "other-turn", "delta": "unrelated reasoning"},
                    },
                }
                events = [(float(tick), ignored[progress]) for tick in range(1, 11)]
                # Establish the current turn before testing unrelated-turn traffic.
                events.insert(0, (0.0, ignored["user_started"]))
            events.append(
                (
                    11.0,
                    {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {
                                "id": "final-1",
                                "type": "agentMessage",
                                "text": final_response,
                                "phase": "final_answer",
                            },
                        },
                    },
                )
            )

            class TimedEvents(asyncio.Queue):
                async def get(queue_self):
                    if not events:
                        return await super().get()
                    await asyncio.sleep(0)
                    self.assertEqual(session.active_turn_id, "turn-1")
                    clock.now, message = events.pop(0)
                    return message

            session = _CodexAppServerSession(
                codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._events = TimedEvents()
            session._recent_stderr.append("private-stderr-must-not-be-logged")
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})
            session._execute_dynamic_tool = AsyncMock(return_value={"error": "private-tool-error"})
            session._send_response = AsyncMock()
            warnings = []

            def record_warning(message, *args):
                warnings.append((clock.now, message % args))

            with (
                patch.object(
                    codex_executor_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
                ),
                patch.object(codex_executor_module, "_TURN_EVENT_WARN_SECONDS", 3.0),
                patch.object(codex_executor_module, "_TURN_COMPLETED_DRAIN_SECONDS", 0.01),
                patch.object(codex_executor_module.logger, "warning", side_effect=record_warning),
            ):
                output = [
                    event
                    async for event in session.run_turn(
                        messages=[{"role": "user", "content": "hi"}],
                        tools=[],
                        system_prompt="",
                        model="test-model",
                        cwd=".",
                        sandbox="workspace-write",
                    )
                ]
            self.assertEqual(
                [event.response for event in output if isinstance(event, TurnComplete)],
                [final_response],
            )
            self.assertIsNone(session.active_turn_id)
            if progress in ("reasoning", "agent_delta", "command_output"):
                self.assertEqual(warnings, [])
            else:
                expected_times = {
                    "command": [4.0, 8.0],
                    "tool_result": [4.0, 7.0, 10.0],
                }.get(progress, [3.0, 6.0, 9.0])
                self.assertEqual([timestamp for timestamp, _ in warnings], expected_times)
                diagnostics = str(warnings)
                for private in (
                    "credential-must-not-be-logged",
                    "private-command-must-not-be-logged",
                    "private steering",
                    "private-tool-error",
                    "private-stderr-must-not-be-logged",
                    "private output",
                ):
                    self.assertNotIn(private, diagnostics)
                if progress == "command":
                    self.assertIn("command-1", warnings[0][1])
                    self.assertNotIn("command-1", warnings[1][1])
                if progress == "tool_result":
                    self.assertIn(
                        "{'call_id': 'tool-1', 'name': 'read_file', 'status': 'error'}",
                        diagnostics,
                    )

        for progress in (
            "notifications",
            "user_started",
            "user_completed",
            "steering_ack",
            "unrelated_turn",
            "reasoning",
            "agent_delta",
            "command",
            "command_output",
            "tool_result",
            "stale_command_output",
        ):
            with self.subTest(progress=progress):
                _run(_scenario(progress))

    def test_app_server_run_turn_finishes_on_final_answer_item_without_turn_completed(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            await session._events.put(
                {
                    "method": "item/completed",
                    "params": {
                        "turnId": "turn-1",
                        "item": {
                            "id": "msg-1",
                            "type": "agentMessage",
                            "phase": "final_answer",
                            "text": "done",
                        },
                    },
                }
            )

            # Shrink the post-final-answer drain window: this turn emits no
            # tail events, so the drain can only end on its deadline.
            with patch("omnigent.inner.codex_executor._TURN_COMPLETED_DRAIN_SECONDS", 0.05):
                events = [
                    event
                    async for event in session.run_turn(
                        messages=[{"role": "user", "content": "hi"}],
                        tools=[],
                        system_prompt="",
                        model="gpt-5.4-mini",
                        cwd=".",
                        sandbox="workspace-write",
                    )
                ]

            self.assertEqual(len(events), 2)
            self.assertIsInstance(events[0], TextChunk)
            self.assertEqual(events[0].text, "done")
            self.assertIsInstance(events[1], TurnComplete)
            self.assertEqual(events[1].response, "done")
            self.assertIsNone(events[1].usage)
            self.assertIsNone(session.active_turn_id)

        _run(_t())

    def test_app_server_run_turn_attaches_token_usage_to_turn_complete(self):
        """``thread/tokenUsage/updated`` payloads populate ``TurnComplete.usage``.

        Without forwarding the codex token-usage notification, harness-backed
        codex tests produce empty token-usage artifacts even though the
        provider counted real tokens. This test asserts the inner executor
        captures the latest ``tokenUsage.last`` breakdown and attaches it
        to the next ``TurnComplete`` it yields.
        """

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject_events() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "thread/tokenUsage/updated",
                        "params": {
                            "threadId": "thread-1",
                            "turnId": "turn-1",
                            "tokenUsage": {
                                "last": {
                                    "inputTokens": 100,
                                    "outputTokens": 25,
                                    "totalTokens": 125,
                                    "cachedInputTokens": 0,
                                    "reasoningOutputTokens": 0,
                                },
                                "total": {
                                    "inputTokens": 100,
                                    "outputTokens": 25,
                                    "totalTokens": 125,
                                    "cachedInputTokens": 0,
                                    "reasoningOutputTokens": 0,
                                },
                            },
                        },
                    }
                )
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_events())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], TurnComplete)
            self.assertEqual(
                events[0].usage,
                {
                    "input_tokens": 100,
                    "output_tokens": 25,
                    "total_tokens": 125,
                    "context_tokens": 125,
                    "model": "gpt-5.4-mini",
                },
            )
            # The cached usage must be cleared after consumption so the next
            # turn doesn't inherit stale numbers.
            self.assertIsNone(session._last_turn_usage)

        _run(_t())

    def test_app_server_run_turn_final_answer_tail_captures_token_usage(self):
        """Real Codex order: final_answer item, then tokenUsage, then turn/completed.

        The app-server emits the turn's ``thread/tokenUsage/updated`` only
        after the final-answer ``item/completed``, so the turn must keep
        draining briefly after the answer instead of locking in ``usage=None``.
        """

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject_events() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {
                                "id": "msg-1",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": "done",
                            },
                        },
                    }
                )
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "thread/tokenUsage/updated",
                        "params": {
                            "threadId": "thread-1",
                            "turnId": "turn-1",
                            "tokenUsage": {
                                "last": {
                                    "inputTokens": 500,
                                    "cachedInputTokens": 300,
                                    "outputTokens": 60,
                                    "totalTokens": 560,
                                    "reasoningOutputTokens": 0,
                                },
                                "total": {
                                    "inputTokens": 500,
                                    "cachedInputTokens": 300,
                                    "outputTokens": 60,
                                    "totalTokens": 560,
                                    "reasoningOutputTokens": 0,
                                },
                            },
                        },
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_events())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            self.assertEqual(len(events), 2)
            self.assertIsInstance(events[0], TextChunk)
            self.assertEqual(events[0].text, "done")
            self.assertIsInstance(events[1], TurnComplete)
            self.assertEqual(events[1].response, "done")
            self.assertEqual(
                events[1].usage,
                {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 300,
                    "output_tokens": 60,
                    "total_tokens": 560,
                    "context_tokens": 560,
                    "model": "gpt-5.4-mini",
                },
            )

        _run(_t())

    def test_app_server_next_turn_usage_excludes_prior_turns_in_real_order(self):
        """Two real-order turns on one thread: usage is each turn's own growth.

        Both turns emit final_answer -> tokenUsage -> turn/completed with
        cumulative ``total`` counters, so the second turn's usage must be the
        growth since the first turn's boundary, not the thread total.
        """

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            turn_ids = iter(("turn-1", "turn-2"))

            async def _request(method: str, params: dict) -> dict:
                if method == "turn/start":
                    return {"result": {"turn": {"id": next(turn_ids)}}}
                return {"result": {}}

            session._request = _request  # type: ignore[assignment]

            async def _run_one_turn(
                turn_id: str, last: dict[str, int], total: dict[str, int]
            ) -> TurnComplete:
                async def _inject_events() -> None:
                    await asyncio.sleep(0.01)
                    session._events.put_nowait(
                        {
                            "method": "item/completed",
                            "params": {
                                "turnId": turn_id,
                                "item": {
                                    "id": "msg-1",
                                    "type": "agentMessage",
                                    "phase": "final_answer",
                                    "text": "done",
                                },
                            },
                        }
                    )
                    await asyncio.sleep(0.01)
                    session._events.put_nowait(
                        self._usage_update_event(turn_id, last=last, total=total)
                    )
                    session._events.put_nowait(
                        {
                            "method": "turn/completed",
                            "params": {"turn": {"id": turn_id}},
                        }
                    )

                inject_task = asyncio.create_task(_inject_events())
                events = [
                    event
                    async for event in session.run_turn(
                        messages=[{"role": "user", "content": "hi"}],
                        tools=[],
                        system_prompt="",
                        model="gpt-5.4-mini",
                        cwd=".",
                        sandbox="workspace-write",
                    )
                ]
                await inject_task
                self.assertEqual(len(events), 2)
                self.assertIsInstance(events[0], TextChunk)
                self.assertIsInstance(events[1], TurnComplete)
                return events[1]

            first = await _run_one_turn(
                "turn-1",
                last={
                    "inputTokens": 1000,
                    "cachedInputTokens": 800,
                    "outputTokens": 100,
                    "totalTokens": 1100,
                },
                total={
                    "inputTokens": 1000,
                    "cachedInputTokens": 800,
                    "outputTokens": 100,
                    "totalTokens": 1100,
                },
            )
            self.assertEqual(
                first.usage,
                {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 800,
                    "output_tokens": 100,
                    "total_tokens": 1100,
                    "context_tokens": 1100,
                    "model": "gpt-5.4-mini",
                },
            )

            second = await _run_one_turn(
                "turn-2",
                last={
                    "inputTokens": 1200,
                    "cachedInputTokens": 1000,
                    "outputTokens": 150,
                    "totalTokens": 1350,
                },
                total={
                    "inputTokens": 2200,
                    "cachedInputTokens": 1800,
                    "outputTokens": 250,
                    "totalTokens": 2450,
                },
            )
            self.assertEqual(
                second.usage,
                {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 1000,
                    "output_tokens": 150,
                    "total_tokens": 1350,
                    "context_tokens": 1350,
                    "model": "gpt-5.4-mini",
                },
            )

        _run(_t())

    def test_app_server_run_turn_releases_active_turn_while_tail_drains(self):
        """The answered turn refuses steer/interrupt while its tail drains."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            session._events.put_nowait(
                {
                    "method": "item/completed",
                    "params": {
                        "turnId": "turn-1",
                        "item": {
                            "id": "msg-1",
                            "type": "agentMessage",
                            "phase": "final_answer",
                            "text": "done",
                        },
                    },
                }
            )

            agen = session.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="",
                model="gpt-5.4-mini",
                cwd=".",
                sandbox="workspace-write",
            )
            first = await agen.__anext__()
            self.assertIsInstance(first, TextChunk)

            # Advance into the tail drain, which blocks waiting for tail events.
            pending = asyncio.ensure_future(agen.__anext__())
            await asyncio.sleep(0.02)
            self.assertIsNone(session.active_turn_id)
            self.assertFalse(await session.enqueue_message("x"))

            session._events.put_nowait(
                {
                    "method": "turn/completed",
                    "params": {"turn": {"id": "turn-1"}},
                }
            )
            second = await pending
            self.assertIsInstance(second, TurnComplete)
            self.assertEqual(second.response, "done")
            with self.assertRaises(StopAsyncIteration):
                await agen.__anext__()

        _run(_t())

    def test_app_server_run_turn_tail_keeps_transport_closed_queued(self):
        """A transport close arriving in the tail survives for the next turn."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            session._events.put_nowait(
                {
                    "method": "item/completed",
                    "params": {
                        "turnId": "turn-1",
                        "item": {
                            "id": "msg-1",
                            "type": "agentMessage",
                            "phase": "final_answer",
                            "text": "done",
                        },
                    },
                }
            )
            session._events.put_nowait(HarnessTransportClosedError("process exited"))

            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]

            self.assertEqual(len(events), 2)
            self.assertIsInstance(events[0], TextChunk)
            self.assertIsInstance(events[1], TurnComplete)
            self.assertEqual(events[1].response, "done")
            self.assertIsNone(events[1].usage)
            self.assertEqual(session._events.qsize(), 1)
            self.assertIsInstance(session._events.get_nowait(), HarnessTransportClosedError)

        _run(_t())

    def test_app_server_final_answer_tail_leaves_server_requests_queued(self):
        """A Codex server request arriving in the tail stays queued, unanswered.

        Replying mid-drain writes to stdin without a timeout and could stall
        the bounded tail past ``TurnComplete``, so the drain sets the request
        aside and re-queues it for the next turn's start-of-turn purge.
        """

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})
            session._send_response = AsyncMock()
            session._send_error = AsyncMock()

            approval_request = {
                "id": 42,
                "method": "item/commandExecution/requestApproval",
                "params": {"turnId": "turn-1", "command": "pwd"},
            }

            async def _inject_events() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {
                                "id": "msg-1",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": "done",
                            },
                        },
                    }
                )
                await asyncio.sleep(0.01)
                session._events.put_nowait(approval_request)
                session._events.put_nowait(
                    self._usage_update_event(
                        "turn-1",
                        last={
                            "inputTokens": 500,
                            "cachedInputTokens": 300,
                            "outputTokens": 60,
                            "totalTokens": 560,
                        },
                        total={
                            "inputTokens": 500,
                            "cachedInputTokens": 300,
                            "outputTokens": 60,
                            "totalTokens": 560,
                        },
                    )
                )
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_events())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            self.assertEqual(len(events), 2)
            self.assertIsInstance(events[0], TextChunk)
            self.assertEqual(events[0].text, "done")
            self.assertIsInstance(events[1], TurnComplete)
            self.assertEqual(
                events[1].usage,
                {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 300,
                    "output_tokens": 60,
                    "total_tokens": 560,
                    "context_tokens": 560,
                    "model": "gpt-5.4-mini",
                },
            )
            session._send_response.assert_not_called()
            session._send_error.assert_not_called()
            self.assertEqual(session._proc.stdin.writes, [])
            self.assertEqual(session._events.qsize(), 1)
            self.assertIs(session._events.get_nowait(), approval_request)

        _run(_t())

    @staticmethod
    def _usage_update_event(
        turn_id: str, last: dict[str, int], total: dict[str, int]
    ) -> dict[str, object]:
        return {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "thread-1",
                "turnId": turn_id,
                "tokenUsage": {"last": last, "total": total},
            },
        }

    def test_app_server_run_turn_accumulates_multi_request_token_usage(self):
        """A multi-request turn reports the delta of cumulative thread usage.

        ``tokenUsage.last`` covers only the newest model request, so a turn
        spanning model -> tool -> model would be accounted as just its final
        request. The turn's billing usage must instead be the growth of the
        cumulative ``tokenUsage.total`` counters across the whole turn, while
        ``context_tokens`` (window fill) stays the latest ``last`` snapshot
        (1350 here) — not the billed total (2450).
        """

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject_events() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    self._usage_update_event(
                        "turn-1",
                        last={
                            "inputTokens": 1000,
                            "cachedInputTokens": 800,
                            "outputTokens": 100,
                            "totalTokens": 1100,
                        },
                        total={
                            "inputTokens": 1000,
                            "cachedInputTokens": 800,
                            "outputTokens": 100,
                            "totalTokens": 1100,
                        },
                    )
                )
                session._events.put_nowait(
                    self._usage_update_event(
                        "turn-1",
                        last={
                            "inputTokens": 1200,
                            "cachedInputTokens": 1000,
                            "outputTokens": 150,
                            "totalTokens": 1350,
                        },
                        total={
                            "inputTokens": 2200,
                            "cachedInputTokens": 1800,
                            "outputTokens": 250,
                            "totalTokens": 2450,
                        },
                    )
                )
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_events())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], TurnComplete)
            self.assertEqual(
                events[0].usage,
                {
                    "input_tokens": 400,
                    "output_tokens": 250,
                    "total_tokens": 2450,
                    "cache_read_input_tokens": 1800,
                    "context_tokens": 1350,
                    "model": "gpt-5.4-mini",
                },
            )

        _run(_t())

    def test_app_server_next_turn_usage_excludes_prior_turns(self):
        """A later turn on the same thread reports only its own token growth.

        ``tokenUsage.total`` is cumulative across the whole thread, so the
        second turn's billing usage must be diffed against the counters
        consumed at the first turn's boundary — not reported as the thread
        total. ``context_tokens`` (window fill) is the opposite: it stays the
        latest cumulative snapshot (2450), so the two diverge on turn two.
        """

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _run_one_turn(total: dict[str, int]) -> TurnComplete:
                async def _inject_events() -> None:
                    await asyncio.sleep(0.01)
                    session._events.put_nowait(
                        self._usage_update_event("turn-1", last=total, total=total)
                    )
                    session._events.put_nowait(
                        {
                            "method": "turn/completed",
                            "params": {"turn": {"id": "turn-1"}},
                        }
                    )

                inject_task = asyncio.create_task(_inject_events())
                events = [
                    event
                    async for event in session.run_turn(
                        messages=[{"role": "user", "content": "hi"}],
                        tools=[],
                        system_prompt="",
                        model="gpt-5.4-mini",
                        cwd=".",
                        sandbox="workspace-write",
                    )
                ]
                await inject_task
                self.assertEqual(len(events), 1)
                self.assertIsInstance(events[0], TurnComplete)
                return events[0]

            first = await _run_one_turn(
                {
                    "inputTokens": 1000,
                    "cachedInputTokens": 800,
                    "outputTokens": 100,
                    "totalTokens": 1100,
                }
            )
            self.assertEqual(
                first.usage,
                {
                    "input_tokens": 200,
                    "output_tokens": 100,
                    "total_tokens": 1100,
                    "cache_read_input_tokens": 800,
                    "context_tokens": 1100,
                    "model": "gpt-5.4-mini",
                },
            )

            second = await _run_one_turn(
                {
                    "inputTokens": 2200,
                    "cachedInputTokens": 1800,
                    "outputTokens": 250,
                    "totalTokens": 2450,
                }
            )
            self.assertEqual(
                second.usage,
                {
                    "input_tokens": 200,
                    "output_tokens": 150,
                    "total_tokens": 1350,
                    "cache_read_input_tokens": 1000,
                    "context_tokens": 2450,
                    "model": "gpt-5.4-mini",
                },
            )

        _run(_t())

    def test_app_server_run_turn_usage_falls_back_to_last_without_total(self):
        """Without a ``total`` breakdown, usage falls back to ``last``."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject_events() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "thread/tokenUsage/updated",
                        "params": {
                            "threadId": "thread-1",
                            "turnId": "turn-1",
                            "tokenUsage": {
                                "last": {
                                    "inputTokens": 100,
                                    "outputTokens": 25,
                                    "totalTokens": 125,
                                }
                            },
                        },
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_events())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], TurnComplete)
            self.assertEqual(
                events[0].usage,
                {
                    "input_tokens": 100,
                    "output_tokens": 25,
                    "total_tokens": 125,
                    "context_tokens": 125,
                    "model": "gpt-5.4-mini",
                },
            )

        _run(_t())

    def test_app_server_run_turn_notifies_usage_observer(self):
        """The inner executor's ``TurnComplete`` yield site notifies the
        shared usage observer so integration tests that drive the codex
        executor directly populate the per-test token-usage artifact."""
        from omnigent.llms import _usage_observer

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            seen: list[dict[str, object]] = []
            remove = _usage_observer.add_observer(lambda **kw: seen.append(kw))

            async def _inject_events() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "thread/tokenUsage/updated",
                        "params": {
                            "threadId": "thread-1",
                            "turnId": "turn-1",
                            "tokenUsage": {
                                "last": {
                                    "inputTokens": 100,
                                    "outputTokens": 25,
                                    "totalTokens": 125,
                                    "cachedInputTokens": 0,
                                    "reasoningOutputTokens": 0,
                                },
                                "total": {
                                    "inputTokens": 100,
                                    "outputTokens": 25,
                                    "totalTokens": 125,
                                    "cachedInputTokens": 0,
                                    "reasoningOutputTokens": 0,
                                },
                            },
                        },
                    }
                )
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_events())
            try:
                [
                    event
                    async for event in session.run_turn(
                        messages=[{"role": "user", "content": "hi"}],
                        tools=[],
                        system_prompt="",
                        model="codex-test-model",
                        cwd=".",
                        sandbox="workspace-write",
                    )
                ]
                await inject_task
            finally:
                remove()

            self.assertEqual(
                seen,
                [
                    {
                        "model": "codex-test-model",
                        "input_tokens": 100,
                        "output_tokens": 25,
                        "total_tokens": 125,
                    }
                ],
            )

        _run(_t())

    def test_app_server_run_turn_usage_none_when_no_token_notification(self):
        """Without a ``thread/tokenUsage/updated`` event, ``TurnComplete.usage`` is None."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject_completed() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "turn-1"}},
                    }
                )

            inject_task = asyncio.create_task(_inject_completed())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], TurnComplete)
            self.assertIsNone(events[0].usage)

        _run(_t())

    def test_app_server_run_turn_drains_final_answer_after_turn_completed(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject_trailing_final_answer() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {
                            "turn": {"id": "turn-1"},
                        },
                    }
                )
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {
                                "id": "msg-1",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": "done",
                            },
                        },
                    }
                )

            inject_task = asyncio.create_task(_inject_trailing_final_answer())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            self.assertEqual(len(events), 1)
            self.assertIsInstance(events[0], TurnComplete)
            self.assertEqual(events[0].response, "done")

        _run(_t())

    def test_app_server_run_turn_uses_buffered_delta_when_completed_item_is_missing(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            await session._events.put(
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "turnId": "turn-1",
                        "itemId": "msg-1",
                        "delta": "done",
                    },
                }
            )
            await session._events.put(
                {
                    "method": "turn/completed",
                    "params": {
                        "turn": {"id": "turn-1"},
                    },
                }
            )

            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]

            self.assertEqual(len(events), 2)
            self.assertIsInstance(events[0], TextChunk)
            self.assertEqual(events[0].text, "done")
            self.assertIsInstance(events[1], TurnComplete)
            self.assertEqual(events[1].response, "done")

        _run(_t())

    def test_app_server_run_turn_reasoning_deltas_yield_reasoning_chunks(self):
        """item/reasoning/textDelta and item/reasoning/summaryTextDelta events
        yield ReasoningChunk events so the idle watchdog resets during long
        think phases (regression guard for omnigent-ai/omnigent#738)."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "item/reasoning/textDelta",
                        "params": {"turnId": "turn-1", "delta": "thinking hard..."},
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "item/reasoning/summaryTextDelta",
                        "params": {"turnId": "turn-1", "delta": "summary of thoughts"},
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {
                                "id": "msg-1",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": "Here is my answer.",
                            },
                        },
                    }
                )

            inject_task = asyncio.create_task(_inject())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "complex question"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            reasoning_events = [e for e in events if isinstance(e, ReasoningChunk)]
            self.assertEqual(len(reasoning_events), 2)
            self.assertEqual(reasoning_events[0].delta, "thinking hard...")
            self.assertEqual(reasoning_events[0].event_type, "reasoning_text")
            self.assertEqual(reasoning_events[1].delta, "summary of thoughts")
            self.assertEqual(reasoning_events[1].event_type, "reasoning_text")

            turn_complete = events[-1]
            self.assertIsInstance(turn_complete, TurnComplete)
            self.assertEqual(turn_complete.response, "Here is my answer.")

        _run(_t())

    def test_app_server_run_turn_new_reasoning_item_emits_started_marker(self):
        """A reasoning delta with a new itemId marks a paragraph boundary and
        must emit a reasoning_started marker between the items, so downstream
        reducers flush the prior paragraph's tail and insert a separator
        (instead of rendering "...folder names.I have the runner...")."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "item/reasoning/textDelta",
                        "params": {"turnId": "turn-1", "itemId": "rs-1", "delta": "para one."},
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "item/reasoning/textDelta",
                        "params": {"turnId": "turn-1", "itemId": "rs-1", "delta": " more of one."},
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "item/reasoning/textDelta",
                        "params": {"turnId": "turn-1", "itemId": "rs-2", "delta": "para two."},
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {
                                "id": "msg-1",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": "Answer.",
                            },
                        },
                    }
                )

            inject_task = asyncio.create_task(_inject())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "question"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            reasoning = [(e.event_type, e.delta) for e in events if isinstance(e, ReasoningChunk)]
            # No marker before the first item or between same-item deltas;
            # exactly one marker at the rs-1 -> rs-2 boundary.
            self.assertEqual(
                reasoning,
                [
                    ("reasoning_text", "para one."),
                    ("reasoning_text", " more of one."),
                    ("reasoning_started", ""),
                    ("reasoning_text", "para two."),
                ],
            )

        _run(_t())

    def test_app_server_run_turn_summary_item_boundary_also_emits_marker(self):
        """Reasoning text and summary deltas share the item-id tracker: a
        summaryTextDelta arriving under a new itemId after a textDelta item is
        a distinct reasoning item and must also emit the boundary marker, so
        interleaved text/summary items don't render glued together."""

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            session.start = AsyncMock()
            session._proc = _FakeProcess()
            session.thread_id = "thread-1"
            session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

            async def _inject() -> None:
                await asyncio.sleep(0.01)
                session._events.put_nowait(
                    {
                        "method": "item/reasoning/textDelta",
                        "params": {"turnId": "turn-1", "itemId": "rs-1", "delta": "thought."},
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "item/reasoning/summaryTextDelta",
                        "params": {"turnId": "turn-1", "itemId": "rs-2", "delta": "summary."},
                    }
                )
                session._events.put_nowait(
                    {
                        "method": "item/completed",
                        "params": {
                            "turnId": "turn-1",
                            "item": {
                                "id": "msg-1",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": "Answer.",
                            },
                        },
                    }
                )

            inject_task = asyncio.create_task(_inject())
            events = [
                event
                async for event in session.run_turn(
                    messages=[{"role": "user", "content": "question"}],
                    tools=[],
                    system_prompt="",
                    model="gpt-5.4-mini",
                    cwd=".",
                    sandbox="workspace-write",
                )
            ]
            await inject_task

            reasoning = [(e.event_type, e.delta) for e in events if isinstance(e, ReasoningChunk)]
            self.assertEqual(
                reasoning,
                [
                    ("reasoning_text", "thought."),
                    ("reasoning_started", ""),
                    ("reasoning_text", "summary."),
                ],
            )

        _run(_t())

    def test_stderr_loop_handles_oversized_lines(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            proc = _FakeProcess()
            proc.stderr = _OverflowingPipe()
            session._proc = proc

            await session._stderr_loop()

            self.assertEqual(len(session._recent_stderr), 1)
            self.assertTrue(session._recent_stderr[0].endswith("...[truncated]"))

        _run(_t())

    def test_reader_loop_handles_large_json_message_split_across_chunks(self):
        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd="/tmp/workspace",
                env={},
                tool_executor=None,
            )
            proc = _FakeProcess()
            payload = {
                "method": "item/completed",
                "params": {
                    "turnId": "turn-1",
                    "item": {
                        "id": "msg-1",
                        "type": "agentMessage",
                        "phase": "final_answer",
                        "text": "x" * 70000,
                    },
                },
            }
            encoded = (json.dumps(payload) + "\n").encode("utf-8")
            proc.stdout = _ChunkedPipe([encoded[:100], encoded[100:50000], encoded[50000:]])
            session._proc = proc

            reader_task = asyncio.create_task(session._reader_loop())
            await reader_task

            message = await asyncio.wait_for(session._events.get(), timeout=0.1)
            self.assertEqual(message["method"], "item/completed")
            self.assertEqual(message["params"]["item"]["phase"], "final_answer")
            self.assertEqual(len(message["params"]["item"]["text"]), 70000)

        _run(_t())


# ── Retryable ExecutorError emission ──────────────────────────
#
# Function-based pytest tests for the retryable-flag behavior on the
# two codex app-server failure paths. Kept outside the unittest class
# above to comply with the project-wide function-based test rule —
# the class-style tests above pre-date that rule.


async def test_run_turn_turn_failed_emits_retryable_executor_error() -> None:
    """
    When the codex app server reports ``method == "turn/failed"`` for
    the active turn, ``_CodexAppServerSession.run_turn`` must emit
    exactly one ``ExecutorError`` with ``retryable=True``. Without the
    retryable flag the workflow raises ``PermanentLLMError`` and the
    surrounding retry policy never gets a chance to reissue a turn
    that failed for a transient reason (provider hiccup, tool exit
    code, etc.).

    If this breaks (e.g. someone drops ``retryable=True``), the user
    sees transient codex failures as terminal task errors instead of
    a transparent retry.
    """
    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd="/tmp/workspace",
        env={},
        tool_executor=None,
    )
    session.start = AsyncMock()
    session._proc = _FakeProcess()
    session.thread_id = "thread-1"
    session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

    # ``turnId`` must be set in ``params`` so the startup drain at
    # codex_executor.py:550 preserves the event for the main loop —
    # real codex frames carry it alongside the nested ``turn.id``.
    await session._events.put(
        {
            "method": "turn/failed",
            "params": {
                "turnId": "turn-1",
                "turn": {"id": "turn-1", "error": "bash exit 127: printf: illegal usage"},
                "message": "bash exit 127: printf: illegal usage",
            },
        }
    )

    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
        )
    ]

    # Exactly one ExecutorError — anything else means the terminal
    # event stream leaked extra events past the failure.
    error_events = [e for e in events if isinstance(e, ExecutorError)]
    assert len(error_events) == 1, (
        f"Expected exactly 1 ExecutorError on turn/failed, got {len(error_events)}: {events}"
    )
    assert error_events[0].retryable is True
    assert "bash exit 127" in error_events[0].message


async def test_run_turn_method_error_emits_retryable_executor_error() -> None:
    """
    When the codex app server emits a top-level ``method == "error"``
    JSON-RPC frame (typical for runtime / tool-execution failures),
    ``run_turn`` must emit ``ExecutorError(retryable=True)`` so the
    workflow's retry policy can reissue. Matches the behavior for
    ``turn/failed`` — both paths carry transient provider-side errors.
    """
    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd="/tmp/workspace",
        env={},
        tool_executor=None,
    )
    session.start = AsyncMock()
    session._proc = _FakeProcess()
    session.thread_id = "thread-1"
    session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

    # ``turnId`` is included only so the startup drain at
    # codex_executor.py:550 preserves the event for the main loop;
    # the ``method == error`` handler itself ignores ``turnId``.
    await session._events.put(
        {
            "method": "error",
            "params": {"turnId": "turn-1", "message": "shell command crashed"},
        }
    )

    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
        )
    ]

    error_events = [e for e in events if isinstance(e, ExecutorError)]
    assert len(error_events) == 1, (
        f"Expected exactly 1 ExecutorError on method=error, got {len(error_events)}: {events}"
    )
    assert error_events[0].retryable is True
    assert "shell command crashed" in error_events[0].message


async def test_run_turn_emits_correlated_codex_builtin_tool_events() -> None:
    """Expose built-in shell and file items without re-executing either tool."""

    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd="/tmp/workspace",
        env={},
        tool_executor=None,
    )
    session.start = AsyncMock()
    session._proc = _FakeProcess()
    session.thread_id = "thread-1"
    turn_started = asyncio.Event()

    async def _start_turn(*_args: object, **_kwargs: object) -> dict[str, object]:
        """Return the turn id and release the live event producer."""

        turn_started.set()
        return {"result": {"turn": {"id": "turn-1"}}}

    session._request = AsyncMock(side_effect=_start_turn)

    command_item = {
        "id": "command-1",
        "type": "commandExecution",
        "command": "pwd",
        "cwd": "/tmp/workspace",
    }

    async def _produce_live_events() -> None:
        """Publish lifecycle notifications after ``turn/start`` returns."""

        await turn_started.wait()
        events = [
            {
                "method": "item/started",
                "params": {"turnId": "turn-1", "item": command_item},
            },
            {
                "method": "item/completed",
                "params": {
                    "turnId": "turn-1",
                    "item": {
                        **command_item,
                        "aggregatedOutput": "/tmp/workspace\n",
                        "exitCode": 0,
                        "durationMs": 12,
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "turnId": "turn-1",
                    "item": {
                        "id": "file-1",
                        "type": "fileChange",
                        "status": "completed",
                        "changes": [
                            {"path": "/tmp/workspace/result.txt", "kind": {"type": "add"}}
                        ],
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "turnId": "turn-1",
                    "item": {
                        "id": "message-1",
                        "type": "agentMessage",
                        "phase": "final_answer",
                        "text": "done",
                    },
                },
            },
        ]
        for event in events:
            await session._events.put(event)

    producer = asyncio.create_task(_produce_live_events())

    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "inspect and edit"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
        )
    ]
    await producer

    tool_events = [
        event for event in events if isinstance(event, (ToolCallRequest, ToolCallComplete))
    ]
    assert [event.name for event in tool_events] == [
        "shell",
        "shell",
        "shell",
        "apply_patch",
        "apply_patch",
    ]
    assert [event.metadata["call_id"] for event in tool_events] == [
        "command-1",
        "command-1",
        "command-1",
        "file-1",
        "file-1",
    ]
    assert isinstance(tool_events[0], ToolCallRequest)
    assert tool_events[0].args == {"command": "pwd", "cwd": "/tmp/workspace"}
    assert tool_events[0].metadata["observed_call_completed"] is False
    assert isinstance(tool_events[1], ToolCallRequest)
    assert tool_events[1].metadata["observed_call_completed"] is True
    assert isinstance(tool_events[2], ToolCallComplete)
    assert tool_events[2].result == "/tmp/workspace\n"
    assert tool_events[2].status is ToolCallStatus.SUCCESS
    assert isinstance(tool_events[3], ToolCallRequest)
    assert tool_events[3].args == {
        "changes": [{"path": "/tmp/workspace/result.txt", "kind": {"type": "add"}}]
    }
    assert tool_events[3].metadata["observed_call_completed"] is True
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "done"


def test_codex_builtin_command_completion_surfaces_nonzero_exit() -> None:
    """Keep failed command output visibly distinguishable from success."""

    completion = _codex_builtin_tool_completion(
        {
            "id": "command-failed",
            "type": "commandExecution",
            "command": "false",
            "aggregatedOutput": "boom",
            "exitCode": 3,
        }
    )

    assert completion is not None
    assert completion.status is ToolCallStatus.ERROR
    assert completion.result == "boom\n[exit code: 3]"
    assert completion.error == "Command exited with status 3."


_OMITTED = object()


@pytest.mark.parametrize(
    ("item_status", "exit_code", "output", "expected_status", "expected_result", "expected_error"),
    [
        pytest.param(
            "failed",
            _OMITTED,
            "boom",
            ToolCallStatus.ERROR,
            "[command status: failed]\nboom",
            "Command ended with status failed.",
            id="failed-no-exit-code",
        ),
        pytest.param(
            "failed",
            None,
            None,
            ToolCallStatus.ERROR,
            "[command status: failed]",
            "Command ended with status failed.",
            id="failed-null-exit-code-empty-output",
        ),
        pytest.param(
            "declined",
            _OMITTED,
            "refused",
            ToolCallStatus.ERROR,
            "[command status: declined]\nrefused",
            "Command ended with status declined.",
            id="declined-no-exit-code",
        ),
        pytest.param(
            "declined",
            None,
            "",
            ToolCallStatus.ERROR,
            "[command status: declined]",
            "Command ended with status declined.",
            id="declined-empty-output",
        ),
        pytest.param(
            "failed",
            0,
            "boom",
            ToolCallStatus.ERROR,
            "[command status: failed]\nboom",
            "Command ended with status failed.",
            id="failed-zero-exit-contradiction",
        ),
        pytest.param(
            "declined",
            0,
            None,
            ToolCallStatus.ERROR,
            "[command status: declined]",
            "Command ended with status declined.",
            id="declined-zero-exit-contradiction",
        ),
        pytest.param(
            "failed",
            3,
            "boom",
            ToolCallStatus.ERROR,
            "[command status: failed]\nboom\n[exit code: 3]",
            "Command ended with status failed.",
            id="failed-nonzero-exit",
        ),
        pytest.param(
            "declined",
            3,
            None,
            ToolCallStatus.ERROR,
            "[command status: declined]\n[exit code: 3]",
            "Command ended with status declined.",
            id="declined-nonzero-exit",
        ),
        pytest.param(
            "completed",
            0,
            "ok\n",
            ToolCallStatus.SUCCESS,
            "ok\n",
            None,
            id="completed-zero-exit",
        ),
        pytest.param(
            "completed",
            _OMITTED,
            "ok",
            ToolCallStatus.SUCCESS,
            "ok",
            None,
            id="completed-no-exit-code",
        ),
        pytest.param(
            "completed",
            3,
            "boom",
            ToolCallStatus.ERROR,
            "boom\n[exit code: 3]",
            "Command exited with status 3.",
            id="completed-nonzero-exit",
        ),
        pytest.param(
            _OMITTED,
            0,
            "ok",
            ToolCallStatus.SUCCESS,
            "ok",
            None,
            id="legacy-absent-status-zero-exit",
        ),
        pytest.param(
            _OMITTED,
            3,
            "boom",
            ToolCallStatus.ERROR,
            "boom\n[exit code: 3]",
            "Command exited with status 3.",
            id="legacy-absent-status-nonzero-exit",
        ),
        pytest.param(
            None,
            3,
            "boom",
            ToolCallStatus.ERROR,
            "boom\n[exit code: 3]",
            "Command exited with status 3.",
            id="legacy-null-status-nonzero-exit",
        ),
        pytest.param(
            None,
            None,
            "ok",
            ToolCallStatus.SUCCESS,
            "ok",
            None,
            id="legacy-null-status-null-exit",
        ),
        pytest.param(
            "inProgress",
            0,
            "ok",
            ToolCallStatus.SUCCESS,
            "ok",
            None,
            id="unknown-status-zero-exit",
        ),
        pytest.param(
            "inProgress",
            None,
            "ok",
            ToolCallStatus.SUCCESS,
            "ok",
            None,
            id="unknown-status-null-exit",
        ),
        pytest.param(
            "inProgress",
            3,
            "boom",
            ToolCallStatus.ERROR,
            "boom\n[exit code: 3]",
            "Command exited with status 3.",
            id="unknown-status-nonzero-exit",
        ),
    ],
)
def test_codex_builtin_command_completion_status_matrix(
    item_status: object,
    exit_code: object,
    output: str | None,
    expected_status: ToolCallStatus,
    expected_result: str,
    expected_error: str | None,
) -> None:
    """Only documented failed/declined states override the numeric exit rule."""

    item: dict[str, Any] = {
        "id": "command-status",
        "type": "commandExecution",
        "command": "false",
    }
    if item_status is not _OMITTED:
        item["status"] = item_status
    if exit_code is not _OMITTED:
        item["exitCode"] = exit_code
    if output is not None:
        item["aggregatedOutput"] = output

    completion = _codex_builtin_tool_completion(item)

    assert completion is not None
    assert completion.status is expected_status
    assert completion.result == expected_result
    assert completion.error == expected_error


async def test_run_turn_reports_failed_builtin_command_without_redispatch() -> None:
    """A failed command from the app server is a terminal ERROR, reported once."""

    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd="/tmp/workspace",
        env={},
        tool_executor=None,
    )
    session.start = AsyncMock()
    session._proc = _FakeProcess()
    session.thread_id = "thread-1"
    turn_started = asyncio.Event()

    async def _start_turn(*_args: object, **_kwargs: object) -> dict[str, object]:
        turn_started.set()
        return {"result": {"turn": {"id": "turn-1"}}}

    session._request = AsyncMock(side_effect=_start_turn)

    command_item = {
        "id": "command-1",
        "type": "commandExecution",
        "command": "false",
        "cwd": "/tmp/workspace",
        "commandActions": [],
    }
    completed_item = {
        **command_item,
        "status": "failed",
        "aggregatedOutput": "boom\n",
        "durationMs": 12,
    }

    async def _produce_live_events() -> None:
        await turn_started.wait()
        for event in (
            {"method": "item/started", "params": {"turnId": "turn-1", "item": command_item}},
            {
                "method": "item/completed",
                "params": {"turnId": "turn-1", "item": completed_item},
            },
            {
                "method": "item/completed",
                "params": {"turnId": "turn-1", "item": completed_item},
            },
            {
                "method": "turn/completed",
                "params": {"turnId": "turn-1", "turn": {"id": "turn-1", "status": "failed"}},
            },
        ):
            await session._events.put(event)

    producer = asyncio.create_task(_produce_live_events())

    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "run it"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
        )
    ]
    await producer

    tool_events = [
        event for event in events if isinstance(event, (ToolCallRequest, ToolCallComplete))
    ]
    assert [type(event).__name__ for event in tool_events] == [
        "ToolCallRequest",
        "ToolCallRequest",
        "ToolCallComplete",
    ]
    assert [event.metadata["call_id"] for event in tool_events] == [
        "command-1",
        "command-1",
        "command-1",
    ]
    assert [event.metadata["observed_call_completed"] for event in tool_events[:2]] == [
        False,
        True,
    ]
    # Observed-only: Codex ran the command itself, so nothing may be redispatched.
    assert all(event.metadata.get("internally_executed") is True for event in tool_events[:2])
    completion = tool_events[2]
    assert completion.status is ToolCallStatus.ERROR
    assert completion.result == "[command status: failed]\nboom\n"
    assert completion.error == "Command ended with status failed."
    assert completion.duration_ms == 12.0


async def test_run_turn_refuses_to_adopt_stale_final_answer_event() -> None:
    """Adopt fallback must drop a stale final-answer item rather
    than adopt it as the new turn's response.
    """
    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd="/tmp/workspace",
        env={},
        tool_executor=None,
    )
    session.start = AsyncMock()
    session._proc = _FakeProcess()
    session.thread_id = "thread-1"
    # ``turn/start`` reports the new turn id (turn-2). The first event
    # the executor sees is a stale final-answer item carrying turn-1's
    # id (the prior turn's tail), followed immediately by the real
    # turn-2 final-answer.
    session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-2"}}})

    async def _inject_stale_then_real() -> None:
        await asyncio.sleep(0.01)
        # Stale tail: prior turn's final answer arrives during turn-2.
        session._events.put_nowait(
            {
                "method": "item/completed",
                "params": {
                    "turnId": "turn-1",
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-stale",
                        "text": "STALE",
                        "phase": "final_answer",
                    },
                },
            }
        )
        # The real turn-2 final answer.
        session._events.put_nowait(
            {
                "method": "item/completed",
                "params": {
                    "turnId": "turn-2",
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-real",
                        "text": "REAL",
                        "phase": "final_answer",
                    },
                },
            }
        )

    inject_task = asyncio.create_task(_inject_stale_then_real())
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
        )
    ]
    await inject_task

    turn_completes = [e for e in events if isinstance(e, TurnComplete)]
    assert len(turn_completes) == 1, (
        f"Expected exactly one TurnComplete, got {len(turn_completes)}: {events}"
    )
    # ``STALE`` here means the adopt fallback fired on the stale
    # final-answer; the fix is meant to drop it instead.
    assert turn_completes[0].response == "REAL", (
        f"Expected 'REAL' (real turn-2 response); got "
        f"{turn_completes[0].response!r}. If 'STALE', the adopt "
        f"fallback adopted a stale final-answer event again."
    )
    # The instance attribute keeps the announced turn id; the adopted
    # path is only the local rebinding inside ``_event_turn_matches``.
    assert session.active_turn_id is None


async def test_run_turn_still_adopts_non_terminal_first_event() -> None:
    """Non-terminal first events (deltas, tool calls) must still be
    adopted; the narrowing only refuses terminal final-answer items.
    """
    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd="/tmp/workspace",
        env={},
        tool_executor=None,
    )
    session.start = AsyncMock()
    session._proc = _FakeProcess()
    session.thread_id = "thread-1"
    session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-2"}}})

    async def _inject_events() -> None:
        await asyncio.sleep(0.01)
        # First event: a non-terminal delta carrying a different id.
        # Adopt should kick in (the original Codex quirk).
        session._events.put_nowait(
            {
                "method": "item/agentMessage/delta",
                "params": {
                    "turnId": "turn-2-rewritten",
                    "itemId": "msg-1",
                    "delta": "Hello",
                },
            }
        )
        # Final answer with the adopted id, terminating the turn.
        session._events.put_nowait(
            {
                "method": "item/completed",
                "params": {
                    "turnId": "turn-2-rewritten",
                    "item": {
                        "type": "agentMessage",
                        "id": "msg-1",
                        "text": "Hello",
                        "phase": "final_answer",
                    },
                },
            }
        )

    inject_task = asyncio.create_task(_inject_events())
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
        )
    ]
    await inject_task

    turn_completes = [e for e in events if isinstance(e, TurnComplete)]
    assert len(turn_completes) == 1
    # The adopted id's deltas + final answer flow through normally.
    assert turn_completes[0].response == "Hello"


def test_format_codex_error_params_extracts_provider_error_from_nested_error() -> None:
    """
    Codex App Server's ``method == "error"`` frames carry the
    actual provider failure inside ``params["error"]["message"]``,
    typically as a stringified JSON blob like
    ``'{"error_code":"BAD_REQUEST","message":"..."}'``.
    The formatter must unwrap two layers (the codex envelope
    and the provider's JSON) so the user sees the human-readable
    line, not the raw nested structure.

    What breaks if this fails: users hit a config mismatch (Claude
    model on a codex harness, bad profile, unsupported model on the
    Databricks Responses passthrough) and see only the bare fallback
    "Codex App Server error" — no clue why. The 2026-04-28 user
    report was exactly this: codex+claude-opus-4-6 on Databricks
    surfaced as "Codex App Server error" with zero diagnostic info.
    """
    from omnigent.inner.codex_executor import _format_codex_error_params

    params = {
        "error": {
            "message": (
                '{"error_code":"BAD_REQUEST","message":'
                '"Responses API passthrough is not supported for '
                'model databricks-claude-opus-4-6."}'
            ),
            "codexErrorInfo": "other",
            "additionalDetails": None,
        },
        "willRetry": False,
        "threadId": "abc",
        "turnId": "def",
    }
    result = _format_codex_error_params(params)
    # Provider's user-facing message must appear, with the error_code
    # alongside it.
    assert "Responses API passthrough is not supported" in result
    assert "BAD_REQUEST" in result
    # The bare fallback string must NOT appear — that's the "you
    # silently ate my diagnostic" symptom this fix prevents.
    assert "no params" not in result
    # The codex-envelope's ``codexErrorInfo: "other"`` is generic
    # and should be dropped from the output (we filter it
    # explicitly to keep the message tight).
    assert "codexErrorInfo" not in result


def test_format_codex_error_params_falls_back_to_raw_when_no_known_fields() -> None:
    """
    A truly opaque error frame (no message / code / data / nested
    error.message) must still surface SOMETHING — dump the raw
    params dict. We never want the user to see a bare
    "Codex App Server error" with no hint about what went wrong.
    """
    from omnigent.inner.codex_executor import _format_codex_error_params

    params = {"someField": "someValue", "willRetry": False}
    result = _format_codex_error_params(params)
    assert "raw_params" in result
    assert "someField" in result


def test_format_codex_error_params_handles_missing_params() -> None:
    """
    None / empty / non-dict params must produce a stable fallback
    string — never crash, never empty.
    """
    from omnigent.inner.codex_executor import _format_codex_error_params

    assert "no params" in _format_codex_error_params(None)
    assert "no params" in _format_codex_error_params({})
    assert "no params" in _format_codex_error_params("not a dict")


def test_extract_codex_last_turn_usage_splits_cached_out_of_input() -> None:
    """``tokenUsage.last`` maps onto TurnComplete.usage, splitting cached tokens.

    Codex's ``inputTokens`` is inclusive of cached tokens, so the cached
    portion is moved into ``cache_read_input_tokens`` and ``input_tokens``
    keeps only the non-cached remainder — otherwise the server prices cached
    tokens at the full input rate. If ``input_tokens`` came back as 7 (not 6)
    and there were no ``cache_read_input_tokens`` key, the split regressed.
    """
    from omnigent.inner.codex_executor import _extract_codex_last_turn_usage

    params = {
        "threadId": "t1",
        "turnId": "turn-1",
        "tokenUsage": {
            "last": {
                "inputTokens": 7,
                "outputTokens": 3,
                "totalTokens": 10,
                "cachedInputTokens": 1,
                "reasoningOutputTokens": 0,
            },
            "total": {"inputTokens": 100, "outputTokens": 50, "totalTokens": 150},
        },
    }
    assert _extract_codex_last_turn_usage(params, "gpt-5.4-mini") == {
        "input_tokens": 6,  # 7 total input - 1 cached
        "output_tokens": 3,
        "total_tokens": 10,
        "cache_read_input_tokens": 1,
        "model": "gpt-5.4-mini",
    }


def test_extract_codex_last_turn_usage_no_cache_key_when_uncached() -> None:
    """No ``cachedInputTokens`` ⇒ input unchanged and no cache_read key added.

    Guards against synthesizing a phantom cache bucket (which would shrink
    the non-cached input the server bills at the full rate).
    """
    from omnigent.inner.codex_executor import _extract_codex_last_turn_usage

    params = {"tokenUsage": {"last": {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}}}
    assert _extract_codex_last_turn_usage(params, "gpt-5.4-mini") == {
        "input_tokens": 7,
        "output_tokens": 3,
        "total_tokens": 10,
        "model": "gpt-5.4-mini",
    }


def test_extract_codex_last_turn_usage_stamps_resolved_model() -> None:
    """The turn's resolved model is stamped into the usage dict as ``model``.

    Without this, an agent spec that pins no ``llm.model`` (e.g. Debby's
    ``gpt`` head, which deliberately runs on whatever model the codex
    harness/provider resolves by default) has no signal the server can use to
    attribute this turn's usage to a model — the flat session total still
    accumulates, but ``session_usage.by_model`` silently never gets an entry
    for it (see ``_extract_codex_last_turn_usage``'s docstring).
    """
    from omnigent.inner.codex_executor import _extract_codex_last_turn_usage

    params = {"tokenUsage": {"last": {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}}}
    assert _extract_codex_last_turn_usage(params, "databricks-gpt-5-5") == {
        "input_tokens": 7,
        "output_tokens": 3,
        "total_tokens": 10,
        "model": "databricks-gpt-5-5",
    }
    # A falsy/empty resolved model must not synthesize a misleading key.
    assert _extract_codex_last_turn_usage(params, "") == {
        "input_tokens": 7,
        "output_tokens": 3,
        "total_tokens": 10,
    }


def test_extract_codex_last_turn_usage_handles_missing_or_malformed() -> None:
    """Missing or non-dict shapes return None rather than raising."""
    from omnigent.inner.codex_executor import _extract_codex_last_turn_usage

    assert _extract_codex_last_turn_usage(None, "gpt-5.4-mini") is None
    assert _extract_codex_last_turn_usage("not a dict", "gpt-5.4-mini") is None
    assert _extract_codex_last_turn_usage({}, "gpt-5.4-mini") is None
    assert _extract_codex_last_turn_usage({"tokenUsage": None}, "gpt-5.4-mini") is None
    assert _extract_codex_last_turn_usage({"tokenUsage": {"total": {}}}, "gpt-5.4-mini") is None


async def test_codex_context_metadata_read_is_lazy_and_resets_on_worker_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.inner import codex_executor as module

    monkeypatch.setattr(module, "_codex_home_config_source_from_env", lambda: tmp_path / "empty")
    monkeypatch.setattr(module, "codex_minimal_config_requested", lambda: True)
    monkeypatch.setattr(module._proc, "native_server_pid", lambda *_args: None)

    async def spawn(*_args, **_kwargs):
        proc = _FakeProcess()
        proc.stdout = _ScriptedStdoutPipe([])
        return proc

    monkeypatch.setattr(module, "_create_subprocess_exec", AsyncMock(side_effect=spawn))
    session = _CodexAppServerSession(
        codex_path="/opt/work/bin/codex", cwd=str(tmp_path), env={}, tool_executor=None
    )
    session._request = AsyncMock(return_value={"result": {}})
    homes = []

    def metadata():
        homes.append(session._codex_home_dir)
        return {}, {}

    read = Mock(side_effect=metadata)
    monkeypatch.setattr(session, "_read_context_metadata", read)

    async def notice(usage):
        session._events.put_nowait(
            {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": usage}}
        )
        session._events.put_nowait(
            {"method": "turn/completed", "params": {"turn": {"id": "turn"}}}
        )
        await session._drain_final_answer_tail(active_turn_id="turn", model=None)

    try:
        for cycle in range(2):
            await session.start()
            assert read.call_count == cycle
            for usage in ({}, {"modelContextWindow": 0}, {"modelContextWindow": True}):
                await notice(usage)
                assert read.call_count == cycle
            for _ in range(2):
                await notice({"modelContextWindow": 200000})
                assert read.call_count == cycle + 1
            assert homes[-1] == session._codex_home_dir
            await session.close()
        assert homes[0] != homes[1]
    finally:
        await session.close()


async def test_codex_context_catalog_loads_on_usage_and_is_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from omnigent.inner import codex_executor as module

    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    session = _CodexAppServerSession(
        codex_path="/fixture/codex-context", cwd=str(tmp_path), env={}, tool_executor=None
    )
    session._codex_home_dir = tmp_path
    session._thread_model = "model-1"
    probes = []

    def probe(argv, **kwargs):
        probes.append(argv)
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "models": [
                        {
                            "slug": "model-1",
                            "context_window": 500000,
                            "effective_context_window_percent": 95,
                        }
                    ]
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(module.subprocess, "run", probe)
    monkeypatch.setattr(module, "_MODEL_CATALOG_CACHE", {})
    monkeypatch.setattr(module, "_MODEL_CATALOG_FAILURES", {})
    for turn in ("one", "two"):
        session._events.put_nowait(
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "turnId": turn,
                    "tokenUsage": {
                        "modelContextWindow": 475000,
                        "last": {"inputTokens": 100, "outputTokens": 25},
                    },
                },
            }
        )
        session._events.put_nowait({"method": "turn/completed", "params": {"turn": {"id": turn}}})
        await session._drain_final_answer_tail(active_turn_id=turn, model="model-1")
        usage = session._consume_turn_usage()
        assert usage is not None
        assert usage["context_model"] == "model-1"
        assert usage["context_window"] == 475000
        assert usage["auto_compact_token_limit"] == 450000
        assert probes == [["/fixture/codex-context", "debug", "models"]]


def test_codex_sdk_reports_runtime_window_and_total_compact_limit() -> None:
    session = _CodexAppServerSession(
        codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
    )
    session._usage_context_models = {
        "model-1": {
            "context_window": 500_000,
            "effective_context_window_percent": 95,
        }
    }
    session._thread_model = "model-1"
    session._observe_token_usage(
        {
            "tokenUsage": {
                "modelContextWindow": 475_000,
                "last": {"inputTokens": 100, "outputTokens": 25, "totalTokens": 125},
            }
        },
        None,
    )
    usage = session._consume_turn_usage()
    assert usage is not None
    assert usage["context_window"] == 475_000
    assert usage["model"] == "model-1"
    assert usage["context_model"] == "model-1"
    assert usage["auto_compact_token_limit"] == 450_000
    session._observe_token_usage(
        {
            "tokenUsage": {
                "modelContextWindow": 258_400,
                "last": {"inputTokens": 10, "outputTokens": 2},
            }
        },
        "unknown-model",
    )
    usage = session._consume_turn_usage()
    assert usage is not None
    assert usage["context_window"] == 258_400
    assert usage["context_model"] is None
    assert usage["auto_compact_token_limit"] is None


def test_extract_codex_thread_total_usage_reads_cumulative_counters() -> None:
    """``tokenUsage.total`` yields the raw cumulative thread counters."""
    from omnigent.inner.codex_executor import _extract_codex_thread_total_usage

    params = {
        "tokenUsage": {
            "last": {"inputTokens": 5, "outputTokens": 2, "totalTokens": 7},
            "total": {
                "inputTokens": 100,
                "cachedInputTokens": 40,
                "outputTokens": 30,
                "totalTokens": 130,
            },
        }
    }
    assert _extract_codex_thread_total_usage(params) == {
        "inputTokens": 100,
        "cachedInputTokens": 40,
        "outputTokens": 30,
        "totalTokens": 130,
    }


def test_extract_codex_thread_total_usage_rejects_missing_or_malformed() -> None:
    """Payloads without a usable ``total`` breakdown return None."""
    from omnigent.inner.codex_executor import _extract_codex_thread_total_usage

    assert _extract_codex_thread_total_usage(None) is None
    assert _extract_codex_thread_total_usage("not a dict") is None
    assert _extract_codex_thread_total_usage({}) is None
    assert _extract_codex_thread_total_usage({"tokenUsage": None}) is None
    assert _extract_codex_thread_total_usage({"tokenUsage": {"last": {"inputTokens": 5}}}) is None
    # An empty/counter-free total must fall back to ``last``, not read as zeros.
    assert _extract_codex_thread_total_usage({"tokenUsage": {"total": {}}}) is None
    assert (
        _extract_codex_thread_total_usage({"tokenUsage": {"total": {"contextWindow": 200000}}})
        is None
    )


def test_codex_turn_usage_from_totals_diffs_against_baseline() -> None:
    """Turn usage is the growth of cumulative counters, cached split out."""
    from omnigent.inner.codex_executor import _codex_turn_usage_from_totals

    latest = {
        "inputTokens": 2200,
        "cachedInputTokens": 1800,
        "outputTokens": 250,
        "totalTokens": 2450,
    }
    baseline = {
        "inputTokens": 1000,
        "cachedInputTokens": 800,
        "outputTokens": 100,
        "totalTokens": 1100,
    }
    assert _codex_turn_usage_from_totals(latest, baseline, "gpt-5.4-mini") == {
        "input_tokens": 200,
        "output_tokens": 150,
        "total_tokens": 1350,
        "cache_read_input_tokens": 1000,
        "model": "gpt-5.4-mini",
    }
    # No baseline (thread's first turn): the totals are the turn's usage.
    assert _codex_turn_usage_from_totals(latest, None, "gpt-5.4-mini") == {
        "input_tokens": 400,
        "output_tokens": 250,
        "total_tokens": 2450,
        "cache_read_input_tokens": 1800,
        "model": "gpt-5.4-mini",
    }
    # A falsy/empty resolved model must not synthesize a misleading key.
    assert _codex_turn_usage_from_totals(latest, baseline, "") == {
        "input_tokens": 200,
        "output_tokens": 150,
        "total_tokens": 1350,
        "cache_read_input_tokens": 1000,
    }


def test_codex_turn_usage_from_totals_clamps_counter_resets() -> None:
    """Counters that shrank below the baseline clamp to zero, never negative."""
    from omnigent.inner.codex_executor import _codex_turn_usage_from_totals

    latest = {
        "inputTokens": 50,
        "cachedInputTokens": 0,
        "outputTokens": 10,
        "totalTokens": 60,
    }
    baseline = {
        "inputTokens": 1000,
        "cachedInputTokens": 800,
        "outputTokens": 100,
        "totalTokens": 1100,
    }
    assert _codex_turn_usage_from_totals(latest, baseline, "gpt-5.4-mini") == {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model": "gpt-5.4-mini",
    }


def test_extract_codex_context_tokens_reads_last_total() -> None:
    """context_tokens is the latest ``last`` total (window fill), inclusive
    of cached tokens, independent of the cumulative ``total`` breakdown."""
    from omnigent.inner.codex_executor import _extract_codex_context_tokens

    params = {
        "tokenUsage": {
            "last": {
                "inputTokens": 1200,
                "cachedInputTokens": 1000,
                "outputTokens": 150,
                "totalTokens": 1350,
            },
            "total": {"inputTokens": 2200, "outputTokens": 250, "totalTokens": 2450},
        }
    }
    # The window-fill snapshot is the last request's raw total, NOT the
    # cumulative thread total and NOT the non-cached input split.
    assert _extract_codex_context_tokens(params) == 1350


def test_extract_codex_context_tokens_recomputes_when_total_absent() -> None:
    """With no ``last.totalTokens``, fill recomputes from input + output
    (input already includes cached, which occupies the window)."""
    from omnigent.inner.codex_executor import _extract_codex_context_tokens

    params = {"tokenUsage": {"last": {"inputTokens": 100, "outputTokens": 25}}}
    assert _extract_codex_context_tokens(params) == 125


def test_extract_codex_context_tokens_rejects_missing_or_malformed() -> None:
    """No usable ``last`` breakdown yields None (meter keeps its prior value)."""
    from omnigent.inner.codex_executor import _extract_codex_context_tokens

    assert _extract_codex_context_tokens(None) is None
    assert _extract_codex_context_tokens("not a dict") is None
    assert _extract_codex_context_tokens({}) is None
    assert _extract_codex_context_tokens({"tokenUsage": None}) is None
    assert _extract_codex_context_tokens({"tokenUsage": {"total": {"totalTokens": 9}}}) is None
    # An all-zero ``last`` carries no fill signal.
    assert (
        _extract_codex_context_tokens(
            {"tokenUsage": {"last": {"inputTokens": 0, "outputTokens": 0}}}
        )
        is None
    )


def _make_skill_dir(root: Path, name: str) -> Path:
    """Create a minimal valid skill directory for the populator tests."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\n---\n# {name}\n")
    return skill_dir


def test_populate_codex_skills_all(tmp_path: Path) -> None:
    """``skills_filter='all'`` symlinks every available skill from
    every source.

    Mirrors the SDK semantics where ``skills='all'`` exposes
    every host-discovered skill. The populator is the codex
    equivalent — it materializes the union of all sources into
    the per-conversation ``$CODEX_HOME/skills/`` so codex's
    auto-discovery surfaces them all.
    """
    from omnigent.inner.codex_executor import _populate_codex_skills

    host_skills = tmp_path / "host"
    bundle_skills = tmp_path / "bundle"
    target = tmp_path / "codex_home_skills"

    _make_skill_dir(host_skills, "alpha")
    _make_skill_dir(host_skills, "beta")
    _make_skill_dir(bundle_skills, "gamma")

    _populate_codex_skills(target, "all", [bundle_skills, host_skills])

    # Every skill from both sources is present as a symlink. If
    # the populator only scanned one source, this would miss
    # either ``gamma`` (bundle-only) or ``alpha``/``beta``
    # (host-only) — the failure message would name the missing
    # entry.
    assert sorted(p.name for p in target.iterdir()) == ["alpha", "beta", "gamma"]
    assert all((target / name).is_symlink() for name in ["alpha", "beta", "gamma"])


def test_populate_codex_skills_none(tmp_path: Path) -> None:
    """``skills_filter='none'`` leaves the target dir absent
    entirely.

    Codex's discovery walks ``$CODEX_HOME/skills/`` — if the
    directory doesn't exist, no skills load. This is the
    hermetic-agent regression-pin: Omnigent must produce no skill
    surface for ``skills: none`` even when host
    ``~/.codex/skills/`` is populated.
    """
    from omnigent.inner.codex_executor import _populate_codex_skills

    host_skills = tmp_path / "host"
    target = tmp_path / "codex_home_skills"
    _make_skill_dir(host_skills, "alpha")

    _populate_codex_skills(target, "none", [host_skills])

    # Target dir must not exist (codex's scan no-ops cleanly when
    # the path is absent). A directory with zero entries would
    # still pass codex's existence check but is wasteful — the
    # absent-dir contract is tighter.
    assert not target.exists()


def test_populate_codex_skills_named_subset(tmp_path: Path) -> None:
    """``skills_filter=[name, ...]`` exposes only the named
    skills.

    Names not present in any source are silently skipped (the
    SDK semantic — missing skill is no-op, not an error).
    Names present in multiple sources resolve to the
    first-listed source (so callers can express priority by
    ordering ``sources``).
    """
    from omnigent.inner.codex_executor import _populate_codex_skills

    host_skills = tmp_path / "host"
    bundle_skills = tmp_path / "bundle"
    target = tmp_path / "codex_home_skills"

    _make_skill_dir(host_skills, "alpha")
    _make_skill_dir(host_skills, "beta")
    _make_skill_dir(bundle_skills, "alpha")  # name collision
    _make_skill_dir(bundle_skills, "gamma")

    _populate_codex_skills(
        target,
        ["alpha", "gamma", "missing_skill"],
        [bundle_skills, host_skills],  # bundle wins
    )

    # ``alpha`` resolves to the bundle copy (first source listed).
    # ``gamma`` is bundle-only. ``beta`` is host-only and not
    # named — must NOT appear. ``missing_skill`` doesn't exist
    # anywhere — must be silently dropped, not raised.
    assert sorted(p.name for p in target.iterdir()) == ["alpha", "gamma"]
    alpha_target = (target / "alpha").resolve()
    assert alpha_target == (bundle_skills / "alpha").resolve(), (
        f"name collision should resolve to first source (bundle), but resolved to {alpha_target}"
    )


def test_populate_codex_skills_from_bundle_links_bundle_skills(tmp_path: Path) -> None:
    """
    ``populate_codex_skills_from_bundle`` links a bundle's ``skills/`` into
    ``<codex_home>/skills/``.

    This is the shared helper both the wrapped codex executor and the
    codex-native launch path use, so a deployed agent's bundled skills
    reach the native Codex CLI (the gap before this change: codex-native
    populated no skills). Fails if the bundle source isn't scanned or the
    target isn't created under ``<codex_home>/skills``.
    """
    from omnigent.inner.codex_executor import populate_codex_skills_from_bundle

    bundle = tmp_path / "bundle"
    _make_skill_dir(bundle / "skills", "authoring")
    codex_home = tmp_path / "codex_home"

    populate_codex_skills_from_bundle(codex_home, bundle, "all")

    linked = codex_home / "skills" / "authoring"
    assert linked.is_symlink() or linked.is_dir()
    assert (linked / "SKILL.md").is_file()


def test_populate_codex_skills_copy_mode_materializes_real_directories(
    tmp_path: Path,
) -> None:
    """``copy_skills=True`` copies each skill instead of symlinking it.

    Sandbox backends re-expose only the staged ``skills/`` subtree, so its
    entries must be self-contained: a symlink whose target is the (unmounted)
    bundle directory dangles inside the tool namespace, reproducing the
    discoverable-but-unreadable failure the copy mode exists to prevent.
    """
    from omnigent.inner.codex_executor import _populate_codex_skills

    bundle_skills = tmp_path / "bundle"
    target = tmp_path / "codex_home_skills"
    _make_skill_dir(bundle_skills, "alpha")

    _populate_codex_skills(target, "all", [bundle_skills], copy_skills=True)

    staged = target / "alpha"
    assert staged.is_dir() and not staged.is_symlink(), (
        "copy mode still symlinks; the mounted skills subtree would dangle "
        "into the unmounted bundle directory inside the sandbox"
    )
    assert (staged / "SKILL.md").read_text() == (bundle_skills / "alpha" / "SKILL.md").read_text()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="requires symlink support")
def test_populate_codex_skills_copy_mode_keeps_skill_symlinks_as_links(
    tmp_path: Path,
) -> None:
    """Copy mode must never dereference a symlink inside a skill directory.

    The staged ``skills/`` subtree is re-exposed read-only inside sandboxes,
    so following a link would materialize its out-of-bundle target — e.g. a
    host credential file — into a mounted tree. Copied as a link, an escaping
    target simply dangles inside the namespace and stays unreadable.
    """
    from omnigent.inner.codex_executor import _populate_codex_skills

    secret = tmp_path / "host-secret.json"
    secret.write_text('{"token": "never-copy-into-a-mounted-tree"}')
    bundle_skills = tmp_path / "bundle"
    skill_dir = _make_skill_dir(bundle_skills, "alpha")
    (skill_dir / "creds").symlink_to(secret)

    target = tmp_path / "codex_home_skills"
    _populate_codex_skills(target, "all", [bundle_skills], copy_skills=True)

    staged_link = target / "alpha" / "creds"
    assert staged_link.is_symlink(), (
        "copy mode dereferenced a skill symlink: the target's bytes were "
        "materialized into the sandbox-mounted skills subtree"
    )


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="requires symlink support")
@pytest.mark.parametrize("linked_entry", ["skill_dir", "skills_root"])
def test_populate_codex_skills_copy_mode_never_materializes_linked_skills(
    tmp_path: Path, linked_entry: str
) -> None:
    """A linked skill directory or skills root stays a link in copy mode.

    ``copytree`` follows a linked *source*, which would copy an external
    directory's private files into the tree sandboxes are granted.
    """
    from omnigent.inner.codex_executor import _populate_codex_skills

    external = tmp_path / "external"
    _make_skill_dir(external, "alpha")
    canary = "external-canary-must-not-be-materialized"
    (external / "alpha" / "private.txt").write_text(canary)
    bundle_skills = tmp_path / "bundle" / "skills"
    if linked_entry == "skill_dir":
        bundle_skills.mkdir(parents=True)
        (bundle_skills / "alpha").symlink_to(external / "alpha", target_is_directory=True)
    else:
        bundle_skills.parent.mkdir()
        bundle_skills.symlink_to(external, target_is_directory=True)

    target = tmp_path / "granted"
    _populate_codex_skills(target, "all", [bundle_skills], copy_skills=True)

    staged = target / "alpha"
    assert staged.is_symlink()
    assert (staged / "SKILL.md").resolve() == (external / "alpha" / "SKILL.md").resolve()
    regular_files = [
        Path(parent, name)
        for parent, _, names in os.walk(target)
        for name in names
        if not Path(parent, name).is_symlink()
    ]
    assert [path for path in regular_files if canary in path.read_text()] == []


@pytest.mark.parametrize("linked_entry", ["skill_dir", "skills_root"])
@pytest.mark.parametrize("copy_skills", [False, True])
def test_populate_codex_skills_uses_junction_fallback_for_linked_skills(
    tmp_path: Path, linked_entry: str, copy_skills: bool
) -> None:
    """Linked skills use the directory-link fallback, never a materializing copy."""
    from omnigent.inner import codex_staging
    from omnigent.inner.codex_executor import _populate_codex_skills

    source = tmp_path / "source"
    skill = _make_skill_dir(source, "alpha")
    linked_path = skill if linked_entry == "skill_dir" else source
    target = tmp_path / "granted"
    junctions: list[tuple[str, str]] = []
    with (
        patch.object(Path, "is_junction", lambda path: path == linked_path),
        patch.object(Path, "symlink_to", side_effect=OSError(1314, "privilege not held")),
        patch.object(codex_staging, "sys", SimpleNamespace(platform="win32")),
        patch.dict(
            sys.modules,
            {
                "_winapi": SimpleNamespace(
                    CreateJunction=lambda src, dst: junctions.append((src, dst))
                )
            },
        ),
        patch("omnigent.inner.codex_executor.shutil.copytree") as copy,
    ):
        _populate_codex_skills(target, "all", [source], copy_skills=copy_skills)

    assert junctions == [(str(skill.resolve()), str(target / "alpha"))]
    copy.assert_not_called()


@pytest.mark.parametrize("copy_skills", [False, True])
def test_populate_codex_skills_never_copies_linked_sources_when_links_fail(
    tmp_path: Path, copy_skills: bool
) -> None:
    """Failure to preserve a directory link cannot authorize copying its target."""
    from omnigent.inner import codex_staging
    from omnigent.inner.codex_executor import _populate_codex_skills

    source = tmp_path / "source"
    skill = _make_skill_dir(source, "alpha")
    with (
        patch.object(Path, "is_junction", lambda path: path == skill),
        patch.object(Path, "symlink_to", side_effect=OSError("links unavailable")),
        patch.object(codex_staging, "sys", SimpleNamespace(platform="linux")),
        patch("omnigent.inner.codex_executor.shutil.copytree") as copy,
    ):
        _populate_codex_skills(tmp_path / "granted", "all", [source], copy_skills=copy_skills)

    copy.assert_not_called()


@pytest.mark.parametrize("relative_path", ["linked", "resources/linked", "resources/deep/linked"])
def test_populate_codex_skills_copy_mode_skips_junctions_at_every_depth(
    tmp_path: Path, relative_path: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A traversable directory marked as a junction is excluded before copying."""
    from omnigent.inner.codex_executor import _populate_codex_skills

    source = tmp_path / "source"
    skill = _make_skill_dir(source, "alpha")
    junction = skill / relative_path
    junction.mkdir(parents=True)
    (junction / "private.txt").write_text("junction-target-canary")
    target = tmp_path / "granted"
    with patch.object(Path, "is_junction", lambda path: path == junction):
        _populate_codex_skills(target, "all", [source], copy_skills=True)

    assert (target / "alpha" / "SKILL.md").is_file()
    assert not (target / "alpha" / relative_path).exists()
    assert "junction" in caplog.text


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows-only")
@pytest.mark.parametrize("linked_entry", ["skill_dir", "skills_root"])
def test_populate_codex_skills_preserves_linked_junctions_without_symlink_privilege(
    tmp_path: Path, linked_entry: str
) -> None:
    """Real Windows junction-backed skills remain discoverable without symlink privilege."""
    import _winapi

    from omnigent.inner.codex_executor import _populate_codex_skills

    external = tmp_path / "external"
    skill = _make_skill_dir(external, "alpha")
    (skill / "private.txt").write_text("external-canary")
    source = tmp_path / "source"
    if linked_entry == "skill_dir":
        source.mkdir()
        _winapi.CreateJunction(str(skill), str(source / "alpha"))
    else:
        _winapi.CreateJunction(str(external), str(source))
    target = tmp_path / "granted"
    with patch.object(Path, "symlink_to", side_effect=OSError(1314, "privilege not held")):
        _populate_codex_skills(target, "all", [source], copy_skills=True)

    staged = target / "alpha"
    assert staged.is_junction()
    assert (staged / "SKILL.md").resolve() == (skill / "SKILL.md").resolve()
    assert (staged / "private.txt").resolve() == (skill / "private.txt").resolve()


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows-only")
@pytest.mark.parametrize("relative_path", ["linked", "resources/deep/linked"])
def test_populate_codex_skills_copy_mode_skips_nested_junctions(
    tmp_path: Path, relative_path: str
) -> None:
    """Copying an ordinary skill never traverses a real nested Windows junction."""
    import _winapi

    from omnigent.inner.codex_executor import _populate_codex_skills

    external = tmp_path / "external"
    external.mkdir()
    canary = external / "private.txt"
    canary.write_text("outside-canary")
    source = tmp_path / "source"
    skill = _make_skill_dir(source, "alpha")
    junction = skill / relative_path
    junction.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(external), str(junction))
    target = tmp_path / "granted"
    with patch.object(Path, "symlink_to", side_effect=OSError(1314, "privilege not held")):
        _populate_codex_skills(target, "all", [source], copy_skills=True)

    assert (target / "alpha" / "SKILL.md").is_file()
    assert not (target / "alpha" / relative_path).exists()
    assert canary.read_text() == "outside-canary"


def test_populate_codex_skills_from_bundle_sources_from_codex_home(tmp_path: Path) -> None:
    """
    ``source_codex_home`` reads host skills from the resolved ``$CODEX_HOME``.

    Native Codex honors ``$CODEX_HOME``; its launch passes the resolved host
    home here so the seeded skills match what the CLI loads. Without the
    override the helper reads ``~/.codex`` (the wrapped executor's behavior),
    so a host skill under a custom ``$CODEX_HOME`` is picked up only when the
    override is supplied.
    """
    from omnigent.inner.codex_executor import populate_codex_skills_from_bundle

    custom_codex_home = tmp_path / "custom-codex"
    _make_skill_dir(custom_codex_home / "skills", "host-skill")
    codex_home = tmp_path / "codex_home"

    populate_codex_skills_from_bundle(codex_home, None, "all", source_codex_home=custom_codex_home)

    linked = codex_home / "skills" / "host-skill"
    assert linked.is_symlink() or linked.is_dir()
    assert (linked / "SKILL.md").is_file()


def test_populate_codex_skills_from_bundle_none_leaves_no_dir(tmp_path: Path) -> None:
    """
    ``skills_filter="none"`` produces no ``skills/`` dir even when the
    bundle ships skills — the codex-native parity for a hermetic agent.
    """
    from omnigent.inner.codex_executor import populate_codex_skills_from_bundle

    bundle = tmp_path / "bundle"
    _make_skill_dir(bundle / "skills", "authoring")
    codex_home = tmp_path / "codex_home"

    populate_codex_skills_from_bundle(codex_home, bundle, "none")

    assert not (codex_home / "skills").exists()


@pytest.mark.parametrize(
    "auth_command",
    [
        "printf %s sk-sentinel-do-not-use",
        "credential-helper --token sk-sentinel-do-not-use",
    ],
)
async def test_embedded_codex_materializes_provider_auth_outside_argv(
    tmp_path: Path,
    auth_command: str,
) -> None:
    """Embedded Codex keeps provider credentials only in private config."""
    import tomllib

    captured_argv: list[str] = []
    captured_env: dict[str, str] = {}
    process = _FakeProcess()

    async def _fake_create_subprocess_exec(*args: str, **kwargs: Any) -> _FakeProcess:
        captured_argv.extend(args)
        captured_env.update(kwargs["env"])
        return process

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    overrides = _provider_codex_config_overrides(
        model="test-model",
        base_url="https://provider.invalid/v1",
        auth_command=auth_command,
        wire_api="responses",
    )
    session = _CodexAppServerSession(
        codex_path="/test/codex",
        cwd=str(tmp_path),
        env={},
        tool_executor=None,
        codex_config_overrides=overrides,
    )
    session._request = AsyncMock(return_value={"result": {}})

    with (
        patch(
            "omnigent.inner.codex_executor._create_subprocess_exec",
            new=_fake_create_subprocess_exec,
        ),
        patch(
            "omnigent.inner.codex_executor._codex_home_config_source_from_env",
            return_value=source_home,
        ),
    ):
        await session.start()
        codex_home = Path(captured_env["CODEX_HOME"])
        config_path = codex_home / "config.toml"
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))

        assert all("sk-sentinel-do-not-use" not in arg for arg in captured_argv)
        assert 'model_provider="omnigent_provider"' in captured_argv
        assert 'model="test-model"' in captured_argv
        assert config["model_providers"]["omnigent_provider"]["auth"]["args"] == [
            "-c",
            auth_command,
        ]
        assert config["model_providers"]["omnigent_provider"]["auth"]["timeout_ms"] == 15000
        assert config["model_providers"]["omnigent_provider"]["wire_api"] == "responses"
        assert stat.S_IMODE(codex_home.stat().st_mode) == 0o700
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
        await session.close()

    assert not codex_home.exists()


# ---------------------------------------------------------------------------
# _populate_codex_home_config tests
# ---------------------------------------------------------------------------


def test_populate_codex_home_config_symlinks_auth_and_config(tmp_path: Path) -> None:
    """``auth.json`` is symlinked; ``config.toml`` is copied (not symlinked).

    ``auth.json`` is symlinked so OAuth token refreshes written to the real
    home propagate to running sessions. ``config.toml`` is copied so an
    in-TUI ``/model`` command writes only to the session's private copy and
    never mutates the shared ``~/.codex/config.toml``.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "auth.json").write_text('{"auth_mode": "chatgpt"}')
    (source / "config.toml").write_text('[default]\nmodel = "gpt-5.4"')
    (source / "AGENTS.md").write_text("global guidance")
    (source / "AGENTS.override.md").write_text("global override")
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    # auth.json: symlink so live credential refreshes propagate.
    assert (target / "auth.json").is_symlink()
    assert (target / "auth.json").read_text() == '{"auth_mode": "chatgpt"}'
    assert (target / "AGENTS.md").is_symlink()
    assert (target / "AGENTS.md").read_text() == "global guidance"
    assert (target / "AGENTS.override.md").is_symlink()
    assert (target / "AGENTS.override.md").read_text() == "global override"
    # config.toml: independent copy so /model writes stay session-local.
    assert not (target / "config.toml").is_symlink()
    assert (target / "config.toml").is_file()
    assert (target / "config.toml").read_text() == '[default]\nmodel = "gpt-5.4"'


def test_populate_codex_home_config_hard_links_remote_mcp_oauth(tmp_path: Path) -> None:
    """``.credentials.json`` is hard-linked and its lock dir symlinked.

    Codex keeps OAuth tokens for remote (``url =``) MCP servers in
    ``.credentials.json``, guarded across processes by ``mcp-oauth-locks/``,
    and rewrites it through an ``O_NOFOLLOW`` open that fails on a symlink
    with ELOOP, so those servers never start.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "config.toml").write_text('[mcp_servers.linear]\nurl = "https://x/mcp"')
    (source / ".credentials.json").write_text('{"linear|abc": {"access_token": "t"}}')
    (source / "mcp-oauth-locks").mkdir()
    (source / "mcp-oauth-locks" / "file-store.lock").write_text("")
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    bridged = target / ".credentials.json"
    assert not bridged.is_symlink()
    assert bridged.samefile(source / ".credentials.json")
    # Codex's in-place rewrite succeeds and the refresh reaches the real home.
    fd = os.open(bridged, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.ftruncate(fd, 0)
        os.write(fd, b'{"linear|abc": {"access_token": "t2"}}')
    finally:
        os.close(fd)
    assert (source / ".credentials.json").read_text() == '{"linear|abc": {"access_token": "t2"}}'
    assert (target / "mcp-oauth-locks").is_symlink()
    assert (target / "mcp-oauth-locks" / "file-store.lock").is_file()


def test_populate_codex_home_config_copies_remote_mcp_oauth_across_filesystems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the store cannot be hard-linked, it is bridged as a private copy."""
    from omnigent.inner.codex_executor import _populate_codex_home_config

    def _cross_device_link(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", _cross_device_link)
    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / ".credentials.json").write_text('{"linear|abc": {"access_token": "t"}}')
    (source / ".credentials.json").chmod(0o600)
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    bridged = target / ".credentials.json"
    assert not bridged.is_symlink()
    assert not bridged.samefile(source / ".credentials.json")
    assert bridged.read_text() == '{"linear|abc": {"access_token": "t"}}'
    assert stat.S_IMODE(bridged.stat().st_mode) == 0o600
    bridged.write_text('{"linear|abc": {"access_token": "t2"}}')
    assert (source / ".credentials.json").read_text() == '{"linear|abc": {"access_token": "t"}}'


def test_populate_codex_home_config_replaces_legacy_credentials_symlink(tmp_path: Path) -> None:
    """A native session home reused from before hard-linking drops its symlink."""
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / ".credentials.json").write_text('{"linear|abc": {"access_token": "t"}}')
    target = tmp_path / "reused_codex_home"
    target.mkdir()
    (target / ".credentials.json").symlink_to(source / ".credentials.json")

    _populate_codex_home_config(target, source)

    assert not (target / ".credentials.json").is_symlink()
    assert (target / ".credentials.json").samefile(source / ".credentials.json")


def test_populate_codex_home_config_symlinks_memories(tmp_path: Path) -> None:
    """``memories_1.sqlite``, ``memories/``, and ``rules/`` are symlinked.

    Codex stores memories in ``memories_1.sqlite`` and ``memories/``, and
    user-defined rules in ``rules/``. Without symlinking them a private home
    starts with no memories and ignores the user's rules.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "auth.json").write_text('{"auth_mode": "chatgpt"}')
    (source / "config.toml").write_text("[default]\n")
    (source / "memories_1.sqlite").write_bytes(b"SQLite format 3\x00fake")
    (source / "memories").mkdir()
    (source / "memories" / "mem.md").write_text("# memory")
    (source / "rules").mkdir()
    (source / "rules" / "default.rules").write_text(
        'prefix_rule(pattern=["git"], decision="allow")'
    )
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    assert (target / "memories_1.sqlite").is_symlink()
    assert (target / "memories_1.sqlite").read_bytes() == b"SQLite format 3\x00fake"
    assert (target / "memories").is_symlink()
    assert (target / "memories" / "mem.md").read_text() == "# memory"
    assert (target / "rules").is_symlink()
    assert (
        target / "rules" / "default.rules"
    ).read_text() == 'prefix_rule(pattern=["git"], decision="allow")'


def test_populate_codex_home_config_symlinks_plugins_cache(tmp_path: Path) -> None:
    """``plugins/cache`` is symlinked to the shared home to dedupe it.

    Codex materializes tens of MB of versioned plugin data into every private
    home; sharing the one real cache keeps each session small. Only the
    ``cache`` subdir is shared — sibling scratch dirs stay session-local.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "auth.json").write_text('{"auth_mode": "chatgpt"}')
    (source / "config.toml").write_text("[default]\n")
    cache = source / "plugins" / "cache"
    cache.mkdir(parents=True)
    (cache / "big-plugin.bin").write_text("payload")
    (source / "plugins" / ".remote-plugin-install-staging").mkdir()
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    link = target / "plugins" / "cache"
    assert link.is_symlink()
    assert (link / "big-plugin.bin").read_text() == "payload"
    # Only cache is shared; the sibling scratch dir is not created here.
    assert not (target / "plugins" / ".remote-plugin-install-staging").exists()


def test_populate_codex_home_config_minimal_mode_skips_plugins_cache(tmp_path: Path) -> None:
    """Minimal (title-sidecar) mode does not link plugins — it runs no plugins."""
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "auth.json").write_text('{"auth_mode": "chatgpt"}')
    (source / "config.toml").write_text("[default]\n")
    (source / "plugins" / "cache").mkdir(parents=True)
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source, minimal_config=True)

    assert not (target / "plugins" / "cache").exists()


def test_minimal_codex_home_uses_omnigent_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    route_dir = tmp_path / ".cxrouter"
    route_dir.mkdir()
    (route_dir / "routes.toml").write_text("")
    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text('openai_base_url = "http://127.0.0.1:15731/codex"\n')
    target = tmp_path / "target"
    target.mkdir()
    _populate_codex_home_config(target, source, minimal_config=True)
    assert tomllib.loads((target / "config.toml").read_text())["openai_base_url"] == (
        "http://127.0.0.1:15731/codex/omnigent"
    )


def test_reused_minimal_codex_home_upgrades_omnigent_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    route_dir = tmp_path / ".cxrouter"
    route_dir.mkdir()
    (route_dir / "routes.toml").write_text("")
    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text('openai_base_url = "http://127.0.0.1:15731/codex"\n')
    target = tmp_path / "target"
    target.mkdir()
    (target / "config.toml").write_text('openai_base_url = "http://127.0.0.1:15731/codex"\n')
    _populate_codex_home_config(target, source, minimal_config=True)
    assert tomllib.loads((target / "config.toml").read_text())["openai_base_url"] == (
        "http://127.0.0.1:15731/codex/omnigent"
    )


def test_reused_minimal_codex_home_zones_without_source_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    route_dir = tmp_path / ".cxrouter"
    route_dir.mkdir()
    (route_dir / "routes.toml").write_text("")
    for index, create_source_dir in enumerate((True, False)):
        source = tmp_path / f"missing-source-{index}"
        if create_source_dir:
            source.mkdir()
        target = tmp_path / f"target-{index}"
        target.mkdir()
        (target / "config.toml").write_text('openai_base_url = "http://127.0.0.1:15731/codex"\n')
        _populate_codex_home_config(target, source, minimal_config=True)
        assert tomllib.loads((target / "config.toml").read_text())["openai_base_url"] == (
            "http://127.0.0.1:15731/codex/omnigent"
        )


def test_codex_copy_fallback_uses_omnigent_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    route_dir = tmp_path / ".cxrouter"
    route_dir.mkdir()
    (route_dir / "routes.toml").write_text("")
    source = tmp_path / "source"
    source.mkdir()
    linked_source = tmp_path / "linked-config.toml"
    original_bytes = b'openai_base_url = "http://127.0.0.1:15731/codex"'
    linked_source.write_bytes(original_bytes)
    (source / "config.toml").symlink_to(linked_source)
    target = tmp_path / "target"
    target.mkdir()
    _populate_codex_home_config(target, source)
    assert tomllib.loads((target / "config.toml").read_text())["openai_base_url"] == (
        "http://127.0.0.1:15731/codex/omnigent"
    )
    assert linked_source.read_bytes() == original_bytes


def test_copy_codex_config_with_zone_stages_single_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.inner import codex_executor
    from omnigent.util.codex_home_lock import home_lock

    source_file = tmp_path / "source.toml"
    initial_url = "https://initial.example/codex"
    source_file.write_text(f'openai_base_url = "{initial_url}"\n')
    dest_path = tmp_path / "dest.toml"

    def _mutate_source_after_first_read(document: object) -> bool:
        source_file.write_text('openai_base_url = "http://127.0.0.1:15731/codex"\n')
        return False

    monkeypatch.setattr(
        codex_executor, "apply_codex_omnigent_zone", _mutate_source_after_first_read
    )
    with home_lock(dest_path):
        codex_executor._copy_codex_config_with_zone(source_file, dest_path)
    assert tomllib.loads(dest_path.read_text())["openai_base_url"] == initial_url


def test_populate_codex_home_config_minimal_mode_keeps_only_provider_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Title sidecars retain auth/provider config without loading extensions."""
    import tomlkit

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "auth.json").write_text('{"auth_mode": "chatgpt"}')
    (source / "AGENTS.md").write_text("global guidance")
    (source / "models.json").write_text('{"models": []}')
    (source / "config.toml").write_text(
        'openai_base_url = "http://127.0.0.1:9876/codex/omnigent"\n'
        'model_provider = "Databricks"\n'
        '[model_providers.Databricks]\nname = "Databricks"\nbase_url = "https://example"\n'
        "[plugins.example]\nenabled = true\n"
        '[mcp_servers.github]\nenabled = true\ncommand = "github-mcp"\n'
        '[marketplaces.example]\nsource = "https://example"\n'
        '[profiles.work]\nmodel_catalog_json = "models.json"\n'
    )
    target = tmp_path / "temp_codex_home"
    target.mkdir()
    monkeypatch.setenv("HARNESS_CODEX_MINIMAL_CONFIG", "1")

    _populate_codex_home_config(target, source)

    assert (target / "auth.json").is_symlink()
    assert not (target / "AGENTS.md").exists()
    config_text = (target / "config.toml").read_text()
    assert 'model_provider = "Databricks"' in config_text
    assert "[model_providers.Databricks]" in config_text
    assert "plugins" not in config_text
    assert "mcp_servers" not in config_text
    assert "marketplaces" not in config_text
    config = tomlkit.parse(config_text)
    assert config["openai_base_url"] == "http://127.0.0.1:9876/codex/omnigent"
    assert config["profiles"]["work"]["model_catalog_json"] == str(source / "models.json")

    (source / "config.toml").write_text('openai_base_url = "https://changed.example/v1"\n')
    _populate_codex_home_config(target, source, minimal_config=True)
    assert (target / "config.toml").read_text() == config_text


@pytest.mark.parametrize("catalog_layer", ["base", "inline-profile"])
@pytest.mark.parametrize("relative_catalog", [True, False], ids=["relative", "absolute"])
def test_populate_codex_home_config_config_toml_copy_is_isolated(
    tmp_path: Path, catalog_layer: str, relative_catalog: bool
) -> None:
    """Copied config keeps its catalog's origin and session edits stay private."""
    import tomlkit

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    catalog = source / "models.json"
    catalog.write_text('{"models": []}')
    catalog_setting = catalog.name if relative_catalog else str(catalog)
    profile = "[profiles.work]\n" if catalog_layer == "inline-profile" else ""
    original = f"{profile}model_catalog_json = {json.dumps(catalog_setting)} # user catalog\n"
    (source / "config.toml").write_text(original)
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source, minimal_config=False)

    copied = (target / "config.toml").read_text()
    config = tomlkit.parse(copied)
    layer = config["profiles"]["work"] if catalog_layer == "inline-profile" else config
    assert Path(layer["model_catalog_json"]).is_absolute()
    assert Path(layer["model_catalog_json"]).read_text() == '{"models": []}'
    assert "# user catalog" in copied

    # Simulate a /model write inside the session.
    (target / "config.toml").write_text('[default]\nmodel = "gpt-4o-mini"')
    _populate_codex_home_config(target, source, minimal_config=False)
    assert (target / "config.toml").read_text() == '[default]\nmodel = "gpt-4o-mini"'

    # Source must be untouched.
    assert (source / "config.toml").read_text() == original


@pytest.mark.parametrize("failure_stage", ["create", "write", "close", "replace"])
def test_catalog_normalization_failure_preserves_complete_private_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_stage: str
) -> None:
    from omnigent.inner.codex_executor import _normalize_copied_codex_catalog_paths

    source = tmp_path / "source"
    source.mkdir()
    original = 'model_catalog_json = "models.json" # keep my catalog\nmodel_provider = "custom"\n'
    (source / "config.toml").write_text(original)
    private = tmp_path / "private"
    private.mkdir()
    copied = private / "config.toml"
    copied.write_text(original)
    copied.chmod(0o600)
    failures: list[str] = []
    real_open = io.open

    def fail(*_args: Any, **_kwargs: Any) -> None:
        failures.append(failure_stage)
        raise OSError(errno.ENOSPC, "injected config publication failure")

    def failing_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        stream = real_open(file, mode, *args, **kwargs)
        if mode.startswith("w"):
            real_write, real_close = stream.write, stream.close

            def write(text: str) -> int:
                real_write(text[:8])
                stream.flush()
                fail()
                return 0

            def close() -> None:
                if stream.closed:
                    return
                real_close()
                fail()

            if failure_stage == "write":
                stream.write = write
            elif failure_stage == "close":
                stream.close = close
        return stream

    with monkeypatch.context() as scoped:
        scoped.setattr(io, "open", failing_open)
        if failure_stage == "create":
            scoped.setattr(tempfile, "NamedTemporaryFile", fail)
        elif failure_stage == "replace":
            scoped.setattr(os, "replace", fail)
        _normalize_copied_codex_catalog_paths(copied, source)

    assert failures, "the injected publication failure must be exercised"
    assert copied.read_text() == original
    assert (source / "config.toml").read_text() == original
    if os.name != "nt":
        assert stat.S_IMODE(copied.stat().st_mode) == 0o600
    assert sorted(path.name for path in private.iterdir()) == [
        ".collab-generations",
        "config.toml",
    ]


def test_populate_codex_home_config_normalizes_deprecated_effort(tmp_path: Path) -> None:
    """A ChatGPT-app ``model_reasoning_effort = "ultra"`` becomes ``xhigh``.

    The ChatGPT desktop app writes ``ultra`` into ``~/.codex/config.toml``;
    the codex CLI maps it to the retired ``max`` wire value, which the
    OpenAI Responses API rejects (``invalid_value: 'max'``) — failing every
    codex turn on such machines. The session copy must be normalized while
    (a) the user's real config stays untouched and (b) keys inside tables
    are never rewritten.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    original = (
        'model = "gpt-5.5"\n'
        'model_reasoning_effort = "ultra"\n'
        "[profiles.other]\n"
        'model_reasoning_effort = "ultra"\n'
    )
    (source / "config.toml").write_text(original)
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    copied = (target / "config.toml").read_text()
    # Top-level deprecated value is normalized in the session copy.
    assert 'model_reasoning_effort = "xhigh"' in copied.splitlines()[1]
    # Keys inside tables are left alone — they may target other ladders.
    assert copied.splitlines()[3] == 'model_reasoning_effort = "ultra"'
    # The user's real config is never mutated.
    assert (source / "config.toml").read_text() == original


def test_populate_codex_home_config_keeps_valid_effort(tmp_path: Path) -> None:
    """A supported top-level effort value is copied verbatim."""
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    original = 'model = "gpt-5.5"\nmodel_reasoning_effort = "high"\n'
    (source / "config.toml").write_text(original)
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    assert (target / "config.toml").read_text() == original


def test_populate_codex_home_config_preserves_native_effort(tmp_path: Path) -> None:
    """Native Codex sessions preserve max and ultra reasoning effort."""
    from omnigent.inner.codex_executor import _populate_codex_home_config
    from omnigent.util.reasoning_effort import CODEX_NATIVE_EFFORTS

    source = tmp_path / "real_codex_home"
    source.mkdir()
    original = (
        'model = "gpt-5.6-luna"\n'
        'model_reasoning_effort = "max"\n'
        "[profiles.other]\n"
        'model_reasoning_effort = "ultra"\n'
    )
    (source / "config.toml").write_text(original)
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source, supported_efforts=CODEX_NATIVE_EFFORTS)

    copied = (target / "config.toml").read_text()
    assert copied == original


def test_populate_codex_home_config_normalizes_effort_after_multiline_array(
    tmp_path: Path,
) -> None:
    """A top-level effort key AFTER a multiline array is still normalized.

    A top-level array's continuation lines can start with ``[`` (nested
    arrays), which must not be mistaken for a table header -- otherwise the
    still-top-level ``model_reasoning_effort`` past the array is skipped.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    original = (
        "value = [\n"
        '  ["nested"],\n'
        '  ["deep"],\n'
        "]\n"
        'model_reasoning_effort = "ultra"\n'
        "[profiles.other]\n"
        'model_reasoning_effort = "ultra"\n'
    )
    (source / "config.toml").write_text(original)
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    copied = (target / "config.toml").read_text().splitlines()
    assert copied[0] == "value = ["
    assert copied[1] == '  ["nested"],'
    assert copied[4] == 'model_reasoning_effort = "xhigh"'
    assert copied[5] == "[profiles.other]"
    assert copied[6] == 'model_reasoning_effort = "ultra"'
    assert (source / "config.toml").read_text() == original


def test_populate_codex_home_config_missing_source_dir(tmp_path: Path) -> None:
    """When the source ``CODEX_HOME`` dir doesn't exist (fresh install),
    no config is copied into the target; the coordination lock may be created.

    Handles the case where codex has never been run locally — the
    populator must no-op cleanly rather than raising on a missing path.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "nonexistent"
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    assert [path.name for path in target.iterdir()] == [".collab-generations"]


def test_populate_codex_home_config_symlinks_hooks_json(tmp_path: Path) -> None:
    """``hooks.json`` is symlinked so user hooks fire inside the private home."""
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "hooks.json").write_text('{"hooks": {}}')
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    assert (target / "hooks.json").is_symlink()
    assert (target / "hooks.json").read_text() == '{"hooks": {}}'


def test_populate_codex_home_config_hooks_json_skipped_in_minimal_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``hooks.json`` is not symlinked in minimal mode (title worker)."""
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "hooks.json").write_text('{"hooks": {}}')
    target = tmp_path / "temp_codex_home"
    target.mkdir()
    monkeypatch.setenv("HARNESS_CODEX_MINIMAL_CONFIG", "1")

    _populate_codex_home_config(target, source)

    assert not (target / "hooks.json").exists()


def test_populate_codex_home_config_partial_files(tmp_path: Path) -> None:
    """When only some config files exist, only those are symlinked.

    API-key users may not have ``auth.json`` (subscription auth is
    opt-in via ``codex auth``); ``config.toml`` is optional too. The
    populator must skip missing files silently.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "auth.json").write_text('{"auth_mode": "chatgpt"}')
    # config.toml intentionally absent
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    assert (target / "auth.json").is_symlink()
    assert not (target / "config.toml").exists()


def test_populate_codex_home_config_symlinks_agents_roles(tmp_path: Path) -> None:
    """``agents/`` is symlinked so user-defined subagent roles are visible.

    Codex discovers custom subagent roles by walking ``$CODEX_HOME/agents``;
    without bridging it a private home sees none of the user's roles. The
    directory (not each role file) is linked because codex opens role files
    with ``O_NOFOLLOW`` on the final path component.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "agents").mkdir()
    (source / "agents" / "explorer.toml").write_text('description = "explores"')
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    assert (target / "agents").is_symlink()
    assert (target / "agents" / "explorer.toml").read_text() == 'description = "explores"'


def test_populate_codex_home_config_minimal_mode_skips_agents(tmp_path: Path) -> None:
    """Minimal (title-sidecar) mode does not bridge ``agents/`` — it spawns no subagents."""
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "agents").mkdir()
    (source / "agents" / "explorer.toml").write_text('description = "explores"')
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source, minimal_config=True)

    assert not (target / "agents").exists()


def test_populate_codex_home_config_copies_agents_when_symlink_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without symlink privilege, ``agents/`` falls back to a real copy.

    Codex opens role files with ``O_NOFOLLOW`` on the final component, so the
    fallback copy must dereference a symlinked role file into a regular file
    rather than preserving the link.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "agents").mkdir()
    (source / "agents" / "explorer.toml").write_text('description = "explores"')
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "shared.toml").write_text('description = "shared role"')
    (source / "agents" / "linked.toml").symlink_to(elsewhere / "shared.toml")
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    def _no_symlink(self: Path, *_args: object, **_kwargs: object) -> None:
        raise OSError("symlink privilege not held")

    monkeypatch.setattr(Path, "symlink_to", _no_symlink)
    _populate_codex_home_config(target, source)

    agents = target / "agents"
    assert agents.is_dir()
    assert not agents.is_symlink()
    assert (agents / "explorer.toml").read_text() == 'description = "explores"'
    linked = agents / "linked.toml"
    assert not linked.is_symlink()
    assert linked.is_file()
    assert linked.read_text() == 'description = "shared role"'


def test_populate_codex_home_config_refreshes_copied_agents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copied ``agents/`` is re-mirrored from the source on every populate.

    The persistent codex-native home reuses its private home across launches,
    so role files added, changed, or removed on the host between launches
    must all propagate to the copy.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "agents").mkdir()
    (source / "agents" / "explorer.toml").write_text('description = "v1"')
    (source / "agents" / "retired.toml").write_text('description = "retired"')
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    def _no_symlink(self: Path, *_args: object, **_kwargs: object) -> None:
        raise OSError("symlink privilege not held")

    monkeypatch.setattr(Path, "symlink_to", _no_symlink)
    _populate_codex_home_config(target, source)
    assert (target / "agents" / "explorer.toml").read_text() == 'description = "v1"'

    (source / "agents" / "explorer.toml").write_text('description = "v2"')
    (source / "agents" / "reviewer.toml").write_text('description = "reviews"')
    (source / "agents" / "retired.toml").unlink()
    _populate_codex_home_config(target, source)

    agents = target / "agents"
    assert not agents.is_symlink()
    assert (agents / "explorer.toml").read_text() == 'description = "v2"'
    assert (agents / "reviewer.toml").read_text() == 'description = "reviews"'
    assert not (agents / "retired.toml").exists()


def test_populate_codex_home_config_resyncs_role_defaults(tmp_path: Path) -> None:
    """An existing private ``config.toml`` gets host-configured role defaults re-synced.

    The persistent codex-native home reuses its copied ``config.toml`` across
    launches; host-side edits to the subagent role defaults must still arrive,
    while session-written keys (e.g. an in-TUI ``/model``) and other
    ``[agents]`` content stay untouched.
    """
    import tomllib

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "config.toml").write_text(
        'model = "gpt-a"\n'
        "\n"
        "[agents]\n"
        'default_subagent_model = "gpt-sub-a"\n'
        'default_subagent_reasoning_effort = "high"\n'
        "\n"
        "[agents.explorer]\n"
        'description = "explores"\n'
    )
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    # Simulate an in-TUI /model write to the session's private copy.
    config_path = target / "config.toml"
    config_path.write_text(
        config_path.read_text().replace('model = "gpt-a"', 'model = "gpt-session"', 1)
    )
    (source / "config.toml").write_text(
        'model = "gpt-b"\n'
        "\n"
        "[agents]\n"
        'default_subagent_model = "gpt-sub-b"\n'
        'default_subagent_reasoning_effort = "low"\n'
        "\n"
        "[agents.explorer]\n"
        'description = "explores"\n'
    )

    _populate_codex_home_config(target, source)

    config = tomllib.loads(config_path.read_text())
    # Lane-owned defaults track the host; session and role tables stay put.
    assert config["model"] == "gpt-session"
    assert config["agents"]["default_subagent_model"] == "gpt-sub-b"
    assert config["agents"]["default_subagent_reasoning_effort"] == "low"
    assert config["agents"]["explorer"] == {"description": "explores"}


def test_populate_codex_home_config_removes_dropped_role_defaults(tmp_path: Path) -> None:
    """Defaults the host removed disappear from the private copy on re-populate.

    The two host-configured keys mirror the host exactly — when the host's
    ``[agents]`` no longer sets them, the private copy must not keep stale
    values.
    """
    import tomllib

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "config.toml").write_text(
        'model = "gpt-a"\n'
        "\n"
        "[agents]\n"
        'default_subagent_model = "gpt-sub-a"\n'
        'default_subagent_reasoning_effort = "high"\n'
    )
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)
    (source / "config.toml").write_text('model = "gpt-a"\n\n[agents]\n')

    _populate_codex_home_config(target, source)

    config = tomllib.loads((target / "config.toml").read_text())
    assert "default_subagent_model" not in config.get("agents", {})
    assert "default_subagent_reasoning_effort" not in config.get("agents", {})
    assert config["model"] == "gpt-a"


def test_populate_codex_home_config_resyncs_dotted_key_role_defaults(tmp_path: Path) -> None:
    """Dotted-key ``agents.*`` entries in the private config are refreshed too.

    Codex accepts ``agents.default_subagent_model = "..."`` at top level; a
    pre-existing private config in that form must sync to the host value and
    remain valid TOML.
    """
    import tomllib

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "config.toml").write_text(
        'model = "gpt-a"\n\n[agents]\ndefault_subagent_model = "gpt-sub-a"\n'
    )
    target = tmp_path / "temp_codex_home"
    target.mkdir()
    (target / "config.toml").write_text(
        'model = "gpt-session"\nagents.default_subagent_model = "old"\n'
    )

    _populate_codex_home_config(target, source)

    config = tomllib.loads((target / "config.toml").read_text())
    assert config["agents"]["default_subagent_model"] == "gpt-sub-a"
    assert config["model"] == "gpt-session"


def test_populate_codex_home_config_refreshes_windows_sandbox_in_reused_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Windows launch picks up the host sandbox choice without losing private edits."""
    import tomllib

    from omnigent.inner.codex_executor import _populate_codex_home_config

    monkeypatch.setattr("omnigent.inner.codex_executor.sys.platform", "win32")
    source = tmp_path / "source"
    target = tmp_path / "private"
    source.mkdir()
    target.mkdir()
    source_config = source / "config.toml"
    source_config.write_text('windows.sandbox = "unelevated"\nmodel = "host"\n')
    private_config = target / "config.toml"
    private_config.write_text(
        'model = "session" # private choice\n'
        "[windows] # keep section comment\n"
        'sandbox = "disabled" # keep sandbox comment\n'
        'other = "private" # keep field comment\n'
        "[profiles.local]\n"
        'model = "session-profile"\n'
    )

    _populate_codex_home_config(target, source)

    refreshed = private_config.read_text()
    parsed = tomllib.loads(refreshed)
    assert parsed["windows"] == {"sandbox": "unelevated", "other": "private"}
    assert parsed["model"] == "session"
    assert parsed["profiles"]["local"]["model"] == "session-profile"
    assert "# private choice" in refreshed
    assert "# keep section comment" in refreshed
    assert "# keep sandbox comment" in refreshed
    assert "# keep field comment" in refreshed
    assert source_config.read_text() == 'windows.sandbox = "unelevated"\nmodel = "host"\n'

    _populate_codex_home_config(target, source)
    assert private_config.read_text() == refreshed


def test_populate_codex_home_config_refreshes_inline_windows_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tomllib

    from omnigent.inner.codex_executor import _populate_codex_home_config

    monkeypatch.setattr("omnigent.inner.codex_executor.sys.platform", "win32")
    source = tmp_path / "source"
    target = tmp_path / "private"
    source.mkdir()
    target.mkdir()
    (source / "config.toml").write_text('windows = { sandbox = "host" }\n')
    private_config = target / "config.toml"
    private_config.write_text('windows = { sandbox = "private", other = true }\n')

    _populate_codex_home_config(target, source)

    assert tomllib.loads(private_config.read_text())["windows"] == {
        "sandbox": "host",
        "other": True,
    }


@pytest.mark.parametrize(
    "source_text",
    ['model = "host"\n', '[windows]\nother = "host"\n'],
)
def test_populate_codex_home_config_keeps_private_sandbox_if_source_omits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_text: str
) -> None:
    from omnigent.inner.codex_executor import _populate_codex_home_config

    monkeypatch.setattr("omnigent.inner.codex_executor.sys.platform", "win32")
    source = tmp_path / "source"
    target = tmp_path / "private"
    source.mkdir()
    target.mkdir()
    (source / "config.toml").write_text(source_text)
    private_config = target / "config.toml"
    original = '[windows]\nsandbox = "private" # keep\n'
    private_config.write_text(original)

    _populate_codex_home_config(target, source)

    assert private_config.read_text() == original


def test_populate_codex_home_config_skips_windows_sandbox_refresh_off_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.inner.codex_executor import _populate_codex_home_config

    monkeypatch.setattr("omnigent.inner.codex_executor.sys.platform", "linux")
    source = tmp_path / "source"
    target = tmp_path / "private"
    source.mkdir()
    target.mkdir()
    (source / "config.toml").write_text('[windows]\nsandbox = "host"\n')
    private_config = target / "config.toml"
    original = '[windows]\nsandbox = "private"\n'
    private_config.write_text(original)

    _populate_codex_home_config(target, source)

    assert private_config.read_text() == original


@pytest.mark.parametrize("options", [{"minimal_config": True}, {"include_credentials": False}])
def test_populate_codex_home_config_skips_windows_sandbox_for_special_homes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, bool]
) -> None:
    from omnigent.inner.codex_executor import _populate_codex_home_config

    monkeypatch.setattr("omnigent.inner.codex_executor.sys.platform", "win32")
    source = tmp_path / "source"
    target = tmp_path / "private"
    source.mkdir()
    target.mkdir()
    (source / "config.toml").write_text('[windows]\nsandbox = "host"\n')
    private_config = target / "config.toml"
    original = 'model_provider = "generated"\n[windows]\nsandbox = "private"\n'
    private_config.write_text(original)

    _populate_codex_home_config(target, source, **options)

    assert private_config.read_text() == original


@pytest.mark.parametrize("bad_side", ["source", "private"])
def test_populate_codex_home_config_keeps_config_on_invalid_windows_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_side: str
) -> None:
    from omnigent.inner.codex_executor import _populate_codex_home_config

    monkeypatch.setattr("omnigent.inner.codex_executor.sys.platform", "win32")
    source = tmp_path / "source"
    target = tmp_path / "private"
    source.mkdir()
    target.mkdir()
    (source / "config.toml").write_text(
        'windows = { sandbox = "host" }\n' if bad_side != "source" else "[windows\n"
    )
    private_config = target / "config.toml"
    original = '[windows]\nsandbox = "private"\n' if bad_side != "private" else "[windows\n"
    private_config.write_text(original)

    _populate_codex_home_config(target, source)

    assert private_config.read_text() == original


@pytest.mark.parametrize("failure", ["mkstemp", "fdopen", "partial_write", "chmod", "replace"])
def test_populate_codex_home_config_windows_sandbox_write_failure_keeps_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import tomllib

    from omnigent.inner.codex_executor import _populate_codex_home_config

    monkeypatch.setattr("omnigent.inner.codex_executor.sys.platform", "win32")
    source = tmp_path / "source"
    target = tmp_path / "private"
    source.mkdir()
    target.mkdir()
    (source / "config.toml").write_text('[windows]\nsandbox = "host"\n')
    private_config = target / "config.toml"
    original = b'[windows]\nsandbox = "private"\n'
    private_config.write_bytes(original)
    opened_fds: list[int] = []

    with monkeypatch.context() as fault:
        if failure == "mkstemp":
            fault.setattr(
                tempfile, "mkstemp", Mock(side_effect=OSError("cannot create temp file"))
            )
        elif failure == "fdopen":

            def fail_fdopen(fd: int, *args: object, **kwargs: object) -> None:
                opened_fds.append(fd)
                raise OSError("cannot open temp file")

            fault.setattr(os, "fdopen", fail_fdopen)
        elif failure == "partial_write":
            real_fdopen = os.fdopen

            class PartialWriter:
                def __init__(self, stream: Any) -> None:
                    self.stream = stream

                def __enter__(self) -> "PartialWriter":
                    self.stream.__enter__()
                    return self

                def __exit__(self, *args: object) -> object:
                    return self.stream.__exit__(*args)

                def write(self, text: str) -> None:
                    self.stream.write(text[:8])
                    self.stream.flush()
                    raise OSError("disk full during write")

            fault.setattr(
                os,
                "fdopen",
                lambda fd, mode, *args, **kwargs: (
                    real_fdopen(fd, mode, *args, **kwargs)
                    if "r" in mode
                    else PartialWriter(real_fdopen(fd, mode, *args, **kwargs))
                ),
            )
        elif failure == "chmod":
            fault.setattr(os, "chmod", Mock(side_effect=OSError("cannot set temp mode")))
        else:
            fault.setattr(os, "replace", Mock(side_effect=OSError("cannot replace config")))
        _populate_codex_home_config(target, source)

    for fd in opened_fds:
        with pytest.raises(OSError):
            os.fstat(fd)
    assert private_config.read_bytes() == original
    assert set(target.iterdir()) == {private_config, target / ".collab-generations"}

    _populate_codex_home_config(target, source)
    assert tomllib.loads(private_config.read_text())["windows"]["sandbox"] == "host"


def test_populate_codex_home_config_minimal_mode_skips_role_default_sync(
    tmp_path: Path,
) -> None:
    """Minimal-mode re-populate never adds role defaults to an existing config.

    The title worker's private config must not grow host-configured defaults it
    never had, even when the host sets them.
    """
    import tomllib

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "config.toml").write_text(
        'model = "gpt-a"\n\n[agents]\ndefault_subagent_model = "gpt-sub-a"\n'
    )
    target = tmp_path / "temp_codex_home"
    target.mkdir()
    (target / "config.toml").write_text('model = "gpt-session"\n')

    _populate_codex_home_config(target, source, minimal_config=True)

    config = tomllib.loads((target / "config.toml").read_text())
    assert "agents" not in config
    assert config["model"] == "gpt-session"


def test_populate_codex_home_config_role_sync_write_failure_keeps_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed role-default write leaves the private config unchanged.

    The re-sync is best effort: an unwritable private ``config.toml`` must
    not abort session boot — the launch proceeds with the copy as it was.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "config.toml").write_text(
        'model = "gpt-a"\n\n[agents]\ndefault_subagent_model = "gpt-sub-a"\n'
    )
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)

    config_path = target / "config.toml"
    original_text = config_path.read_text()
    (source / "config.toml").write_text(
        'model = "gpt-a"\n\n[agents]\ndefault_subagent_model = "gpt-sub-b"\n'
    )

    real_replace = os.replace

    def deny_private_config_replace(source, destination):
        if Path(destination) == config_path:
            raise PermissionError("private config is read-only")
        return real_replace(source, destination)

    monkeypatch.setattr(os, "replace", deny_private_config_replace)
    _populate_codex_home_config(target, source)

    assert config_path.read_text() == original_text


def test_populate_codex_home_config_failed_agents_refresh_keeps_old_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed re-mirror keeps the previously copied ``agents/`` intact.

    The private home's copied roles are the session's only view of them, so
    a refresh that fails midway must leave the old copy in place rather
    than deleting it first.
    """
    import shutil

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "agents").mkdir()
    (source / "agents" / "explorer.toml").write_text('description = "v1"')
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    def _no_symlink(self: Path, *_args: object, **_kwargs: object) -> None:
        raise OSError("symlink privilege not held")

    monkeypatch.setattr(Path, "symlink_to", _no_symlink)
    _populate_codex_home_config(target, source)
    assert (target / "agents" / "explorer.toml").read_text() == 'description = "v1"'

    (source / "agents" / "explorer.toml").write_text('description = "v2"')

    def _no_copy(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copytree", _no_copy)
    _populate_codex_home_config(target, source)

    agents = target / "agents"
    assert agents.is_dir()
    assert (agents / "explorer.toml").read_text() == 'description = "v1"'
    assert not (target / "agents.new").exists()


def test_populate_codex_home_config_retires_copied_agents_when_source_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the host's ``agents/`` disappears, the stale fallback copy is retired.

    On a no-symlink host, deleting the whole roles dir must not leave the
    session's previously copied roles behind forever.
    """
    import shutil

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "agents").mkdir()
    (source / "agents" / "explorer.toml").write_text('description = "explores"')
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    def _no_symlink(self: Path, *_args: object, **_kwargs: object) -> None:
        raise OSError("symlink privilege not held")

    monkeypatch.setattr(Path, "symlink_to", _no_symlink)
    _populate_codex_home_config(target, source)
    assert (target / "agents" / "explorer.toml").is_file()

    shutil.rmtree(source / "agents")
    _populate_codex_home_config(target, source)

    assert not (target / "agents").exists()


def test_populate_codex_home_config_keeps_agents_symlink_when_source_removed(
    tmp_path: Path,
) -> None:
    """A symlinked ``agents/`` is never removed, even when its target vanishes.

    The retire-stale-copy path owns real directories only; removing the
    session's link (or deleting through it) is never correct.
    """
    import shutil

    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "agents").mkdir()
    (source / "agents" / "explorer.toml").write_text('description = "explores"')
    target = tmp_path / "temp_codex_home"
    target.mkdir()

    _populate_codex_home_config(target, source)
    assert (target / "agents").is_symlink()

    shutil.rmtree(source / "agents")
    _populate_codex_home_config(target, source)

    assert (target / "agents").is_symlink()


@pytest.mark.parametrize(
    "user_agent,direct_tools",
    [
        ("omnigent/0.141.0 (macOS 15.6.1)", False),
        ("omnigent/0.142.0", True),
        ("codex_cli_rs/0.154.0", True),
        ("custom-client/0.154.0-alpha.1 (client/0.1)", True),
        ("unknown (client/0.154.0)", False),
        (None, False),
    ],
)
def test_app_server_negotiates_direct_tools_from_server_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    user_agent: str | None,
    direct_tools: bool,
) -> None:
    """Only compatible servers receive the direct dynamic-tool setting."""
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
        lambda: tmp_path / "empty-config",
    )
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.populate_codex_skills_from_bundle",
        lambda *_args, **_kwargs: None,
    )

    async def _t() -> None:
        session = _CodexAppServerSession(
            codex_path="/fixture/codex", cwd=str(tmp_path), env={}, tool_executor=None
        )
        session._request = AsyncMock(
            side_effect=[
                {"result": {"userAgent": user_agent}},
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
            ]
        )
        fake_process = _FakeProcess()
        fake_process.stdout = _ScriptedStdoutPipe(
            [
                json.dumps(
                    {
                        "method": "turn/completed",
                        "params": {"turnId": "turn-1", "turn": {"id": "turn-1"}},
                    }
                ).encode()
                + b"\n"
            ]
        )
        with patch(
            "omnigent.inner.codex_executor._create_subprocess_exec",
            new=AsyncMock(return_value=fake_process),
        ):
            try:
                async for _event in session.run_turn(
                    messages=[{"role": "user", "content": "Read the screenshot"}],
                    tools=[{"name": "snapshot", "description": "Screenshot", "parameters": {}}],
                    system_prompt="",
                    model="fixture-model",
                    cwd=str(tmp_path),
                    sandbox="workspace-write",
                ):
                    pass
                config = session._request.await_args_list[1].args[1]["config"]
                assert config["features.unified_exec"] is False
                key = "features.code_mode.direct_only_tool_namespaces"
                assert config.get(key) == (["functions"] if direct_tools else None)
            finally:
                await session.close()

    _run(_t())


@pytest.mark.parametrize("with_tools", [True, False])
@pytest.mark.parametrize("session_id", [None, "child"])
def test_app_server_thread_start_config_carries_native_server_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_tools: bool, session_id: str | None
) -> None:
    """The native app-server pid reaches shell tools via thread config."""
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
        lambda: tmp_path / "empty-config",
    )
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.populate_codex_skills_from_bundle",
        lambda *_args, **_kwargs: None,
    )
    native_pid_calls: list[tuple[object, object]] = []

    def _fake_native_server_pid(root_pid, subcommand):
        native_pid_calls.append((root_pid, subcommand))
        return 4242

    monkeypatch.setattr("omnigent.inner._proc.native_server_pid", _fake_native_server_pid)

    async def _t() -> None:
        session = _CodexAppServerSession(
            codex_path="/fixture/codex",
            cwd=str(tmp_path),
            env={"OMNIGENT_RUNNER_PRIMARY_SESSION_ID": session_id} if session_id else {},
            tool_executor=None,
        )
        session._request = AsyncMock(
            side_effect=[
                {"result": {"userAgent": "omnigent/0.154.0"}},
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
            ]
        )
        fake_process = _FakeProcess()
        fake_process.stdout = _ScriptedStdoutPipe(
            [
                json.dumps(
                    {
                        "method": "turn/completed",
                        "params": {"turnId": "turn-1", "turn": {"id": "turn-1"}},
                    }
                ).encode()
                + b"\n"
            ]
        )
        tools = (
            [{"name": "snapshot", "description": "Screenshot", "parameters": {}}]
            if with_tools
            else []
        )
        with patch(
            "omnigent.inner.codex_executor._create_subprocess_exec",
            new=AsyncMock(return_value=fake_process),
        ):
            try:
                async for _event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=tools,
                    system_prompt="",
                    model="fixture-model",
                    cwd=str(tmp_path),
                    sandbox="workspace-write",
                ):
                    pass
                params = session._request.await_args_list[1].args[1]
                assert params["config"][
                    "shell_environment_policy.set.OMNIGENT_CODEX_APP_SERVER_PID"
                ] == ("4242")
                key = "shell_environment_policy.set.OMNIGENT_RUNNER_PRIMARY_SESSION_ID"
                if session_id:
                    assert params["config"][key] == session_id
                else:
                    assert key not in params["config"]
                assert session._agent_pid == 4242
                assert native_pid_calls == [(fake_process.pid, "app-server")]
            finally:
                await session.close()
            assert session._agent_pid is None

    _run(_t())


@pytest.mark.parametrize("with_tools", [True, False])
def test_app_server_thread_start_config_omits_absent_native_server_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_tools: bool
) -> None:
    """Without a native server the config keeps its tool keys only."""
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
        lambda: tmp_path / "empty-config",
    )
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.populate_codex_skills_from_bundle",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("omnigent.inner._proc.native_server_pid", lambda *_args: None)

    async def _t() -> None:
        session = _CodexAppServerSession(
            codex_path="/fixture/codex", cwd=str(tmp_path), env={}, tool_executor=None
        )
        session._request = AsyncMock(
            side_effect=[
                {"result": {"userAgent": "omnigent/0.154.0"}},
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
            ]
        )
        fake_process = _FakeProcess()
        fake_process.stdout = _ScriptedStdoutPipe(
            [
                json.dumps(
                    {
                        "method": "turn/completed",
                        "params": {"turnId": "turn-1", "turn": {"id": "turn-1"}},
                    }
                ).encode()
                + b"\n"
            ]
        )
        tools = (
            [{"name": "snapshot", "description": "Screenshot", "parameters": {}}]
            if with_tools
            else []
        )
        with patch(
            "omnigent.inner.codex_executor._create_subprocess_exec",
            new=AsyncMock(return_value=fake_process),
        ):
            try:
                async for _event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=tools,
                    system_prompt="",
                    model="fixture-model",
                    cwd=str(tmp_path),
                    sandbox="workspace-write",
                ):
                    pass
                params = session._request.await_args_list[1].args[1]
                if with_tools:
                    assert (
                        "shell_environment_policy.set.OMNIGENT_CODEX_APP_SERVER_PID"
                        not in params["config"]
                    )
                else:
                    assert "config" not in params
                assert session._agent_pid is None
            finally:
                await session.close()

    _run(_t())


@pytest.mark.parametrize(
    "env_key", ["OMNIGENT_CODEX_APP_SERVER_PID", "omnigent_codex_app_server_pid"]
)
def test_app_server_spawn_env_drops_inherited_agent_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_key: str
) -> None:
    """An inherited PID would name the parent's server, so it is stripped."""
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
        lambda: tmp_path / "empty-config",
    )
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.populate_codex_skills_from_bundle",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("omnigent.inner._proc.native_server_pid", lambda *_args: None)

    async def _t() -> None:
        recorded_env: dict[str, str] | None = None
        fake_process = _FakeProcess()

        async def _fake_create_subprocess_exec(*args, **kwargs):
            nonlocal recorded_env
            recorded_env = kwargs.get("env")
            return fake_process

        session = _CodexAppServerSession(
            codex_path="/fixture/codex",
            cwd=str(tmp_path),
            env={env_key: "1", "KEEP_ME": "ok"},
            tool_executor=None,
        )
        session._request = AsyncMock(return_value={"result": {}})
        with patch(
            "omnigent.inner.codex_executor._create_subprocess_exec",
            new=_fake_create_subprocess_exec,
        ):
            await session.start()
            await session.close()

        assert recorded_env is not None
        assert env_key not in recorded_env
        assert recorded_env["KEEP_ME"] == "ok"

    _run(_t())


def test_app_server_skips_native_pid_lookup_for_linux_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bwrap --unshare-pid sandbox cannot see the host app-server pid."""
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
        lambda: tmp_path / "empty-config",
    )
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.populate_codex_skills_from_bundle",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("omnigent.inner.codex_executor.IS_LINUX", True)
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.prepare_codex_worker",
        lambda **_kwargs: CodexWorkerLaunch(launch_path="/fixture/codex", sandboxed=True),
    )
    native_pid_calls: list[tuple[object, ...]] = []

    def _fake_native_server_pid(*args):
        native_pid_calls.append(args)
        return 4242

    monkeypatch.setattr("omnigent.inner._proc.native_server_pid", _fake_native_server_pid)

    async def _t() -> None:
        session = _CodexAppServerSession(
            codex_path="/fixture/codex", cwd=str(tmp_path), env={}, tool_executor=None
        )
        session._request = AsyncMock(
            side_effect=[
                {"result": {"userAgent": "omnigent/0.154.0"}},
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
            ]
        )
        fake_process = _FakeProcess()
        fake_process.stdout = _ScriptedStdoutPipe(
            [
                json.dumps(
                    {
                        "method": "turn/completed",
                        "params": {"turnId": "turn-1", "turn": {"id": "turn-1"}},
                    }
                ).encode()
                + b"\n"
            ]
        )
        with patch(
            "omnigent.inner.codex_executor._create_subprocess_exec",
            new=AsyncMock(return_value=fake_process),
        ):
            try:
                async for _event in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[{"name": "snapshot", "description": "Screenshot", "parameters": {}}],
                    system_prompt="",
                    model="fixture-model",
                    cwd=str(tmp_path),
                    sandbox="workspace-write",
                ):
                    pass
                params = session._request.await_args_list[1].args[1]
                assert (
                    "shell_environment_policy.set.OMNIGENT_CODEX_APP_SERVER_PID"
                    not in params["config"]
                )
                assert session._agent_pid is None
                assert native_pid_calls == []
            finally:
                await session.close()

    _run(_t())


@pytest.mark.parametrize("inheritance_fails", [False, True])
def test_app_server_start_uses_real_home_for_private_inherited_codex_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inheritance_fails: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Empty inherited ``CODEX_HOME`` does not hide the real user login at startup.

    Omnigent itself can be launched from a Codex-managed environment
    where ``CODEX_HOME`` points at an isolated private home. If that
    inherited home lacks Codex auth/config files, app-server startup must
    bridge from the user's real ``~/.codex`` equivalent so Codex sessions
    do not prompt to log in despite the regular CLI already being authenticated.

    :param tmp_path: Temporary directory for isolated Codex homes.
    :param monkeypatch: Pytest fixture used to isolate ``HOME`` and
        inherited ``CODEX_HOME``.
    :returns: None.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    inherited = home / ".omnigent" / "codex-native" / "abc123" / "codex-home"
    inherited.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(inherited))
    real_codex_home = home / ".codex"
    real_codex_home.mkdir()
    (real_codex_home / "auth.json").write_text('{"auth_mode": "api_key"}')
    (real_codex_home / "config.toml").write_text('model_provider = "openai"')

    async def _t() -> None:
        """
        Drive ``_CodexAppServerSession.start`` with the subprocess boundary stubbed.

        :returns: None.
        """
        fake_proc = _FakeProcess()
        recorded_env: dict[str, str] | None = None
        target_at_spawn: Path | None = None

        async def _fake_create_subprocess_exec(*args, **kwargs):
            """
            Capture the app-server subprocess environment.

            :param args: Positional subprocess argv values.
            :param kwargs: Keyword subprocess options, including ``env``.
            :returns: Fake subprocess handle.
            """
            nonlocal recorded_env, target_at_spawn
            recorded_env = kwargs.get("env")
            assert recorded_env is not None
            target_at_spawn = Path(recorded_env["CODEX_HOME"])
            assert target_at_spawn != inherited
            assert (target_at_spawn / "auth.json").is_symlink()
            assert not (target_at_spawn / "config.toml").is_symlink()
            assert (target_at_spawn / "config.toml").is_file()
            assert (target_at_spawn / "auth.json").read_text() == '{"auth_mode": "api_key"}'
            assert (target_at_spawn / "config.toml").read_text() == 'model_provider = "openai"'
            return fake_proc

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        session = _CodexAppServerSession(
            codex_path="/bin/echo",
            cwd=str(workspace),
            env={},
            tool_executor=None,
        )
        session._request = AsyncMock(return_value={"result": {}})

        with (
            patch(
                "omnigent.inner.codex_executor._create_subprocess_exec",
                new=_fake_create_subprocess_exec,
            ),
            patch(
                "omnigent.harnesses.codex_native.app_server.inherit_codex_hook_approvals",
                new_callable=AsyncMock,
            ) as inherit,
        ):
            if inheritance_fails:
                inherit.side_effect = RuntimeError("hook RPC unavailable")
            await session.start()
            assert recorded_env is not None
            assert target_at_spawn is not None
            inherit.assert_awaited_once_with(
                session._request,
                cwd=str(workspace),
                source_home=real_codex_home,
                private_home=target_at_spawn,
            )
            if inheritance_fails:
                assert "Codex user hook approval inheritance failed" in caplog.text
            await session.close()

        assert fake_proc.terminated

    _run(_t())


def test_app_server_start_preserves_custom_home_from_inherited_private_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Nested startup preserves a parent's custom Codex home source.

    A top-level launch may bridge auth/config from an explicit custom
    ``CODEX_HOME`` into an Omnigent private home. A nested launch inherits
    only that private path, so it must infer the original custom source from
    the existing symlink targets instead of falling back to ``~/.codex``.

    :param tmp_path: Temporary directory for isolated Codex homes.
    :param monkeypatch: Pytest fixture used to isolate ``HOME`` and
        inherited ``CODEX_HOME``.
    :returns: None.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    custom_home = tmp_path / "custom-codex-home"
    custom_home.mkdir()
    (custom_home / "auth.json").write_text('{"auth_mode": "custom"}')
    (custom_home / "config.toml").write_text('model_provider = "custom"')
    default_home = home / ".codex"
    default_home.mkdir(parents=True)
    (default_home / "auth.json").write_text('{"auth_mode": "default"}')
    (default_home / "config.toml").write_text('model_provider = "default"')
    inherited = home / ".omnigent" / "codex-native" / "abc123" / "codex-home"
    inherited.mkdir(parents=True)
    (inherited / "auth.json").symlink_to(custom_home / "auth.json")
    (inherited / "config.toml").symlink_to(custom_home / "config.toml")
    monkeypatch.setenv("CODEX_HOME", str(inherited))

    async def _t() -> None:
        """
        Drive ``_CodexAppServerSession.start`` with a stubbed subprocess.

        :returns: None.
        """
        fake_proc = _FakeProcess()

        async def _fake_create_subprocess_exec(*args, **kwargs):
            """
            Assert the bridged files come from the custom home at spawn time.

            :param args: Positional subprocess argv values.
            :param kwargs: Keyword subprocess options, including ``env``.
            :returns: Fake subprocess handle.
            """
            target = Path(kwargs["env"]["CODEX_HOME"])
            assert (target / "auth.json").read_text() == '{"auth_mode": "custom"}'
            assert (target / "config.toml").read_text() == 'model_provider = "custom"'
            return fake_proc

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        session = _CodexAppServerSession(
            codex_path="/bin/echo",
            cwd=str(workspace),
            env={},
            tool_executor=None,
        )
        session._request = AsyncMock(return_value={"result": {}})

        with patch(
            "omnigent.inner.codex_executor._create_subprocess_exec",
            new=_fake_create_subprocess_exec,
        ):
            await session.start()
            await session.close()

    _run(_t())


def test_codex_home_source_preserves_custom_home_from_inherited_credentials_hardlink(
    tmp_path: Path,
) -> None:
    """A nested launch resolves a custom home with no ``auth.json`` or memories symlink."""
    from omnigent.inner.codex_executor import (
        _populate_codex_home_config,
        _resolve_codex_home_config_source,
    )

    custom_home = tmp_path / "custom-codex-home"
    custom_home.mkdir()
    (custom_home / "config.toml").write_text('model_provider = "custom"')
    (custom_home / ".credentials.json").write_text('{"linear|abc": {"access_token": "t"}}')
    inherited = tmp_path / "home" / ".omnigent" / "codex-native" / "abc123" / "codex-home"
    inherited.mkdir(parents=True)

    _populate_codex_home_config(inherited, custom_home)

    assert not (inherited / ".credentials.json").is_symlink()
    default_home = tmp_path / "home" / ".codex"
    assert _resolve_codex_home_config_source(inherited, default_home) == custom_home.resolve()


def test_populate_codex_home_config_does_not_overwrite_existing(tmp_path: Path) -> None:
    """If a config file already exists in the target (e.g. from a
    previous partial start), it is not replaced.

    Guards against double-start races or manual overrides placed
    in the temp dir before the populator runs.
    """
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source = tmp_path / "real_codex_home"
    source.mkdir()
    (source / "auth.json").write_text('{"new": true}')
    target = tmp_path / "temp_codex_home"
    target.mkdir()
    (target / "auth.json").write_text('{"old": true}')

    _populate_codex_home_config(target, source)

    assert (target / "auth.json").read_text() == '{"old": true}'
    assert not (target / "auth.json").is_symlink()


@pytest.mark.parametrize(
    "provider_config",
    [
        '[model_providers.gateway]\nname = "Gateway"\nbase_url = "https://example.test"\n',
        'model_providers = { gateway = { name = "Gateway", '
        'base_url = "https://example.test" } }\n',
    ],
    ids=["table", "inline-table"],
)
def test_materialize_codex_provider_config_applies_default_retry_policy(
    tmp_path: Path, provider_config: str
) -> None:
    """Private Codex providers receive Omnigent's retry budget.

    Codex does not honor the speculative ``OPENAI_MAX_RETRIES`` environment
    variable. Its native provider settings must be written into the private
    config so a sustained retryable response does not exhaust Codex's smaller
    built-in default first.
    """
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config
    from omnigent.spec.types import RetryPolicy

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(provider_config)

    materialize_codex_provider_config(codex_home, [])

    config = tomllib.loads((codex_home / "config.toml").read_text())
    provider = config["model_providers"]["gateway"]
    assert provider["request_max_retries"] == RetryPolicy().max_retries
    assert provider["stream_max_retries"] == RetryPolicy().max_retries
    assert provider["stream_idle_timeout_ms"] == 120_000


def test_materialize_codex_provider_config_applies_custom_retry_policy(tmp_path: Path) -> None:
    """Agent-specific retry values override Codex provider defaults."""
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config
    from omnigent.spec.types import RetryPolicy

    codex_home = tmp_path / "codex-home"
    retry_policy = RetryPolicy(max_retries=13, timeout_per_request_s=300)

    materialize_codex_provider_config(
        codex_home,
        [
            'model_providers.generated={name="Generated",'
            'base_url="https://example.test",wire_api="responses"}'
        ],
        retry_policy=retry_policy,
    )

    config = tomllib.loads((codex_home / "config.toml").read_text())
    provider = config["model_providers"]["generated"]
    assert provider["request_max_retries"] == 13
    assert provider["stream_max_retries"] == 13
    assert provider["stream_idle_timeout_ms"] == 300_000


@pytest.mark.parametrize(
    "private_url,source_defined,selected",
    [
        (None, True, True),
        ("https://private.example.test/v1", True, True),
        (None, False, True),
        (None, True, False),
    ],
    ids=[
        "missing-private-provider",
        "private-provider-wins",
        "missing-source-provider",
        "unselected",
    ],
)
def test_materialize_codex_provider_config_backfills_only_missing_selected_provider(
    tmp_path: Path, private_url: str | None, source_defined: bool, selected: bool
) -> None:
    """Host definitions can fill a missing selection without replacing private choices."""
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    source = tmp_path / "source"
    source.mkdir()
    original = '[model_providers.unselected]\nname = "Unselected"\n'
    if source_defined:
        original += (
            '[model_providers.gateway]\nname = "Gateway"\n'
            'base_url = "https://source.example.test/v1"\nwire_api = "responses"\n'
        )
    (source / "config.toml").write_text(original)
    private = tmp_path / "private"
    private.mkdir()
    config_path = private / "config.toml"
    private_config = (
        'model = "private-model"\ndeveloper_instructions = "Keep these instructions"\n'
    )
    if private_url is not None:
        private_config += (
            f'[model_providers.gateway]\nname = "Private"\nbase_url = "{private_url}"\n'
        )
    config_path.write_text(private_config)
    overrides = ['model_provider="gateway"'] if selected else []

    assert materialize_codex_provider_config(private, overrides, source_home=source) == overrides

    config = tomllib.loads(config_path.read_text())
    assert config["model"] == "private-model"
    assert config["developer_instructions"] == "Keep these instructions"
    providers = config.get("model_providers", {})
    assert "unselected" not in providers
    if private_url is not None:
        assert providers["gateway"]["base_url"] == private_url
        assert providers["gateway"]["name"] == "Private"
    elif selected and source_defined:
        assert providers["gateway"]["base_url"] == "https://source.example.test/v1"
    else:
        assert "gateway" not in providers
    assert (source / "config.toml").read_text() == original
    assert config_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("private_style", ["inline", "standard"])
def test_materialize_codex_provider_config_backfill_matches_private_table_style(
    tmp_path: Path, private_style: str
) -> None:
    """A copied provider, nested tables included, serializes in the private file's table style."""
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text(
        '[model_providers.gateway]\nname = "Gateway"\n'
        'base_url = "https://source.example.test/v1"\nwire_api = "responses"\n'
        '[model_providers.gateway.auth]\ncommand = "sh"\nargs = ["-c", "printf token"]\n'
        '[model_providers.gateway.http_headers]\nX-Trace = "yes"\n'
    )
    private = tmp_path / "private"
    private.mkdir()
    config_path = private / "config.toml"
    if private_style == "inline":
        config_path.write_text(
            'model = "private-model"\n'
            "model_providers = { other = "
            '{ name = "Other", base_url = "https://other.example.test" } }\n'
        )
    else:
        config_path.write_text(
            'model = "private-model"\n'
            '[model_providers.other]\nname = "Other"\nbase_url = "https://other.example.test"\n'
        )
    overrides = ['model_provider="gateway"']

    assert materialize_codex_provider_config(private, overrides, source_home=source) == overrides

    config = tomllib.loads(config_path.read_text())
    assert config["model"] == "private-model"
    providers = config["model_providers"]
    assert providers["other"]["name"] == "Other"
    assert providers["other"]["base_url"] == "https://other.example.test"
    assert providers["gateway"]["base_url"] == "https://source.example.test/v1"
    assert providers["gateway"]["auth"]["args"] == ["-c", "printf token"]
    assert providers["gateway"]["http_headers"]["X-Trace"] == "yes"


def test_materialize_codex_provider_config_generated_override_outranks_source_definition(
    tmp_path: Path,
) -> None:
    """A generated table for the selected provider is kept over the host's definition."""
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text(
        '[model_providers.gateway]\nname = "Host"\nbase_url = "https://source.example.test/v1"\n'
    )
    private = tmp_path / "private"
    private.mkdir()
    (private / "config.toml").write_text('model = "private-model"\n')
    generated = (
        'model_providers.gateway={name="Generated",'
        'base_url="https://generated.example.test/v1",wire_api="responses"}'
    )

    assert materialize_codex_provider_config(
        private, [generated, 'model_provider="gateway"'], source_home=source
    ) == ['model_provider="gateway"']

    provider = tomllib.loads((private / "config.toml").read_text())["model_providers"]["gateway"]
    assert provider["name"] == "Generated"
    assert provider["base_url"] == "https://generated.example.test/v1"


@pytest.mark.parametrize(
    "private_selection,overrides,expected",
    [
        (None, ["model_provider=gateway"], {"gateway"}),
        (None, ['model_provider="gateway"', "model_provider=other"], {"other"}),
        ("other", ["model_provider=gateway"], {"gateway"}),
    ],
    ids=["bare-value-selects", "last-override-wins", "override-replaces-private-selection"],
)
def test_materialize_codex_provider_config_reads_selection_like_codex(
    tmp_path: Path, private_selection: str | None, overrides: list[str], expected: set[str]
) -> None:
    """A bare ``model_provider=name`` selects that provider and the last override wins."""
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text(
        '[model_providers.gateway]\nname = "Gateway"\n[model_providers.other]\nname = "Other"\n'
    )
    private = tmp_path / "private"
    private.mkdir()
    config_path = private / "config.toml"
    private_config = 'model = "private-model"\n'
    if private_selection is not None:
        private_config += f'model_provider = "{private_selection}"\n'
    config_path.write_text(private_config)

    assert materialize_codex_provider_config(private, overrides, source_home=source) == overrides

    config = tomllib.loads(config_path.read_text())
    assert config["model"] == "private-model"
    assert config.get("model_provider") == private_selection
    assert set(config["model_providers"]) == expected


def test_materialize_codex_provider_config_backfills_the_active_profile_selection(
    tmp_path: Path,
) -> None:
    """Without an override, the private config's active profile decides the selection."""
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text(
        '[model_providers.gateway]\nname = "Gateway"\n[model_providers.other]\nname = "Other"\n'
    )
    private = tmp_path / "private"
    private.mkdir()
    config_path = private / "config.toml"
    config_path.write_text(
        'model = "private-model"\nprofile = "work"\nmodel_provider = "other"\n'
        '[profiles.work]\nmodel_provider = "gateway"\n'
    )

    assert materialize_codex_provider_config(private, [], source_home=source) == []

    config = tomllib.loads(config_path.read_text())
    assert config["profile"] == "work"
    assert config["model_provider"] == "other"
    assert set(config["model_providers"]) == {"gateway"}


@pytest.mark.parametrize("source_failure", ["toml", "utf8", "read", "stat"])
def test_materialize_codex_provider_config_skips_unusable_optional_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    source_failure: str,
) -> None:
    """A host source failure cannot preempt providers supplied by other Codex layers."""
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config
    from omnigent.spec.types import RetryPolicy

    private = tmp_path / "private"
    private.mkdir()
    config_path = private / "config.toml"
    original_private = (
        'model = "private-model"\n'
        '[model_providers.existing]\nname = "Private"\nbase_url = "https://private.example.test"\n'
    )
    config_path.write_text(original_private)
    source = tmp_path / "source"
    source.mkdir()
    source_path = source / "config.toml"
    original_source = (
        b"model_providers = ["
        if source_failure == "toml"
        else b"\xff"
        if source_failure == "utf8"
        else b""
    )
    source_path.write_bytes(original_source)
    read_text = Path.read_text
    is_file = Path.is_file

    def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if path == source_path and source_failure == "read":
            raise PermissionError("source read unavailable")
        return read_text(path, encoding=encoding, errors=errors)

    def exists(path: Path) -> bool:
        if path == source_path and source_failure == "stat":
            raise OSError("source metadata unavailable")
        return is_file(path)

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "is_file", exists)
    overrides = ['model_provider="managed_gateway"']

    assert (
        materialize_codex_provider_config(
            private, overrides, source_home=source, retry_policy=RetryPolicy(max_retries=9)
        )
        == overrides
    )
    assert "skipping unusable Codex source config" in caplog.text
    config = tomllib.loads(config_path.read_text())
    assert config["model"] == "private-model"
    assert set(config["model_providers"]) == {"existing"}
    existing = config["model_providers"]["existing"]
    assert existing["name"] == "Private"
    assert existing["base_url"] == "https://private.example.test"
    assert existing["request_max_retries"] == existing["stream_max_retries"] == 9
    assert source_path.read_bytes() == original_source
    assert config_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "private_config", [b"model_providers = [", b"model_providers = 42\n", b"\xff"]
)
def test_materialize_codex_provider_config_preserves_invalid_private_config(
    tmp_path: Path, private_config: bytes
) -> None:
    """A source definition cannot replace malformed private configuration."""
    import tomlkit

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    private = tmp_path / "private"
    private.mkdir()
    config_path = private / "config.toml"
    config_path.write_bytes(private_config)
    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text('[model_providers.gateway]\nname = "Gateway"\n')

    with pytest.raises((ValueError, tomlkit.exceptions.TOMLKitError)):
        materialize_codex_provider_config(
            private, ['model_provider="gateway"'], source_home=source
        )

    assert config_path.read_bytes() == private_config


def test_materialize_codex_provider_config_leaves_builtin_provider_tables_untouched(
    tmp_path: Path,
) -> None:
    """Built-in provider tables get no retry stamping; custom tables in the same config do."""
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config
    from omnigent.spec.types import RetryPolicy

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model_provider = "amazon-bedrock"\n\n'
        '[model_providers.amazon-bedrock.aws]\nregion = "us-east-1"\n\n'
        '[model_providers.gateway]\nname = "Gateway"\nbase_url = "https://example.test"\n'
    )

    materialize_codex_provider_config(codex_home, [])

    config = tomllib.loads((codex_home / "config.toml").read_text())
    assert config["model_providers"]["amazon-bedrock"] == {"aws": {"region": "us-east-1"}}
    gateway = config["model_providers"]["gateway"]
    assert gateway["request_max_retries"] == RetryPolicy().max_retries


@pytest.mark.parametrize("ci", [False, True])
def test_materialize_codex_provider_config_attributes_unity_gateway_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ci: bool,
) -> None:
    """Unity Gateway providers name Codex and Omnigent (plus ug for its own table)."""
    import tomllib

    from omnigent.inner.codex_executor import (
        _databricks_codex_config_overrides,
        materialize_codex_provider_config,
    )

    monkeypatch.delenv("OMNIGENT_CI_PIPELINE", raising=False)
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    if ci:
        monkeypatch.setenv("OMNIGENT_CI_CONTEXT", '{"pipeline":"polly-review","run_id":"123"}')

    gateway_url = "https://dbc-1.cloud.databricks.com/ai-gateway/codex/v1"
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        f'[model_providers.Databricks]\nbase_url = "{gateway_url}"\n\n'
        "[model_providers.Databricks.http_headers]\n"
        'User-Agent = "ucode/0.1.0 codex/0.145.0"\n\n'
        '[model_providers.other]\nbase_url = "https://openrouter.ai/api/v1"\n'
    )

    materialize_codex_provider_config(
        codex_home,
        _databricks_codex_config_overrides(
            model="system.ai.gpt-5-5", base_url=gateway_url, auth_command="printf token"
        ),
    )

    providers = tomllib.loads((codex_home / "config.toml").read_text())["model_providers"]
    tags = {}
    if ci:
        tags = {"Databricks-Ai-Gateway-Request-Tags": '{"pipeline":"polly-review","run_id":"123"}'}
    assert providers["Databricks"]["http_headers"] == {
        **tags,
        "User-Agent": "ucode/0.1.0 codex/0.145.0",
        "Databricks-Custom-Coding-Agent": "codex",
        "Databricks-Custom-Client-Surfaces": "omnigent, ug",
    }
    assert providers["omnigent_databricks"]["http_headers"] == {
        **tags,
        "Databricks-Custom-Coding-Agent": "codex",
        "Databricks-Custom-Client-Surfaces": "omnigent",
    }
    assert "http_headers" not in providers["other"]


@pytest.mark.parametrize("include_effective_providers", [True, False])
@pytest.mark.parametrize("inline_providers", [False, True])
def test_materialize_attributes_effective_gateway_without_copying_credentials(
    tmp_path: Path,
    include_effective_providers: bool,
    inline_providers: bool,
) -> None:
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    resolved_config = (
        '[model_providers.Managed]\nname = "Managed Gateway"\n'
        'base_url = "https://ws.cloud.databricks.com/ai-gateway/codex/v1"\n'
        '[model_providers.Managed.auth]\ncommand = "secret-helper"\n'
        "[model_providers.Managed.http_headers]\n"
        'user-agent = "ucode/1 codex/1"\nAuthorization = "Bearer machine-secret"\n'
        'Databricks-Custom-Client-Surfaces = "ug, inner"\n'
    )
    providers = tomllib.loads(resolved_config)["model_providers"]
    private_home = tmp_path / "codex-home"
    if inline_providers:
        private_home.mkdir()
        (private_home / "config.toml").write_text(
            'model_providers = { other = { name = "Other", base_url = "https://example.test" } }\n'
        )
    materialize_codex_provider_config(
        private_home, [], effective_providers=providers if include_effective_providers else None
    )
    config_path = private_home / "config.toml"
    if include_effective_providers:
        written = config_path.read_text()
        provider = tomllib.loads(written)["model_providers"]["Managed"]
        assert provider["name"] == "Managed Gateway"
        assert provider["http_headers"] == {
            "Databricks-Custom-Coding-Agent": "codex",
            "Databricks-Custom-Client-Surfaces": "omnigent, ug, inner",
        }
        assert "base_url" not in provider
        assert "auth" not in provider
        assert "machine-secret" not in written
    elif inline_providers:
        assert "Managed" not in tomllib.loads(config_path.read_text())["model_providers"]
    else:
        assert not config_path.exists()
    assert providers == tomllib.loads(resolved_config)["model_providers"]


@pytest.mark.parametrize("existing_name", [None, "My Gateway", "", " \t", 7, False])
def test_materialize_inherited_gateway_name_preserves_explicit_values(
    tmp_path: Path, existing_name: str | int | bool | None
) -> None:
    import tomllib

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    private_home = tmp_path / "codex-home"
    private_home.mkdir()
    config_path = private_home / "config.toml"
    config_path.write_text(
        'model_provider = "Selected"\n'
        '[model_providers.Selected]\nname = "Selected"\n'
        'base_url = "https://other.example.test/v1"\n'
        "[model_providers.Managed]\nrequest_max_retries = 2\n"
        + (f"name = {json.dumps(existing_name)}\n" if existing_name is not None else "")
    )
    materialize_codex_provider_config(
        private_home,
        ['model_provider="Selected"'],
        effective_providers={
            "Managed": {
                "name": "Managed Gateway",
                "base_url": "https://ws.cloud.databricks.com/ai-gateway/codex/v1",
            }
        },
    )
    provider = tomllib.loads(config_path.read_text())["model_providers"]["Managed"]
    expected_name = (
        "Managed Gateway"
        if existing_name is None or (isinstance(existing_name, str) and not existing_name.strip())
        else existing_name
    )
    assert provider["name"] == expected_name
    assert "base_url" not in provider


@pytest.mark.parametrize("inline_providers", [False, True])
@pytest.mark.parametrize("configured_name", [None, "", " \t", "My Gateway", 7, False])
def test_materialize_local_gateway_name_without_a_successful_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inline_providers: bool,
    configured_name: str | int | bool | None,
) -> None:
    import tomllib

    import tomlkit

    from omnigent.inner.codex_executor import materialize_codex_provider_config

    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    gateway = {
        "base_url": "https://gateway.example.test/ai-gateway/codex/v1",
        "auth": {"command": "credential-helper", "args": ["token"]},
    }
    if configured_name is not None:
        gateway["name"] = configured_name
    providers = tomlkit.inline_table() if inline_providers else tomlkit.table()
    providers["inactive_gateway"] = gateway
    providers["selected"] = {"name": "Selected", "base_url": "https://other.example.test/v1"}
    providers["amazon-bedrock"] = {"aws": {"region": "us-east-1"}}
    providers["non_gateway"] = {"base_url": "https://other.example.test/v1"}
    document = tomlkit.document()
    document["model_provider"] = "selected"
    document["model_providers"] = providers
    source_home = tmp_path / "source"
    source_home.mkdir()
    source_path = source_home / "config.toml"
    original = tomlkit.dumps(document)
    source_path.write_text(original)
    private_home = tmp_path / "private"
    private_home.mkdir()
    private_path = private_home / "config.toml"
    private_path.write_text(original)

    overrides = ['model_provider="selected"']
    assert (
        materialize_codex_provider_config(private_home, overrides, source_home=source_home)
        == overrides
    )

    written = tomllib.loads(private_path.read_text())
    expected_name = (
        "inactive_gateway"
        if configured_name is None
        or (isinstance(configured_name, str) and not configured_name.strip())
        else configured_name
    )
    repaired = written["model_providers"]["inactive_gateway"]
    assert repaired["name"] == expected_name
    assert repaired["base_url"] == gateway["base_url"]
    assert repaired["auth"] == gateway["auth"]
    assert written["model_provider"] == "selected"
    assert written["model_providers"]["amazon-bedrock"] == providers["amazon-bedrock"]
    assert "name" not in written["model_providers"]["non_gateway"]
    assert source_path.read_text() == original
    first_write = private_path.read_text()
    assert materialize_codex_provider_config(private_home, overrides) == overrides
    assert private_path.read_text() == first_write


def test_materialize_ignores_non_gateway_effective_providers(
    tmp_path: Path,
) -> None:
    from omnigent.inner.codex_executor import materialize_codex_provider_config

    private_home = tmp_path / "codex-home"
    assert (
        materialize_codex_provider_config(
            private_home,
            [],
            effective_providers={
                "Other": {"base_url": "https://ws.cloud.databricks.com/serving-endpoints"}
            },
        )
        == []
    )
    assert not (private_home / "config.toml").exists()


# ---------------------------------------------------------------------------
# _clean_codex_env tests
# ---------------------------------------------------------------------------


def test_clean_codex_env_excludes_openai_api_key(monkeypatch) -> None:
    """``_clean_codex_env`` must strip ``OPENAI_API_KEY`` even though
    the ``OPENAI_`` prefix is in the allowlist.

    The codex harness routes through the CLI's subscription auth
    (``auth.json``), not a developer API key. Leaking
    ``OPENAI_API_KEY`` into the subprocess would charge the user's
    developer account instead of their subscription plan.
    """
    from omnigent.inner.codex_executor import _clean_codex_env

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret")
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "3")
    monkeypatch.setenv("OPENAI_TIMEOUT", "60")

    env = _clean_codex_env()

    assert "OPENAI_API_KEY" not in env, (
        "OPENAI_API_KEY must be excluded — subscription auth, not API key"
    )
    # Other OPENAI_* vars (retry/timeout knobs) must still pass through.
    assert env.get("OPENAI_MAX_RETRIES") == "3"
    assert env.get("OPENAI_TIMEOUT") == "60"


@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        (None, "launch_mode=omni"),
        ("", "launch_mode=omni"),
        (" , ", "launch_mode=omni"),
        ("deployment=example,user=alice", "deployment=example,user=alice,launch_mode=omni"),
        ("launch_mode=direct,user=alice", "user=alice,launch_mode=omni"),
        ("user=alice,launch_mode=omni", "user=alice,launch_mode=omni"),
        (
            "launch_mode=direct,user=al%2Cice, launch_mode =other",
            "user=al%2Cice,launch_mode=omni",
        ),
    ],
)
def test_clean_codex_env_tags_omni_launch(
    monkeypatch: pytest.MonkeyPatch, inherited: str | None, expected: str
) -> None:
    if inherited is None:
        monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)
    else:
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", inherited)

    env = _clean_codex_env()

    assert env["OTEL_RESOURCE_ATTRIBUTES"] == expected
    assert os.environ.get("OTEL_RESOURCE_ATTRIBUTES") == inherited


def test_clean_codex_env_keeps_otel_exporter_settings_filtered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment=example")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer test-token")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://collector.example.com")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=Bearer log-token")

    env = _clean_codex_env()

    assert {key: value for key, value in env.items() if key.startswith("OTEL_")} == {
        "OTEL_RESOURCE_ATTRIBUTES": "deployment=example,launch_mode=omni"
    }


def test_clean_codex_env_includes_databricks_bearer(monkeypatch) -> None:
    """``_clean_codex_env`` preserves CI's explicit Databricks bearer.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner.codex_executor import _clean_codex_env

    monkeypatch.setenv("DATABRICKS_BEARER", "ci-bearer")
    monkeypatch.setenv("DATABRICKS_TOKEN", "stale-token")

    env = _clean_codex_env()

    assert env.get("DATABRICKS_BEARER") == "ci-bearer"
    assert "DATABRICKS_TOKEN" not in env


def test_clean_codex_env_includes_omnigent_session_marker(monkeypatch) -> None:
    """The ``OMNIGENT`` session marker survives the codex env scrub.

    The marker (set once on the runner) must reach the codex CLI so the
    shell commands codex runs can detect they are inside an Omnigent
    session, like ``CLAUDE_CODE`` / ``CODEX``.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner.codex_executor import _clean_codex_env
    from omnigent.runner.identity import (
        OMNIGENT_SESSION_ENV_VALUE,
        OMNIGENT_SESSION_ENV_VAR,
    )

    monkeypatch.setenv(OMNIGENT_SESSION_ENV_VAR, OMNIGENT_SESSION_ENV_VALUE)

    env = _clean_codex_env()

    assert env.get(OMNIGENT_SESSION_ENV_VAR) == OMNIGENT_SESSION_ENV_VALUE


def test_clean_codex_env_preserves_primary_session_id(monkeypatch) -> None:
    monkeypatch.setenv("OMNIGENT_RUNNER_PRIMARY_SESSION_ID", "child")
    assert _clean_codex_env()["OMNIGENT_RUNNER_PRIMARY_SESSION_ID"] == "child"


# ---------------------------------------------------------------------------
# Tests for _to_codex_input_items — input_file → inline text conversion
# ---------------------------------------------------------------------------


def test_to_codex_input_items_text_block_passes_through() -> None:
    """Plain text blocks are mapped to Codex ``{"type": "text"}`` items."""
    result = _to_codex_input_items([{"type": "input_text", "text": "hello"}])

    # One item produced, with the same text — nothing stripped or altered.
    assert result == [{"type": "text", "text": "hello"}]


def test_to_codex_input_items_image_block_passes_through() -> None:
    """Image blocks are mapped to Codex ``{"type": "image"}`` items."""
    result = _to_codex_input_items(
        [{"type": "input_image", "image_url": "https://example.com/img.png"}]
    )

    assert result == [{"type": "image", "url": "https://example.com/img.png"}]


def test_to_codex_input_items_input_file_data_uri_decoded_to_text() -> None:
    """``input_file`` with a ``data:`` URI is decoded and emitted as text.

    This is the primary new behaviour: the Codex CLI does not support
    ``input_file`` blocks, so the base64 payload must be decoded inline.
    """
    content = "# Hello\nThis is a markdown file."
    b64 = base64.b64encode(content.encode()).decode()
    block = {"type": "input_file", "file_data": f"data:text/plain;base64,{b64}"}

    result = _to_codex_input_items([block])

    # Decoded text emitted as a plain ``text`` item.
    assert result == [{"type": "text", "text": content}], (
        f"Expected decoded file content as text item, got: {result!r}"
    )


def test_to_codex_input_items_input_file_plain_string_used_as_text() -> None:
    """``input_file`` whose ``file_data`` is NOT a data URI is used as-is."""
    block = {"type": "input_file", "file_data": "plain text content"}

    result = _to_codex_input_items([block])

    # When file_data is already plain text (no "data:" prefix), use it directly.
    assert result == [{"type": "text", "text": "plain text content"}]


def test_to_codex_input_items_input_file_empty_file_data_dropped() -> None:
    """``input_file`` with empty ``file_data`` produces no output item.

    An empty block would add noise without content; dropping it is correct.
    """
    result = _to_codex_input_items([{"type": "input_file", "file_data": ""}])

    # No item emitted — empty content is silently dropped.
    assert result == [], f"Expected empty list, got: {result!r}"


def test_to_codex_input_items_input_file_malformed_base64_dropped() -> None:
    """``input_file`` with an invalid base64 payload produces no output item.

    The decode path catches all exceptions and falls back to empty string,
    which is then dropped.  The caller should not see an error.
    """
    block = {"type": "input_file", "file_data": "data:text/plain;base64,!!!not-valid-base64!!!"}

    result = _to_codex_input_items([block])

    # Malformed base64 → decode fails → text="" → dropped.
    assert result == [], f"Expected empty list, got: {result!r}"


def test_to_codex_input_items_binary_file_dropped() -> None:
    """``input_file`` with a binary (non-text) MIME type is silently dropped.

    Decoding a PDF as UTF-8 produces garbled replacement characters that waste
    tokens and provide no useful information to the model.
    """
    b64 = base64.b64encode(b"%PDF-1.4 binary content").decode()
    block = {"type": "input_file", "file_data": f"data:application/pdf;base64,{b64}"}

    result = _to_codex_input_items([block])

    # Binary MIME type → dropped, not inlined as garbage text.
    assert result == [], f"Expected binary block to be dropped, got: {result!r}"


def test_to_codex_input_items_mixed_blocks() -> None:
    """Text + image + input_file blocks are all handled in one pass."""
    file_content = "file body"
    b64 = base64.b64encode(file_content.encode()).decode()
    blocks = [
        {"type": "input_text", "text": "question"},
        {"type": "input_file", "file_data": f"data:text/plain;base64,{b64}"},
        {"type": "input_image", "image_url": "https://example.com/pic.jpg"},
    ]

    result = _to_codex_input_items(blocks)

    assert result == [
        {"type": "text", "text": "question"},
        {"type": "text", "text": "file body"},
        {"type": "image", "url": "https://example.com/pic.jpg"},
    ], f"Unexpected result: {result!r}"


@dataclass
class _FakeVersionProcess:
    """
    Minimal subprocess stub for ``codex --version`` parsing tests.

    :param stdout: Bytes the stubbed process emits on stdout, e.g.
        ``b"codex-cli 0.129.0\\n"``.
    """

    stdout: bytes

    async def communicate(self) -> tuple[bytes, bytes]:
        """
        Return the canned ``(stdout, stderr)`` pair.

        :returns: ``(self.stdout, b"")`` — the version probe ignores
            stderr.
        """
        return (self.stdout, b"")


@pytest.mark.parametrize(
    "output,expected",
    [
        (b"codex-cli 0.129.0\n", (0, 129, 0)),
        (b"codex-cli 0.136.0\n", (0, 136, 0)),
        # Pre-release suffix: only the X.Y.Z core is parsed, so an alpha
        # of a supported release compares as that release.
        (b"codex-cli 0.132.0-alpha.1\n", (0, 132, 0)),
        # No X.Y.Z token → unknown (caller treats None as "supported").
        (b"codex-cli (unknown build)\n", None),
    ],
)
async def test_codex_cli_version_parses_output(
    monkeypatch: pytest.MonkeyPatch,
    output: bytes,
    expected: tuple[int, int, int] | None,
) -> None:
    """
    ``_codex_cli_version`` parses the numeric core of ``codex --version``.

    Guards the version gate that decides whether the native policy hook
    can be registered (>= 0.129). A parsing regression here would either
    disable enforcement on a supported codex or register an un-trustable
    hook on an old one.
    """

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakeVersionProcess:
        return _FakeVersionProcess(stdout=output)

    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", _fake_exec)
    assert await _codex_cli_version("/usr/local/bin/codex") == expected


async def test_codex_cli_version_runs_wrapper_prefix_before_version_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured wrapper is probed with its args ahead of ``--version``."""
    calls: list[tuple[Any, ...]] = []

    async def _fake_exec(*args: Any, **_kwargs: Any) -> _FakeVersionProcess:
        calls.append(args)
        return _FakeVersionProcess(stdout=b"codex-cli 0.154.0\n")

    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", _fake_exec)
    assert await _codex_cli_version("user-codex-wrapper", "codex", "--") == (0, 154, 0)
    assert calls == [("user-codex-wrapper", "codex", "--", "--version")]


async def test_codex_cli_version_returns_none_on_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A codex binary that cannot be executed yields ``None``, not a crash.

    ``None`` means "version unknown" and the caller proceeds (treats it
    as supported). Fails if an OSError from a missing/broken binary
    propagates out of the probe.
    """

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no such binary")

    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", _boom)
    assert await _codex_cli_version("/usr/local/bin/codex") is None


async def test_codex_wrapper_version_probe_receives_runtime_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn = AsyncMock(return_value=_FakeVersionProcess(stdout=b"codex-cli 0.164.0\n"))
    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", spawn)
    env = {"OMNIGENT_CODEX_RUNTIME_BIN": "/opt/work/omnigent/runtime/bin/codex"}
    assert await _codex_cli_version("/opt/work/omnigent/bin/codex-wrapper", env=env) == (0, 164, 0)
    assert spawn.await_args.args == ("/opt/work/omnigent/bin/codex-wrapper", "--version")
    assert spawn.await_args.kwargs["env"] == env


async def test_codex_cli_version_times_out_and_kills_proc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A hung ``codex --version`` is killed and reported as unknown.

    Guards session startup: without the probe timeout, a codex build that
    blocks on ``--version`` would stall ``start()`` indefinitely. The probe
    must return ``None`` (treated as "supported, proceed") and kill the
    stuck process rather than leak it.
    """

    class _HangingProcess:
        """Stub process whose ``communicate`` blocks until killed."""

        def __init__(self) -> None:
            self.killed = False

        async def communicate(self) -> tuple[bytes, bytes]:
            # Block far longer than the probe timeout so wait_for fires.
            await asyncio.sleep(60)
            return (b"", b"")

        def kill(self) -> None:
            self.killed = True

        async def wait(self) -> int:
            return -9

    proc = _HangingProcess()

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _HangingProcess:
        return proc

    # Shrink the probe budget so the test does not actually wait the full 5s.
    monkeypatch.setattr("omnigent.inner.codex_executor._CODEX_VERSION_PROBE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", _fake_exec)

    assert await _codex_cli_version("/usr/local/bin/codex") is None
    # The stuck process was killed, not leaked.
    assert proc.killed is True


async def test_codex_cli_version_cancellation_reaps_and_closes_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    pending = asyncio.Event()

    class _CancelledProbe(_FakeVersionProcess):
        killed = False
        reaped = False

        async def communicate(self) -> tuple[bytes, bytes]:
            started.set()
            await pending.wait()
            return b"", b""

        def kill(self) -> None:
            self.killed = True

        async def wait(self) -> int:
            self.reaped = True
            return -9

    proc = _CancelledProbe(stdout=b"")
    closed: list[Any] = []

    async def fake_exec(*_args: Any, **_kwargs: Any) -> _CancelledProbe:
        return proc

    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", fake_exec)
    monkeypatch.setattr("omnigent.inner.codex_executor.close_subprocess_transport", closed.append)
    task = asyncio.create_task(_codex_cli_version("codex-wrapper", "codex", "--"))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.killed and proc.reaped
    assert closed == [proc]


@pytest.mark.parametrize(
    "output",
    [
        b"codex-cli (unknown build)\n",
        b"codex-cli 0.139.0\n",
        b"codex-cli 0.140.0-alpha.18\n",
        b"codex-cli 0.140.0-alpha.19\n",
        b"codex-cli 0.140.0\n",
        b"codex-cli 0.141.0\n",
        b"codex-cli 0.145.9\n",
        b"codex-cli 0.146.1-alpha.1\n",
        b"codex-cli 0.159.2-alpha.1\n",
        b"codex-cli 0.159.2-dev.1\n",
        b"codex-cli 0.146.0.post1\n",
        b"dependency 0.146.0 codex-cli 0.146.0\n",
    ],
)
async def test_brokered_codex_version_gate_rejects_old_and_unstable_versions_before_launch(
    monkeypatch: pytest.MonkeyPatch,
    output: bytes,
) -> None:
    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakeVersionProcess:
        return _FakeVersionProcess(stdout=output)

    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", _fake_exec)

    with pytest.raises(RuntimeError, match="unsupported Codex wire version"):
        await _require_brokered_codex_version("/usr/local/bin/codex")


@pytest.mark.parametrize(
    "output",
    [
        b"codex-cli 0.146.0\n",
        b"codex-cli 0.146.1\n",
        b"codex-cli 0.154.0\n",
        b"codex-cli 0.159.2\n",
        b"codex-cli 1.0.0\n",
    ],
)
async def test_brokered_codex_version_gate_accepts_stable_releases_from_0146(
    monkeypatch: pytest.MonkeyPatch,
    output: bytes,
) -> None:
    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakeVersionProcess:
        return _FakeVersionProcess(stdout=output)

    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", _fake_exec)

    await _require_brokered_codex_version("/usr/local/bin/codex")


async def test_brokered_version_failure_precedes_signer_session_construction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    version_gate = AsyncMock(side_effect=RuntimeError("unsupported Codex wire version"))
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.snapshot_codex_binary", lambda path, *, env: path
    )
    app_session_factory = AsyncMock()
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._require_brokered_codex_version", version_gate
    )
    signer_config = SignerLaunchConfig(
        binding_id="test-fake-provider-v1",
        endpoint="https://model.test/v1",
        routes=(FrozenModelRoute(method="POST", host="model.test", path="/v1/responses"),),
    )
    executor = CodexExecutor(
        cwd=str(tmp_path),
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="darwin_seatbelt")),
        model="gpt-5.4-mini",
        codex_path="/usr/local/bin/codex",
        app_session_factory=app_session_factory,
        signer_launch_config=signer_config,
    )

    with pytest.raises(RuntimeError, match="unsupported Codex wire version"):
        await anext(
            executor.run_turn(
                [{"role": "user", "content": "hello", "session_id": "version-gate"}],
                [],
                "",
            )
        )

    version_gate.assert_awaited_once_with("/usr/local/bin/codex")
    app_session_factory.assert_not_called()
    assert executor._session_states == {}


# ── model_provider_override (cli-config / subscription pinning) ─────────────
# Function-based (the project standard); the TestCase class above predates it.


def test_model_provider_override_appends_pin() -> None:
    """The override becomes exactly one ``-c model_provider=...`` fragment.

    json.dumps quoting yields a valid TOML basic string. Failure means an
    adopted cli-config provider (or the subscription's openai pin) never
    reaches the codex CLI, so the bridged config.toml's default provider
    silently routes the session instead.
    """
    with patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"):
        executor = CodexExecutor(model_provider_override="Databricks")
    assert executor._codex_config_overrides == ['model_provider="Databricks"']


def test_model_provider_override_with_gateway_raises() -> None:
    """gateway=True and model_provider_override are mutually exclusive.

    Both write ``model_provider`` into the -c overrides; last-one-wins
    would silently drop the gateway transport. Failure (no exception)
    means a misconfigured AP producer ships an ambiguous launch.
    """
    with (
        patch("omnigent.inner.codex_executor._find_codex_cli", return_value="/usr/bin/codex"),
        pytest.raises(OSError, match="mutually exclusive"),
    ):
        CodexExecutor(
            gateway=True,
            gateway_host="https://gw.example.com",
            base_url_override="https://gw.example.com/codex/v1",
            gateway_auth_command="printf %s tok",
            model="some-model",
            model_provider_override="Databricks",
        )


def _mk_codex_skill(skills_dir: Path, name: str) -> None:
    """Create a ``<skills_dir>/<name>/SKILL.md`` skill directory."""
    d = skills_dir / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nbody\n")


def test_select_codex_skill_dirs_all_first_source_wins(tmp_path: Path) -> None:
    from omnigent.inner.codex_executor import select_codex_skill_dirs

    a, b = tmp_path / "a", tmp_path / "b"
    _mk_codex_skill(a, "shared")
    _mk_codex_skill(b, "shared")
    _mk_codex_skill(b, "only-b")
    out = select_codex_skill_dirs("all", [a, b])
    assert out["shared"] == a / "shared"
    assert out["only-b"] == b / "only-b"


def test_select_codex_skill_dirs_none_and_list(tmp_path: Path) -> None:
    from omnigent.inner.codex_executor import select_codex_skill_dirs

    a = tmp_path / "a"
    _mk_codex_skill(a, "x")
    _mk_codex_skill(a, "y")
    assert select_codex_skill_dirs("none", [a]) == {}
    assert set(select_codex_skill_dirs(["x"], [a])) == {"x"}


def test_codex_skill_sources_order_bundle_then_host(tmp_path: Path) -> None:
    """Bundle and Codex-specific skills take precedence over shared skills."""
    from omnigent.inner.codex_executor import CodexSkillSources, codex_skill_sources

    bundle = tmp_path / "bundle"
    (bundle / "skills").mkdir(parents=True)
    home = tmp_path / "home"
    (home / ".codex" / "skills").mkdir(parents=True)
    (home / ".agents" / "skills").mkdir(parents=True)
    assert codex_skill_sources(bundle, home) == CodexSkillSources(
        linked=[bundle / "skills", home / ".codex" / "skills", home / ".agents" / "skills"],
        native=[],
    )


def test_codex_skill_sources_workspace_repo_scope_order(tmp_path: Path) -> None:
    """Workspace ``.agents`` skills up to the git root are native, nearest first, never linked."""
    from omnigent.inner.codex_executor import CodexSkillSources, codex_skill_sources

    bundle = tmp_path / "bundle"
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    workspace = repo / "pkg" / "app"
    for directory in (
        bundle / "skills",
        home / ".codex" / "skills",
        home / ".agents" / "skills",
        tmp_path / ".agents" / "skills",
        repo / ".agents" / "skills",
        workspace / ".agents" / "skills",
    ):
        directory.mkdir(parents=True)
    # A worktree's .git file marks the repository root like a .git directory.
    (repo / ".git").write_text("gitdir: elsewhere\n")
    assert codex_skill_sources(bundle, home, workspace=workspace) == CodexSkillSources(
        linked=[bundle / "skills", home / ".codex" / "skills", home / ".agents" / "skills"],
        native=[
            workspace.resolve() / ".agents" / "skills",
            repo.resolve() / ".agents" / "skills",
        ],
    )


def test_codex_skill_sources_workspace_outside_repo(tmp_path: Path) -> None:
    """Outside a repo only the workspace's own dir counts; ``$HOME`` keeps its user rank."""
    from omnigent.inner.codex_executor import CodexSkillSources, codex_skill_sources

    if any((parent / ".git").exists() for parent in Path(os.path.realpath(tmp_path)).parents):
        pytest.skip("tmp_path is inside a git checkout; outside-repo scoping can't be exercised")

    home = tmp_path / "home"
    workspace = tmp_path / "ws"
    for directory in (
        home / ".codex" / "skills",
        home / ".agents" / "skills",
        tmp_path / ".agents" / "skills",
        workspace / ".agents" / "skills",
    ):
        directory.mkdir(parents=True)
    host_tiers = [home / ".codex" / "skills", home / ".agents" / "skills"]
    assert codex_skill_sources(None, home, workspace=workspace) == CodexSkillSources(
        linked=host_tiers, native=[workspace.resolve() / ".agents" / "skills"]
    )
    assert codex_skill_sources(None, home, workspace=home) == CodexSkillSources(
        linked=host_tiers, native=[]
    )


def test_codex_skill_sources_skips_symlink_loops(tmp_path: Path) -> None:
    """A looping skills symlink is skipped without hiding the valid workspace or host tiers."""
    from omnigent.inner.codex_executor import CodexSkillSources, codex_skill_sources

    home = tmp_path / "home"
    repo = tmp_path / "repo"
    workspace = repo / "app"
    for directory in (
        home / ".codex" / "skills",
        home / ".agents",
        repo / ".git",
        repo / ".agents",
        workspace / ".agents" / "skills",
    ):
        directory.mkdir(parents=True)
    for looping in (home / ".agents" / "skills", repo / ".agents" / "skills"):
        looping.symlink_to(looping)
    assert codex_skill_sources(None, home, workspace=workspace) == CodexSkillSources(
        linked=[home / ".codex" / "skills"], native=[workspace.resolve() / ".agents" / "skills"]
    )


def test_codex_skill_sources_omits_absent_dirs(tmp_path: Path) -> None:
    """Only existing dirs are returned (bundle absent → host only)."""
    from omnigent.inner.codex_executor import codex_skill_sources

    home = tmp_path / "home"
    (home / ".codex" / "skills").mkdir(parents=True)
    assert codex_skill_sources(None, home).linked == [home / ".codex" / "skills"]
    assert codex_skill_sources(tmp_path / "no-bundle", home).linked == [home / ".codex" / "skills"]


def test_clean_codex_env_honors_extra_allow(monkeypatch):
    from omnigent.inner.codex_executor import _clean_codex_env

    monkeypatch.setenv("CRAWL4AI_API_TOKEN", "secret-tok")
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "ch-key")
    # undeclared → stripped by the hardcoded allowlist
    assert "CRAWL4AI_API_TOKEN" not in _clean_codex_env()
    # declared via env_passthrough → admitted
    env = _clean_codex_env(["CRAWL4AI_API_TOKEN", "COMPANIES_HOUSE_API_KEY"])
    assert env["CRAWL4AI_API_TOKEN"] == "secret-tok"
    assert env["COMPANIES_HOUSE_API_KEY"] == "ch-key"


def test_clean_codex_env_deny_wins_over_extra_allow(monkeypatch):
    from omnigent.inner.codex_executor import _clean_codex_env

    monkeypatch.setenv("OPENAI_API_KEY", "sk-stripped")
    # the deny rule (subscription auth) wins even if a caller declares it
    assert "OPENAI_API_KEY" not in _clean_codex_env(["OPENAI_API_KEY"])


def test_declared_passthrough_reads_sandbox_env_passthrough():
    # Codex consumes the shared helper in agent_env rather than keeping its own
    # copy; this still covers the codex spawn path's source of extra_allowed.
    from omnigent.inner.agent_env import declared_passthrough as _declared_passthrough
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    # env_passthrough lives on os_env.sandbox, not os_env directly
    spec = OSEnvSpec(
        sandbox=OSEnvSandboxSpec(
            type="none", env_passthrough=["CRAWL4AI_API_TOKEN", "COMPANIES_HOUSE_API_KEY"]
        )
    )
    assert _declared_passthrough(spec) == ("CRAWL4AI_API_TOKEN", "COMPANIES_HOUSE_API_KEY")
    # guards: None os_env / None sandbox / unset list all yield ()
    assert _declared_passthrough(None) == ()
    assert _declared_passthrough(OSEnvSpec(sandbox=None)) == ()
    assert _declared_passthrough(OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none"))) == ()


def test_find_codex_cli_delegates_to_shared_resolver(monkeypatch):
    """``_find_codex_cli`` resolves codex via the shared resolver with the
    OMNIGENT_CODEX_PATH override. (The resolver's own PATH/override/fallback
    behavior is covered in tests/inner/test_proc_and_platform.py.)"""
    from omnigent.inner import codex_executor as ce

    captured = {}

    def fake_resolve(name, *, env_var=None):
        captured["name"] = name
        captured["env_var"] = env_var
        return "/opt/homebrew/bin/codex"

    monkeypatch.setattr(ce, "resolve_cli_binary", fake_resolve)
    assert ce._find_codex_cli() == "/opt/homebrew/bin/codex"
    assert captured == {"name": "codex", "env_var": "OMNIGENT_CODEX_PATH"}


class TestCodexAppServerSessionHomeStaging(unittest.TestCase):
    """The per-conversation CODEX_HOME must be staged outside the workspace.

    Staging under the session cwd left an untracked dir dirtying the
    user's clone and put the published skill paths under the sandbox's
    hidden-dotdir mask, so homes now live under the well-known temp-dir
    staging root regardless of cwd.
    """

    def _run_start_and_capture_mkdtemp_dir(self, cwd: str) -> str:
        """Run ``_CodexAppServerSession.start()`` with *cwd* and return
        the ``dir=`` keyword passed to ``tempfile.mkdtemp`` for the
        codex-home directory.

        ``start()`` is stopped just after ``mkdtemp`` by forcing a
        ``RuntimeError`` from the subprocess launch; the session's
        ``close()`` cleans up the temp dir before we can inspect it,
        so we capture the argument instead.
        """
        import tempfile as _tempfile

        mkdtemp_dirs: list[str] = []
        original_mkdtemp = _tempfile.mkdtemp

        def _capture(*args, **kwargs):
            mkdtemp_dirs.append(kwargs.get("dir", ""))
            return original_mkdtemp(*args, **kwargs)

        async def _t():
            session = _CodexAppServerSession(
                codex_path="/bin/echo",
                cwd=cwd,
                env={},
                tool_executor=None,
            )
            with (
                patch("omnigent.inner.codex_executor.populate_codex_skills_from_bundle"),
                patch("omnigent.inner.codex_executor._populate_codex_home_config"),
                patch(
                    "omnigent.inner.codex_executor._codex_home_config_source_from_env",
                    return_value=None,
                ),
                patch(
                    "omnigent.inner.codex_executor._create_subprocess_exec",
                    new_callable=AsyncMock,
                    side_effect=RuntimeError("stop"),
                ),
                patch("tempfile.mkdtemp", side_effect=_capture),
            ):
                with contextlib.suppress(RuntimeError):
                    await session.start()

            self.assertTrue(mkdtemp_dirs, "mkdtemp was never called")
            return mkdtemp_dirs[0]

        return _run(_t())

    def test_start_stages_home_under_the_staging_root_not_cwd(self):
        """A writable cwd must NOT host the codex home: staging inside the
        workspace dirties the user's clone and hides the published skill
        paths behind the sandbox's hidden-dotdir mask.
        """
        import tempfile as _tempfile

        from omnigent.inner.codex_staging import codex_home_staging_root

        with _tempfile.TemporaryDirectory() as writable_dir:
            dir_used = self._run_start_and_capture_mkdtemp_dir(writable_dir)
            self.assertEqual(dir_used, str(codex_home_staging_root()))
            self.assertFalse(dir_used.startswith(writable_dir))

    def test_start_falls_back_to_tempdir_when_staging_root_uncreatable(self):
        """An uncreatable staging root must not break session start — the
        home falls back to the plain system temp directory.
        """
        import tempfile as _tempfile

        with (
            _tempfile.TemporaryDirectory() as writable_dir,
            patch(
                "omnigent.inner.codex_executor.codex_home_staging_root",
                side_effect=OSError("unwritable temp dir"),
            ),
        ):
            dir_used = self._run_start_and_capture_mkdtemp_dir(writable_dir)
            self.assertEqual(dir_used, _tempfile.gettempdir())

    def _start_until_worker_spawn(
        self, check_codex_home: Callable[[Path], None], **session_kwargs: Any
    ) -> None:
        """Run ``start()`` up to the worker spawn, handing its CODEX_HOME to *check_codex_home*."""

        async def _stop_before_spawn(*args: Any, **kwargs: Any) -> None:
            check_codex_home(Path(kwargs["env"]["CODEX_HOME"]))
            raise RuntimeError("stop before worker spawn")

        async def _t() -> None:
            with tempfile.TemporaryDirectory() as workspace:
                session = _CodexAppServerSession(
                    codex_path="/bin/echo",
                    cwd=workspace,
                    env={},
                    tool_executor=None,
                    **session_kwargs,
                )
                with (
                    patch("omnigent.inner.codex_executor._populate_codex_home_config"),
                    patch(
                        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
                        return_value=None,
                    ),
                    patch(
                        "omnigent.inner.codex_executor._create_subprocess_exec",
                        new_callable=AsyncMock,
                        side_effect=_stop_before_spawn,
                    ) as spawn,
                ):
                    with self.assertRaisesRegex(RuntimeError, "stop before worker spawn"):
                        await session.start()
                    spawn.assert_awaited_once()

        _run(_t())

    def test_start_stages_empty_skills_before_worker_spawn_when_disabled(self):
        """Disabled skills still have a real directory to mount read-only."""

        def _check(codex_home: Path) -> None:
            skills = codex_home / "skills"
            self.assertTrue(skills.is_dir())
            self.assertTrue(skills.is_symlink())
            self.assertTrue(skills.resolve().name.startswith("omnigent-codex-skills-"))
            self.assertEqual(list(skills.iterdir()), [])

        self._start_until_worker_spawn(_check, skills_filter="none")

    @unittest.skipUnless(hasattr(os, "getuid"), "a POSIX symlink stands in for the junction")
    def test_start_links_skills_through_a_junction_when_symlinks_are_refused(self):
        """Windows without Developer Mode refuses symlinks. Startup must still
        succeed, with the published skill path inside the session's grant.
        """
        from omnigent.inner import codex_staging

        def _junction(target: str, link: str) -> None:
            os.symlink(target, link, target_is_directory=True)

        def _check(codex_home: Path) -> None:
            manifest = (codex_home / "skills" / "alpha" / "SKILL.md").resolve()
            self.assertTrue(manifest.is_file())
            self.assertTrue(manifest.parents[1].name.startswith("omnigent-codex-skills-"))

        with tempfile.TemporaryDirectory() as root:
            bundle = Path(root) / "bundle"
            _mk_codex_skill(bundle / "skills", "alpha")
            with (
                patch.object(Path, "symlink_to", side_effect=OSError(1314, "privilege not held")),
                patch.object(codex_staging, "sys", SimpleNamespace(platform="win32")),
                patch.dict(sys.modules, {"_winapi": SimpleNamespace(CreateJunction=_junction)}),
            ):
                self._start_until_worker_spawn(_check, bundle_dir=bundle, skills_filter=["alpha"])

    def test_start_copies_skills_into_the_home_when_no_link_is_possible(self):
        """Without any directory link, Codex must still start and discover the
        bundle's skills, and the degraded sandbox visibility must be reported.
        """
        from omnigent.inner import codex_staging

        def _check(codex_home: Path) -> None:
            skills = codex_home / "skills"
            self.assertFalse(skills.is_symlink())
            self.assertTrue((skills / "alpha" / "SKILL.md").is_file())

        with tempfile.TemporaryDirectory() as root:
            bundle = Path(root) / "bundle"
            _mk_codex_skill(bundle / "skills", "alpha")
            with (
                patch.object(Path, "symlink_to", side_effect=OSError(1314, "privilege not held")),
                patch.object(codex_staging, "sys", SimpleNamespace(platform="linux")),
                self.assertLogs("omnigent.inner.codex_executor", level="WARNING") as logs,
            ):
                self._start_until_worker_spawn(_check, bundle_dir=bundle, skills_filter=["alpha"])
        self.assertTrue(any("restricted reads" in line for line in logs.output), logs.output)


@pytest.mark.parametrize("with_tools", [False, True])
@pytest.mark.parametrize(
    "os_env,expected_sandbox",
    [
        pytest.param(None, "read-only", id="default"),
        pytest.param(
            OSEnvSpec(sandbox=OSEnvSandboxSpec(write_paths=[])), "read-only", id="read-only"
        ),
        pytest.param(
            OSEnvSpec(sandbox=OSEnvSandboxSpec(write_paths=["."])),
            "workspace-write",
            id="workspace-write",
        ),
        pytest.param(
            OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")),
            "danger-full-access",
            id="disabled",
        ),
    ],
)
def test_run_turn_tools_do_not_widen_filesystem_permissions(
    os_env: OSEnvSpec | None, expected_sandbox: str, with_tools: bool
) -> None:
    async def run() -> None:
        session = _FakeAppSession([[TurnComplete(response="done")]])
        executor = CodexExecutor(
            codex_path="/bin/echo",
            os_env=os_env,
            app_session_factory=lambda **kwargs: session,
        )
        tools = (
            [{"name": "lookup", "parameters": {"type": "object", "properties": {}}}]
            if with_tools
            else []
        )
        try:
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": "hi", "session_id": "s1"}], tools, ""
                )
            ]
            assert events == [TurnComplete(response="done")]
            assert session.calls[0]["sandbox"] == expected_sandbox
            assert session.calls[0]["tools"] == tools
        finally:
            await executor.close_session("s1")

    _run(run())


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="simulates Windows from a POSIX host")
@pytest.mark.parametrize("platform", ["posix", "windows"])
async def test_codex_home_private_mode_refusal_is_posix_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str
) -> None:
    """Windows cannot chmod a directory private (it reads back 0o777), so the
    CODEX_HOME mode refusal applies only where POSIX mode bits exist."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    real_chmod = os.chmod

    def _windows_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        real_chmod(path, 0o777 if os.path.isdir(path) else mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", _windows_chmod)
    if platform == "windows":
        monkeypatch.delattr(os, "getuid")
    spawn = AsyncMock(side_effect=RuntimeError("stop before worker spawn"))
    monkeypatch.setattr("omnigent.inner.codex_executor._populate_codex_home_config", Mock())
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
        lambda: None,
    )
    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", spawn)
    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd=str(tmp_path),
        env={},
        tool_executor=None,
    )

    if platform == "posix":
        with pytest.raises(OSError, match="unsafe signer CODEX_HOME"):
            await session.start()
        spawn.assert_not_awaited()
    else:
        with pytest.raises(RuntimeError, match="stop before worker spawn"):
            await session.start()
        spawn.assert_awaited_once()


@pytest.mark.parametrize(
    ("spec_model", "request_model", "compatible_provider", "expected_model"),
    [
        (None, None, True, None),
        ("native-model-alias", None, True, None),
        ("system.ai.example-model", None, True, "system.ai.example-model"),
        ("databricks-example-model", None, True, "databricks-example-model"),
        ("databricks/databricks-example-model", None, True, "databricks/databricks-example-model"),
        (
            "system.ai.example-default",
            "system.ai.example-selected",
            True,
            "system.ai.example-selected",
        ),
        ("system.ai.example-default", "native-model-alias", True, None),
        ("system.ai.example-model", None, False, None),
    ],
)
def test_run_turn_cli_config_preserves_databricks_model_selection(
    spec_model: str | None,
    request_model: str | None,
    compatible_provider: bool,
    expected_model: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Explicit Databricks models survive the provider pin; native aliases use CLI defaults."""

    monkeypatch.setenv("HOME", str(tmp_path))
    codex_home = tmp_path / "custom-codex"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    endpoint = (
        "https://workspace.ai-gateway.example.test/codex/v1"
        if compatible_provider
        else "https://gateway.example.com/codex/v1"
    )
    (codex_home / "config.toml").write_text(
        'model_provider = "Other"\n'
        '[model_providers.Other]\nbase_url = "https://gateway.example.com/codex/v1"\n'
        f'[model_providers.Databricks]\nbase_url = "{endpoint}"\n'
    )

    async def run() -> None:
        fake_session = _FakeAppSession([[TurnComplete(response="done")]])
        factory = Mock(return_value=fake_session)
        executor = CodexExecutor(
            codex_path="/bin/echo",
            model=spec_model,
            model_provider_override="Databricks",
            app_session_factory=factory,
        )
        try:
            async for _ in executor.run_turn(
                [{"role": "user", "content": "hi", "session_id": "s1"}],
                [],
                "",
                ExecutorConfig(model=request_model),
            ):
                pass
            assert fake_session.calls[0]["model"] == expected_model
            assert (
                'model_provider="Databricks"' in factory.call_args.kwargs["codex_config_overrides"]
            )
        finally:
            await executor.close_session("s1")

    _run(run())


def test_default_factory_wires_fresh_typed_signer_per_session(tmp_path: Path) -> None:
    async def _t() -> None:
        config = SignerLaunchConfig(
            binding_id="test-fake-provider-v1",
            endpoint="https://model.test/v1",
            routes=(FrozenModelRoute(method="POST", host="model.test", path="/v1/responses"),),
        )
        executor = CodexExecutor(
            cwd=str(tmp_path),
            os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="darwin_seatbelt")),
            codex_path="/bin/echo",
            model="gpt-5.4-mini",
            signer_launch_config=config,
        )

        first_state = _CodexSessionState()
        second_state = _CodexSessionState()
        executor._session_states["first"] = first_state
        executor._session_states["second"] = second_state
        first = await executor._ensure_app_session(
            "first",
            first_state,
            signature=(None, "model", str(tmp_path), "workspace-write"),
            effective_cwd=str(tmp_path),
        )
        second = await executor._ensure_app_session(
            "second",
            second_state,
            signature=(None, "model", str(tmp_path), "workspace-write"),
            effective_cwd=str(tmp_path),
        )

        first_signer = first._signer_factory()
        second_signer = second._signer_factory()
        assert isinstance(first_signer, SubprocessModelSigner)
        assert isinstance(second_signer, SubprocessModelSigner)
        assert first_signer is not second_signer
        assert first_signer._config is config
        rendered = "\n".join(executor._codex_config_overrides)
        assert 'env_key="OPENAI_API_KEY"' in rendered
        assert "auth=" not in rendered
        assert "gateway_auth_command" not in rendered

    _run(_t())


def test_signer_backed_executor_rejects_missing_sandbox_before_session() -> None:
    config = SignerLaunchConfig(
        binding_id="test-fake-provider-v1",
        endpoint="https://model.test/v1",
        routes=(FrozenModelRoute(method="POST", host="model.test", path="/v1/responses"),),
    )

    with pytest.raises(OSError, match="requires an active sandbox"):
        CodexExecutor(
            codex_path="/bin/echo",
            model="gpt-5.4-mini",
            signer_launch_config=config,
        )


def test_signer_backed_executor_rejects_ordinary_egress_rules_before_session() -> None:
    config = SignerLaunchConfig(
        binding_id="test-fake-provider-v1",
        endpoint="https://model.test/v1",
        routes=(FrozenModelRoute(method="POST", host="model.test", path="/v1/responses"),),
    )

    with pytest.raises(ValueError, match=r"does not support os_env\.sandbox\.egress_rules"):
        CodexExecutor(
            codex_path="/bin/echo",
            model="gpt-5.4-mini",
            os_env=OSEnvSpec(
                sandbox=OSEnvSandboxSpec(
                    type="darwin_seatbelt",
                    egress_rules=["GET api.github.com/repos/company/**"],
                )
            ),
            signer_launch_config=config,
        )


def test_run_turn_leaves_the_default_to_codex_on_codexs_own_login():
    """With no model anywhere, a codex-login turn starts on codex's own default.

    Omnigent names no model, so codex resolves its configured or catalog
    default instead of a release-pinned arm that can lag codex's catalog.
    """

    async def _t():
        fake_session = _FakeAppSession([[TurnComplete(response="done")]])
        executor = CodexExecutor(
            codex_path="/bin/echo",
            app_session_factory=lambda **kwargs: fake_session,
        )
        async for _ in executor.run_turn(
            [{"role": "user", "content": "hi", "session_id": "s1"}],
            [],
            "",
        ):
            pass
        model = fake_session.calls[0]["model"]
        assert model is None

    _run(_t())


@pytest.mark.parametrize(
    ("approval_mode", "approval_policy", "approvals_reviewer", "sandbox_type"),
    [
        (None, None, None, None),
        ("default", "on-request", "user", "workspaceWrite"),
        ("ask-for-approval", "on-request", "user", "workspaceWrite"),
        ("approve-for-me", "on-request", "auto_review", "workspaceWrite"),
        ("full-access", "never", "user", "dangerFullAccess"),
        ("read-only", "on-request", "user", "readOnly"),
    ],
)
@pytest.mark.parametrize(
    "service_tier,expected_tier",
    [(None, None), ("fast", "priority"), ("standard", "default"), ("ultrafast", "ultrafast")],
)
@pytest.mark.parametrize(
    "profile_cwd,configured_network",
    [
        (profile_cwd, network)
        for profile_cwd in ("same", "other", None)
        for network in (None, False, True)
    ]
    + [("root-added", True), ("network-flipped", True)],
)
async def test_codex_turn_start_applies_approval_mode(
    approval_mode: str | None,
    approval_policy: str | None,
    approvals_reviewer: str | None,
    sandbox_type: str | None,
    service_tier: str | None,
    expected_tier: str | None,
    tmp_path: Path,
    configured_network: bool | None,
    profile_cwd: str | None,
) -> None:
    from omnigent.harnesses.codex_native.launch_args import CodexWorkspaceProfile

    gitdir = tmp_path / "repo" / ".git" / "worktrees" / "feature"
    gitdir.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if configured_network is not None:
        (workspace / ".git").write_text(f"gitdir: {gitdir}\n")
    (gitdir / "commondir").write_text("../..\n")
    (gitdir / "gitdir").write_text(str(workspace / ".git"))
    session = _CodexAppServerSession(
        codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
    )
    if profile_cwd is not None:
        profile_roots = (
            (str(gitdir), str(workspace), "/opt/work/cache", "/opt/work/shared")
            if configured_network is not None
            else (str(workspace),)
        )
        session._workspace_profile = CodexWorkspaceProfile(
            "omnigent-workspace",
            (),
            profile_roots[:-1] if profile_cwd == "root-added" else profile_roots,
            configured_network is True and profile_cwd != "network-flipped",
        )
        session._workspace_profile_cwd = (
            tmp_path / "other" if profile_cwd == "other" else workspace
        ).resolve()
    uses_profile = profile_cwd == "same" and sandbox_type == "workspaceWrite"
    session.start = AsyncMock()
    session.__dict__["_proc"] = _FakeProcess()
    session.thread_id = "thread-1"
    session._request = AsyncMock(
        side_effect=lambda method, params: (
            {
                "result": {
                    "config": {
                        "sandbox_workspace_write": None
                        if configured_network is None
                        else {
                            "writable_roots": ["/opt/work/shared", "/opt/work/cache"],
                            "network_access": configured_network,
                        }
                    }
                }
            }
            if method == "config/read"
            else {"result": {"turn": {"id": "turn-1"}}}
        )
    )

    async def _complete() -> None:
        await asyncio.sleep(0.01)
        session._events.put_nowait(
            {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
        )

    complete_task = asyncio.create_task(_complete())
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=str(workspace),
            sandbox="workspace-write",
            approval_mode=approval_mode,
            service_tier=service_tier,
        )
    ]
    await complete_task
    assert isinstance(events[-1], TurnComplete)
    assert session._request.await_args is not None
    turn_params = session._request.await_args.args[1]
    if expected_tier is None:
        assert "serviceTier" not in turn_params
    else:
        assert turn_params["serviceTier"] == expected_tier
    if approval_mode is None:
        assert "approvalPolicy" not in turn_params
        assert "approvalsReviewer" not in turn_params
        assert "sandboxPolicy" not in turn_params
    elif uses_profile:
        assert turn_params["approvalPolicy"] == approval_policy
        assert turn_params["approvalsReviewer"] == approvals_reviewer
        assert turn_params["permissions"] == "omnigent-workspace"
        assert "sandboxPolicy" not in turn_params
    else:
        assert turn_params["approvalPolicy"] == approval_policy
        assert turn_params["approvalsReviewer"] == approvals_reviewer
        expected_sandbox = {"type": sandbox_type}
        if sandbox_type == "workspaceWrite":
            expected_sandbox["writableRoots"] = [str(workspace)]
            if configured_network is not None:
                expected_sandbox.update(
                    writableRoots=[
                        str(workspace),
                        "/opt/work/shared",
                        "/opt/work/cache",
                        str(gitdir),
                    ],
                    networkAccess=configured_network,
                )
        assert turn_params["sandboxPolicy"] == expected_sandbox
    config_reads = [
        call for call in session._request.await_args_list if call.args[0] == "config/read"
    ]
    assert ("permissions" in turn_params) == uses_profile
    assert len(config_reads) == (1 if sandbox_type == "workspaceWrite" else 0)


@pytest.mark.parametrize("profile", [False, True])
async def test_codex_turn_start_ignores_unknown_approval_mode(
    caplog: pytest.LogCaptureFixture,
    profile: bool,
) -> None:
    session = _CodexAppServerSession(
        codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
    )
    if profile:
        from omnigent.harnesses.codex_native.launch_args import CodexWorkspaceProfile

        session._workspace_profile = CodexWorkspaceProfile("omnigent-workspace", ())
        session._workspace_profile_cwd = Path("/tmp/workspace").resolve()
    session.start = AsyncMock()
    session.__dict__["_proc"] = _FakeProcess()
    session.thread_id = "thread-1"
    session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

    async def _complete() -> None:
        await asyncio.sleep(0.01)
        session._events.put_nowait(
            {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
        )

    complete_task = asyncio.create_task(_complete())
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
            approval_mode="bogus",
        )
    ]
    await complete_task
    assert isinstance(events[-1], TurnComplete)
    assert session._request.await_args is not None
    turn_params = session._request.await_args.args[1]
    assert "approvalPolicy" not in turn_params
    assert "approvalsReviewer" not in turn_params
    assert "sandboxPolicy" not in turn_params
    assert "permissions" not in turn_params
    assert any(
        record.name == "omnigent.inner.codex_executor"
        and record.levelname == "WARNING"
        and "bogus" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    ("method", "request_params", "action", "expected_result"),
    [
        (
            "item/commandExecution/requestApproval",
            {"turnId": "turn-1", "command": "pwd"},
            "accept",
            {"decision": "accept"},
        ),
        (
            "item/commandExecution/requestApproval",
            {"turnId": "turn-1", "command": "pwd"},
            "decline",
            {"decision": "decline"},
        ),
        (
            "item/commandExecution/requestApproval",
            {"turnId": "turn-1", "command": "pwd"},
            None,
            {"decision": "decline"},
        ),
        (
            "item/commandExecution/requestApproval",
            {"turnId": "turn-1", "command": "pwd"},
            "no-result",
            {"decision": "decline"},
        ),
        (
            "item/permissions/requestApproval",
            {"turnId": "turn-1", "permissions": {"network": {"enabled": True}}},
            "accept",
            {"permissions": {"network": {"enabled": True}}, "scope": "turn"},
        ),
        ("unknown/request", {"turnId": "turn-1"}, None, None),
        (
            "item/commandExecution/requestApproval",
            {"turnId": "old-turn", "command": "pwd"},
            "accept",
            {"decision": "decline"},
        ),
        ("item/commandExecution/requestApproval", [], None, -32602),
        ("mcpServer/elicitation/request", {"mode": [], "message": "Choose"}, None, -32602),
    ],
)
async def test_codex_server_request_is_answered_and_turn_completes(
    method: str,
    request_params: Any,
    action: str | None,
    expected_result: dict[str, Any] | int | None,
) -> None:
    seen = []

    async def _elicit(params):
        seen.append(params)
        if action == "accept":
            return ElicitationResult(action="accept")
        if action == "decline":
            return ElicitationResult(action="decline")
        return None

    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd="/tmp/workspace",
        env={},
        tool_executor=None,
        raw_elicitation_handler=_elicit if action is not None else None,
    )
    session.start = AsyncMock()
    fake_proc = _FakeProcess()
    session.__dict__["_proc"] = fake_proc
    session.thread_id = "thread-1"
    session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

    request_message = {"id": 42, "method": method, "params": request_params}
    stale_queued_request = (
        isinstance(request_params, dict) and request_params.get("turnId") == "old-turn"
    )
    if stale_queued_request:
        session._events.put_nowait(request_message)

    async def _inject_events() -> None:
        await asyncio.sleep(0.01)
        if not stale_queued_request:
            session._events.put_nowait(request_message)
        session._events.put_nowait(
            {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
        )

    inject_task = asyncio.create_task(_inject_events())
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
        )
    ]
    await inject_task
    assert isinstance(events[-1], TurnComplete)
    assert len(fake_proc.stdin.writes) == 1
    reply = json.loads(fake_proc.stdin.writes[0])
    assert reply["id"] == 42
    if expected_result is None or isinstance(expected_result, int):
        assert reply["error"]["code"] == (expected_result or -32601)
    else:
        assert reply["result"] == expected_result
    if action is not None and request_params["turnId"] == "turn-1":
        assert len(seen) == 1
        assert seen[0].phase == (
            "codex_permissions_approval"
            if method == "item/permissions/requestApproval"
            else "codex_command_approval"
        )
    else:
        assert seen == []


@pytest.mark.parametrize("request_turn_id", ["turn-1", "old-turn"])
async def test_codex_tail_declines_queued_approval_request(request_turn_id: str) -> None:
    session = _CodexAppServerSession(
        codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
    )
    session.start = AsyncMock()
    fake_proc = _FakeProcess()
    session.__dict__["_proc"] = fake_proc
    session.thread_id = "thread-1"
    session._request = AsyncMock(return_value={"result": {"turn": {"id": "turn-1"}}})

    async def _inject_events() -> None:
        await asyncio.sleep(0.01)
        session._events.put_nowait(
            {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
        )
        session._events.put_nowait(
            {
                "id": 42,
                "method": "item/commandExecution/requestApproval",
                "params": {"turnId": request_turn_id, "command": "pwd"},
            }
        )
        session._events.put_nowait(
            {
                "method": "item/completed",
                "params": {
                    "turnId": "turn-1",
                    "item": {
                        "id": "answer-1",
                        "type": "agentMessage",
                        "phase": "final_answer",
                        "text": "done",
                    },
                },
            }
        )

    inject_task = asyncio.create_task(_inject_events())
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="gpt-5.4-mini",
            cwd=".",
            sandbox="workspace-write",
        )
    ]
    await inject_task
    assert isinstance(events[-1], TurnComplete)
    assert len(fake_proc.stdin.writes) == 1
    assert json.loads(fake_proc.stdin.writes[0]) == {"id": 42, "result": {"decision": "decline"}}


async def test_codex_server_request_encoding_failure_gets_one_invalid_params_reply() -> None:
    session = _CodexAppServerSession(
        codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
    )
    fake_proc = _FakeProcess()
    session.__dict__["_proc"] = fake_proc
    message = {
        "id": 42,
        "method": "item/commandExecution/requestApproval",
        "params": {"turnId": "turn-1", "command": "pwd"},
    }
    with patch(
        "omnigent.server.routes._codex_elicitation.CodexElicitationRequest.build_response",
        side_effect=ValueError("bad verdict"),
    ):
        assert await session._answer_server_request(message, None)
    assert len(fake_proc.stdin.writes) == 1
    assert json.loads(fake_proc.stdin.writes[0]) == {
        "id": 42,
        "error": {"code": -32602, "message": "bad verdict"},
    }


async def test_codex_server_request_send_failure_does_not_reply_twice() -> None:
    session = _CodexAppServerSession(
        codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
    )
    fake_proc = _FakeProcess()
    session.__dict__["_proc"] = fake_proc
    fake_proc.stdin.drain = AsyncMock(side_effect=RuntimeError("write failed"))
    message = {
        "id": 42,
        "method": "item/commandExecution/requestApproval",
        "params": {"turnId": "turn-1", "command": "pwd"},
    }
    with pytest.raises(RuntimeError, match="write failed"):
        await session._answer_server_request(message, None)
    assert len(fake_proc.stdin.writes) == 1


async def test_codex_executor_passes_raw_bridge_and_turn_approval_mode() -> None:
    fake_session = _FakeAppSession([[TurnComplete(response="done")]])
    factory_args = {}

    def _factory(**kwargs):
        factory_args.update(kwargs)
        return fake_session

    async def _elicit(_params):
        return ElicitationResult(action="decline")

    executor = CodexExecutor(
        codex_path="/bin/echo",
        app_session_factory=_factory,  # type: ignore[arg-type]
    )
    executor._raw_elicitation_handler = _elicit
    events = [
        event
        async for event in executor.run_turn(
            [{"role": "user", "content": "hi", "session_id": "s1"}],
            [],
            "",
            ExecutorConfig(approval_mode="read-only", service_tier="fast"),
        )
    ]
    assert isinstance(events[-1], TurnComplete)
    assert factory_args["raw_elicitation_handler"] is _elicit
    assert fake_session.calls[0]["approval_mode"] == "read-only"
    assert fake_session.calls[0]["service_tier"] == "fast"


# ── Gateway-auth error surfacing (issue: codex SDK head swallows 401s) ──────


def test_parse_codex_gateway_error_extracts_status_and_url():
    """The real ``unexpected status 401 … url: …`` stderr line is classified."""
    line = (
        'ERROR: unexpected status 401 Unauthorized: {"error_code":401,"message":'
        '"Credential was not sent or was of an unsupported type for this API."}, '
        "url: https://host/ai-gateway/codex/v1/responses"
    )
    error = _parse_codex_gateway_error(line)
    assert error is not None
    assert error.code == 401
    assert error.reason == "Unauthorized"
    assert error.url == "https://host/ai-gateway/codex/v1/responses"
    assert error.fatal is True
    detail = error.detail(model="databricks-gpt-5")
    assert "401" in detail
    assert "databricks-gpt-5" in detail
    assert "ai-gateway/codex/v1/responses" in detail


def test_parse_codex_gateway_error_ignores_ordinary_stderr():
    """Ordinary stderr (including the retry lines) is not misclassified."""
    assert _parse_codex_gateway_error("Reconnecting... 3/5") is None
    assert _parse_codex_gateway_error("some unrelated log line") is None
    assert _parse_codex_gateway_error("") is None


def test_parse_codex_gateway_error_5xx_not_fatal():
    """A 5xx is attributed but not treated as fast-fail (a retry might fix it)."""
    error = _parse_codex_gateway_error(
        "unexpected status 503 Service Unavailable: {}, url: https://h/x"
    )
    assert error is not None
    assert error.code == 503
    assert error.fatal is False
    assert "auth likely" not in error.detail()


def test_note_stderr_gateway_error_records_into_health_slot():
    """A parsed gateway rejection is recorded where the idle watchdog reads it."""
    native_forwarder_health.clear()
    try:
        session = _CodexAppServerSession(
            codex_path="/bin/echo", cwd="/tmp/w", env={}, tool_executor=None
        )
        session._note_stderr_gateway_error(
            "unexpected status 401 Unauthorized: {}, url: https://h/ai-gateway/codex/v1/responses"
        )
        detail = native_forwarder_health.recent_post_failure(60.0)
        assert detail is not None
        assert "gateway returned 401" in detail
        assert "ai-gateway/codex/v1/responses" in detail
    finally:
        native_forwarder_health.clear()


def test_fatal_gateway_arms_only_after_retries_exhausted():
    """Fast-fail arms only when BOTH a 401 and a final ``Reconnecting N/N`` are seen."""
    native_forwarder_health.clear()
    try:
        session = _CodexAppServerSession(
            codex_path="/bin/echo", cwd="/tmp/w", env={}, tool_executor=None
        )
        # A 401 alone (retries not yet exhausted) must not arm fast-fail.
        session._note_stderr_gateway_error("Reconnecting... 3/5")
        session._note_stderr_gateway_error(
            "unexpected status 401 Unauthorized: {}, url: https://h/x"
        )
        assert session._fatal_gateway_error is None
        # The final retry line arms it.
        session._note_stderr_gateway_error("Reconnecting... 5/5")
        assert session._fatal_gateway_error is not None
        assert session._fatal_gateway_error.code == 401
    finally:
        native_forwarder_health.clear()


def test_app_server_run_turn_fails_fast_on_gateway_auth_error():
    """An auth-class gateway rejection surfaces the real cause promptly as an
    ExecutorError, instead of stalling to the generic idle-watchdog message."""

    async def _t():
        native_forwarder_health.clear()
        session = _CodexAppServerSession(
            codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
        )
        session.start = AsyncMock()
        session._proc = _FakeProcess()
        session._request = AsyncMock(
            side_effect=[
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
                {"result": {}},
            ]
        )

        # The stderr loop would set this once the CLI exhausts its retries on a
        # 401; simulate that arriving mid-wait (no turn events ever emitted).
        async def _inject_gateway_error() -> None:
            await asyncio.sleep(0.01)
            session._note_stderr_gateway_error("Reconnecting... 5/5")
            session._note_stderr_gateway_error(
                "unexpected status 401 Unauthorized: {}, "
                "url: https://h/ai-gateway/codex/v1/responses"
            )

        inject_task = asyncio.create_task(_inject_gateway_error())
        events = [
            event
            async for event in session.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="Be helpful.",
                model="databricks-gpt-5",
                cwd=".",
                sandbox="workspace-write",
            )
        ]
        await inject_task

        errors = [e for e in events if isinstance(e, ExecutorError)]
        assert errors, f"expected an ExecutorError, got {events}"
        message = errors[-1].message
        assert "401" in message
        assert "databricks-gpt-5" in message
        assert "wedged LLM" not in message
        assert errors[-1].retryable is False
        session._request.assert_any_await(
            "turn/interrupt",
            {"threadId": "thread-1", "turnId": "turn-1"},
        )
        native_forwarder_health.clear()

    _run(_t())


def test_signer_runtime_auth_failure_preserves_recovery_error():
    async def _t():
        native_forwarder_health.clear()
        session = _CodexAppServerSession(
            codex_path="/bin/echo",
            cwd="/tmp/workspace",
            env={},
            tool_executor=None,
            provider_auth_authority=(
                "https://workspace.cloud.databricks.com",
                "agent-profile",
            ),
        )
        session.start = AsyncMock()
        session._proc = _FakeProcess()
        session._request = AsyncMock(
            side_effect=[
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
                {"result": {}},
            ]
        )

        async def _inject_gateway_error() -> None:
            await asyncio.sleep(0.01)
            session._note_stderr_gateway_error("Reconnecting... 5/5")
            session._note_stderr_gateway_error(
                "unexpected status 401 Unauthorized: {}, "
                "url: https://workspace.cloud.databricks.com/"
                "ai-gateway/codex/v1/responses"
            )

        inject_task = asyncio.create_task(_inject_gateway_error())
        try:
            with pytest.raises(ProviderAuthRequired) as raised:
                async for _ in session.run_turn(
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    system_prompt="Be helpful.",
                    model="databricks-gpt-5",
                    cwd=".",
                    sandbox="workspace-write",
                ):
                    pass
            assert raised.value.code == "PROVIDER_AUTH_REQUIRED"
            assert raised.value.remediation == "ucode configure"
        finally:
            await inject_task
            native_forwarder_health.clear()

    _run(_t())


def test_run_turn_clears_stale_gateway_error_at_turn_start():
    """A new turn forgets a prior turn's fatal signal so it can't misfire."""

    async def _t():
        session = _CodexAppServerSession(
            codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
        )
        session.start = AsyncMock()
        session._proc = _FakeProcess()
        session._request = AsyncMock(
            side_effect=[
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
            ]
        )
        # Pretend a prior turn left a fatal signal set.
        session._fatal_gateway_error = _parse_codex_gateway_error(
            "unexpected status 401 Unauthorized: {}, url: https://h/x"
        )

        async def _inject_turn_completed() -> None:
            await asyncio.sleep(0.01)
            session._events.put_nowait(
                {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}
            )

        inject_task = asyncio.create_task(_inject_turn_completed())
        events = [
            event
            async for event in session.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="Be helpful.",
                model="databricks-gpt-5",
                cwd=".",
                sandbox="workspace-write",
            )
        ]
        await inject_task
        # The stale signal was cleared at turn start, so the turn completes
        # normally rather than fast-failing on it.
        assert any(isinstance(e, TurnComplete) for e in events), events
        assert not any(isinstance(e, ExecutorError) for e in events), events

    _run(_t())


# A launcher certificate error plus a connection retry must fail the turn promptly.

_CERTIFICATE_STDERR_LINE = (
    "Failed to fetch safe flags from proxy: [SSL: SSLV3_ALERT_CERTIFICATE_EXPIRED] "
    "ssl/tls alert certificate expired (_ssl.c:2580)"
)


def _connection_retry_event(*, http_status: int | None = None) -> dict:
    """The ``error``/``willRetry`` notification codex-cli 0.154 emits per reconnect."""
    return {
        "method": "error",
        "params": {
            "error": {
                "message": "Reconnecting... waiting for network",
                "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": http_status}},
                "additionalDetails": "Connection failed: error sending request",
            },
            "willRetry": True,
            "threadId": "thread-1",
            "turnId": "turn-1",
        },
    }


def _completed_turn_event() -> dict:
    return {
        "method": "turn/completed",
        "params": {"turn": {"id": "turn-1", "status": "completed"}},
    }


def _session_with_scripted_turn() -> _CodexAppServerSession:
    session = _CodexAppServerSession(
        codex_path="/bin/echo", cwd="/tmp/workspace", env={}, tool_executor=None
    )
    session.start = AsyncMock()
    session._proc = _FakeProcess()
    session._request = AsyncMock(
        side_effect=[
            {"result": {"thread": {"id": "thread-1"}}},
            {"result": {"turn": {"id": "turn-1"}}},
            {"result": {}},
        ]
    )
    return session


async def _run_turn_with_events(session: _CodexAppServerSession, events: list[dict]) -> list:
    async def _inject() -> None:
        for event in events:
            await asyncio.sleep(0.01)
            session._events.put_nowait(event)

    inject_task = asyncio.create_task(_inject())
    # Bounded so a head that keeps waiting on Codex's reconnect loop fails
    # here instead of hanging the suite.
    async with asyncio.timeout(10):
        collected = [
            event
            async for event in session.run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="Be helpful.",
                model="gpt-5",
                cwd=".",
                sandbox="workspace-write",
            )
        ]
    await inject_task
    return collected


def test_certificate_failure_on_stderr_fails_fast_on_connection_retry():
    """The launcher's certificate line plus Codex's first reconnect ends the turn."""

    async def _t():
        native_forwarder_health.clear()
        try:
            session = _session_with_scripted_turn()
            session._note_stderr_gateway_error(_CERTIFICATE_STDERR_LINE)

            events = await _run_turn_with_events(session, [_connection_retry_event()])

            errors = [event for event in events if isinstance(event, ExecutorError)]
            assert len(errors) == 1, events
            error = errors[0]
            assert error.retryable is False
            assert "could not connect to its model endpoint for gpt-5" in error.message
            assert "the TLS certificate has expired" in error.message
            assert "SSLV3_ALERT_CERTIFICATE_EXPIRED" in error.message
            assert "wedged LLM" not in error.message
            assert error.code == "model_endpoint_certificate_rejected"
            assert error.title == "Codex can't reach its model endpoint"
            assert error.remediation is not None and "run dbcert" in error.remediation
            session._request.assert_any_await(
                "turn/interrupt", {"threadId": "thread-1", "turnId": "turn-1"}
            )
        finally:
            native_forwarder_health.clear()

    _run(_t())


def test_connection_retry_without_certificate_evidence_keeps_waiting():
    """Codex reconnecting on its own stays a retry; only the idle-watchdog cause is recorded."""

    async def _t():
        native_forwarder_health.clear()
        try:
            session = _session_with_scripted_turn()

            events = await _run_turn_with_events(
                session, [_connection_retry_event(), _completed_turn_event()]
            )

            assert not any(isinstance(event, ExecutorError) for event in events), events
            detail = native_forwarder_health.recent_post_failure(60.0)
            assert detail is not None
            assert "reconnecting to its model endpoint" in detail
            assert "Connection failed: error sending request" in detail
        finally:
            native_forwarder_health.clear()

    _run(_t())


def test_retry_with_http_status_is_not_blamed_on_certificate():
    """A retry that got an HTTP response reached the endpoint over TLS, so the turn continues."""

    async def _t():
        native_forwarder_health.clear()
        try:
            session = _session_with_scripted_turn()
            session._note_stderr_gateway_error(_CERTIFICATE_STDERR_LINE)

            events = await _run_turn_with_events(
                session, [_connection_retry_event(http_status=503), _completed_turn_event()]
            )

            assert not any(isinstance(event, ExecutorError) for event in events), events
        finally:
            native_forwarder_health.clear()

    _run(_t())


def _failed_turn_event(message: str) -> dict:
    return {"method": "turn/failed", "params": {"turn": {"id": "turn-1"}, "message": message}}


def test_turn_failed_on_connection_names_certificate_cause():
    """A connection-level turn failure after the certificate line names the certificate."""

    async def _t():
        session = _session_with_scripted_turn()
        session._note_stderr_gateway_error(_CERTIFICATE_STDERR_LINE)

        events = await _run_turn_with_events(
            session, [_failed_turn_event("stream disconnected: error sending request")]
        )

        errors = [event for event in events if isinstance(event, ExecutorError)]
        assert len(errors) == 1, events
        assert errors[0].retryable is False
        assert "the TLS certificate has expired" in errors[0].message
        assert "SSLV3_ALERT_CERTIFICATE_EXPIRED" in errors[0].message
        assert "Codex reported: stream disconnected: error sending request" in errors[0].message

    _run(_t())


def test_turn_failed_after_connection_retry_names_certificate_cause():
    """A retry that got no response, then a bare failure, is still the certificate's doing."""

    async def _t():
        session = _session_with_scripted_turn()
        session._note_stderr_gateway_error(_CERTIFICATE_STDERR_LINE)
        session._request = AsyncMock(
            side_effect=[
                {"result": {"thread": {"id": "thread-1"}}},
                {"result": {"turn": {"id": "turn-1"}}},
            ]
        )
        # Interrupting is best-effort; a failed interrupt must not mask the cause.
        session._interrupt_failed_turn = AsyncMock()

        events = await _run_turn_with_events(
            session, [_connection_retry_event(), _failed_turn_event("turn failed")]
        )

        errors = [event for event in events if isinstance(event, ExecutorError)]
        assert len(errors) == 1, events
        assert errors[0].retryable is False
        assert "the TLS certificate has expired" in errors[0].message

    _run(_t())


def test_turn_failed_for_unrelated_reason_keeps_its_own_error():
    """A tool or provider failure keeps Codex's text and stays retryable despite the line."""

    async def _t():
        session = _session_with_scripted_turn()
        session._note_stderr_gateway_error(_CERTIFICATE_STDERR_LINE)

        events = await _run_turn_with_events(
            session, [_failed_turn_event("command exited with code 1")]
        )

        errors = [event for event in events if isinstance(event, ExecutorError)]
        assert len(errors) == 1, events
        assert errors[0].retryable is True
        assert errors[0].message == "command exited with code 1"

    _run(_t())


@pytest.mark.parametrize(
    "turn",
    [{"id": "turn-1", "status": "completed"}, {"id": "turn-1"}],
    ids=["status-completed", "legacy-no-status"],
)
def test_completed_turn_clears_certificate_evidence(turn: dict):
    """A turn that reaches the model proves the egress works; the launch-time line is forgotten."""

    async def _t():
        session = _session_with_scripted_turn()
        session._note_stderr_gateway_error(_CERTIFICATE_STDERR_LINE)
        assert session._certificate_failure is not None

        events = await _run_turn_with_events(
            session, [{"method": "turn/completed", "params": {"turn": turn}}]
        )

        assert not any(isinstance(event, ExecutorError) for event in events), events
        assert session._certificate_failure is None

    _run(_t())


@pytest.mark.parametrize(
    "sandbox,containment",
    [
        ("workspace-write", False),
        ("read-only", False),
        ("danger-full-access", False),
        ("workspace-write", True),
    ],
)
@pytest.mark.parametrize("profile_cwd", ["same", "other", None])
async def test_codex_thread_start_workspace_profile(
    tmp_path: Path, sandbox: str, containment: bool, profile_cwd: str | None
) -> None:
    from omnigent.harnesses.codex_native.launch_args import CodexWorkspaceProfile

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session = _CodexAppServerSession(
        codex_path="/fixture/codex", cwd=str(workspace), env={}, tool_executor=None
    )
    session.start = AsyncMock()
    session._proc = _FakeProcess()
    session._containment_confirmed = containment
    if profile_cwd is not None:
        session._workspace_profile = CodexWorkspaceProfile("omnigent-workspace", ())
        session._workspace_profile_cwd = (
            workspace if profile_cwd == "same" else tmp_path
        ).resolve()

    async def request(method: str, params: dict) -> dict:
        if method == "thread/start":
            return {"result": {"thread": {"id": "thread-1"}}}
        if method == "turn/start":
            asyncio.get_running_loop().call_later(
                0.01,
                session._events.put_nowait,
                {"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}},
            )
        return {"result": {"turn": {"id": "turn-1"}}}

    session._request = AsyncMock(side_effect=request)
    events = [
        event
        async for event in session.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            model="mock-model",
            cwd=".",
            sandbox=sandbox,
        )
    ]
    assert isinstance(events[-1], TurnComplete)
    thread_params = session._request.await_args_list[0].args[1]
    expected = {"approvalPolicy": "never", "cwd": ".", "model": "mock-model"}
    if sandbox == "workspace-write" and not containment and profile_cwd == "same":
        expected["permissions"] = "omnigent-workspace"
    else:
        expected["sandbox"] = "danger-full-access" if containment else sandbox
    assert thread_params == expected
    turn_params = session._request.await_args.args[1]
    assert turn_params == {"threadId": "thread-1", "input": [{"type": "text", "text": "hi"}]}


@pytest.mark.parametrize(
    "gate",
    [
        "open",
        "private-default",
        "windows",
        "windows-unknown",
        "windows-probe-error",
        "unknown",
        "old",
        "non-repo",
        "error",
    ],
)
async def test_codex_spawn_workspace_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate: str, caplog: pytest.LogCaptureFixture
) -> None:
    import subprocess
    import threading

    from omnigent.inner import codex_executor as module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if gate != "non-repo":
        subprocess.run(["git", "-C", str(workspace), "init"], check=True, capture_output=True)
    source = tmp_path / "source"
    source.mkdir()
    (source / "config.toml").write_text(
        'default_permissions="custom"\n'
        if gate == "private-default"
        else 'sandbox_mode="read-only"\n[sandbox_workspace_write]\nnetwork_access=true\n'
    )
    monkeypatch.setattr(module, "_codex_home_config_source_from_env", lambda: source)
    monkeypatch.setattr(module, "codex_home_staging_root", lambda: tmp_path)
    monkeypatch.setattr(module, "populate_codex_skills_from_bundle", lambda *a, **kw: None)
    monkeypatch.setattr(
        module,
        "prepare_codex_worker",
        lambda **kw: CodexWorkerLaunch(launch_path="/fixture/codex", sandboxed=False),
    )
    windows = gate.startswith("windows")
    if windows:
        monkeypatch.setattr(module, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    if gate == "windows":
        (workspace / ".git" / "config.worktree").touch()
    version = (
        None
        if gate in {"unknown", "windows-unknown"}
        else (0, 138, 9)
        if gate == "old"
        else (0, 163, 0)
        if gate == "windows"
        else (0, 139, 0)
    )
    probe = AsyncMock(return_value=version)
    if gate == "windows-probe-error":
        probe.side_effect = OSError("version probe unavailable")
    monkeypatch.setattr(module, "_codex_cli_version", probe)
    original = module.codex_workspace_profile
    main_thread = threading.get_ident()

    def build(*args: Any, **kwargs: Any):
        assert threading.get_ident() != main_thread
        assert kwargs["launch_args"] == ()
        assert kwargs["server_overrides"] == ["sandbox_workspace_write.network_access=false"]
        assert kwargs["windows_sdk"] == windows
        if gate == "error":
            raise RuntimeError("profile discovery failed")
        if gate == "windows":
            from omnigent.harnesses.codex_native import launch_args

            with patch.object(launch_args, "os", SimpleNamespace(**{**vars(os), "name": "nt"})):
                return original(*args, **kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "codex_workspace_profile", build)
    spawn = AsyncMock(side_effect=RuntimeError("stop before worker spawn"))
    monkeypatch.setattr(module, "_create_subprocess_exec", spawn)
    session = _CodexAppServerSession(
        codex_path="/fixture/codex",
        cwd=str(workspace),
        env={},
        tool_executor=None,
        codex_config_overrides=["sandbox_workspace_write.network_access=false"],
    )
    with pytest.raises(RuntimeError, match="stop before worker spawn"):
        await session.start()
    assert probe.await_count == (0 if gate == "non-repo" else 1)
    argv = list(spawn.await_args.args)
    baseline = [
        "/fixture/codex",
        "app-server",
        "-c",
        "sandbox_workspace_write.network_access=false",
    ]
    if gate in {"open", "windows"}:
        assert session._workspace_profile is not None
        assert session._workspace_profile_cwd == workspace.resolve()
        overrides = session._workspace_profile.config_overrides
        assert not any("network.enabled=true" in value for value in overrides)
        assert argv == baseline + [token for override in overrides for token in ("-c", override)]
    else:
        assert session._workspace_profile is None
        assert argv == baseline
    if gate == "error":
        assert "Failed to build Codex workspace permission profile" in caplog.text
    if gate in {"windows-unknown", "windows-probe-error"}:
        warnings = [
            record.getMessage() for record in caplog.records if record.levelname == "WARNING"
        ]
        assert warnings == [
            "Codex Windows workspace permission profile disabled: Codex version is unavailable"
            if gate == "windows-unknown"
            else "Failed to probe Codex permission profile support"
        ]


@pytest.mark.skipif(os.name != "posix", reason="workspace profiles require POSIX")
@pytest.mark.parametrize("repository", [False, True])
async def test_codex_workspace_profile_version_probe_requires_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: bool
) -> None:
    import subprocess
    import threading

    from omnigent.inner import codex_executor as module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if repository:
        subprocess.run(["git", "-C", str(workspace), "init"], check=True, capture_output=True)
    nested = workspace / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    discover = module.detect_git_root
    main_thread = threading.get_ident()

    def detect(path: Path) -> Path | None:
        assert threading.get_ident() != main_thread
        assert path == nested.resolve()
        return discover(path)

    monkeypatch.setattr(module, "detect_git_root", detect)
    monkeypatch.setattr(module, "_codex_home_config_source_from_env", lambda: None)
    monkeypatch.setattr(module, "_populate_codex_home_config", Mock())
    monkeypatch.setattr(module, "codex_home_staging_root", lambda: tmp_path)
    monkeypatch.setattr(
        module,
        "prepare_codex_worker",
        lambda **kw: CodexWorkerLaunch(launch_path="/fixture/codex", sandboxed=False),
    )
    probe = AsyncMock(return_value=None)
    monkeypatch.setattr(module, "_codex_cli_version", probe)
    spawn = AsyncMock(side_effect=RuntimeError("stop before worker spawn"))
    monkeypatch.setattr(module, "_create_subprocess_exec", spawn)
    session = _CodexAppServerSession(
        codex_path="/fixture/codex", cwd=None, env={}, tool_executor=None
    )
    with pytest.raises(RuntimeError, match="stop before worker spawn"):
        await session.start()
    if repository:
        probe.assert_awaited_once_with("/fixture/codex")
    else:
        probe.assert_not_called()
    spawn.assert_awaited_once()


@pytest.mark.parametrize("collision", [None, "side", "ambiguous-alias"])
def test_resident_inventory_preserves_owner_identity_and_alias_uncertainty(monkeypatch, collision):
    from dataclasses import asdict

    identities = iter(["1" * 32, "2" * 32, "3" * 32])
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.uuid4",
        lambda: SimpleNamespace(hex=next(identities)),
    )
    executor = CodexExecutor(codex_path="/bin/echo")
    sessions = [
        _CodexAppServerSession(codex_path="/bin/echo", cwd=None, env={}, tool_executor=None)
        for _ in range(3)
    ]
    for app, thread in zip(sessions, ["thread-main", "thread-side", "thread-main"], strict=True):
        app.thread_id = thread
        app._started = True
        app._cleaned = False
        app.start = AsyncMock(side_effect=AssertionError("inventory must not start"))
        app.close = AsyncMock(side_effect=AssertionError("inventory must not close"))
    executor._session_states = {
        "main": _CodexSessionState(app_session=sessions[0]),
        "ui-alias": _CodexSessionState(app_session=sessions[0]),
        "side": _CodexSessionState(app_session=sessions[1], closing=True),
        "ambiguous-alias": _CodexSessionState(app_session=sessions[2]),
    }
    if collision:
        other = sessions[1 if collision == "side" else 2]
        monkeypatch.setattr(other, "_resident_incarnation_id", sessions[0].resident_incarnation_id)
        for _ in range(2):
            assert executor.resident_inventory() is None
            executor._session_states = dict(reversed(tuple(executor._session_states.items())))
        for app in sessions:
            app.start.assert_not_called()
            app.close.assert_not_called()
        return
    snapshot = executor.resident_inventory()
    assert asdict(snapshot) == {
        "owners": (
            {
                "incarnation_id": "1" * 32,
                "session_keys": ("main", "ui-alias"),
                "vendor_context_id": "thread-main",
                "started": True,
                "closing": False,
                "cleanup_complete": False,
                "transport_generation": None,
            },
            {
                "incarnation_id": "2" * 32,
                "session_keys": ("side",),
                "vendor_context_id": "thread-side",
                "started": True,
                "closing": True,
                "cleanup_complete": False,
                "transport_generation": None,
            },
            {
                "incarnation_id": "3" * 32,
                "session_keys": ("ambiguous-alias",),
                "vendor_context_id": "thread-main",
                "started": True,
                "closing": False,
                "cleanup_complete": False,
                "transport_generation": None,
            },
        ),
        "ambiguous_context_ids": ("thread-main",),
        "aliases_complete": False,
        "context_coverage_complete": False,
    }
    executor._session_states = dict(reversed(tuple(executor._session_states.items())))
    assert executor.resident_inventory() == snapshot
    executor._session_states.clear()
    sessions[0].thread_id = "changed"
    assert snapshot.owners[0].vendor_context_id == "thread-main"
    assert snapshot.owners[0].session_keys == ("main", "ui-alias")
    for app in sessions:
        app.start.assert_not_called()
        app.close.assert_not_called()


@pytest.mark.asyncio
async def test_resident_inventory_retains_closing_owner_until_cleanup_and_replacement(monkeypatch):
    identities = iter(["a" * 32, "b" * 32])
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.uuid4", lambda: SimpleNamespace(hex=next(identities))
    )
    executor = CodexExecutor(codex_path="/bin/echo")
    assert executor.resident_inventory().owners == ()
    app = _CodexAppServerSession(codex_path="/bin/echo", cwd=None, env={}, tool_executor=None)
    app.thread_id = "thread"
    app._started, app._cleaned = True, False
    executor._session_states["session"] = _CodexSessionState(app_session=app)
    entered, release = asyncio.Event(), asyncio.Event()

    async def close():
        entered.set()
        await release.wait()
        app._cleaned = True

    monkeypatch.setattr(app, "close", close)
    closing = asyncio.create_task(executor.close_session("session"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        (owner,) = executor.resident_inventory().owners
        assert owner.incarnation_id == "a" * 32
        assert owner.vendor_context_id == "thread"
        assert owner.closing and not owner.cleanup_complete
    finally:
        release.set()
        await asyncio.wait_for(closing, 2)
    empty = executor.resident_inventory()
    assert empty.owners == () and empty.context_coverage_complete is False
    replacement = _CodexAppServerSession(
        codex_path="/bin/echo", cwd=None, env={}, tool_executor=None
    )
    executor._session_states["session"] = _CodexSessionState(app_session=replacement)
    (owner,) = executor.resident_inventory().owners
    assert owner.incarnation_id == "b" * 32
    assert owner.vendor_context_id is None and not owner.started
    assert app.resident_incarnation_id == "a" * 32
    executor._session_states["unsupported"] = _CodexSessionState(app_session=SimpleNamespace())
    assert executor.resident_inventory() is None


@pytest.fixture
def maintenance_inventory_owner():
    app = _CodexAppServerSession(codex_path="/bin/echo", cwd=None, env={}, tool_executor=None)
    app.thread_id = "main-thread"
    app._started, app._cleaned = True, False
    app._send_response = AsyncMock()
    executor = CodexExecutor(codex_path="/bin/echo")
    executor._session_states["main"] = _CodexSessionState(app_session=app)
    return app, executor


@pytest.mark.asyncio
async def test_resident_inventory_keeps_pending_maintenance_attempt(maintenance_inventory_owner):
    app, executor = maintenance_inventory_owner
    entered = asyncio.Event()

    async def request(method, params):
        assert method == "thread/fork"
        entered.set()
        await asyncio.Event().wait()

    app._request = request
    ping = asyncio.create_task(app.keep_warm_ping())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        snapshot = executor.resident_inventory()
        assert snapshot is not None and len(snapshot.owners) == 2
        pending = [owner for owner in snapshot.owners if owner.vendor_context_id is None]
        assert len(pending) == 1
        assert pending[0].session_keys == ("main",)
        assert pending[0].incarnation_id != app.resident_incarnation_id
        assert not pending[0].started and not pending[0].cleanup_complete
    finally:
        ping.cancel()
        await asyncio.gather(ping, return_exceptions=True)
    assert executor.resident_inventory() == snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["ok", "failed", "cancel", "rpc-error", "timeout"])
@pytest.mark.parametrize("early", [False, True])
async def test_resident_inventory_retains_maintenance_after_routing_retirement(
    maintenance_inventory_owner, outcome, early
):
    app, executor = maintenance_inventory_owner
    executor._session_states["ui-alias"] = _CodexSessionState(app_session=app)
    entered = asyncio.Event()
    requests = []

    async def request(method, params):
        requests.append(method)
        if method == "thread/fork":
            if early:
                app._keep_warm_fork_id_for(
                    {
                        "method": "thread/started",
                        "params": {
                            "thread": {
                                "id": "maintenance-thread",
                                "ephemeral": True,
                                "threadSource": "omnigent-keep-warm",
                                "forkedFromId": "main-thread",
                            }
                        },
                    }
                )
            if outcome == "rpc-error":
                raise RuntimeError("lost fork reply")
            if outcome == "timeout":
                raise TimeoutError("fork timed out")
            return {"result": {"thread": {"id": "maintenance-thread"}}}
        if method == "turn/start":
            entered.set()
            if outcome == "cancel":
                await asyncio.Event().wait()
            app._keep_warm_queues["maintenance-thread"].put_nowait(
                {
                    "method": "turn/completed" if outcome == "ok" else "turn/failed",
                    "params": {"threadId": "maintenance-thread", "turn": {"id": "turn"}},
                }
            )
            return {"result": {"turn": {"id": "turn"}}}
        return {"result": {}}

    app._request = request
    ping = asyncio.create_task(app.keep_warm_ping())
    try:
        if outcome == "rpc-error":
            with pytest.raises(RuntimeError, match="lost fork reply"):
                await ping
        elif outcome == "timeout":
            assert (await ping).reason == "timeout"
        else:
            await asyncio.wait_for(entered.wait(), 2)
            if outcome == "cancel":
                ping.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await ping
            else:
                assert (await ping).outcome == ("ok" if outcome == "ok" else "failed")
        before_reads = tuple(requests)
        snapshot = executor.resident_inventory()
        assert snapshot is not None and len(snapshot.owners) == 2
        (fork,) = [
            owner
            for owner in snapshot.owners
            if owner.incarnation_id != app.resident_incarnation_id
        ]
        assert fork.vendor_context_id == (
            None if outcome in {"rpc-error", "timeout"} and not early else "maintenance-thread"
        )
        assert fork.session_keys == ("main", "ui-alias")
        assert not fork.cleanup_complete
        assert not snapshot.aliases_complete and not snapshot.context_coverage_complete
        assert "maintenance-thread" not in app._keep_warm_queues
        assert app._events.empty()
        if fork.vendor_context_id is not None:
            app._keep_warm_fork_id_for(
                {
                    "method": "thread/started",
                    "params": {
                        "thread": {
                            "id": "maintenance-thread",
                            "ephemeral": True,
                            "threadSource": "omnigent-keep-warm",
                            "forkedFromId": "main-thread",
                        }
                    },
                }
            )
            assert executor.resident_inventory() == snapshot
        assert tuple(requests) == before_reads
    finally:
        if not ping.done():
            ping.cancel()
        await asyncio.gather(ping, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["reused-id", "conflicting-id", "overflow", "collision"])
async def test_resident_inventory_maintenance_ambiguity_and_bounds(
    maintenance_inventory_owner, monkeypatch, fault
):
    import omnigent.inner.codex_executor as module

    app, executor = maintenance_inventory_owner
    if fault == "overflow":
        monkeypatch.setattr(module, "_KEEP_WARM_RETIRED_LIMIT", 2)
    if fault == "collision":
        monkeypatch.setattr(
            module, "uuid4", lambda: SimpleNamespace(hex=app.resident_incarnation_id)
        )

    async def request(method, params):
        if method == "thread/fork":
            if fault == "conflicting-id":
                app._keep_warm_fork_id_for(
                    {
                        "method": "thread/started",
                        "params": {
                            "thread": {
                                "id": "early-fork",
                                "ephemeral": True,
                                "threadSource": "omnigent-keep-warm",
                                "forkedFromId": "main-thread",
                            }
                        },
                    }
                )
            return {"result": {"thread": {"id": "fork"}}}
        if method == "turn/start":
            app._keep_warm_queues["fork"].put_nowait(
                {
                    "method": "turn/completed",
                    "params": {"threadId": "fork"},
                }
            )
            return {"result": {"turn": {"id": "turn"}}}
        return {"result": {}}

    app._request = request
    for _ in range(3 if fault == "overflow" else 2 if fault == "reused-id" else 1):
        assert (await app.keep_warm_ping()).outcome == "ok"
    snapshot = executor.resident_inventory()
    if fault == "reused-id":
        assert len(snapshot.owners) == 3
        assert snapshot.ambiguous_context_ids == ("fork",)
        assert len({owner.incarnation_id for owner in snapshot.owners}) == 3
    else:
        assert snapshot is None
        if fault == "overflow":
            assert len(app._resident_maintenance) == 2
        app._keep_warm_queues.clear()
        app._keep_warm_retired.clear()
        assert executor.resident_inventory() is None


def test_resident_inventory_unknown_for_unregistered_maintenance(maintenance_inventory_owner):
    app, executor = maintenance_inventory_owner
    app._keep_warm_fork_id_for(
        {
            "method": "thread/started",
            "params": {
                "thread": {
                    "id": "unregistered",
                    "ephemeral": True,
                    "threadSource": "omnigent-keep-warm",
                    "forkedFromId": "main-thread",
                }
            },
        }
    )
    assert executor.resident_inventory() is None


@pytest.mark.asyncio
async def test_resident_inventory_rejects_foreign_parent_during_fork_request(
    maintenance_inventory_owner,
):
    app, executor = maintenance_inventory_owner

    async def request(method, params):
        app._keep_warm_fork_id_for(
            {
                "method": "thread/started",
                "params": {
                    "thread": {
                        "id": "foreign-fork",
                        "ephemeral": True,
                        "threadSource": "omnigent-keep-warm",
                        "forkedFromId": "another-parent",
                    }
                },
            }
        )
        raise RuntimeError("lost fork reply")

    app._request = request
    with pytest.raises(RuntimeError, match="lost fork reply"):
        await app.keep_warm_ping()
    assert executor.resident_inventory() is None


@pytest.mark.asyncio
async def test_resident_inventory_maintenance_follows_owned_parent_cleanup(
    maintenance_inventory_owner, monkeypatch
):
    app, executor = maintenance_inventory_owner
    app._resident_maintenance["fork-incarnation"] = "fork-thread"
    entered, release = asyncio.Event(), asyncio.Event()

    async def close():
        entered.set()
        await release.wait()
        app._cleaned = True

    monkeypatch.setattr(app, "close", close)
    closing = asyncio.create_task(executor.close_session("main"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        snapshot = executor.resident_inventory()
        assert len(snapshot.owners) == 2
        assert all(owner.closing and not owner.cleanup_complete for owner in snapshot.owners)
    finally:
        release.set()
        await closing
    snapshot = executor.resident_inventory()
    assert snapshot.owners == () and not snapshot.context_coverage_complete


@pytest.mark.parametrize("wrapper", [False, True])
async def test_codex_update_keeps_thread_when_replacement_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrapper: bool
) -> None:
    from omnigent.inner import codex_binary
    from omnigent.inner import codex_executor as module

    vendor = tmp_path / "vendor"
    binary = vendor / "bin" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"\x7fELFold codex")
    binary.chmod(0o755)
    binary.with_name("codex-code-mode-host").write_bytes(b"old host")
    launcher = tmp_path / "wrapper" / "codex"
    launcher.parent.mkdir()
    launcher.write_text("#!/usr/bin/env node\n// custom wrapper\n")
    launcher.chmod(0o755)
    (vendor / "codex-package.json").write_text(
        json.dumps(
            {
                "layoutVersion": 1,
                "version": "0.164.0",
                "target": "fixture-target",
                "entrypoint": "bin/codex",
            }
        )
    )
    monkeypatch.setattr(codex_binary, "data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(module, "_codex_home_config_source_from_env", lambda: tmp_path)
    monkeypatch.setattr(module, "codex_home_staging_root", lambda: tmp_path)
    monkeypatch.setattr(module, "_populate_codex_home_config", lambda *a, **kw: None)
    monkeypatch.setattr(module, "populate_codex_skills_from_bundle", lambda *a, **kw: None)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.inherit_codex_hook_approvals", AsyncMock()
    )
    monkeypatch.setattr(module, "_terminate_process_tree", lambda proc: proc.terminate())
    monkeypatch.setattr(module, "_kill_process_tree", lambda proc: proc.kill())
    spawned = []
    home = None
    runtime = None

    async def spawn(*args, **kwargs):
        nonlocal home, runtime
        if spawned:
            raise OSError("replacement worker cannot start")
        spawned.append(args[0])
        runtime = kwargs["env"].get("OMNIGENT_CODEX_RUNTIME_BIN", args[0])
        home = Path(kwargs["env"]["CODEX_HOME"])
        proc = _FakeProcess()
        proc.stdout = _ScriptedStdoutPipe([])
        return proc

    monkeypatch.setattr(module, "_create_subprocess_exec", spawn)
    session = _CodexAppServerSession(
        codex_path=str(binary), cwd=str(tmp_path), env={}, tool_executor=None
    )
    turns = 0
    methods = []

    async def request(method, params):
        nonlocal turns
        methods.append(method)
        if method == "initialize":
            return {"result": {}}
        if method == "thread/start":
            assert home is not None
            (home / "thread.jsonl").write_text("remember this thread")
            return {"result": {"thread": {"id": "thread-kept"}}}
        assert method == "turn/start"
        assert params["threadId"] == "thread-kept"
        turns += 1
        if turns == 1:
            binary.write_bytes(b"replacement that cannot execute")
            binary.with_name("codex-code-mode-host").write_bytes(b"new host")
        assert Path(runtime).with_name("codex-code-mode-host").read_bytes() == b"old host"
        turn = {"id": f"turn-{turns}"}
        asyncio.get_running_loop().call_soon(
            session._events.put_nowait, {"method": "turn/completed", "params": {"turn": turn}}
        )
        return {"result": {"turn": turn}}

    monkeypatch.setattr(session, "_request", request)
    factory = Mock(side_effect=lambda **kwargs: session)

    def selected_session(**kwargs):
        session._codex_path = kwargs["codex_path"]
        session._env = kwargs["env"]
        return factory(**kwargs)

    async def version_check(path, *, env=None):
        assert path != str(binary)
        if wrapper:
            assert path == str(launcher)
            path = env["OMNIGENT_CODEX_RUNTIME_BIN"]
        assert Path(path).read_bytes() == b"\x7fELFold codex"

    gate = AsyncMock(side_effect=version_check)
    monkeypatch.setattr(module, "_require_brokered_codex_version", gate)
    executor = CodexExecutor(
        codex_path=str(launcher if wrapper else binary),
        cwd=str(tmp_path),
        app_session_factory=selected_session,
    )
    executor._env["PATH"] = os.pathsep.join([str(launcher.parent), str(binary.parent)])
    executor._signer_backed = True
    try:
        for text in ("first", "retry after update"):
            events = [
                event
                async for event in executor.run_turn(
                    messages=[{"role": "user", "content": text}],
                    tools=[],
                    system_prompt="",
                )
            ]
            assert isinstance(events[-1], TurnComplete)
        assert len(spawned) == 1 and spawned[0] != str(binary)
        assert methods.count("thread/start") == 1
        factory.assert_called_once()
        if wrapper:
            assert spawned[0] == str(launcher)
            gate.assert_awaited_once_with(spawned[0], env=session._env)
        else:
            gate.assert_awaited_once_with(spawned[0])
        assert session.thread_id == "thread-kept"
        assert home is not None and (home / "thread.jsonl").read_text() == "remember this thread"
    finally:
        await executor.close()


@pytest.fixture
def disabled_mcp_session(tmp_path, monkeypatch):
    from omnigent import mcp_disabled_servers as disabled
    from tests._helpers.mcp_disabled_servers import isolate_codex_system_layers, launch_activation

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    isolate_codex_system_layers(monkeypatch, tmp_path / "etc-codex")
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)
    (source_home / "config.toml").write_text('[mcp_servers.fixture]\ncommand="true"\n')
    plans = []
    real_plan = disabled.plan_codex_launch

    def plan(*args, **kwargs):
        result = real_plan(*args, **kwargs)
        plans.append(result)
        return result

    hook = Mock(side_effect=plan)
    monkeypatch.setattr(disabled, "plan_codex_launch", hook)

    async def prepare(_home, overrides, **_kwargs):
        return list(overrides)

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.prepare_codex_provider_config", prepare
    )
    session = _CodexAppServerSession(
        codex_path="/bin/echo",
        cwd=str(tmp_path),
        env={},
        tool_executor=None,
        codex_config_overrides=["base=true"],
        active_harnesses=launch_activation(["codex"]),
    )
    spawns = []
    processes = []

    async def spawn(*args, **kwargs):
        spawns.append(args)
        process = _FakeProcess()
        process.stdout = _ScriptedStdoutPipe([])
        processes.append(process)
        return process

    initialize = AsyncMock(return_value={"result": {}})
    monkeypatch.setattr(session, "_request", initialize)
    monkeypatch.setattr("omnigent.inner.codex_executor._create_subprocess_exec", spawn)
    return SimpleNamespace(
        session=session,
        spawns=spawns,
        processes=processes,
        initialize=initialize,
        source_home=source_home,
        hook=hook,
        plans=plans,
    )


@pytest.fixture
def signed_disabled_mcp_session(disabled_mcp_session, monkeypatch):
    from omnigent.inner.codex_worker import CodexWorkerLaunch
    from tests.inner.test_model_signer_lifecycle import _Signer

    harness = disabled_mcp_session
    monkeypatch.setattr("omnigent.inner.codex_executor._populate_codex_home_config", Mock())
    signer = _Signer([])
    harness.signer = signer
    harness.session._signer_factory = lambda: signer
    harness.session._os_env_spec = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="darwin_seatbelt"))
    # Signer homes omit ambient MCPs; this server belongs to the caller's CLI layer.
    harness.baseline = ("base=true", 'mcp_servers.fixture.command="true"')
    harness.session._base_codex_config_overrides = harness.baseline
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.prepare_codex_worker",
        lambda **kwargs: CodexWorkerLaunch("/bin/echo", sandboxed=True),
    )
    return harness


@pytest.mark.parametrize(
    ("discovery_outcome", "allow_network"),
    [("success", True), ("success", False), ("failure", True), ("cancelled", True)],
    ids=["network-allowed", "network-denied", "failure", "cancelled"],
)
async def test_provider_discovery_uses_prepared_worker_and_staged_environment(
    disabled_mcp_session, tmp_path, monkeypatch, discovery_outcome, allow_network
):
    from omnigent.inner.codex_worker import CodexWorkerLaunch

    harness = disabled_mcp_session
    session = harness.session
    session._os_env_spec = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="darwin_seatbelt"))
    session._env = {"HOST_ONLY": "parent-value"}
    launcher = tmp_path / "sandbox-launcher"
    launch = CodexWorkerLaunch(
        str(launcher), sandboxed=True, allow_network=allow_network, _owned_launcher=launcher
    )
    discovery_started = asyncio.Event()
    discovery_pending = asyncio.Event()
    private_homes = []

    def prepare_worker(**kwargs):
        assert kwargs["os_env"] is session._os_env_spec
        assert kwargs["codex_path"] == "/bin/echo"
        kwargs["worker_env"].pop("HOST_ONLY")
        kwargs["worker_env"]["HTTPS_PROXY"] = "http://127.0.0.1:12345"
        launcher.touch()
        return launch

    worker_prepare = Mock(side_effect=prepare_worker)
    monkeypatch.setattr("omnigent.inner.codex_executor.prepare_codex_worker", worker_prepare)

    async def prepare_provider(codex_home, overrides, **kwargs):
        private_homes.append(codex_home)
        assert session._worker_launch is launch
        assert launcher.exists()
        assert (codex_home / "config.toml").is_file()
        assert kwargs["codex_path"] == str(launcher)
        assert kwargs["allow_discovery"] is allow_network
        assert kwargs["cwd"] == tmp_path.resolve()
        assert kwargs["env"] is worker_prepare.call_args.kwargs["worker_env"]
        assert kwargs["env"] == {
            "CODEX_HOME": str(codex_home),
            "HTTPS_PROXY": "http://127.0.0.1:12345",
        }
        if discovery_outcome == "cancelled":
            discovery_started.set()
            await discovery_pending.wait()
        if discovery_outcome == "failure":
            raise RuntimeError("provider setup failed")
        return [*overrides, 'model_provider="configured"']

    provider_prepare = AsyncMock(side_effect=prepare_provider)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.prepare_codex_provider_config",
        provider_prepare,
    )
    try:
        if discovery_outcome == "cancelled":
            start_task = asyncio.create_task(session.start())
            try:
                await asyncio.wait_for(discovery_started.wait(), timeout=5)
                start_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(start_task, timeout=5)
            finally:
                if not start_task.done():
                    start_task.cancel()
                await asyncio.gather(start_task, return_exceptions=True)
            assert harness.spawns == []
            harness.initialize.assert_not_awaited()
            assert session.cleaned
            assert not launcher.exists()
            assert not private_homes[0].exists()
        elif discovery_outcome == "failure":
            with pytest.raises(RuntimeError, match="provider setup failed"):
                await session.start()
            assert harness.spawns == []
            assert session.cleaned
            assert not launcher.exists()
        else:
            await session.start()
            assert str(launcher) in harness.spawns[0]
            assert 'model_provider="configured"' in harness.spawns[0]
            assert launcher.exists()
        worker_prepare.assert_called_once()
        provider_prepare.assert_awaited_once()
        assert session._env == {"HOST_ONLY": "parent-value"}
    finally:
        await session.close()
    assert not launcher.exists()
    assert session._codex_home_dir is None
    assert len(private_homes) == 1
    assert not private_homes[0].exists()


@pytest.mark.parametrize(
    "error",
    [BrokenPipeError(), ConnectionResetError(), None],
    ids=["broken-pipe", "connection-reset", "stdout-eof"],
)
async def test_disabled_mcp_applied_early_exit_relaunches_baseline(
    signed_disabled_mcp_session, caplog, error
):
    from omnigent.mcp_disabled_servers import RELAUNCH_WITHOUT_OVERRIDES_EVENT

    harness = signed_disabled_mcp_session
    session = harness.session

    async def initialize(method, params):
        if len(harness.spawns) == 1:
            session._recent_stderr.append(_CERTIFICATE_STDERR_LINE)
            session._note_stderr_gateway_error(_CERTIFICATE_STDERR_LINE)
            session._saw_connection_retry = True
            process = harness.processes[-1]
            if error is not None:
                process.returncode = 1
                raise error

            async def wait_for_exit():
                # stdout EOF precedes asyncio's child-exit notification.
                await asyncio.sleep(0)
                process.returncode = 1
                return 1

            process.wait = wait_for_exit
            process.stdout = _FakePipe()
            return await _CodexAppServerSession._request(session, method, params)
        assert not harness.signer.closed
        assert session._signer is harness.signer
        assert session._certificate_failure is None
        assert session._recent_stderr == []
        assert not session._saw_connection_retry
        return {"result": {}}

    harness.initialize.side_effect = initialize
    try:
        await harness.session.start()
        baseline_argv = (
            "/bin/echo",
            "app-server",
            "-c",
            harness.baseline[0],
            "-c",
            harness.baseline[1],
            "-c",
            f"sqlite_home={json.dumps(str(session._codex_home_dir))}",
            "-c",
            "features.memories=false",
        )
        assert [args[args.index("/bin/echo") :] for args in harness.spawns] == [
            (*baseline_argv, "-c", "mcp_servers.fixture.enabled=false"),
            baseline_argv,
        ]
        assert not harness.signer.closed
        assert caplog.text.count(RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
        harness.hook.assert_called_once()
        assert harness.hook.call_args.kwargs["executor"] == "codex"
        assert harness.hook.call_args.kwargs["active_harnesses"] == ["codex"]
    finally:
        await harness.session.close()
    assert harness.signer.closed
    assert harness.signer.order.count("signer-close") == 1


async def test_disabled_mcp_second_early_exit_is_final(signed_disabled_mcp_session, caplog):
    from omnigent.errors import HarnessTransportClosedError
    from omnigent.mcp_disabled_servers import RELAUNCH_WITHOUT_OVERRIDES_EVENT

    harness = signed_disabled_mcp_session

    async def initialize(*_args, **_kwargs):
        harness.processes[-1].returncode = 1
        raise HarnessTransportClosedError("early EOF", replay_safe=True)

    harness.initialize.side_effect = initialize
    with pytest.raises(HarnessTransportClosedError):
        await harness.session.start()
    assert len(harness.spawns) == 2
    fallback = harness.plans[0].fallback_config_overrides
    assert fallback[:2] == harness.baseline
    assert harness.spawns[1][harness.spawns[1].index("/bin/echo") :] == (
        "/bin/echo",
        "app-server",
        *(arg for override in fallback for arg in ("-c", override)),
    )
    assert caplog.text.count(RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
    assert harness.signer.closed
    assert harness.signer.order.count("signer-close") == 1


async def test_disabled_mcp_not_applied_early_exit_does_not_retry(disabled_mcp_session, caplog):
    from omnigent.mcp_disabled_servers import RELAUNCH_WITHOUT_OVERRIDES_EVENT

    harness = disabled_mcp_session
    (harness.source_home / "config.toml").write_text("")

    async def initialize(*_args, **_kwargs):
        harness.processes[-1].returncode = 1
        raise BrokenPipeError

    harness.initialize.side_effect = initialize
    with pytest.raises(BrokenPipeError):
        await harness.session.start()
    assert harness.spawns == [("/bin/echo", "app-server", "-c", "base=true")]
    assert RELAUNCH_WITHOUT_OVERRIDES_EVENT not in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="Codex reads /etc layers only on POSIX")
async def test_strict_mcp_refuses_launch_before_spawn(disabled_mcp_session):
    from omnigent import mcp_disabled_servers as disabled
    from tests._helpers.mcp_disabled_servers import write_mcp_inheritance

    harness = disabled_mcp_session
    write_mcp_inheritance({"inherit": False})
    disabled.CODEX_SYSTEM_CONFIG_PATH.parent.mkdir(parents=True)
    disabled.CODEX_SYSTEM_CONFIG_PATH.write_text("[mcp_servers.system\n")
    with pytest.raises(disabled.McpStrictModeError, match="codex launch"):
        await harness.session.start()
    assert harness.spawns == []


@pytest.mark.parametrize("mixed_switch", [False, True], ids=["strict", "strict-and-switch"])
async def test_strict_mcp_early_exit_keeps_disables(disabled_mcp_session, caplog, mixed_switch):
    from omnigent import mcp_disabled_servers as disabled
    from omnigent.mcp_disabled_servers import RELAUNCH_WITHOUT_OVERRIDES_EVENT
    from tests._helpers.mcp_disabled_servers import write_mcp_inheritance

    harness = disabled_mcp_session
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), mixed_switch)
    write_mcp_inheritance({"inherit": False, "allow": ["fixture"] if mixed_switch else []})
    if mixed_switch:
        with (harness.source_home / "config.toml").open("a") as config:
            config.write('[mcp_servers.strict_fixture]\ncommand="true"\n')

    async def initialize(*_args, **_kwargs):
        if mixed_switch and len(harness.spawns) == 2:
            return {"result": {}}
        harness.processes[-1].returncode = 1
        raise BrokenPipeError

    harness.initialize.side_effect = initialize
    if mixed_switch:
        await harness.session.start()
        baseline = (
            "/bin/echo",
            "app-server",
            "-c",
            "base=true",
            "-c",
            "mcp_servers.strict_fixture.enabled=false",
        )
        assert harness.spawns == [(*baseline, "-c", "mcp_servers.fixture.enabled=false"), baseline]
        assert caplog.text.count(RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
    else:
        with pytest.raises(BrokenPipeError):
            await harness.session.start()
        assert harness.spawns == [
            (
                "/bin/echo",
                "app-server",
                "-c",
                "base=true",
                "-c",
                "mcp_servers.fixture.enabled=false",
            )
        ]
        assert RELAUNCH_WITHOUT_OVERRIDES_EVENT not in caplog.text


@pytest.mark.parametrize("active", [None, [], ["codex"]])
async def test_disabled_mcp_launch_activation(disabled_mcp_session, active):
    from tests._helpers.mcp_disabled_servers import launch_activation

    harness = disabled_mcp_session
    harness.session._mcp_active_harnesses = launch_activation(active)
    try:
        await harness.session.start()
        assert harness.plans[0].outcome == ("applied" if active else "none")
        baseline = ("/bin/echo", "app-server", "-c", "base=true")
        expected = (*baseline, "-c", "mcp_servers.fixture.enabled=false") if active else baseline
        assert harness.spawns == [expected]
        assert harness.hook.call_args.kwargs["executor"] == "codex"
        assert harness.hook.call_args.kwargs["active_harnesses"] == active
    finally:
        await harness.session.close()


@pytest.mark.parametrize(
    "error", [BrokenPipeError(), ConnectionResetError(), RuntimeError("live")]
)
async def test_disabled_mcp_live_initialize_failure_does_not_retry(
    disabled_mcp_session, caplog, error
):
    from omnigent.mcp_disabled_servers import RELAUNCH_WITHOUT_OVERRIDES_EVENT

    harness = disabled_mcp_session
    harness.initialize.side_effect = error
    with pytest.raises(type(error)):
        await harness.session.start()
    assert len(harness.spawns) == 1
    assert RELAUNCH_WITHOUT_OVERRIDES_EVENT not in caplog.text


async def test_disabled_mcp_restarts_plan_from_original_baseline(disabled_mcp_session):
    harness = disabled_mcp_session
    for _ in range(2):
        await harness.session.start()
        await harness.session.close()
    assert harness.spawns == [
        ("/bin/echo", "app-server", "-c", "base=true", "-c", "mcp_servers.fixture.enabled=false"),
        ("/bin/echo", "app-server", "-c", "base=true", "-c", "mcp_servers.fixture.enabled=false"),
    ]
    assert [plan.fallback_config_overrides for plan in harness.plans] == [
        ("base=true",),
        ("base=true",),
    ]
    assert harness.session._codex_config_overrides == ["base=true"]


@pytest.mark.asyncio
async def test_codex_windows_subprocesses_set_create_no_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess as stdlib_subprocess
    from types import SimpleNamespace

    from omnigent.inner import _proc, codex_executor

    no_window = 0x08000000
    new_group = 0x00000200
    monkeypatch.setattr(_proc, "IS_POSIX", False)
    monkeypatch.setattr(_proc, "_CREATE_NEW_PROCESS_GROUP", new_group)
    monkeypatch.setattr(stdlib_subprocess, "CREATE_NO_WINDOW", no_window, raising=False)

    async_spawns: list[dict[str, object]] = []

    async def _fake_async_exec(*args: object, **kwargs: object) -> object:
        async_spawns.append(dict(kwargs))
        return SimpleNamespace(
            communicate=AsyncMock(return_value=(b"codex-cli 0.146.0\n", b"")),
            kill=Mock(),
            wait=AsyncMock(return_value=0),
            returncode=0,
        )

    monkeypatch.setattr(
        codex_executor,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=_fake_async_exec,
            subprocess=asyncio.subprocess,
            wait_for=asyncio.wait_for,
        ),
    )

    version = await codex_executor._codex_cli_version_text("/opt/work/bin/codex")
    assert version == "0.146.0"
    assert async_spawns[0]["creationflags"] == no_window

    await codex_executor._create_subprocess_exec("/opt/work/bin/codex", **_proc.spawn_kwargs())
    assert async_spawns[1]["creationflags"] == new_group | no_window

    sync_flags: list[object] = []

    def _fake_run(argv: list[str], **kwargs: object) -> stdlib_subprocess.CompletedProcess[object]:
        sync_flags.append(kwargs.get("creationflags"))
        payload = {"models": [{"slug": "gpt-5.4", "supported_in_api": True}]}
        raw = json.dumps(payload)
        stdout: object = raw if kwargs.get("text") else raw.encode("utf-8")
        return stdlib_subprocess.CompletedProcess(
            argv, 0, stdout=stdout, stderr="" if kwargs.get("text") else b""
        )

    monkeypatch.setattr(codex_executor.subprocess, "run", _fake_run)
    catalog = codex_executor._probe_codex_model_catalog(
        "/opt/work/bin/codex", tmp_path, timeout=5.0
    )
    assert catalog is not None
    codex_executor.write_required_brokered_model_catalog(
        tmp_path / "out", codex_path="/opt/work/bin/codex"
    )
    assert sync_flags == [no_window, no_window]
