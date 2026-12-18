"""Unit tests for :mod:`omnigent.inner.os_env` helper-env construction."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import IO
from unittest.mock import Mock

import psutil
import pytest

from omnigent.inner import file_mutations
from omnigent.inner._proc import process_alive
from omnigent.inner.datamodel import CredentialProxySpec, OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import (
    CallerProcessOSEnvironment,
    _child_shell_env,
    _handle_helper_request,
    _HelperProcessClient,
    _project_root,
    _read_impl,
    _shell_impl,
    build_helper_env,
    create_os_environment,
)
from omnigent.inner.sandbox import HOST_SANDBOX_BACKEND_ENV, SandboxPolicy
from omnigent.runner.identity import (
    OMNIGENT_SESSION_ENV_VALUE,
    OMNIGENT_SESSION_ENV_VAR,
    RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
)


def _inactive_policy() -> SandboxPolicy:
    """A ``sandbox.type: none`` policy (user opted out of sandboxing).

    :returns: An inactive :class:`SandboxPolicy` whose ``build_helper_env``
        branch mirrors the parent environment.
    """
    return SandboxPolicy(
        backend_type="none",
        active=False,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )


def _active_policy() -> SandboxPolicy:
    """An active policy that drives ``build_helper_env``'s allowlist branch.

    ``build_helper_env`` only consults ``active`` and ``env_passthrough``;
    the ``backend_type`` is never activated here, so ``"none"`` is fine.

    :returns: An active :class:`SandboxPolicy`.
    """
    return SandboxPolicy(
        backend_type="none",
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )


def test_build_helper_env_inactive_strips_binding_token() -> None:
    """``sandbox.type: none`` mirrors parent env MINUS the binding token.

    Opting out of sandboxing grants the agent broad
    file/network access, but it must NOT additionally leak the runner's
    control-plane auth secret. Asserts ``PATH`` survives (the opt-out
    still mirrors the parent env) while the token is dropped.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        HOST_SANDBOX_BACKEND_ENV: "phoenix-kubernetes",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "bug-binding-token-secret",
    }

    env = build_helper_env(parent, _inactive_policy())

    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in env
    assert env[HOST_SANDBOX_BACKEND_ENV] == "phoenix-kubernetes"
    assert "bug-binding-token-secret" not in env.values()
    assert env["PATH"] == "/usr/bin"


def test_build_helper_env_active_drops_binding_token() -> None:
    """The active allowlist branch never admits the binding token.

    The deny-by-default allowlist excludes the token's name, so even if
    it is present in the parent env it does not reach the helper.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        HOST_SANDBOX_BACKEND_ENV: "phoenix-kubernetes",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "bug-binding-token-secret",
    }
    policy = _active_policy()
    policy.env_passthrough = [HOST_SANDBOX_BACKEND_ENV]

    env = build_helper_env(parent, policy)

    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in env
    assert HOST_SANDBOX_BACKEND_ENV not in env
    assert "bug-binding-token-secret" not in env.values()
    assert env["PATH"] == "/usr/bin"  # PATH is in the default allowlist


def test_build_helper_env_active_passes_omnigent_session_marker() -> None:
    """The ``OMNIGENT`` session marker survives the active allowlist.

    The marker (set once on the runner process) must reach an agent's
    sandboxed shell so code running there can detect it is inside an
    Omnigent session, the way ``CLAUDE_CODE`` / ``CODEX`` are visible in
    their own agents' shells.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        OMNIGENT_SESSION_ENV_VAR: OMNIGENT_SESSION_ENV_VALUE,
    }

    env = build_helper_env(parent, _active_policy())

    assert env[OMNIGENT_SESSION_ENV_VAR] == OMNIGENT_SESSION_ENV_VALUE


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_build_helper_env_desktop_session_policy(active: bool, explicit: bool) -> None:
    parent = {
        "PATH": "/usr/bin",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "XDG_RUNTIME_DIR": "/run/user/1000",
    }

    policy = _active_policy() if active else _inactive_policy()
    if explicit:
        policy.env_passthrough = ["DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"]
    env = build_helper_env(parent, policy)

    assert env["PATH"] == "/usr/bin"
    if active:
        assert "DBUS_SESSION_BUS_ADDRESS" not in env
        assert "XDG_RUNTIME_DIR" not in env
    else:
        assert env == parent


def test_build_helper_env_active_honors_runner_passthrough_and_keeps_denies() -> None:
    parent = {
        "PATH": "/usr/bin",
        "OMNIGENT_RUNNER_EXTRA_ENV_NAMES": (
            f"TOOL_GATE,{RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR},"
            f"DBUS_SESSION_BUS_ADDRESS,{HOST_SANDBOX_BACKEND_ENV},"
            "LD_PRELOAD,DYLD_INSERT_LIBRARIES,PYTHONSTARTUP,BASH_ENV,NODE_OPTIONS"
        ),
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "HARNESS_ONLY_SECRET",
        "OMNIGENT_RUNNER_SESSION_ENV_NAMES": "SESSION_TOOL",
        "TOOL_GATE": "/opt/tools/shims",
        "HARNESS_ONLY_SECRET": "must-stay-out-of-sandbox",
        "SESSION_TOOL": "must-stay-out-of-sandbox",
        "UNLISTED_SECRET": "must-not-pass",
        "LD_PRELOAD": "/opt/test/evil.so",
        "DYLD_INSERT_LIBRARIES": "/opt/test/evil.dylib",
        "PYTHONSTARTUP": "/opt/test/startup.py",
        "BASH_ENV": "/opt/test/bashenv.sh",
        "NODE_OPTIONS": "--require=/opt/test/evil.js",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "bug-binding-token-secret",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        HOST_SANDBOX_BACKEND_ENV: "phoenix-kubernetes",
    }

    env = build_helper_env(parent, _active_policy())

    assert env["TOOL_GATE"] == "/opt/tools/shims"
    assert "HARNESS_ONLY_SECRET" not in env
    assert "SESSION_TOOL" not in env
    assert "UNLISTED_SECRET" not in env
    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in env
    assert "DBUS_SESSION_BUS_ADDRESS" not in env
    assert HOST_SANDBOX_BACKEND_ENV not in env
    for startup_var in (
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "PYTHONSTARTUP",
        "BASH_ENV",
        "NODE_OPTIONS",
    ):
        assert startup_var not in env


# ---------------------------------------------------------------------------
# _shell_impl — timeout result shape
# ---------------------------------------------------------------------------


def test_shell_impl_environment_overrides_are_per_command(tmp_path: Path, monkeypatch) -> None:
    shell_path = shutil.which("bash") or shutil.which("sh")
    assert shell_path is not None
    monkeypatch.setenv("PI_SESSION_ID", "unrelated")

    def session_id(value: str | None) -> str:
        result = _shell_impl(
            command="printf '%s' \"${PI_SESSION_ID-unset}\"",
            timeout=10,
            shell_path=shell_path,
            cwd=tmp_path,
            env_overrides={"PI_SESSION_ID": value},
        )
        assert result["exit_code"] == 0
        return result["stdout"]

    assert session_id("conv_one") == "conv_one"
    assert session_id("conv_two") == "conv_two"
    assert session_id(None) == "unset"
    assert os.environ["PI_SESSION_ID"] == "unrelated"


def test_isolated_shell_request_applies_environment_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.inner._bounded_output import CapturedOutput
    from omnigent.inner._bwrap_request_control import BwrapRequestResult
    from omnigent.inner._bwrap_shell_request import BwrapShellRequest
    from omnigent.inner.os_env import _PreparedHelper

    policy = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=None,
        write_roots=[tmp_path],
        write_files=[],
        allow_network=False,
    )
    helper = _HelperProcessClient(cwd=tmp_path, shell_path="/bin/sh", sandbox=policy)
    prepared = _PreparedHelper(policy, tmp_path, {"PATH": os.defpath})
    helper._prepared = prepared
    helper._shell_metadata = ("utf-8", {})
    monkeypatch.setattr(helper, "_ensure_started_locked", lambda: None)
    command_envs: list[dict[str, str]] = []

    def run(*, command_env: dict[str, str], **_options: object) -> BwrapRequestResult:
        command_envs.append(dict(command_env))
        return BwrapRequestResult(CapturedOutput(""), CapturedOutput(""), 0, False, "utf-8")

    try:
        for overrides in ({"PI_SESSION_ID": "conv_pi"}, None):
            request = BwrapShellRequest()
            monkeypatch.setattr(request, "run", run)
            assert helper.shell_request("example", 7, 100, request, overrides)["exit_code"] == 0
    finally:
        helper.close()
    assert [env.get("PI_SESSION_ID") for env in command_envs] == ["conv_pi", None]
    assert "PI_SESSION_ID" not in prepared.env


@pytest.mark.parametrize("exit_code", [0, 7])
def test_shell_impl_refuses_undecodable_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    """Undecodable output fails the call, as upstream's request paths report it."""
    popen = subprocess.Popen

    def ascii_popen(*args, **kwargs):
        return popen(*args, encoding="ascii", **kwargs)

    monkeypatch.setattr(subprocess, "Popen", ascii_popen)
    with pytest.raises(UnicodeDecodeError):
        _shell_impl(
            command=(
                "import sys; "
                "sys.stdout.buffer.write(b'out\\xff'); "
                "sys.stderr.buffer.write(b'err\\xff'); "
                f"sys.exit({exit_code})"
            ),
            timeout=10,
            shell_path=sys.executable,
            cwd=tmp_path,
        )


@pytest.mark.parametrize("missing_stream", ["stdout", "stderr", "both"])
@pytest.mark.parametrize("exit_code", [0, 7])
def test_shell_impl_handles_missing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_stream: str, exit_code: int
) -> None:
    communicate = subprocess.Popen.communicate

    def missing_output(process, *args, **kwargs):
        stdout, stderr = communicate(process, *args, **kwargs)
        return (
            None if missing_stream in ("stdout", "both") else stdout,
            None if missing_stream in ("stderr", "both") else stderr,
        )

    monkeypatch.setattr(subprocess.Popen, "communicate", missing_output)
    result = _shell_impl(
        command=f"import sys; print('out'); print('err', file=sys.stderr); sys.exit({exit_code})",
        timeout=10,
        shell_path=sys.executable,
        cwd=tmp_path,
    )

    assert result["stdout"] == ("out\n" if missing_stream == "stderr" else "")
    assert result["stderr"] == ("err\n" if missing_stream == "stdout" else "")
    assert result["exit_code"] == exit_code
    assert result["timed_out"] is False
    if exit_code:
        detail = {"stdout": ": err", "stderr": ": out", "both": ""}[missing_stream]
        assert result["error"] == f"Command exited with status 7{detail}"
    else:
        assert "error" not in result


def test_shell_impl_timeout_includes_exit_code(tmp_path: Path) -> None:
    """Timed-out shell commands still return the documented result fields."""
    shell_path = shutil.which("bash") or shutil.which("sh")
    assert shell_path is not None

    result = _shell_impl(
        command="printf partial-stdout; printf partial-stderr >&2; sleep 2",
        timeout=1,
        shell_path=shell_path,
        cwd=tmp_path,
    )

    assert result["stdout"] == "partial-stdout"
    assert result["stderr"] == "partial-stderr"
    assert result["exit_code"] is None
    assert result["timed_out"] is True
    assert result["error"] == "Command timed out after 1 seconds"


@pytest.mark.skipif(os.name == "nt", reason="Exercises POSIX shell job and session inheritance")
@pytest.mark.parametrize("layout", ["foreground", "background", "detached", "background-detached"])
def test_shell_timeout_stops_descendants(tmp_path: Path, layout: str) -> None:
    """A helper shell timeout stops both its command and that command's child."""
    pid_file = tmp_path / "pids.json"
    script = tmp_path / "spawn_tree.py"
    script.write_text(
        "import json, os, psutil, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)', "
        "sys.argv[1]], start_new_session=sys.argv[2].endswith('detached'))\n"
        "identities = [[pid, psutil.Process(pid).create_time()] "
        "for pid in (os.getpid(), child.pid)]\n"
        "Path(sys.argv[1]).write_text(json.dumps(identities))\n"
        "time.sleep(60)\n"
    )
    command = shlex.join([sys.executable, str(script), str(pid_file), layout])
    command += " &" if layout.startswith("background") else "; :"
    os_env = create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert os_env is not None
    processes: list[psutil.Process] = []
    try:
        started = time.monotonic()
        result = asyncio.run(os_env.shell(command, timeout=1))
        elapsed = time.monotonic() - started
        assert result.get("timed_out") is True, result
        identities = json.loads(pid_file.read_text())
        assert len({pid for pid, _created in identities}) == 2, identities
        for pid, created in identities:
            with contextlib.suppress(psutil.NoSuchProcess):
                process = psutil.Process(pid)
                if process.create_time() == created:
                    processes.append(process)
        _gone, alive = psutil.wait_procs(processes, timeout=2)
        for process in alive:
            assert str(pid_file) in process.cmdline()
        assert not alive, f"Timed-out command left live descendants: {[p.pid for p in alive]}"
        assert elapsed < 10, f"Timeout cleanup took {elapsed:.1f}s instead of stopping the command"
    finally:
        for process in processes:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()
        psutil.wait_procs(processes, timeout=2)
        os_env.close()


@pytest.mark.asyncio
async def test_shell_without_timeout_fits_a_thirty_minute_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.inner import os_env as os_env_module

    sandbox = _inactive_policy()
    environment = CallerProcessOSEnvironment(
        spec=OSEnvSpec(), cwd=tmp_path, shell_path=sys.executable, sandbox=sandbox
    )
    duration = 1800
    executed_with = []

    def shell_process(*, timeout, **_kwargs):
        executed_with.append(timeout)
        return {"timed_out": duration >= timeout}

    def request(packet, **_kwargs):
        return _handle_helper_request(
            request=packet, cwd=tmp_path, shell_path=sys.executable, sandbox=sandbox
        )

    monkeypatch.setattr(os_env_module, "_shell_impl", shell_process)
    monkeypatch.setattr(environment._helper, "request", request)

    assert await environment.shell("run tests") == {"timed_out": False}
    duration = 2200
    assert await environment.shell("run tests") == {"timed_out": True}
    assert await environment.shell("run tests", timeout=45) == {"timed_out": True}
    assert request({"op": "shell", "command": "run tests"}) == {"timed_out": True}
    assert executed_with == [2100, 2100, 45, 2100]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "close"])
async def test_shell_cancellation_stops_owned_tree(tmp_path: Path, action: str) -> None:
    """Cancelling a shell or closing its environment must stop detached descendants."""
    from omnigent.inner.async_utils import run_sync_on_thread

    marker = tmp_path / "pids.json"
    script = tmp_path / "tree.py"
    script.write_text(
        "import json, os, subprocess, sys, time\nfrom pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "start_new_session=os.name != 'nt')\n"
        "Path(sys.argv[1]).write_text(json.dumps([os.getpid(), child.pid]))\n"
        "time.sleep(60)\n"
    )
    argv = [sys.executable, str(script), str(marker)]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    environment = create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert environment is not None
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    task = asyncio.create_task(environment.shell(command, timeout=30))
    close_task = None
    processes: list[psutil.Process] = []
    try:
        async with asyncio.timeout(10):
            while not marker.exists():
                await asyncio.sleep(0.01)
        processes = [psutil.Process(pid) for pid in json.loads(marker.read_text())]
        if action == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            close_task = asyncio.create_task(run_sync_on_thread(environment.close))
            await asyncio.wait_for(asyncio.shield(close_task), timeout=3)
        _, alive = await asyncio.to_thread(psutil.wait_procs, processes, timeout=2)
        assert not alive, f"{action} left live processes: {[p.pid for p in alive]}"
        assert unrelated.poll() is None
        if action == "cancel":
            # Shared environments must remain usable after interrupting one request.
            assert (await environment.read(str(script)))["content"]
    finally:
        for process in processes:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()
        await asyncio.to_thread(psutil.wait_procs, processes, timeout=2)
        unrelated.terminate()
        await asyncio.to_thread(unrelated.wait, timeout=3)
        await run_sync_on_thread(environment.close)
        if close_task is not None:
            await close_task
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_cancelled_queued_shell_does_not_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled request waiting for the shared helper lock must have no side effects."""
    from omnigent.inner.async_utils import run_sync_on_thread

    environment = create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert environment is not None
    helper = environment._helper
    entered, done = threading.Event(), threading.Event()
    request = helper.request

    def queued(*args: object, **kwargs: object) -> object:
        entered.set()
        try:
            return request(*args, **kwargs)
        finally:
            done.set()

    monkeypatch.setattr(helper, "request", queued)
    marker = tmp_path / "must-not-run"
    argv = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    helper._lock.acquire()
    try:
        task = asyncio.create_task(environment.shell(command))
        assert await run_sync_on_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        helper._lock.release()
        assert await run_sync_on_thread(done.wait, 3)
        await run_sync_on_thread(environment.close)
    assert not marker.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX shell commands and signals")
@pytest.mark.parametrize(
    ("command_kind", "timed_out"),
    [("foreground", True), ("live-shell", True), ("exited-shell", True), ("redirected", False)],
    ids=["foreground", "live-shell", "exited-shell", "successful-background"],
)
def test_shell_impl_child_lifetime(tmp_path: Path, command_kind: str, timed_out: bool) -> None:
    shell_path = shutil.which("bash") or shutil.which("sh")
    assert shell_path is not None
    pid_file = tmp_path / "child.pid"
    if command_kind == "foreground":
        child_command = f"echo $$ > {shlex.quote(str(pid_file))}; exec sleep 30"
        command = f"sh -c {shlex.quote(child_command)}; echo after"
    else:
        redirect = " > /dev/null 2>&1" if command_kind == "redirected" else ""
        command = f"sleep 30{redirect} & echo $! > {shlex.quote(str(pid_file))}"
        if command_kind == "live-shell":
            command += "; wait"

    try:
        started = time.monotonic()
        result = _shell_impl(
            command=command,
            timeout=1,
            shell_path=shell_path,
            cwd=tmp_path,
        )

        assert result["timed_out"] is timed_out
        if timed_out:
            assert time.monotonic() - started < 15
        assert result["stdout"] == ""
        assert result["stderr"] == ""
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 2
        while timed_out and process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process_alive(pid) is not timed_out
    finally:
        if pid_file.exists():
            pid = int(pid_file.read_text())
            if process_alive(pid):
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# _read_impl — binary file handling
# ---------------------------------------------------------------------------

_BINARY = b"\x89PNG\r\n\x1a\n\x00\x01\x02\xff"


def test_read_impl_binary_descriptor_for_agent(tmp_path: Path) -> None:
    """With no byte cap (agent ``sys_os_read`` path) binary is not inlined.

    The base64 payload would be useless to the model and could saturate the
    context window, so only a descriptor is returned.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "base64"
    assert result["content"] == ""
    assert result["total_bytes"] == len(_BINARY)
    # Not truncated — the payload was deliberately omitted, not cut short.
    assert result["truncated"] is False
    assert "note" in result


def test_read_impl_binary_inlined_within_cap(tmp_path: Path) -> None:
    """A byte cap larger than the file inlines the whole payload, untruncated.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000, max_bytes=10 * 1024 * 1024)

    assert result["encoding"] == "base64"
    assert base64.b64decode(result["content"]) == _BINARY
    assert result["total_bytes"] == len(_BINARY)
    assert result["truncated"] is False


def test_read_impl_binary_truncated_at_cap(tmp_path: Path) -> None:
    """A byte cap smaller than the file truncates and flags it.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000, max_bytes=4)

    assert base64.b64decode(result["content"]) == _BINARY[:4]
    assert result["returned_bytes"] == 4
    assert result["total_bytes"] == len(_BINARY)
    assert result["truncated"] is True


@pytest.mark.parametrize("kind", ["text", "binary", "large", "fifo", "outside"])
def test_regular_original_read_is_bounded(tmp_path: Path, kind: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = workspace / "file"
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO requires POSIX")
        os.mkfifo(path)
    elif kind == "outside":
        outside = tmp_path / "outside"
        outside.write_text("private")
        path.symlink_to(outside)
    else:
        path.write_bytes({"text": b"hello\n", "binary": b"\x00\xff", "large": b"x" * 20}[kind])
    result = _handle_helper_request(
        request={"op": "read", "path": "file", "max_bytes": 10, "regular_only": True},
        cwd=workspace,
        shell_path="/bin/sh",
        sandbox=_inactive_policy(),
    )
    if kind == "text":
        assert result["content"] == "hello\n"
    else:
        assert "error" in result


def _make_large_binary(path: Path, size: int) -> None:
    """Write a sparse file with a binary prefix and a logical size of *size*.

    The 8 KB binary prefix forces the prefix-sniff to classify it binary; the
    ``truncate`` extends the (sparse) file to *size* without writing the bytes,
    so the test stays cheap while exercising a large logical file.

    :returns: None.
    """
    with path.open("wb") as fh:
        fh.write(b"\xff\xfe\x00\x01" * 2_048)  # 8 KB of non-UTF-8 bytes
        fh.truncate(size)


def test_read_impl_binary_descriptor_does_not_read_whole_file(tmp_path: Path) -> None:
    """The descriptor path is O(1): it stats the size, never reading content.

    Regression guard for inlining the whole file (``path.read_bytes()``) just
    to compute ``total_bytes`` — which would OOM on large workspace blobs.

    :returns: None.
    """
    size = 256 * 1024 * 1024  # 256 MB logical, only ~8 KB on disk
    f = tmp_path / "big.bin"
    _make_large_binary(f, size)

    tracemalloc.start()
    try:
        result = _read_impl(f, offset=1, limit=2_000)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["total_bytes"] == size
    assert result["content"] == ""
    # A full read would have allocated ~256 MB; bounded reads stay tiny.
    assert peak < 10 * 1024 * 1024


def test_read_impl_binary_cap_reads_only_the_cap(tmp_path: Path) -> None:
    """The byte-capped path reads at most ``max_bytes``, not the file.

    :returns: None.
    """
    size = 256 * 1024 * 1024
    f = tmp_path / "big.bin"
    _make_large_binary(f, size)

    tracemalloc.start()
    try:
        result = _read_impl(f, offset=1, limit=2_000, max_bytes=16)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["returned_bytes"] == 16
    assert result["total_bytes"] == size
    assert result["truncated"] is True
    assert peak < 10 * 1024 * 1024


@pytest.mark.parametrize(
    ("file_size", "byte_cap"),
    [
        pytest.param(11 * 1024**2, 10 * 1024**2, id="11MiB-10MiB-cap"),
        pytest.param(1024**3, 64 * 1024, id="1GiB-64KiB-cap"),
    ],
)
def test_read_impl_text_cap_does_not_read_entire_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_size: int, byte_cap: int
) -> None:
    """Oversized files, even with a huge first line, only read a bounded prefix."""
    path = tmp_path / "oversized.txt"
    with path.open("wb") as fh:
        fh.write(b"x" * (byte_cap + 1))
        fh.truncate(file_size)
    assert path.stat().st_size == file_size

    reads: list[int] = []
    original_open = Path.open

    class BoundedReader(io.BufferedReader):
        def read(self, size: int = -1) -> bytes:
            assert 0 <= size <= byte_cap + 1, "attempted an unbounded file read"
            data = super().read(size)
            reads.append(len(data))
            return data

    def guarded_open(file_path, mode="r", *args, **kwargs):
        if file_path != path:
            return original_open(file_path, mode, *args, **kwargs)
        assert mode == "rb", "text reads must enforce the byte cap before decoding"
        return BoundedReader(io.FileIO(path, "r"))

    monkeypatch.setattr(Path, "open", guarded_open)
    tracemalloc.start()
    try:
        result = _read_impl(path, offset=1, limit=None, max_bytes=byte_cap)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["encoding"] == "utf-8"
    assert result["content"] == "x" * byte_cap
    assert result["truncated"] is True
    assert result["total_lines"] is None
    assert sum(reads) <= byte_cap + 1 + 8192
    assert sum(reads) < file_size
    assert peak < max(4 * 1024**2, 4 * byte_cap)


@pytest.mark.parametrize(
    ("raw", "byte_cap", "expected", "truncated"),
    [
        (b"", 1, "", False),
        (b"abc", 3, "abc", False),
        (b"abcdef", 3, "abc", True),
        ("abcé".encode(), 4, "abc", True),
        ("abcé".encode(), 5, "abcé", False),
        ("a😀tail".encode(), 4, "a", True),
    ],
)
def test_read_impl_text_byte_cap_preserves_utf8(
    tmp_path: Path, raw: bytes, byte_cap: int, expected: str, truncated: bool
) -> None:
    """The byte cap distinguishes complete files from prefixes ending mid-codepoint."""
    path = tmp_path / "text.txt"
    path.write_bytes(raw)

    result = _read_impl(path, offset=1, limit=None, max_bytes=byte_cap)

    assert result["encoding"] == "utf-8"
    assert result["content"] == expected
    assert result["truncated"] is truncated


def test_read_impl_invalid_utf8_after_sniff_falls_back_to_bounded_binary(tmp_path: Path) -> None:
    """A text prefix followed by invalid UTF-8 retains the byte cap on fallback."""
    path = tmp_path / "late-binary.dat"
    raw = b"a" * 8192 + b"\xff" + b"b" * 128
    byte_cap = 8192 + 64
    path.write_bytes(raw)

    result = _read_impl(path, offset=1, limit=None, max_bytes=byte_cap)

    assert result["encoding"] == "base64"
    assert base64.b64decode(result["content"]) == raw[:byte_cap]
    assert result["returned_bytes"] == byte_cap
    assert result["total_bytes"] == len(raw)
    assert result["truncated"] is True


def test_read_impl_multibyte_char_straddling_sniff_boundary_is_text(tmp_path: Path) -> None:
    """A multi-byte char split across the 8 KB sniff boundary stays text.

    The incremental decoder must treat the truncated trailing sequence as
    *incomplete*, not invalid — otherwise valid UTF-8 would be misread as
    binary purely because of where the prefix happened to be cut.

    :returns: None.
    """
    # 8 KB sniff window cuts the 3-byte '€' (0xE2 0x82 0xAC) at byte 8191.
    text = "a" * 8_190 + "€" + "tail\n"
    f = tmp_path / "wide.txt"
    f.write_text(text, encoding="utf-8")

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "utf-8"
    assert result["content"] == text


def test_read_impl_nul_byte_file_classified_binary(tmp_path: Path) -> None:
    """A NUL byte marks a file binary even though ``\\x00`` is valid UTF-8.

    UTF-16/NUL-laden files decode cleanly as UTF-8, so without an explicit NUL
    check they'd be misread as text and line-windowed into garbage.

    :returns: None.
    """
    # UTF-16-LE-style ASCII: every byte is valid UTF-8, but the interleaved
    # NULs make this binary.
    f = tmp_path / "utf16.bin"
    f.write_bytes(b"H\x00e\x00l\x00l\x00o\x00")

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "base64"
    assert result["total_bytes"] == 10


# ---------------------------------------------------------------------------
# _child_shell_env — omnigent's own package root must not leak onto the
# PYTHONPATH of agent shell commands (it would shadow the project's packages).
# ---------------------------------------------------------------------------


def test_child_shell_env_strips_project_root_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """omnigent's project root is removed; a project entry is preserved.

    The helper prepends its project root to ``PYTHONPATH`` so it can import
    omnigent at startup. Commands the agent runs must not inherit that entry,
    or omnigent's ``site-packages`` shadows the project venv's own packages.

    :returns: None.
    """
    project_entry = "/opt/venvs/proj/lib/python3.13/site-packages"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(_project_root()), project_entry]))

    env = _child_shell_env()

    assert env["PYTHONPATH"] == project_entry


def test_child_shell_env_drops_var_when_only_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the sole entry is omnigent's root, ``PYTHONPATH`` is unset.

    Leaving an empty ``PYTHONPATH`` would put the shell command's cwd on
    ``sys.path``; dropping the var entirely avoids that surprise.

    :returns: None.
    """
    monkeypatch.setenv("PYTHONPATH", str(_project_root()))

    env = _child_shell_env()

    assert "PYTHONPATH" not in env


def test_child_shell_env_noop_without_pythonpath(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``PYTHONPATH`` in the parent env means nothing to strip.

    :returns: None.
    """
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")

    env = _child_shell_env()

    assert "PYTHONPATH" not in env
    assert env["PATH"] == "/usr/bin"


def test_child_shell_env_synthesizes_tmpdir_from_temp_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner import os_env as os_env_mod

    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setenv("TEMP", r"C:\Temp\omnigent-temp")
    monkeypatch.setenv("TMP", r"C:\Temp\fallback")

    monkeypatch.setattr(os_env_mod, "IS_WINDOWS", False)
    assert "TMPDIR" not in _child_shell_env()

    monkeypatch.setattr(os_env_mod, "IS_WINDOWS", True)
    assert _child_shell_env()["TMPDIR"] == r"C:\Temp\omnigent-temp"

    monkeypatch.delenv("TEMP", raising=False)
    assert _child_shell_env()["TMPDIR"] == r"C:\Temp\fallback"

    monkeypatch.setenv("TMPDIR", r"C:\CustomTmp")
    assert _child_shell_env()["TMPDIR"] == r"C:\CustomTmp"


# ---------------------------------------------------------------------------
# End-to-end: the real helper must not leak omnigent's package root into a
# sys_os_shell command's PYTHONPATH. Guards the wiring in _shell_impl, not
# just _child_shell_env in isolation.
# ---------------------------------------------------------------------------


def test_shell_command_does_not_see_omnigent_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shell command's ``PYTHONPATH`` drops omnigent's root, keeps the rest.

    Spawns a real ``caller_process`` helper (``sandbox: none`` so it runs on
    every platform) with omnigent's root pre-seeded on ``PYTHONPATH`` — the
    same shape the helper spawn produces — and asserts the agent's command
    sees the sibling project entry but not omnigent's, so project subprocesses
    resolve their own packages.

    :returns: None.
    """
    project_entry = "/opt/venvs/proj/site-packages"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(_project_root()), project_entry]))
    if os.name == "nt":
        # ``bash.exe`` may be the WSL launcher, which intentionally does not
        # inherit arbitrary Windows variables unless WSLENV opts them in.
        # Exercise the Windows-native helper boundary through COMSPEC here.
        from omnigent.inner import os_env as os_env_mod

        real_which = os_env_mod.shutil.which
        monkeypatch.setattr(
            os_env_mod.shutil,
            "which",
            lambda name, *_, **__: None if name in {"bash", "sh"} else real_which(name),
        )

    os_env = create_os_environment(
        OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert os_env is not None
    try:
        command = "echo PP=%PYTHONPATH%" if os.name == "nt" else "echo PP=$PYTHONPATH"
        result = asyncio.run(os_env.shell(command))
    finally:
        os_env.close()

    out = result.get("stdout", "")
    assert project_entry in out
    assert str(_project_root()) not in out


# ---------------------------------------------------------------------------
# create_os_environment — shell selection on Windows
# ---------------------------------------------------------------------------


def _windows_like_tree(root: Path) -> tuple[Path, Path]:
    """Lay out the two ``bash`` binaries a Windows+WSL+Git machine carries.

    ``Windows/System32/bash`` is the WSL launcher and sits first on PATH;
    Git for Windows' ``usr/bin/bash`` is installed but only ``Git/cmd`` is
    on PATH. Each shell exists both as ``bash`` and ``bash.exe`` so the
    lookup works on this POSIX filesystem as well as with ``PATHEXT``.

    :returns: ``(system32_dir, git_usr_bin_dir)``.
    """
    system32 = root / "Windows" / "System32"
    git_root = root / "Program Files" / "Git"
    git_usr_bin = git_root / "usr" / "bin"
    for directory in (system32, git_usr_bin, git_root / "bin", git_root / "cmd"):
        directory.mkdir(parents=True)
    for exe in (
        system32 / "bash",
        system32 / "bash.exe",
        system32 / "cmd.exe",
        git_usr_bin / "bash",
        git_usr_bin / "bash.exe",
        git_root / "bin" / "bash",
        git_root / "bin" / "bash.exe",
        git_root / "cmd" / "git.exe",
    ):
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    return system32, git_usr_bin


@pytest.fixture
def fresh_windows_shell_selection():
    from omnigent._platform import _windows_os_env_shell_selection

    _windows_os_env_shell_selection.cache_clear()
    yield
    _windows_os_env_shell_selection.cache_clear()


@pytest.mark.usefixtures("fresh_windows_shell_selection")
def test_create_os_environment_skips_wsl_launcher_bash_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows the System32 ``bash`` (the WSL launcher) is not the agent shell.

    With WSL installed and the host started from PowerShell, the first
    ``bash`` on PATH is ``%SystemRoot%\\System32\\bash.exe``, which boots the
    Linux distro instead of running against the Windows checkout. The
    environment must pick Git for Windows' bash (or a Windows shell), never
    the launcher.

    :returns: None.
    """
    from omnigent import _platform
    from omnigent.inner import os_env as os_env_module

    system32, git_usr_bin = _windows_like_tree(tmp_path)
    git_cmd = tmp_path / "Program Files" / "Git" / "cmd"
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    monkeypatch.setattr(os_env_module, "IS_WINDOWS", True)
    monkeypatch.setenv("PATH", os.pathsep.join([str(system32), str(git_cmd)]))
    # Spelled as Windows stores them: ``os.environ`` keys are uppercased there.
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path / "Windows"))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "Program Files"))
    monkeypatch.setenv("COMSPEC", str(system32 / "cmd.exe"))

    os_env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type="none"),
        )
    )
    assert os_env is not None
    try:
        shell = Path(os_env.shell_path)
    finally:
        os_env.close()

    is_wsl_launcher = shell.name.lower() in ("bash", "bash.exe") and shell.parent == system32
    assert not is_wsl_launcher, f"agent shell resolved to the WSL launcher {shell}"
    assert shell == git_usr_bin.parent.parent / "bin" / "bash.exe"


@pytest.mark.usefixtures("fresh_windows_shell_selection")
def test_create_os_environment_falls_back_to_comspec_without_posix_shell_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With only the WSL launcher installed, the agent shell is ``%COMSPEC%``, not WSL.

    :returns: None.
    """
    from omnigent import _platform
    from omnigent.inner import os_env as os_env_module

    system32 = tmp_path / "Windows" / "System32"
    system32.mkdir(parents=True)
    for exe in (system32 / "bash", system32 / "bash.exe", system32 / "cmd.exe"):
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    monkeypatch.setattr(os_env_module, "IS_WINDOWS", True)
    monkeypatch.setenv("PATH", str(system32))
    monkeypatch.setenv("COMSPEC", str(system32 / "cmd.exe"))
    for var in ("PROGRAMFILES", "PROGRAMW6432", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)

    os_env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type="none"),
        )
    )
    assert os_env is not None
    try:
        assert os_env.shell_path == str(system32 / "cmd.exe")
    finally:
        os_env.close()


# ---------------------------------------------------------------------------
# _HelperProcessClient — Windows config delivery without an active sandbox
# ---------------------------------------------------------------------------


def test_helper_windows_config_delivery_without_active_sandbox(tmp_path: Path) -> None:
    """The Windows config-file branch must start the helper with NO sandbox.

    Native Windows never has an active sandbox, but only an active sandbox
    creates the private scratch tmpdir the ``--config-file`` fallback writes
    into. The branch must create that tmpdir itself instead of asserting a
    precondition the platform can never meet (which left every OS tool call
    returning a bare error payload).
    """
    from unittest import mock

    from omnigent.inner import os_env as os_env_mod
    from omnigent.inner.sandbox import resolve_sandbox

    spec = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none"))
    sandbox = resolve_sandbox(spec, tmp_path)
    assert not sandbox.active

    client = os_env_mod._HelperProcessClient(
        cwd=tmp_path,
        shell_path=(
            os.environ.get("COMSPEC", "cmd.exe")
            if os.name == "nt"
            else shutil.which("sh") or "/bin/sh"
        ),
        sandbox=sandbox,
    )
    try:
        with mock.patch.object(os_env_mod, "IS_WINDOWS", True):
            result = client.request({"op": "shell", "command": "echo tmpdir-ok", "timeout": 30})
        assert not result.get("error"), result
        assert "tmpdir-ok" in result.get("stdout", "")
        created = client._tmpdir
        assert created is not None and created.exists()
    finally:
        client.close()
    assert client._tmpdir is None
    assert not created.exists()


# Helper restarts: a request that may already have run is never sent twice.
# ---------------------------------------------------------------------------

_HELPER_BACKENDS = [
    "none",
    pytest.param(
        "linux_bwrap",
        marks=pytest.mark.skipif(
            sys.platform != "linux" or shutil.which("bwrap") is None,
            reason="requires Linux and bwrap",
        ),
    ),
]


def _helper_env(
    workspace: Path,
    backend: str,
    *,
    relaunch_when_stale: bool = False,
    env_passthrough: list[str] | None = None,
) -> CallerProcessOSEnvironment:
    os_env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(workspace),
            sandbox=OSEnvSandboxSpec(
                type=backend,
                read_paths=[str(_project_root())],
                write_paths=["."],
                env_passthrough=env_passthrough,
            ),
        ),
        relaunch_when_stale=relaunch_when_stale,
    )
    assert isinstance(os_env, CallerProcessOSEnvironment)
    return os_env


@pytest.mark.parametrize("declares_stability", [False, True])
def test_reused_helper_requires_declared_launch_stability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declares_stability: bool
) -> None:
    """A live helper is reusable only when its backend declares a stable fingerprint."""
    os_env = _helper_env(tmp_path, "none", relaunch_when_stale=True)
    helper = os_env._helper
    process = Mock()
    process.poll.return_value = None
    helper._proc = process
    helper._launch = (lambda: "stable", "stable" if declares_stability else None)
    start = Mock()
    terminate = Mock()
    kill = Mock()
    monkeypatch.setattr("omnigent.inner.os_env._proc.terminate_tree", terminate)
    monkeypatch.setattr("omnigent.inner.os_env._proc.kill_tree", kill)
    monkeypatch.setattr(helper, "_start_locked", start)
    try:
        with helper._lock:
            helper._ensure_started_locked()
        if declares_stability:
            start.assert_not_called()
            terminate.assert_not_called()
            kill.assert_not_called()
            assert helper._proc is process
        else:
            start.assert_called_once_with()
            terminate.assert_called_once_with(process)
            kill.assert_called_once_with(process)
    finally:
        os_env.close()


@pytest.mark.posix_only
@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
def test_reused_helper_refreshes_effective_parent_environment(
    tmp_path: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changed or removed inherited values relaunch; filtered-out values do not."""
    name = "TEST_HARMLESS_PASSTHROUGH"
    monkeypatch.setenv(name, "first")
    os_env = _helper_env(tmp_path, backend, relaunch_when_stale=True, env_passthrough=[name])
    command = 'printf "%s" "${TEST_HARMLESS_PASSTHROUGH-unset}"'
    try:
        assert asyncio.run(os_env.shell(command))["stdout"] == "first"
        first = os_env._helper._proc
        assert first is not None
        monkeypatch.setenv("TEST_HARMLESS_FILTERED", "changed")
        assert asyncio.run(os_env.shell(command))["stdout"] == "first"
        unchanged = os_env._helper._proc
        if backend == "none":
            assert unchanged is not first and first.poll() is not None
        else:
            assert unchanged is first

        monkeypatch.setenv(name, "second")
        assert asyncio.run(os_env.shell(command))["stdout"] == "second"
        changed = os_env._helper._proc
        assert changed is not None and changed is not unchanged
        assert unchanged is not None and unchanged.poll() is not None
        monkeypatch.delenv(name)
        assert asyncio.run(os_env.shell(command))["stdout"] == "unset"
        removed = os_env._helper._proc
        assert removed is not None and removed is not changed and changed.poll() is not None
        assert asyncio.run(os_env.shell(command))["stdout"] == "unset"
        assert os_env._helper._proc is removed
    finally:
        os_env.close()


@pytest.mark.parametrize(
    "backend",
    [
        *_HELPER_BACKENDS,
        pytest.param(
            "darwin_seatbelt",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="macOS only"),
        ),
    ],
)
def test_git_reads_preserve_filters_inside_the_session_sandbox(
    tmp_path: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_text("outside-sentinel")

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init")
    (repo / "file").write_text("HELLO\n")
    (repo / "binary").write_bytes(b"\x00\xff")
    (repo / "large").write_bytes(b"x" * (10 * 1024 * 1024 + 1))
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
    git("clone", "--bare", str(repo), str(tmp_path / "outside-git"))
    (workspace / "filter.sh").write_text(
        f"if cat {shlex.quote(str(outside))} >/dev/null 2>&1; then echo readable; "
        "else echo blocked; fi >../attempt\ntr '[:lower:]' '[:upper:]'\n"
    )
    git("config", "filter.guard.clean", "sh ../filter.sh")
    git("config", "filter.guard.required", "true")
    git("config", "core.fsmonitor", "touch ../fsmonitor-ran")
    (repo / ".git/info/attributes").write_text("file filter=guard\n")
    (repo / "file").write_text("hello\n")
    index = (repo / ".git/index").read_bytes()
    monkeypatch.setenv("HOME", str(workspace))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing-git-dir"))
    os_env = _helper_env(workspace, backend)
    try:
        # User Git retains filters inside containment; internal reads disable callbacks.
        user_result = asyncio.run(
            os_env.shell(
                "git -C repo --no-optional-locks -c diff.autoRefreshIndex=false "
                "-c core.fsmonitor=false status --porcelain -- file",
                timeout=5,
                env_overrides={"GIT_DIR": None},
            )
        )
        assert user_result["exit_code"] == 0 and user_result["stdout"] == "", user_result
        assert (workspace / "attempt").read_text().strip() == (
            "readable" if backend == "none" else "blocked"
        )
        (workspace / "attempt").unlink()
        result = os_env.run_git(["status", "--porcelain", "--", "file"], repo, 5)
        assert result.returncode == 0 and result.stdout == b" M file\n", result.stderr
        assert not (workspace / "attempt").exists()
        assert not (workspace / "fsmonitor-ran").exists()
        assert (repo / ".git/index").read_bytes() == index
        (repo / "file").write_text("different\n")
        assert (
            os_env.run_git(["diff", "--numstat", "HEAD", "--", "file"], repo, 5).stdout
            == b"1\t1\tfile\n"
        )
        assert os_env.run_git(["show", "HEAD:binary"], repo, 5).stdout == b"\x00\xff"
        assert os_env.run_git(["show", "HEAD:missing"], repo, 5).returncode != 0
        with pytest.raises(OSError, match="10 MiB"):
            os_env.run_git(["show", "HEAD:large"], repo, 5)
        with pytest.raises(OSError, match="outside"):
            os_env.run_git(["status"], tmp_path, 5)
        if backend != "none":
            redirect = workspace / "redirect"
            redirect.mkdir()
            (redirect / ".git").write_text(f"gitdir: {tmp_path}/outside-git\n")
            with pytest.raises(OSError, match="Git callback configuration snapshot"):
                os_env.run_git(["show", "HEAD:binary"], redirect, 5)
    finally:
        os_env.close()

    if backend == "none":
        return
    (repo / ".git/info/attributes").unlink()
    scratch_env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(workspace),
            sandbox=OSEnvSandboxSpec(
                type=backend,
                read_paths=[str(_project_root()), str(workspace)],
            ),
            start_in_scratch=True,
        )
    )
    assert scratch_env is not None
    try:
        assert scratch_env.run_git(["status", "--porcelain"], repo, 5).returncode == 0
        assert scratch_env.run_git(["show", "HEAD:binary"], repo, 5).stdout == b"\x00\xff"
        with pytest.raises(OSError, match="outside"):
            scratch_env.run_git(["status"], tmp_path, 5)
    finally:
        scratch_env.close()


def test_git_read_timeout_survives_helper_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os_env = _helper_env(tmp_path, "none")

    def timed_out(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("git", 0.1)

    monkeypatch.setattr(subprocess, "run", timed_out)
    monkeypatch.setattr(
        os_env._helper,
        "request",
        lambda request: _handle_helper_request(
            request=request, cwd=tmp_path, shell_path="/bin/sh", sandbox=_inactive_policy()
        ),
    )
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            os_env.run_git(["status", "--porcelain"], tmp_path, 0.1)
        with pytest.raises(OSError, match="Invalid Git"):
            os_env.run_git(["config", "core.worktree", "/outside"], tmp_path, 1)
    finally:
        os_env.close()


def test_git_read_deadline_includes_waiting_for_the_helper(tmp_path: Path) -> None:
    os_env = _helper_env(tmp_path, "none")
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with os_env._helper._lock:
                result = executor.submit(os_env.run_git, ["status"], tmp_path, 0.02)
                with pytest.raises(subprocess.TimeoutExpired):
                    result.result(timeout=1)
            assert os_env._helper._proc is None
    finally:
        os_env.close()


class _UnsentRequest:
    """Helper stdin that fails like a dead pipe, so the helper never sees the request."""

    def __init__(self, stdin: IO[str]) -> None:
        self._stdin = stdin

    def write(self, text: str) -> int:
        raise BrokenPipeError("helper pipe is closed")

    def flush(self) -> None:
        self._stdin.flush()

    def close(self) -> None:
        self._stdin.close()


class _UnreadReply:
    """Helper stdout whose helper is killed before its reply is read."""

    def __init__(self, helper: subprocess.Popen[str]) -> None:
        assert helper.stdout is not None
        self._helper = helper
        self._stdout = helper.stdout

    def readline(self) -> str:
        self._helper.kill()
        self._helper.wait(timeout=10)
        return ""

    def close(self) -> None:
        self._stdout.close()


@pytest.mark.parametrize("failure_at", ["write", "flush"])
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"op": "read", "path": "notes.txt"}, id="read"),
        pytest.param({"op": "write", "path": "notes.txt", "content": "next"}, id="write"),
        pytest.param(
            {"op": "edit", "path": "notes.txt", "oldText": "before", "newText": "after"},
            id="edit",
        ),
        pytest.param({"op": "delete", "path": "notes.txt"}, id="delete"),
        pytest.param(
            {"op": "file_mutation", "action": "rename", "source": "old", "destination": "new"},
            id="file-rename",
        ),
        pytest.param(
            {"op": "file_mutation", "action": "publish", "handle": "a" * 32},
            id="file-publish",
        ),
        pytest.param(
            {"op": "file_mutation", "action": "remove_copied", "path": "old", "version": "a" * 64},
            id="conditional-source-remove",
        ),
        pytest.param({"op": "shell", "command": "true", "timeout": 1}, id="shell"),
    ],
)
def test_helper_send_failure_does_not_prove_the_request_was_undelivered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    failure_at: str,
) -> None:
    helper = _HelperProcessClient(cwd=tmp_path, shell_path="/bin/sh", sandbox=_inactive_policy())
    delivered: list[dict[str, object]] = []
    processes: list[Mock] = []

    def start() -> None:
        if helper._proc is not None:
            return
        first = not processes
        process = Mock()

        def write(line: str) -> int:
            delivered.append(json.loads(line))
            if first and failure_at == "write":
                raise BrokenPipeError("request accepted before the write failed")
            return len(line)

        process.stdin.write.side_effect = write
        if first and failure_at == "flush":
            process.stdin.flush.side_effect = BrokenPipeError(
                "request accepted before flush failed"
            )
        process.stdout.readline.return_value = '{"content": "observed"}\n'
        processes.append(process)
        helper._proc = process

    def stop() -> None:
        helper._proc = None

    monkeypatch.setattr(helper, "_ensure_started_locked", start)
    monkeypatch.setattr(helper, "_stop_locked", stop)
    try:
        result = helper.request(payload)
        if payload["op"] == "read":
            assert result == {"content": "observed"}
            assert delivered == [payload, payload]
            assert len(processes) == 2
        else:
            assert "may already have run" in result.get("error", ""), result
            assert "not sent again" in result["error"]
            assert delivered == [payload]
            assert len(processes) == 1 and helper._proc is None
            assert helper.request({"op": "read", "path": "notes.txt"}) == {"content": "observed"}
            assert delivered == [payload, {"op": "read", "path": "notes.txt"}]
    finally:
        helper.close()


@pytest.mark.skipif(sys.platform == "win32", reason="requires no-follow directory descriptors")
def test_failed_directory_publication_restores_modes_with_bounded_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import resource

    session = file_mutations.MutationSession(
        file_mutations.FileRoot(
            tmp_path,
            lambda: os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY),
            lambda path, write: None,
        )
    )
    handle = "a" * 32
    session.execute(
        {"action": "begin_write", "handle": handle, "path": "destination", "kind": "directory"}
    )
    published = False

    def fail_publish(*args: object) -> None:
        nonlocal published
        published = True
        raise file_mutations.conflict("destination became occupied")

    monkeypatch.setattr(file_mutations, "_replace_or_publish", fail_publish)
    descriptors = "/proc/self/fd" if sys.platform.startswith("linux") else "/dev/fd"
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    limit = len(os.listdir(descriptors)) + 24
    if soft != resource.RLIM_INFINITY:
        limit = min(limit, soft)
    try:
        for name in ["", *(f"sibling-{index}" for index in range(96)), "sibling-0/child"]:
            session.execute(
                {
                    "action": "write",
                    "handle": handle,
                    "frame": {"entry": name, "kind": "directory", "mode": 0},
                }
            )
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
            with pytest.raises(file_mutations.OmnigentError, match="destination became occupied"):
                session.execute({"action": "publish", "handle": handle})
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        assert published
        assert not list(tmp_path.iterdir())
    finally:
        session.close()


def _fail_next_request(
    os_env: CallerProcessOSEnvironment, *, delivered: bool
) -> subprocess.Popen[str]:
    helper = os_env._helper._proc
    assert helper is not None and helper.stdin is not None
    if delivered:
        helper.stdout = _UnreadReply(helper)  # type: ignore[assignment]
    else:
        helper.stdin = _UnsentRequest(helper.stdin)  # type: ignore[assignment]
    return helper


@pytest.mark.parametrize("stderr_text", ["", "helper startup failed\n", "helper failed: café\n"])
@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
def test_helper_exit_detail_does_not_wait_for_stderr_eof(
    tmp_path: Path, stderr_text: str, encoding: str
) -> None:
    os_env = _helper_env(tmp_path, "none")
    read_fd, write_fd = os.pipe()
    try:
        with (
            os.fdopen(read_fd, "r", encoding=encoding) as stderr_reader,
            os.fdopen(write_fd, "wb", buffering=0) as stderr_writer,
        ):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import os, sys; os.close(1); "
                    "os.write(2, sys.argv[1].encode(sys.argv[2])); os._exit(7)",
                    stderr_text,
                    encoding,
                ],
                stdout=subprocess.PIPE,
                stderr=stderr_writer,
                text=True,
                encoding=encoding,
            )
            process.stderr = stderr_reader
            os_env._helper._proc = process
            assert process.stdout is not None
            assert process.stdout.read() == ""
            # A surviving descendant can keep this pipe open after the helper exits.
            with ThreadPoolExecutor(max_workers=1) as executor:
                result = executor.submit(os_env._helper._helper_exit_detail_locked)
                try:
                    detail = result.result(timeout=5)
                finally:
                    stderr_writer.close()
            assert process.wait(timeout=10) == 7
            expected = "OS environment helper exited with code 7"
            if stderr_text:
                expected += f": {stderr_text.strip()}"
            assert detail == expected
    finally:
        os_env.close()


@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
def test_shell_command_is_not_rerun_when_its_helper_dies_before_replying(
    tmp_path: Path, backend: str
) -> None:
    """A command that ran before its helper died is reported, not run again."""
    workspace = tmp_path.resolve()
    os_env = _helper_env(workspace, backend)
    try:
        result = asyncio.run(os_env.shell("echo once >> marker.txt; kill -9 $PPID"))
        assert "may already have run" in result.get("error", ""), result
        assert (workspace / "marker.txt").read_text() == "once\n"
        after = asyncio.run(os_env.shell("echo next"))
        assert after.get("stdout") == "next\n", after
    finally:
        os_env.close()


@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
@pytest.mark.parametrize("config_file_transport", [False, True], ids=["native", "config-file"])
def test_read_is_answered_by_a_new_helper_when_the_first_dies_before_replying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    config_file_transport: bool,
) -> None:
    """Read retries and helper cleanup work with either config transport."""
    import omnigent.inner.os_env as os_env_module

    created_scratch_dirs: list[Path] = []
    create_tmpdir = os_env_module.create_private_tmpdir

    def track_tmpdir() -> Path:
        path = create_tmpdir()
        created_scratch_dirs.append(path)
        return path

    monkeypatch.setattr(os_env_module, "create_private_tmpdir", track_tmpdir)
    if config_file_transport:
        monkeypatch.setattr(os_env_module, "IS_WINDOWS", True)
    workspace = tmp_path.resolve()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(workspace / "parent-runtime"))
    (workspace / "notes.txt").write_text("kept\n")
    os_env = _helper_env(workspace, backend)
    try:
        if config_file_transport:
            spawn = Mock(side_effect=OSError("controlled helper spawn failure"))
            with monkeypatch.context() as failed_spawn:
                failed_spawn.setattr(os_env_module.subprocess, "Popen", spawn)
                with pytest.raises(OSError, match="controlled helper spawn failure"):
                    asyncio.run(os_env.read("notes.txt"))
            if backend == "none":
                assert spawn.call_args.kwargs["env"]["XDG_RUNTIME_DIR"] == str(
                    workspace / "parent-runtime"
                )
            assert created_scratch_dirs and all(not path.exists() for path in created_scratch_dirs)
            assert os_env._helper._tmpdir is None
        assert asyncio.run(os_env.read("notes.txt")).get("content") == "kept\n"
        first_scratch_dir = os_env._helper._tmpdir
        if first_scratch_dir is not None:
            assert not (first_scratch_dir / "helper-config.json").exists()
        dead_helper = _fail_next_request(os_env, delivered=True)
        result = asyncio.run(os_env.read("notes.txt"))
        assert result.get("content") == "kept\n", result
        assert os_env._helper._proc is not dead_helper
        if first_scratch_dir is not None:
            assert not first_scratch_dir.exists()

        os_env.close()
        os_env = _helper_env(workspace, backend, relaunch_when_stale=True)
        helper = os_env._helper
        # Empty sources exercise credential refresh without an upstream.
        helper.sandbox.credential_proxy = CredentialProxySpec(entries=[])
        start_helper = helper._start_locked
        started_helpers: list[subprocess.Popen[str]] = []
        started_scratch_dirs: list[Path | None] = []

        def start_with_lost_first_reply() -> None:
            start_helper()
            assert helper._proc is not None
            started_helpers.append(helper._proc)
            started_scratch_dirs.append(helper._tmpdir)
            if len(started_helpers) == 1:
                _fail_next_request(os_env, delivered=True)

        monkeypatch.setattr(helper, "_start_locked", start_with_lost_first_reply)
        result = asyncio.run(os_env.read("notes.txt"))
        assert result.get("content") == "kept\n", result
        assert len(started_helpers) == 2
        assert helper._proc is started_helpers[-1] and helper._proc is not started_helpers[0]
        first_scratch_dir = started_scratch_dirs[0]
        if first_scratch_dir is not None:
            assert not first_scratch_dir.exists()
        if helper._tmpdir is not None:
            assert not (helper._tmpdir / "helper-config.json").exists()
    finally:
        os_env.close()
    assert all(not path.exists() for path in created_scratch_dirs)


@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
def test_mutation_send_failure_requires_an_explicit_retry(tmp_path: Path, backend: str) -> None:
    """A failed send leaves delivery uncertain even when this fault sent no bytes."""
    workspace = tmp_path.resolve()
    os_env = _helper_env(workspace, backend)
    try:
        assert asyncio.run(os_env.shell("true")).get("exit_code") == 0
        first_helper = _fail_next_request(os_env, delivered=False)
        result = asyncio.run(os_env.shell("echo once >> marker.txt"))
        assert "may already have run" in result.get("error", ""), result
        assert not (workspace / "marker.txt").exists()
        assert os_env._helper._proc is None
        result = asyncio.run(os_env.shell("echo once >> marker.txt"))
        assert result.get("exit_code") == 0, result
        assert (workspace / "marker.txt").read_text() == "once\n"
        assert os_env._helper._proc is not first_helper
    finally:
        os_env.close()


@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
@pytest.mark.parametrize("timeout_child", [False, True], ids=["completed", "timed-out-child"])
def test_close_stops_the_helper_and_releases_its_spawner_thread(
    tmp_path: Path, backend: str, timeout_child: bool
) -> None:
    """Closing ends the helper and its spawning thread, and can be repeated."""
    (tmp_path / "notes.txt").write_text("kept\n")
    os_env = _helper_env(tmp_path.resolve(), backend)
    if timeout_child:
        pid_file = tmp_path / "child.pid"
        try:
            result = asyncio.run(
                os_env.shell(f"sleep 30 & echo $! > {shlex.quote(str(pid_file))}", timeout=1)
            )
            assert result.get("timed_out") is True
            child_pid = int(pid_file.read_text())
            # The sandbox may have a private PID namespace; inspect it there.
            check = (
                "import psutil; "
                f"print({child_pid} in [p.pid for p in psutil.process_iter(['status']) "
                "if p.info['status'] != psutil.STATUS_ZOMBIE])"
            )
            status = asyncio.run(
                os_env.shell(f"{shlex.quote(sys.executable)} -c {shlex.quote(check)}")
            )
            assert status.get("stdout", "").strip() == "False", status
        except BaseException:
            try:
                with suppress(Exception):
                    if pid_file.exists():
                        asyncio.run(os_env.shell(f"kill -9 {int(pid_file.read_text())}"))
            finally:
                os_env.close()
            raise
    assert asyncio.run(os_env.read("notes.txt")).get("content") == "kept\n"
    helper = os_env._helper._proc
    assert helper is not None
    spawner_threads = list(os_env._helper._spawner._threads)
    assert spawner_threads
    os_env.close()
    assert helper.wait(timeout=10) is not None
    for thread in spawner_threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    os_env.close()
    assert asyncio.run(os_env.shell("true")) == {"error": "OS environment helper is closed"}
