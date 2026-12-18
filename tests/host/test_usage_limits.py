"""Native usage probes ask each CLI for usage and publish only an allowlist."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from omnigent.host import usage_limits
from omnigent.host.usage_limits import AccountUsage, UsageCache, UsageWindow

FIXTURES = Path(__file__).parent / "fixtures" / "usage_limits"
CLAUDE_USAGE = json.loads((FIXTURES / "claude_get_usage.json").read_text())
CODEX_LIMITS = json.loads((FIXTURES / "codex_rate_limits.json").read_text())
OBSERVED = datetime(2026, 11, 1, 12, tzinfo=UTC)


def _windows(usage: AccountUsage) -> list[tuple[str, str, float, int | None]]:
    return [(w.kind, w.label, w.percent_used, w.window_minutes) for w in usage.windows]


@pytest.fixture
def antigravity_reply():
    return {
        "status": "SUCCESS",
        "conversation_id": "",
        "num_turns": 0,
        "usage": dict.fromkeys(
            (
                "input_tokens",
                "output_tokens",
                "thinking_tokens",
                "cache_read_tokens",
                "total_tokens",
            ),
            0,
        ),
        "account": "private@example.invalid",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "buckets": [
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1},
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 1,
                                "reset_time": "1970-01-01T00:00:00Z",
                            },
                            {"id": "3p-5h", "window": "5h", "disabled": True},
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.725,
                                "reset_time": "2026-11-05T09:00:00Z",
                                "label": "private@example.invalid",
                            },
                        ]
                    }
                ],
            },
        },
    }


def test_antigravity_only_keeps_enabled_quota_windows(antigravity_reply):
    gemini, claude_gpt = usage_limits.normalize_antigravity_usage(
        json.dumps(antigravity_reply).encode(), OBSERVED
    )
    assert (gemini.account, claude_gpt.account) == ("gemini", "claude-gpt")
    assert [(window.percent_used, window.resets_at) for window in gemini.windows] == [
        (0.0, None),
        (0.0, None),
    ]
    assert _windows(claude_gpt) == [("weekly", "7d", 27.5, 10080)]
    assert claude_gpt.windows[0].resets_at == datetime(2026, 11, 5, 9, tzinfo=UTC)
    assert "private@example.invalid" not in gemini.model_dump_json() + claude_gpt.model_dump_json()


@pytest.mark.parametrize("counter", ["num_turns", "total_tokens", "cache_write_tokens"])
def test_antigravity_rejects_nonzero_usage(antigravity_reply, counter):
    receipt = antigravity_reply if counter == "num_turns" else antigravity_reply["usage"]
    receipt[counter] = 1
    with pytest.raises(usage_limits.ProbeError, match=r"^nonzero_tokens$"):
        usage_limits.normalize_antigravity_usage(json.dumps(antigravity_reply).encode(), OBSERVED)


@pytest.mark.parametrize("contained", [True, False])
async def test_antigravity_starts_windows_cli_only_inside_a_hidden_job(
    monkeypatch, antigravity_reply, contained
):
    from omnigent.inner import _proc

    events = []
    monkeypatch.setattr(usage_limits, "IS_WINDOWS", True)
    monkeypatch.setattr(_proc, "IS_POSIX", False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    def contain(pid):
        assert pid == 1234
        events.append("job")
        return SimpleNamespace(close=lambda: events.append("close job")) if contained else None

    monkeypatch.setitem(
        sys.modules,
        "omnigent.inner.windows_jobobject_sandbox",
        SimpleNamespace(
            create_kill_on_close_job=contain,
        ),
    )

    async def spawn(*args, **kwargs):
        assert args[4] == "agy.exe"
        assert kwargs["creationflags"] & 0x08000000
        assert kwargs["stdin"] == asyncio.subprocess.PIPE
        assert Path(kwargs["env"]["BROWSER"]).name == "rundll32.cmd"
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(json.dumps(antigravity_reply).encode())
        stdout.feed_eof()
        stderr.feed_eof()

        async def drain():
            pass

        async def wait():
            process.returncode = 0
            return 0

        process = SimpleNamespace(
            pid=1234,
            stdout=stdout,
            stderr=stderr,
            wait=wait,
            returncode=None,
            stdin=SimpleNamespace(
                write=lambda data: events.append(data), drain=drain, close=lambda: None
            ),
            kill=lambda: events.append("kill gate"),
        )
        return process

    monkeypatch.setattr(usage_limits, "create_subprocess_exec", spawn)
    if contained:
        assert len(await usage_limits.probe_antigravity("agy.exe")) == 2
        assert events == ["job", b"1", "close job"]
    else:
        with pytest.raises(usage_limits.ProbeError, match=r"^unsupported$"):
            await usage_limits.probe_antigravity("agy.exe")
        assert events == ["job", "kill gate"]


def test_antigravity_stale_sweep_removes_only_old_matching_dirs(tmp_path):
    now = 2_000_000_000.0
    old = now - usage_limits._STALE_AG_USAGE_SECONDS - 1
    fresh = now - usage_limits._STALE_AG_USAGE_SECONDS + 60
    for name, mtime, is_dir in (
        ("omnigent-ag-usage-old", old, True),
        ("omnigent-ag-usage-fresh", fresh, True),
        ("omnigent-ag-usage", old, True),
        ("omnigent-other-old", old, True),
        ("omnigent-ag-usage-old-file", old, False),
    ):
        path = tmp_path / name
        if is_dir:
            path.mkdir()
        else:
            path.write_text("x")
        os.utime(path, (mtime, mtime))
    usage_limits._sweep_stale_ag_usage_dirs(tmp_path, now=now)
    remaining = sorted(path.name for path in tmp_path.iterdir())
    assert remaining == [
        "omnigent-ag-usage",
        "omnigent-ag-usage-fresh",
        "omnigent-ag-usage-old-file",
        "omnigent-other-old",
    ]


async def test_antigravity_locked_scratch_cleanup_retries_until_removed(tmp_path, monkeypatch):
    scratch = tmp_path / "omnigent-ag-usage-locked"
    scratch.mkdir()
    (scratch / "usage.log").write_text("locked")
    locked = [PermissionError("WinError 32"), PermissionError("WinError 32")]
    calls: list[Path] = []

    def flaky_remove(path: Path) -> None:
        calls.append(path)
        if locked:
            raise locked.pop(0)
        shutil.rmtree(path)

    monkeypatch.setattr(usage_limits, "_SCRATCH_CLEANUP_DELAY_S", 0)
    await usage_limits._cleanup_ag_usage_scratch(scratch, remove=flaky_remove)
    assert calls == [scratch, scratch, scratch]
    assert not scratch.exists()


async def test_antigravity_scratch_cleanup_warns_once_when_locked(tmp_path, monkeypatch, caplog):
    scratch = tmp_path / "omnigent-ag-usage-stuck"
    scratch.mkdir()
    calls: list[Path] = []

    def deny_remove(path: Path) -> None:
        calls.append(path)
        raise PermissionError("WinError 32")

    monkeypatch.setattr(usage_limits, "_SCRATCH_CLEANUP_DELAY_S", 0)
    with caplog.at_level(logging.WARNING, logger=usage_limits.__name__):
        await usage_limits._cleanup_ag_usage_scratch(scratch, remove=deny_remove)
    assert len(calls) == usage_limits._SCRATCH_CLEANUP_ATTEMPTS
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert scratch.exists()


def test_antigravity_stale_sweep_continues_after_locked_entry(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    old = now - usage_limits._STALE_AG_USAGE_SECONDS - 1
    locked = tmp_path / "omnigent-ag-usage-locked"
    free = tmp_path / "omnigent-ag-usage-free"
    for path in (locked, free):
        path.mkdir()
        os.utime(path, (old, old))

    real_rmtree = shutil.rmtree

    def flaky_remove(path: Path) -> None:
        if Path(path) == locked:
            raise PermissionError("locked")
        real_rmtree(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(usage_limits.shutil, "rmtree", flaky_remove)
        usage_limits._sweep_stale_ag_usage_dirs(tmp_path, now=now)
    assert locked.is_dir()
    assert not free.exists()


@pytest.mark.posix_only
def test_antigravity_stale_sweep_does_not_follow_symlinks(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    marker = target / "keep"
    marker.write_text("x")
    old = time.time() - usage_limits._STALE_AG_USAGE_SECONDS - 60
    os.utime(target, (old, old))
    link = tmp_path / "omnigent-ag-usage-link"
    link.symlink_to(target, target_is_directory=True)
    usage_limits._sweep_stale_ag_usage_dirs(tmp_path)
    assert link.is_symlink()
    assert target.is_dir()
    assert marker.exists()


@pytest.mark.posix_only
async def test_antigravity_probe_keeps_reading_when_cleanup_fails(
    tmp_path, monkeypatch, antigravity_reply, caplog
):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    cli = tmp_path / "agy"
    cli.write_text(f"#!/bin/sh\nprintf '%s' '{json.dumps(antigravity_reply)}'\n")
    cli.chmod(0o700)

    def deny_remove(_path: Path) -> None:
        raise PermissionError("WinError 32")

    with monkeypatch.context() as scoped:
        scoped.setattr(usage_limits.shutil, "rmtree", deny_remove)
        scoped.setattr(usage_limits, "_SCRATCH_CLEANUP_DELAY_S", 0)
        with caplog.at_level(logging.WARNING, logger=usage_limits.__name__):
            readings = await usage_limits.probe_antigravity(str(cli), timeout_s=5)
    assert len(readings) == 2
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert len([p for p in tmp_path.iterdir() if p.name.startswith("omnigent-ag-usage-")]) == 1


@pytest.mark.posix_only
async def test_antigravity_probe_sweeps_and_cleans_scratch(
    tmp_path, monkeypatch, antigravity_reply
):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    stale = tmp_path / "omnigent-ag-usage-stale"
    stale.mkdir()
    other = tmp_path / "omnigent-other"
    other.mkdir()
    old = time.time() - usage_limits._STALE_AG_USAGE_SECONDS - 60
    os.utime(stale, (old, old))
    os.utime(other, (old, old))
    cli = tmp_path / "agy"
    cli.write_text(f"#!/bin/sh\nprintf '%s' '{json.dumps(antigravity_reply)}'\n")
    cli.chmod(0o700)
    assert len(await usage_limits.probe_antigravity(str(cli), timeout_s=5)) == 2
    assert not stale.exists()
    assert other.is_dir()
    assert [p for p in tmp_path.iterdir() if p.name.startswith("omnigent-ag-usage-")] == []


def test_antigravity_resolves_the_vendor_install_with_no_path_fallback(monkeypatch, tmp_path):
    router = tmp_path / "router"
    router.mkdir()
    (router / "agy").touch(mode=0o700)
    monkeypatch.setenv("PATH", str(router))
    monkeypatch.setattr(usage_limits, "IS_WINDOWS", False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert usage_limits.antigravity_usage_command() is None
    vendor = tmp_path / ".local" / "bin" / "agy"
    vendor.parent.mkdir(parents=True)
    vendor.touch(mode=0o700)
    assert usage_limits.antigravity_usage_command() == str(vendor)


async def test_antigravity_host_publishes_with_native_terminal_unavailable(
    monkeypatch, antigravity_reply
):
    from omnigent.host import connect
    from omnigent.host.frames import HostAntigravityUsageFrame, decode_host_frame
    from tests.host.test_connect import _cancel, _cleanup_host, _make_host_process, _RecordingWS

    async def probe(command):
        assert command == "agy.exe"
        return usage_limits.normalize_antigravity_usage(
            json.dumps(antigravity_reply).encode(), OBSERVED
        )

    monkeypatch.setattr(connect, "antigravity_usage_command", lambda: "agy.exe")
    monkeypatch.setattr(connect, "probe_antigravity", probe)
    host, ws = _make_host_process(), _RecordingWS()
    host._configured_harnesses = {"antigravity-native": False}
    task = asyncio.create_task(host._antigravity_usage_loop(ws))
    try:
        await asyncio.wait_for(ws.first_send.wait(), 10)
    finally:
        await _cancel(task)
        _cleanup_host(host)
    frame = decode_host_frame(ws.sent[0])
    assert isinstance(frame, HostAntigravityUsageFrame)
    assert frame.buckets.gemini["5h"].resets_at is None
    assert frame.buckets.claude_gpt["7d"].percent_used == 27.5
    assert "private@example.invalid" not in ws.sent[0]


@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("echo 'Please sign in: private@example.invalid' >&2; sleep 60", "signed_out"),
        ("printf '%0100d' 0", "parse_error"),
        ("printf 'unstructured private output'", "parse_error"),
    ],
)
async def test_antigravity_probe_reports_fixed_statuses(tmp_path, body, error):
    cli = tmp_path / "agy"
    cli.write_text(f"#!/bin/sh\n{body}\n")
    cli.chmod(0o700)
    with pytest.raises(usage_limits.ProbeError, match=f"^{error}$"):
        await usage_limits.probe_antigravity(str(cli), timeout_s=2, max_output_bytes=64)


@pytest.mark.posix_only
@pytest.mark.parametrize("census_denied", [False, True])
async def test_antigravity_timeout_stops_a_child_holding_stdout(
    tmp_path, monkeypatch, census_denied
):
    def deny_census(_proc):
        raise PermissionError

    if census_denied:
        monkeypatch.setattr(usage_limits, "kill_tree", deny_census)
    pid_file = tmp_path / "child.pid"
    cli = tmp_path / "agy"
    cli.write_text(
        f'#!/bin/sh\nsleep 60 &\nprintf "%s" "$!" > "{pid_file}.tmp"\n'
        f'mv "{pid_file}.tmp" "{pid_file}"\n'
    )
    cli.chmod(0o700)
    # Trigger the real asyncio timeout after the process is observable.
    deadline = asyncio.timeout(20)
    monkeypatch.setattr(usage_limits, "timeout", lambda _seconds: deadline)
    probe = asyncio.create_task(usage_limits.probe_antigravity(str(cli)))
    try:
        while not (pid_file.is_file() or probe.done()):
            await asyncio.sleep(0.05)
        assert pid_file.is_file(), "fixture CLI did not start before the backstop"
        deadline.reschedule(asyncio.get_running_loop().time())
        with pytest.raises(usage_limits.ProbeError, match=r"^timeout$"):
            await probe
    finally:
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)
    assert _process_stopped(int(pid_file.read_text()))


@pytest.mark.posix_only
def test_antigravity_supervisor_detaches_child_stdin_while_control_pipe_open(
    monkeypatch,
):
    import os
    import selectors
    import signal

    child_code = "import sys; data = sys.stdin.buffer.read(); sys.exit(0 if data == b'' else 9)"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            usage_limits._AG_SUPERVISOR,
            sys.executable,
            "-c",
            child_code,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        proc.stdin.write(b"1")
        proc.stdin.flush()
        # Read closed pipes with a bounded deadline; clean up session if DEVNULL regresses.
        out = bytearray()
        err = bytearray()
        deadline = time.monotonic() + 5.0
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ, out)
            sel.register(proc.stderr, selectors.EVENT_READ, err)
            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    os.killpg(proc.pid, signal.SIGKILL)
                    raise AssertionError(
                        "child blocked reading inherited stdin instead of DEVNULL"
                    )
                for key, _ in sel.select(timeout=remaining):
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        sel.unregister(key.fileobj)
                    else:
                        key.data.extend(chunk)
        assert out == b""
        assert err == b""
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            with __import__("contextlib").suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)

    captured: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(
        subprocess, "call", lambda *args, **kwargs: captured.append((args, kwargs)) or 0
    )
    monkeypatch.setattr(sys, "argv", ["supervisor", "agy.exe", "--print"])
    fake_stdin = SimpleNamespace(buffer=SimpleNamespace(read=lambda n=-1: b"1" if n == 1 else b""))
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    monkeypatch.setattr(os, "close", lambda _fd: None)
    with pytest.raises(SystemExit) as exc:
        exec(compile(usage_limits._AG_SUPERVISOR, "<supervisor>", "exec"), {})
    assert exc.value.code == 0
    assert captured == [
        ((["agy.exe", "--print"],), {"stdin": subprocess.DEVNULL, "creationflags": 0x08000000})
    ]


@pytest.mark.posix_only
async def test_antigravity_normal_exit_stops_descendant_after_closing_outputs(
    tmp_path, antigravity_reply
):
    pid_file = tmp_path / "descendant.pid"
    cli = tmp_path / "agy"
    cli.write_text(
        f'#!/bin/sh\nsleep 60 </dev/null >/dev/null 2>&1 &\nprintf "%s" "$!" > "{pid_file}.tmp"\n'
        f"mv \"{pid_file}.tmp\" \"{pid_file}\"\nprintf '%s' '{json.dumps(antigravity_reply)}'\n"
    )
    cli.chmod(0o700)
    assert len(await usage_limits.probe_antigravity(str(cli), timeout_s=5)) == 2
    assert _process_stopped(int(pid_file.read_text()))


@pytest.mark.posix_only
async def test_antigravity_teardown_signals_group_despite_psutil_access_denied_and_hung_executor(
    tmp_path, monkeypatch
):
    import threading

    from omnigent.inner import _proc

    pid_file = tmp_path / "child.pid"
    cli = tmp_path / "agy"
    cli.write_text(
        f'#!/bin/sh\nsleep 60 &\nprintf "%s" "$!" > "{pid_file}.tmp"\n'
        f'mv "{pid_file}.tmp" "{pid_file}"\nwait\n'
    )
    cli.chmod(0o700)

    def deny_psutil(*_args, **_kwargs):
        raise psutil.AccessDenied(0)

    release = asyncio.get_running_loop().run_in_executor
    blocked = threading.Event()

    async def stuck_to_thread(func, *args, **kwargs):
        await release(None, blocked.wait)
        return func(*args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(_proc.psutil, "Process", deny_psutil)
        scoped.setattr(asyncio, "to_thread", stuck_to_thread)
        scoped.setattr(usage_limits, "_REAP_SECONDS", 0.25)
        deadline = asyncio.timeout(20)
        scoped.setattr(usage_limits, "timeout", lambda _seconds: deadline)
        probe = asyncio.create_task(usage_limits.probe_antigravity(str(cli)))
        try:
            while not (pid_file.is_file() or probe.done()):
                await asyncio.sleep(0.05)
            assert pid_file.is_file()
            probe.cancel()
            with pytest.raises(asyncio.CancelledError):
                await probe
            # Backstop must never be reached; probe teardown must finish with executor blocked.
            assert not deadline.expired()
            assert not blocked.is_set()
        finally:
            blocked.set()
            if not probe.done():
                probe.cancel()
                await asyncio.gather(probe, return_exceptions=True)
    assert _process_stopped(int(pid_file.read_text()))


@pytest.mark.posix_only
async def test_antigravity_output_cap_disconnect_during_reader_join_kills_group(
    tmp_path, monkeypatch
):
    pid_file = tmp_path / "cap.pid"
    cli = tmp_path / "agy"
    cli.write_text(
        f'#!/bin/sh\nsleep 60 &\nprintf "%s" "$!" > "{pid_file}.tmp"\n'
        f'mv "{pid_file}.tmp" "{pid_file}"\nprintf "%0100d" 0\nwait\n'
    )
    cli.chmod(0o700)
    real_gather = asyncio.gather
    cancel_injected = False
    probe: asyncio.Task[list[AccountUsage]]

    async def cancel_on_cleanup_gather(*coros, **kwargs):
        nonlocal cancel_injected
        if kwargs.get("return_exceptions") and not cancel_injected:
            cancel_injected = True
            probe.cancel()
        return await real_gather(*coros, **kwargs)

    monkeypatch.setattr(asyncio, "gather", cancel_on_cleanup_gather)
    probe = asyncio.create_task(
        usage_limits.probe_antigravity(str(cli), timeout_s=5, max_output_bytes=32)
    )
    with pytest.raises(asyncio.CancelledError):
        await probe
    assert cancel_injected
    assert _process_stopped(int(pid_file.read_text()))


@pytest.mark.posix_only
async def test_antigravity_missing_status_keeps_supervisor_alive_and_fails(
    tmp_path, antigravity_reply
):
    pid_file = tmp_path / "orphan.pid"
    cli = tmp_path / "agy"
    cli.write_text(
        f'#!/bin/sh\nsleep 60 </dev/null >/dev/null 2>&1 &\nprintf "%s" "$!" > "{pid_file}.tmp"\n'
        f'mv "{pid_file}.tmp" "{pid_file}"\nmkdir -p supervisor.code.tmp\n'
        f"printf '%s' '{json.dumps(antigravity_reply)}'\n"
    )
    cli.chmod(0o700)
    with pytest.raises(usage_limits.ProbeError, match=r"^parse_error$"):
        await usage_limits.probe_antigravity(str(cli), timeout_s=5)
    assert _process_stopped(int(pid_file.read_text()))


def test_antigravity_frame_bounds_resets_at_to_supported_utc_range():
    from omnigent.host.frames import (
        HostAntigravityUsageFrame,
        decode_host_frame,
        encode_host_frame,
    )

    frame = decode_host_frame(
        json.dumps(
            {
                "kind": "host.antigravity_usage",
                "buckets": {
                    "gemini": {"5h": {"percent_used": 10.0, "resets_at": 1793988000.0}},
                    "claude-gpt": {"7d": {"percent_used": 20.0, "resets_at": None}},
                },
            }
        )
    )
    assert isinstance(frame, HostAntigravityUsageFrame)
    for bad in (1e308, datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC).timestamp() + 100.0):
        payload = json.dumps(
            {
                "kind": "host.antigravity_usage",
                "buckets": {
                    "gemini": {"5h": {"percent_used": 10.0, "resets_at": bad}},
                    "claude-gpt": {},
                },
            }
        )
        with pytest.raises(ValueError):
            decode_host_frame(payload)
    assert encode_host_frame(frame)


def test_antigravity_note_usage_updates_both_buckets_under_one_lock(monkeypatch):
    import threading

    from omnigent.db.db_models import current_workspace_id
    from omnigent.host.frames import AntigravityUsageBuckets
    from omnigent.server.agent_quota import AgentQuotaService

    service = AgentQuotaService(None, None, None, None, None)
    buckets_one = AntigravityUsageBuckets.model_validate(
        {
            "gemini": {"5h": {"percent_used": 10.0, "resets_at": 1793988000.0}},
            "claude-gpt": {"5h": {"percent_used": 10.0, "resets_at": 1793988000.0}},
        }
    )
    service.note_antigravity_usage("local", "host-1", buckets_one)

    real_lock = service._lock
    acquires = 0

    class CountingLock:
        def __enter__(self) -> bool:
            nonlocal acquires
            acquires += 1
            return real_lock.__enter__()

        def __exit__(self, *args: object) -> None:
            real_lock.__exit__(*args)

        def acquire(self, *args: object, **kwargs: object) -> bool:
            return real_lock.acquire(*args, **kwargs)

        def release(self) -> None:
            real_lock.release()

    service._lock = CountingLock()
    snapshots_seen: list[tuple[bool, tuple[float | None, float | None]]] = []
    real_note = service._note_display_locked

    def spy_locked(*args, **kwargs):
        real_note(*args, **kwargs)
        contended: list[bool] = []

        def try_lock():
            acquired = real_lock.acquire(blocking=False)
            contended.append(acquired)
            if acquired:
                real_lock.release()

        probe_thread = threading.Thread(target=try_lock)
        probe_thread.start()
        probe_thread.join(timeout=2)
        snapshots_seen.append(
            (
                contended == [False],
                tuple(
                    entry["snapshot"]["windows"][0]["used_percent"]
                    if (
                        entry := service._display.get(
                            (current_workspace_id(), "local", "host-1", f"antigravity:{b}")
                        )
                    )
                    else None
                    for b in ("gemini", "claude-gpt")
                ),
            )
        )

    monkeypatch.setattr(service, "_note_display_locked", spy_locked)
    buckets_two = AntigravityUsageBuckets.model_validate(
        {
            "gemini": {"5h": {"percent_used": 55.0, "resets_at": 1793988000.0}},
            "claude-gpt": {"5h": {"percent_used": 77.0, "resets_at": 1793988000.0}},
        }
    )
    service.note_antigravity_usage("local", "host-1", buckets_two)
    assert acquires == 1
    assert snapshots_seen == [(True, (55.0, 10.0)), (True, (55.0, 77.0))]


def test_claude_usage_keeps_account_and_model_windows_only():
    usage = usage_limits.normalize_claude_usage("work", CLAUDE_USAGE, OBSERVED)
    assert usage.status == "available"
    assert usage.observed_at == OBSERVED
    assert _windows(usage) == [
        ("session", "5-hour", 16.0, 300),
        ("weekly", "Weekly", 42.0, 10080),
        ("weekly_model", "Fable", 3.0, 10080),
    ]
    assert usage.windows[0].resets_at == datetime(2026, 11, 1, 15, tzinfo=UTC)
    wire = usage.model_dump_json()
    for private in ("max", "synthetic", "USD", "claude_code", "Claude Code"):
        assert private not in wire


@pytest.mark.parametrize(
    "response",
    [
        {**CLAUDE_USAGE, "rate_limits_available": False},
        {"rate_limits_available": True, "rate_limits": None},
        {"rate_limits_available": True, "rate_limits": {"five_hour": {"utilization": True}}},
        "not an object",
    ],
)
def test_claude_usage_without_windows_is_unavailable(response):
    usage = usage_limits.normalize_claude_usage("work", response, OBSERVED)
    assert (usage.status, usage.windows, usage.observed_at) == ("unavailable", [], None)


def test_claude_usage_tolerates_odd_values():
    limits = {
        "five_hour": {"utilization": 130, "resets_at": None},
        "seven_day": {"utilization": float("nan"), "resets_at": "2026-11-05T09:00:00Z"},
        "model_scoped": [
            {"display_name": "\x1b[31m", "utilization": 1, "resets_at": None},
            *[{"display_name": f"M{i}", "utilization": i, "resets_at": None} for i in range(10)],
        ],
    }
    usage = usage_limits.normalize_claude_usage(
        "work", {"rate_limits_available": True, "rate_limits": limits}, OBSERVED
    )
    assert _windows(usage)[0] == ("session", "5-hour", 100.0, 300)
    assert usage.windows[0].resets_at is None
    assert [w.label for w in usage.windows[1:]] == [f"M{i}" for i in range(8)]


def test_codex_limits_classify_by_duration_and_keep_main_bucket():
    usage = usage_limits.normalize_codex_rate_limits("default", CODEX_LIMITS, OBSERVED)
    assert _windows(usage) == [("session", "5-hour", 12.0, 300), ("weekly", "Weekly", 47.0, 10080)]
    assert usage.windows[1].resets_at == datetime.fromtimestamp(1793988000, UTC)
    assert "private-account-id" not in usage.model_dump_json()


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        # Some plans report the weekly window as primary with no secondary.
        (
            {"primary": {"usedPercent": 5, "windowDurationMins": 10080}, "secondary": None},
            [("weekly", "Weekly", 5.0, 10080)],
        ),
        (
            {"planType": "free", "primary": {"usedPercent": 80, "resetsAt": None}},
            [],
        ),
        (
            {"individualLimit": {"remainingPercent": 99, "resetsAt": 1793988000}},
            [("monthly", "Monthly credit limit", 1.0, None)],
        ),
        ({"limitId": "codex_spark", "primary": {"usedPercent": 5}}, []),
    ],
)
def test_codex_limit_shapes(snapshot, expected):
    usage = usage_limits.normalize_codex_rate_limits("default", {"rateLimits": snapshot}, OBSERVED)
    assert _windows(usage) == expected
    assert usage.status == ("available" if expected else "unavailable")


@pytest.fixture
def probe_host(tmp_path: Path, monkeypatch):
    """Isolated host with fake ``claude`` and ``codex`` CLIs on PATH."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.delenv("OMNIGENT_CONFIG_HOME", raising=False)
    monkeypatch.delenv("OMNIGENT_DATA_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "private-token")
    # An inherited kill-switch would make the CLI replay its cache instead of fetching.
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    log = tmp_path / "calls.log"
    claude = tmp_path / "claude"
    claude.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys, time
assert tuple(sys.argv[1:]) == {usage_limits.CLAUDE_PROBE_ARGS!r}, sys.argv
assert os.environ["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
assert "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC" not in os.environ
helper_pid_file = os.environ.get("FAKE_HELPER_PID_FILE")
if helper_pid_file:
    # A launcher-style helper inherits stdout and outlives the CLI.
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(helper_pid_file, "w") as pid_file:
        pid_file.write(str(helper.pid))
folder = os.environ.get("CLAUDE_CONFIG_DIR")
if folder:
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
with open({str(log)!r}, "a") as log:
    log.write(f"claude {{folder or 'default'}}\\n")
mode = os.environ.get("FAKE_USAGE_MODE")
if mode == "late":
    with open(os.environ["FAKE_CLI_PID_FILE"], "w") as pid_file:
        pid_file.write(str(os.getpid()))
if mode == "exit":
    sys.exit(1)
usage = json.load(open({str(FIXTURES / "claude_get_usage.json")!r}))
if folder:
    usage["rate_limits"]["five_hour"]["utilization"] = 70
for line in sys.stdin:
    message = json.loads(line)
    # A prompt would spend quota: only control requests are allowed.
    assert message["type"] == "control_request", message
    request = message["request"]
    print(json.dumps({{"type": "system", "subtype": "noise"}}), flush=True)
    if request["subtype"] == "initialize":
        body = {{"account": {{"email": "private@example.com"}}}}
    elif mode == "hang":
        time.sleep(30)
    elif mode == "error":
        print(json.dumps({{"type": "control_response", "response": {{
            "subtype": "error", "request_id": message["request_id"],
            "error": "PRIVATE ERROR"}}}}), flush=True)
        continue
    else:
        assert request == {{"subtype": "get_usage", "skip_behaviors": True}}
        body = usage
        if mode == "late":
            time.sleep(1.5)
    print(json.dumps({{"type": "control_response", "response": {{
        "subtype": "success", "request_id": message["request_id"], "response": body}}}}),
        flush=True)
    if mode == "late" and request["subtype"] == "get_usage":
        time.sleep(60)
""")
    codex = tmp_path / "codex"
    codex.write_text(f"""#!{sys.executable}
import json, os, sys
assert tuple(sys.argv[1:]) == {usage_limits.CODEX_PROBE_ARGS!r}, sys.argv
with open({str(log)!r}, "a") as log:
    log.write(f"codex {{os.environ.get('CODEX_HOME', 'default')}}\\n")
initialized = False
for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "initialized":
        initialized = True
        continue
    if message["method"] == "initialize":
        result = {{"userAgent": "codex/0.166.0"}}
    else:
        assert initialized and message["method"] == "account/rateLimits/read"
        result = json.load(open({str(FIXTURES / "codex_rate_limits.json")!r}))
    print(json.dumps({{"method": "account/updated", "params": {{}}}}), flush=True)
    print(json.dumps({{"id": message["id"], "result": result}}), flush=True)
""")
    claude.chmod(0o700)
    codex.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    return log


@pytest.mark.parametrize("folder", [None, "work"])
def test_probes_read_each_login_without_prompting(probe_host, monkeypatch, folder):
    log = probe_host
    if folder:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(log.parent / folder))
    monkeypatch.setenv("CODEX_HOME", "/codex-home")
    readings = asyncio.run(usage_limits.read_usage_limits(cache=UsageCache()))
    assert [(r.provider, r.account, r.status) for r in readings] == [
        ("claude", "default", "available"),
        ("codex", "default", "available"),
    ]
    assert [r.windows[0].percent_used for r in readings] == [70 if folder else 16, 12]
    claude_call = f"claude {log.parent / folder}" if folder else "claude default"
    assert sorted(log.read_text().splitlines()) == [claude_call, "codex /codex-home"]
    wire = json.dumps([r.model_dump(mode="json") for r in readings])
    assert "private" not in wire and str(log.parent) not in wire


@pytest.mark.parametrize("mode", ["exit", "hang", "error"])
def test_probe_failures_are_unavailable(probe_host, monkeypatch, mode):
    monkeypatch.setenv("FAKE_USAGE_MODE", mode)
    monkeypatch.setattr(usage_limits, "CLAUDE_PROBE_SECONDS", 1.0)
    readings = asyncio.run(usage_limits.read_usage_limits(("claude",), cache=UsageCache()))
    assert [(r.account, r.status, r.windows) for r in readings] == [
        ("default", "unavailable", []),
    ]


def test_claude_probe_lets_the_cli_fetch_usage(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    for folder in (None, "/work"):
        env = usage_limits.claude_probe_environment(folder)
        assert "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC" not in env
        assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"


def _process_stopped(pid: int, wait_seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            # A killed orphan can remain a zombie until its new parent reaps it.
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.posix_only
def test_process_stopped_recognizes_an_unreaped_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert not _process_stopped(child.pid, wait_seconds=0.01)
        child.kill()
        deadline = time.monotonic() + 3.0
        while psutil.Process(child.pid).status() != psutil.STATUS_ZOMBIE:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert _process_stopped(child.pid, wait_seconds=0.01)
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize(("mode", "status"), [("hang", None), (None, "available")])
async def test_probe_stops_helpers_that_hold_its_output_open(
    probe_host, monkeypatch, tmp_path, mode, status
):
    pid_file = tmp_path / "helper.pid"
    monkeypatch.setenv("FAKE_HELPER_PID_FILE", str(pid_file))
    if mode is not None:
        monkeypatch.setenv("FAKE_USAGE_MODE", mode)
    monkeypatch.setattr(usage_limits, "CLAUDE_PROBE_SECONDS", 2.0)
    started = time.monotonic()
    try:
        reading = await usage_limits.probe_claude("work", None, str(tmp_path / "claude"))
    except TimeoutError:
        reading = None
    elapsed = time.monotonic() - started
    assert (reading.status if reading else None) == status
    # Both paths finish well before the helper's own 60 s lifetime.
    assert elapsed < usage_limits.CLAUDE_PROBE_SECONDS + usage_limits._REAP_SECONDS + 1.5
    assert _process_stopped(int(pid_file.read_text()))


async def test_late_answer_shares_the_probe_deadline_with_shutdown(
    probe_host, monkeypatch, tmp_path
):
    pid_file = tmp_path / "cli.pid"
    monkeypatch.setenv("FAKE_USAGE_MODE", "late")
    monkeypatch.setenv("FAKE_CLI_PID_FILE", str(pid_file))
    monkeypatch.setattr(usage_limits, "CLAUDE_PROBE_SECONDS", 5.0)
    started = time.monotonic()
    reading = await usage_limits.probe_claude("work", None, str(tmp_path / "claude"))
    elapsed = time.monotonic() - started
    assert reading.status == "available"
    assert elapsed < usage_limits.CLAUDE_PROBE_SECONDS + usage_limits._REAP_SECONDS
    assert _process_stopped(int(pid_file.read_text()))


def test_missing_cli_is_unavailable(probe_host, monkeypatch, tmp_path):
    (tmp_path / "claude").unlink()
    (tmp_path / "codex").unlink()
    readings = asyncio.run(usage_limits.read_usage_limits(cache=UsageCache()))
    assert [(r.provider, r.status) for r in readings] == [
        ("claude", "unavailable"),
        ("codex", "unavailable"),
    ]


def _reading(percent: float) -> AccountUsage:
    window = UsageWindow(kind="session", label="5-hour", percent_used=percent)
    return AccountUsage(
        provider="claude", account="a", status="available", windows=[window], observed_at=OBSERVED
    )


def test_cache_shares_probes_reuses_readings_and_backs_off():
    now = [0.0]
    cache = UsageCache(clock=lambda: now[0])
    unavailable = AccountUsage(provider="claude", account="a")
    results: list[AccountUsage | Exception] = [_reading(10), TimeoutError(), _reading(30)]
    calls: list[int] = []

    async def probe() -> AccountUsage:
        calls.append(1)
        await asyncio.sleep(0.01)
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def read() -> AccountUsage:
        return await cache.read(("claude", "a"), unavailable, probe)

    async def scenario() -> list[tuple[str, float | None]]:
        seen = []
        # Concurrent readers share one probe.
        first = await asyncio.gather(read(), read(), read())
        assert len(calls) == 1 and first[0] is first[2]
        seen.append(first[0])
        now[0] = 299
        seen.append(await read())  # still cached
        now[0] = 300
        seen.append(await read())  # probe fails: last reading, marked stale
        now[0] = 599
        seen.append(await read())  # backing off: no new probe
        now[0] = 600
        seen.append(await read())  # retried after the back-off
        return [(r.status, r.windows[0].percent_used) for r in seen]

    assert asyncio.run(scenario()) == [
        ("available", 10),
        ("available", 10),
        ("stale", 10),
        ("stale", 10),
        ("available", 30),
    ]
    assert len(calls) == 3


def test_first_failure_without_reading_is_unavailable():
    cache = UsageCache(clock=lambda: 0.0)
    unavailable = AccountUsage(provider="codex", account="default")

    async def probe() -> AccountUsage:
        raise usage_limits.ProbeError("codex not found")

    assert asyncio.run(cache.read(("codex",), unavailable, probe)) is unavailable


@pytest.mark.parametrize("minutes", [None, 0, -1, True, 300.0, "10080"])
@pytest.mark.parametrize("position", ["primary", "secondary"])
def test_codex_omits_windows_without_positive_integer_duration(minutes, position):
    reading = usage_limits.normalize_codex_rate_limits(
        "default",
        {
            "rateLimits": {
                "planType": "pro",
                position: {
                    "usedPercent": 40,
                    "windowDurationMins": minutes,
                },
            }
        },
        OBSERVED,
    )
    assert (reading.status, reading.windows) == ("unavailable", [])


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_missing_cli_preserves_stale_reading_and_backoff(probe_host, tmp_path, provider):
    now = [0.0]
    cache = UsageCache(clock=lambda: now[0])
    first = await usage_limits.read_usage_limits((provider,), cache=cache)
    command = tmp_path / provider
    command.rename(tmp_path / (provider + "-hidden"))
    now[0] = 300
    stale = await usage_limits.read_usage_limits((provider,), cache=cache)
    assert all(r.status == "stale" for r in stale)
    assert [r.windows for r in stale] == [r.windows for r in first]
    (tmp_path / (provider + "-hidden")).rename(command)
    now[0] = 599
    assert await usage_limits.read_usage_limits((provider,), cache=cache) == stale
    now[0] = 600
    assert all(
        r.status == "available"
        for r in await usage_limits.read_usage_limits((provider,), cache=cache)
    )
