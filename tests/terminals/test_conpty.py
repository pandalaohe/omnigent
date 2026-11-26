"""Windows shells share the terminal contract without starting native/REPL panes."""

import asyncio
import json
import logging
import queue
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnigent.inner import terminal
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_CODING_AGENT
from omnigent.terminals import conpty
from omnigent.terminals.conpty import ConPtyTerminalInstance, _OutputState
from omnigent.terminals.conpty_bridge import bridge_conpty_to_websocket
from omnigent.tools.builtins.sys_terminal import _describe_entry, _format_launch_envelope
from tests._helpers.polling import poll_until_async


@pytest.mark.asyncio
async def test_windows_plain_terminal_uses_conpty_without_tmux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terminal, "IS_WINDOWS", True)

    def require_tmux() -> None:
        pytest.fail("a Windows shell must not require tmux")

    monkeypatch.setattr(terminal, "_require_supported_tmux", require_tmux)
    created = terminal.create_terminal_instance(
        "shell",
        "one",
        TerminalEnvSpec(
            command="cmd.exe",
            os_env=OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none")),
        ),
    )
    try:
        assert created.instance.backend == "conpty"
        assert created.cwd == tmp_path
        assert created.instance._clipboard_bridge is None
    finally:
        await created.instance.close()


@pytest.mark.parametrize("kind", ["native", "repl", "keep_alive", "sandbox", "network"])
def test_windows_refuses_unsupported_contract_before_allocation(monkeypatch, kind):
    monkeypatch.setattr(terminal, "IS_WINDOWS", True)
    allocate = Mock(side_effect=AssertionError("must reject before allocation"))
    monkeypatch.setattr(terminal.tempfile, "mkdtemp", allocate)
    spec = TerminalEnvSpec(
        command="cmd.exe", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none"))
    )
    name = CLAUDE_NATIVE_CODING_AGENT.terminal_name if kind == "native" else "shell"
    if kind == "repl":
        spec.tmux_start_on_attach = True
    if kind == "keep_alive":
        spec.keep_alive_after_exit = True
    if kind == "sandbox":
        spec.os_env = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="windows_job"))
    if kind == "network":
        spec.os_env = OSEnvSpec(
            sandbox=OSEnvSandboxSpec(type="none", egress_rules=["https://example.com"])
        )
    with pytest.raises(RuntimeError, match="not supported on Windows"):
        terminal.create_terminal_instance(name, "one", spec)
    allocate.assert_not_called()


def test_windows_environment_precedence_and_case_insensitive_exclusions():
    env = conpty.windows_terminal_environment(
        {"Path": "user", "UserName": "owner"},
        {"PATH": "service", "SystemRoot": "C:\\Windows", "ssh_auth_sock": "unused"},
        {"pAtH": "override", "omnigent_runner_tunnel_binding_token": "test-token"},
        ["sSh_AuTh_SoCk"],
        {},
    )
    assert env["PATH"] == "override" and env["USERNAME"] == "owner"
    assert env["SYSTEMROOT"] == "C:\\Windows"
    assert "SSH_AUTH_SOCK" not in env and "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN" not in env


def test_replay_trims_to_line_and_tracks_split_mode_sequences():
    state = _OutputState(limit=24)
    state.append(b"discarded line\r\n")
    state.append(b"partial\r\nkept\r\n")
    assert state.snapshot() == b"kept\r\n"
    state.append(b"\x1b[?104")
    state.append(b"9;2004h")
    assert state.modes[1049] and state.modes[2004]
    state.append(b"\x1b[?;25l")
    assert not state.modes[25]


def test_repeated_overflow_retains_recent_history_at_chunk_boundaries():
    state = _OutputState()
    chunk = (b"x" * 62 + b"\r\n") * 1024
    for index in range(130):
        state.append(chunk)
        if index >= 64:
            assert 4 * 1024 * 1024 - len(chunk) <= state.size <= 4 * 1024 * 1024
            assert state.snapshot().endswith(chunk)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX import boundary")
def test_posix_attach_imports_do_not_load_windows_backend():
    script = """
import importlib, sys
windows = {
    'omnigent.terminals.conpty',
    'omnigent.terminals.conpty_process',
    'omnigent.inner.windows_jobobject_sandbox',
}
for path in (
    'omnigent.runner.host_terminals',
    'omnigent.runner.resource_routes',
    'omnigent.server.routes.terminal_attach',
):
    importlib.import_module(path)
    assert not windows.intersection(sys.modules), path
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True)


class _Process:
    pid = 42

    def __init__(self):
        self.output = queue.Queue()
        self.exited = threading.Event()
        self.writes = []
        self.sizes = []
        self.code = None
        self.closed = False

    def read_chunk(self):
        return self.output.get(timeout=5)

    def write(self, data):
        self.writes.append(data)

    def resize(self, cols, rows):
        self.sizes.append((cols, rows))

    def exit_code(self):
        return self.code

    def wait(self):
        assert self.exited.wait(5)
        return self.code

    def close(self, *, output_drained=None):
        if not self.closed:
            self.closed = True
            self.code = self.code if self.code is not None else 1
            self.output.put(b"final\r\n")
            self.output.put(b"")
            self.exited.set()
        if output_drained is not None:
            assert output_drained.wait(5)


@pytest.fixture
def instance(tmp_path):
    return ConPtyTerminalInstance(
        name="shell", session_key="one", private_dir=tmp_path, socket_path=tmp_path / "unused"
    )


def test_conpty_tool_outputs_have_identity_without_tmux_socket(instance):
    entry = _describe_entry("shell", "one", instance)
    launch = json.loads(
        _format_launch_envelope(
            SimpleNamespace(terminal_name="shell", session_key="one"), instance, False
        )
    )
    for result in (entry, launch):
        assert result["instance_id"] == instance.instance_id
        assert "tmux_socket" not in result


@pytest.mark.parametrize("running", [False, True])
def test_startup_diagnostics_read_buffer_without_screen_read(instance, running):
    instance.running = running
    with instance._output_lock:
        instance._output.append(b"\x1b[31mpi-subagents is missing ")
        instance._output.append(b"./native-child-lifecycle\x1b[0m\r\n")
    assert instance._last_pane_snapshot is None
    assert instance.startup_diagnostic_text() == (
        "pi-subagents is missing ./native-child-lifecycle"
    )
    assert instance._last_pane_snapshot is None


@pytest.mark.asyncio
async def test_launch_read_send_exit_and_cleanup(instance, monkeypatch):
    process = _Process()
    spawn = Mock(return_value=process)
    monkeypatch.setattr(conpty.PseudoConsoleProcess, "spawn", spawn)
    monkeypatch.setattr(conpty, "registered_user_environment", dict)
    callback = threading.Event()
    await instance.launch(cwd=instance.private_dir)
    instance.start_idle_watcher_thread(on_exit=callback.set)
    process.output.put("\x1b[2J\x1b[H你好\r\nready".encode())
    await poll_until_async(lambda: b"ready" in instance._output.snapshot())
    assert "你好" in (await instance.read())["screen"]
    assert (await instance.send("echo", keys="Enter C-c"))["status"] == "sent"
    assert process.writes == [b"echo\r\x03"]
    assert "error" in await instance.send("never", keys="unknown")
    assert len(process.writes) == 1
    # The pipe deliberately has not reached EOF. Only the process waiter decides exit.
    process.code = 7
    process.exited.set()
    await poll_until_async(callback.is_set)
    assert instance._last_exit_status == 7 and not instance.running
    assert b"final" in instance._output.snapshot()
    await instance.close()
    await instance.close()
    assert not instance.private_dir.exists()


def test_wait_for_exit_flush_sliding_cap_and_inflight_eof(instance, monkeypatch):
    """Sliding flush extends on bytes, caps at max, wakes on EOF, and decides under lock."""
    assert pytest.approx(0.1) == conpty._EXIT_FLUSH_IDLE_S
    assert pytest.approx(0.5) == conpty._EXIT_FLUSH_MAX_S

    now = 0.0
    monkeypatch.setattr(conpty.time, "monotonic", lambda: now)

    class _Waiter:
        def __init__(self, on_wait):
            self.done = False
            self.waits: list[float] = []
            self._on_wait = on_wait

        def is_set(self) -> bool:
            return self.done

        def wait(self, timeout: float) -> bool:
            self.waits.append(timeout)
            if not self.done:
                self._on_wait(timeout)
            return self.done

    # 1. Sliding window extends for chunks arriving at 0.06s and 0.14s, then ends at 0.24s.
    arrivals = [0.06, 0.14]

    def slide_wait(timeout: float) -> None:
        nonlocal now
        now += timeout
        if arrivals and arrivals[0] <= now:
            instance._screen_changed_at = arrivals.pop(0)

    now = 0.0
    instance._screen_changed_at = None
    waiter = _Waiter(slide_wait)
    instance._reader_done = waiter
    instance._wait_for_exit_flush()
    assert waiter.waits == pytest.approx([0.1, 0.06, 0.08])
    assert now == pytest.approx(0.24)

    # 2. Continuous output hits the exact 0.5s cap and does not close early.
    def continuous_wait(timeout: float) -> None:
        nonlocal now
        now += timeout
        instance._screen_changed_at = now - 0.01

    now = 0.0
    instance._screen_changed_at = None
    waiter = _Waiter(continuous_wait)
    instance._reader_done = waiter
    instance._wait_for_exit_flush()
    assert now == pytest.approx(0.5)
    assert len(waiter.waits) > 1

    # 3. In-flight EOF wakes the waiter immediately without waiting out the idle window.
    def inflight_eof(timeout: float) -> None:
        nonlocal now
        assert timeout == pytest.approx(0.1)
        now += 0.02
        waiter.done = True

    now = 0.0
    instance._screen_changed_at = None
    waiter = _Waiter(inflight_eof)
    instance._reader_done = waiter
    instance._wait_for_exit_flush()
    assert now == pytest.approx(0.02)
    assert len(waiter.waits) == 1

    # 4. Every expiry check calls time.monotonic() while holding _output_lock.
    class _LockProbe:
        def __init__(self) -> None:
            self.held = False

        def __enter__(self) -> None:
            self.held = True

        def __exit__(self, *exc: object) -> None:
            self.held = False

    lock_probe = _LockProbe()
    monotonic_under_lock: list[bool] = []

    def probe_monotonic() -> float:
        monotonic_under_lock.append(lock_probe.held)
        return now

    monkeypatch.setattr(conpty.time, "monotonic", probe_monotonic)
    now = 0.0
    instance._screen_changed_at = None
    instance._output_lock = lock_probe

    def advance(timeout: float) -> None:
        nonlocal now
        now += timeout

    waiter = _Waiter(advance)
    instance._reader_done = waiter
    instance._wait_for_exit_flush()
    assert monotonic_under_lock == [False, True, True]
    assert now == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_concurrent_close_after_natural_exit_waits_for_flush_and_delivers_before_eof(
    instance, monkeypatch
):
    """Concurrent reaper close after natural exit waits for flush and preserves tail bytes."""
    flush_started = threading.Event()
    allow_flush_finish = threading.Event()
    close_entered_wait = threading.Event()
    orig_flush = instance._wait_for_exit_flush
    orig_exit_wait = instance._exit_done.wait

    def controlled_flush() -> None:
        flush_started.set()
        assert allow_flush_finish.wait(5)
        orig_flush()

    def tracked_exit_wait(timeout: float | None = None) -> bool:
        close_entered_wait.set()
        return orig_exit_wait(timeout)

    monkeypatch.setattr(conpty, "_EXIT_FLUSH_IDLE_S", 0.05)
    monkeypatch.setattr(conpty, "_EXIT_FLUSH_MAX_S", 0.5)
    monkeypatch.setattr(instance, "_wait_for_exit_flush", controlled_flush)
    monkeypatch.setattr(instance._exit_done, "wait", tracked_exit_wait)
    process = _Process()
    monkeypatch.setattr(conpty.PseudoConsoleProcess, "spawn", Mock(return_value=process))
    monkeypatch.setattr(conpty, "registered_user_environment", dict)
    await instance.launch(cwd=instance.private_dir)
    seed = instance.attach_snapshot()
    try:
        process.code = 0
        process.exited.set()
        await poll_until_async(flush_started.is_set)
        # Simulate host_terminals.reap_exited() calling close() mid-flush.
        close_task = asyncio.create_task(instance.close())
        await poll_until_async(close_entered_wait.is_set)
        assert not process.closed and not close_task.done()
        process.output.put(b"late-tail\r\n")
        await poll_until_async(lambda: b"late-tail\r\n" in instance._output.snapshot())
        assert not process.closed
        allow_flush_finish.set()
        await asyncio.wait_for(close_task, timeout=3.0)
        assert process.closed
        delivered: list[bytes | None] = []
        while True:
            item = await asyncio.wait_for(seed.queue.get(), timeout=1.0)
            delivered.append(item)
            if item is None:
                break
        assert b"late-tail\r\n" in delivered[:-1]
        assert delivered[-1] is None
    finally:
        allow_flush_finish.set()
        instance.unsubscribe(seed.queue)
        await instance.close()


@pytest.mark.asyncio
async def test_explicit_close_on_live_terminal_tears_down_immediately(instance, monkeypatch):
    """Explicit close on a still-live terminal must not wait out the exit flush window."""
    monkeypatch.setattr(conpty, "_EXIT_FLUSH_IDLE_S", 5.0)
    monkeypatch.setattr(conpty, "_EXIT_FLUSH_MAX_S", 10.0)
    process = _Process()
    monkeypatch.setattr(conpty.PseudoConsoleProcess, "spawn", Mock(return_value=process))
    monkeypatch.setattr(conpty, "registered_user_environment", dict)
    await instance.launch(cwd=instance.private_dir)
    await asyncio.wait_for(instance.close(), timeout=1.5)
    assert process.closed and not instance.running


@pytest.mark.asyncio
async def test_atomic_attach_snapshot_and_alt_screen(instance):
    instance._output.append(b"history")
    seed = instance.attach_snapshot()
    with instance._output_lock:
        instance._output.append(b"next")
        for subscriber in instance._subscribers:
            subscriber.offer(b"next")
    assert seed.output.endswith(b"history")
    assert await seed.queue.get() == b"next"
    instance.unsubscribe(seed.queue)
    instance._output.append(b"\x1b[?1049h")
    alt = instance.attach_snapshot()
    assert b"history" not in alt.output and b"\x1b[?1049h" in alt.output
    instance.unsubscribe(alt.queue)


class _WebSocket:
    def __init__(self, messages=()):
        self.incoming = asyncio.Queue()
        for message in messages:
            self.incoming.put_nowait(message)
        self.frames = []
        self.code = None

    async def receive(self):
        return await self.incoming.get()

    async def send_json(self, frame):
        self.frames.append(frame)

    async def send_bytes(self, frame):
        self.frames.append(frame)

    async def close(self, code=1000):
        self.code = code


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
async def test_bridge_metadata_input_resize_and_detach(instance, read_only):
    process = _Process()
    instance._process, instance.running = process, True
    ws = _WebSocket(
        [
            {"type": "websocket.receive", "bytes": "中文".encode()},
            {"type": "websocket.receive", "text": '{"type":"resize","cols":100,"rows":30}'},
            {"type": "websocket.receive", "text": '{"type":"resize","cols":true,"rows":30}'},
            {"type": "websocket.disconnect"},
        ]
    )
    await asyncio.wait_for(bridge_conpty_to_websocket(ws, instance, read_only=read_only), 3)
    assert ws.frames[0] == {"type": "pty_info", "windows_pty": {"backend": "conpty", "build": 0}}
    assert process.writes == ([] if read_only else ["中文".encode()])
    assert ((100, 30) in process.sizes) is not read_only
    assert len(instance._subscribers) == 0 and not process.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
async def test_conpty_host_clipboard_reply_is_not_pty_input(instance, monkeypatch, read_only):
    from omnigent.terminals import host_clipboard

    read_started = asyncio.Event()
    release_read = asyncio.Event()

    async def read_clipboard():
        read_started.set()
        await release_read.wait()
        return "pwd", True

    monkeypatch.setattr(host_clipboard, "read_host_clipboard", read_clipboard)
    process = _Process()
    instance._process, instance.running = process, True
    ws = _WebSocket()
    bridge = asyncio.create_task(bridge_conpty_to_websocket(ws, instance, read_only=read_only))

    def request(request_id):
        ws.incoming.put_nowait(
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "host-clipboard-read", "id": request_id}),
            }
        )

    try:
        capability = {"type": "capabilities", "hostClipboard": 1}
        await poll_until_async(lambda: capability in ws.frames)
        request("first")
        if read_only:
            refusal = {"type": "host-clipboard", "id": "first", "ok": False, "reason": "read-only"}
            await poll_until_async(lambda: refusal in ws.frames)
            assert not read_started.is_set()
        else:
            await asyncio.wait_for(read_started.wait(), 3)
            request("second")
            busy = {"type": "host-clipboard", "id": "second", "ok": False, "reason": "busy"}
            await poll_until_async(lambda: busy in ws.frames)
            release_read.set()
            reply = {"type": "host-clipboard", "id": "first", "ok": True, "text": "pwd"}
            await poll_until_async(lambda: reply in ws.frames)
        assert not process.writes
    finally:
        ws.incoming.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(bridge, 3)


@pytest.mark.asyncio
async def test_bridge_browser_write_runs_off_the_event_loop_thread(instance):
    """A browser input write must never block the event-loop thread."""
    process = _Process()
    instance._process, instance.running = process, True
    write_threads = []
    direct_write = instance.write_input

    def record_write(data):
        write_threads.append(threading.get_ident())
        direct_write(data)

    instance.write_input = record_write
    ws = _WebSocket(
        [
            {"type": "websocket.receive", "bytes": b"off-loop"},
            {"type": "websocket.disconnect"},
        ]
    )
    await asyncio.wait_for(bridge_conpty_to_websocket(ws, instance), 3)
    assert write_threads and write_threads[0] != threading.get_ident()
    assert process.writes == [b"off-loop"]


@pytest.mark.asyncio
async def test_bridge_input_write_failure_is_logged_without_input_bytes(
    instance, monkeypatch, caplog
):
    """A ConPTY input write OSError becomes an operator-visible warning, no payload."""
    process = _Process()
    instance._process, instance.running = process, True
    payload = b"secret-input-marker"

    def fail_write(_data):
        raise OSError(22, "WriteFile failed")

    monkeypatch.setattr(instance, "write_input", fail_write)
    caplog.set_level(logging.WARNING, logger="omnigent.terminals.conpty_bridge")
    ws = _WebSocket(
        [
            {"type": "websocket.receive", "bytes": payload},
            {"type": "websocket.disconnect"},
        ]
    )
    await asyncio.wait_for(bridge_conpty_to_websocket(ws, instance), 3)
    messages = [record.getMessage() for record in caplog.records]
    assert any("OSError" in message for message in messages), messages
    assert payload.decode() not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_bridge_exit_or_backpressure_close(instance, monkeypatch, overflow):
    ws = _WebSocket()
    task = asyncio.create_task(bridge_conpty_to_websocket(ws, instance))
    await poll_until_async(lambda: len(ws.frames) > 0)
    if overflow:
        monkeypatch.setattr(conpty, "_SUBSCRIBER_BYTES", 4)
        instance._subscribers[0].offer(b"12345")
    else:
        instance._exit_done.set()
        instance._subscribers[0].offer(None)
    await asyncio.wait_for(task, 3)
    assert ws.code == (1013 if overflow else 4404)
    assert not instance._subscribers
