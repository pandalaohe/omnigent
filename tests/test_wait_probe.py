"""Wait probe tests: process, file, command, and manual observations."""

import os
import shutil
import subprocess
import sys
import threading
import time

import psutil
import pytest

import omnigent.wait_probe as wait_probe
from omnigent.session_wait import (
    WAIT_COMMAND_MAX_OUTPUT_BYTES,
    WAIT_FILE_MAX_BYTES,
    CommandWaitSpec,
    FileWaitSpec,
    ManualWaitSpec,
    ProcessWaitSpec,
    WaitSpec,
)
from omnigent.wait_probe import (
    WaitProbeRequest,
    WaitProbeResult,
    _filtered_probe_env,
    _read_probe_file,
    run_wait_probe,
)

POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="requires POSIX semantics")


def _base(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "id": "wait-1",
        "session_id": "session-1",
        "summary": "waiting for work",
    }
    data.update(overrides)
    return data


def _run(
    spec: WaitSpec, cwd: str | None = None, semaphore: threading.Semaphore | None = None
) -> WaitProbeResult:
    request = WaitProbeRequest(wait_id=spec.id, spec=spec, cwd=cwd)
    return run_wait_probe(request, command_semaphore=semaphore)


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        pytest.skip(f"{name} is not available on this host")
    return path


def _wait_for_exit(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            process = psutil.Process(pid)
            if process.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture()
def live_process():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    create_time = psutil.Process(process.pid).create_time()
    try:
        yield process.pid, create_time
    finally:
        process.kill()
        process.wait(timeout=10)


@pytest.fixture()
def finished_process():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    create_time = psutil.Process(process.pid).create_time()
    process.wait(timeout=30)
    return process.pid, create_time


# --- process waits -------------------------------------------------------


def test_process_running_is_waiting(live_process) -> None:
    pid, create_time = live_process
    spec = ProcessWaitSpec(**_base(pid=pid, create_time=create_time))
    result = _run(spec)
    assert result.wait_id == "wait-1"
    assert result.status == "waiting"
    assert result.detail == "process_alive"
    assert result.duration_ms >= 0


def test_process_exit_is_ended(finished_process) -> None:
    pid, create_time = finished_process
    spec = ProcessWaitSpec(**_base(pid=pid, create_time=create_time))
    result = _run(spec)
    assert result.status == "ended"
    assert result.detail == "process_exited"


def test_process_pid_reuse_is_treated_as_exited(live_process) -> None:
    pid, create_time = live_process
    spec = ProcessWaitSpec(**_base(pid=pid, create_time=create_time + 30.0))
    assert _run(spec).status == "ended"


def test_process_exit_file_fail_match_is_failed(tmp_path, finished_process) -> None:
    pid, create_time = finished_process
    status_file = tmp_path / "status.txt"
    status_file.write_text("TOKEN-LEAK-9 failed\n", encoding="utf-8")
    spec = ProcessWaitSpec(
        **_base(
            pid=pid,
            create_time=create_time,
            exit_file=str(status_file),
            fail_match="failed",
        )
    )
    result = _run(spec)
    assert result.status == "failed"
    assert result.detail == "exit_file_failed"
    assert "TOKEN-LEAK-9" not in result.detail


def test_process_exit_file_without_fail_match_is_ended(tmp_path, finished_process) -> None:
    pid, create_time = finished_process
    spec = ProcessWaitSpec(
        **_base(pid=pid, create_time=create_time, exit_file=str(tmp_path / "missing"))
    )
    assert _run(spec).status == "ended"


def test_process_secret_exit_file_reports_probe_error(finished_process) -> None:
    pid, create_time = finished_process
    spec = ProcessWaitSpec(**_base(pid=pid, create_time=create_time, exit_file=".ssh/id_rsa"))
    result = _run(spec, cwd="/opt/work/project")
    assert result.status == "probe_error"
    assert result.detail == "secret_path_blocked"


# --- file waits ----------------------------------------------------------


def test_file_exists(tmp_path) -> None:
    target = tmp_path / "ready.flag"
    spec = FileWaitSpec(**_base(path=str(target)))
    assert _run(spec, cwd=str(tmp_path)).status == "waiting"
    target.write_text("ok", encoding="utf-8")
    result = _run(spec, cwd=str(tmp_path))
    assert result.status == "ended"
    assert result.detail == "file_exists"


def test_file_relative_path_without_cwd_is_probe_error(tmp_path) -> None:
    spec = FileWaitSpec(**_base(path="ready.flag"))
    result = _run(spec)
    assert result.status == "probe_error"
    assert result.detail == "relative_path_without_cwd"


def test_file_relative_path_resolves_against_cwd(tmp_path) -> None:
    (tmp_path / "ready.flag").write_text("ok", encoding="utf-8")
    spec = FileWaitSpec(**_base(path="ready.flag"))
    assert _run(spec, cwd=str(tmp_path)).status == "ended"


def test_file_absent(tmp_path) -> None:
    target = tmp_path / "lock"
    target.write_text("held", encoding="utf-8")
    spec = FileWaitSpec(**_base(path=str(target), condition="absent"))
    assert _run(spec).status == "waiting"
    target.unlink()
    result = _run(spec)
    assert result.status == "ended"
    assert result.detail == "file_absent"


def test_file_contains_match(tmp_path) -> None:
    target = tmp_path / "log.txt"
    target.write_text("state=running\n", encoding="utf-8")
    spec = FileWaitSpec(**_base(path=str(target), condition="contains", match="state=done"))
    assert _run(spec).status == "waiting"
    target.write_text("state=done\n", encoding="utf-8")
    result = _run(spec)
    assert result.status == "ended"
    assert result.detail == "file_match"


def test_file_fail_match_does_not_leak_content(tmp_path) -> None:
    target = tmp_path / "log.txt"
    target.write_text("LEAK-ME-42\n", encoding="utf-8")
    spec = FileWaitSpec(**_base(path=str(target), fail_match="LEAK-ME-42"))
    result = _run(spec)
    assert result.status == "failed"
    assert result.detail == "file_fail_match"
    assert "LEAK-ME-42" not in result.detail


def test_file_directory_is_not_regular(tmp_path) -> None:
    result = _run(FileWaitSpec(**_base(path=str(tmp_path))))
    assert result.status == "probe_error"
    assert result.detail == "not_regular_file"


def test_file_missing_path_is_waiting(tmp_path) -> None:
    spec = FileWaitSpec(**_base(path=str(tmp_path / "absent")))
    assert _run(spec).status == "waiting"


@POSIX_ONLY
def test_posix_file_wait_with_missing_parent_directory(tmp_path, finished_process) -> None:
    missing_nested = tmp_path / "no-such-dir" / "nested" / "done.flag"
    absent_result = _run(FileWaitSpec(**_base(path=str(missing_nested), condition="absent")))
    assert absent_result.status == "ended"
    assert absent_result.detail == "file_absent"

    exists_result = _run(FileWaitSpec(**_base(path=str(missing_nested), condition="exists")))
    assert exists_result.status == "waiting"
    assert exists_result.detail == "file_missing"

    pid, create_time = finished_process
    proc_result = _run(
        ProcessWaitSpec(**_base(pid=pid, create_time=create_time, exit_file=str(missing_nested)))
    )
    assert proc_result.status == "ended"


def test_windows_handle_verification_blocks_reparse_and_mismatch(tmp_path, monkeypatch) -> None:
    target = tmp_path / "status.txt"
    target.write_text("hello", encoding="utf-8")
    other = tmp_path / "other.txt"
    other.write_text("other", encoding="utf-8")

    monkeypatch.setattr(wait_probe, "_windows_handle_is_reparse_point", lambda _fd: False)
    monkeypatch.setattr(wait_probe, "_windows_handle_path", lambda _fd: str(target))
    assert wait_probe._read_windows_probe_file(str(target)) == (True, "hello", None)

    monkeypatch.setattr(wait_probe, "_windows_handle_is_reparse_point", lambda _fd: True)
    assert wait_probe._read_windows_probe_file(str(target)) == (False, "", "not_regular_file")

    monkeypatch.setattr(wait_probe, "_windows_handle_is_reparse_point", lambda _fd: None)
    assert wait_probe._read_windows_probe_file(str(target)) == (False, "", "not_regular_file")

    monkeypatch.setattr(wait_probe, "_windows_handle_is_reparse_point", lambda _fd: False)
    monkeypatch.setattr(wait_probe, "_windows_handle_path", lambda _fd: None)
    assert wait_probe._read_windows_probe_file(str(target)) == (False, "", "not_regular_file")

    monkeypatch.setattr(wait_probe, "_windows_handle_path", lambda _fd: str(other))
    assert wait_probe._read_windows_probe_file(str(target)) == (False, "", "not_regular_file")

    secret = str(tmp_path / ".ssh" / "id_rsa")
    monkeypatch.setattr(wait_probe, "_windows_handle_path", lambda _fd: secret)
    assert wait_probe._read_windows_probe_file(str(target)) == (False, "", "secret_path_blocked")


@POSIX_ONLY
def test_file_symlink_is_rejected(tmp_path) -> None:
    real = tmp_path / "real.txt"
    real.write_text("payload", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    result = _run(FileWaitSpec(**_base(path=str(link))))
    assert result.status == "probe_error"
    assert result.detail.startswith("open_error:")


@POSIX_ONLY
def test_file_symlink_into_secret_dir_is_blocked(tmp_path) -> None:
    secret_dir = tmp_path / ".ssh"
    secret_dir.mkdir()
    secret = secret_dir / "config"
    secret.write_text("LEAK-ME-7", encoding="utf-8")
    link = tmp_path / "harmless.txt"
    link.symlink_to(secret)
    result = _run(FileWaitSpec(**_base(path=str(link))))
    assert result.status == "probe_error"
    assert result.detail == "secret_path_blocked"


@POSIX_ONLY
def test_file_parent_directory_symlink_is_rejected(tmp_path) -> None:
    real = tmp_path / "real_dir"
    real.mkdir()
    (real / "report.md").write_text("status: done", encoding="utf-8")
    link = tmp_path / "sub_link"
    link.symlink_to(real)
    result = _run(FileWaitSpec(**_base(path=str(link / "report.md"))))
    assert result.status == "probe_error"
    assert result.detail.startswith("open_error:")
    assert "status: done" not in result.detail


@POSIX_ONLY
def test_file_fifo_is_rejected_without_blocking(tmp_path) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    started = time.monotonic()
    result = _run(FileWaitSpec(**_base(path=str(fifo))))
    assert time.monotonic() - started < 5.0
    assert result.status == "probe_error"
    assert result.detail == "not_regular_file"


@pytest.mark.parametrize(
    "relative",
    [".env", ".ssh/id_rsa", "foo.secret/bar", "notes.se.md", "keys/thing.se/data"],
)
def test_file_secret_paths_are_blocked(tmp_path, relative: str) -> None:
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("LEAK-ME-1", encoding="utf-8")
    result = _run(FileWaitSpec(**_base(path=str(target))))
    assert result.status == "probe_error"
    assert result.detail == "secret_path_blocked"
    assert "LEAK-ME-1" not in result.detail


def test_file_read_is_capped(tmp_path) -> None:
    target = tmp_path / "big.txt"
    target.write_text("a" * (WAIT_FILE_MAX_BYTES + 4096), encoding="utf-8")
    exists, text, error = _read_probe_file(str(target), None)
    assert exists is True
    assert error is None
    assert len(text) == WAIT_FILE_MAX_BYTES
    spec = FileWaitSpec(**_base(path=str(target), condition="contains", match="zzz-tail"))
    assert _run(spec).status == "waiting"


def test_file_read_missing_returns_not_exists(tmp_path) -> None:
    assert _read_probe_file(str(tmp_path / "nope"), None) == (False, "", None)


# --- command waits -------------------------------------------------------


def test_command_exit_zero_done() -> None:
    result = _run(CommandWaitSpec(**_base(argv=[_tool("true")])))
    assert result.status == "ended"
    assert result.detail == "command_exit_zero"


def test_command_exit_zero_done_fails_on_nonzero() -> None:
    result = _run(CommandWaitSpec(**_base(argv=[_tool("false")])))
    assert result.status == "failed"
    assert result.detail == "command_exit_nonzero"


def test_command_exit_nonzero_done() -> None:
    spec = CommandWaitSpec(**_base(argv=[_tool("false")], mode="exit_nonzero_done"))
    assert _run(spec).status == "ended"
    spec = CommandWaitSpec(**_base(argv=[_tool("true")], mode="exit_nonzero_done"))
    assert _run(spec).status == "failed"


def test_command_waiting_codes() -> None:
    spec = CommandWaitSpec(**_base(argv=[_tool("false")], waiting_codes=[1]))
    result = _run(spec)
    assert result.status == "waiting"
    assert result.detail == "command_waiting_code"


def test_command_done_output_beats_exit_mode() -> None:
    spec = CommandWaitSpec(
        **_base(
            argv=[_tool("printf"), "%s", "job done"],
            mode="exit_nonzero_done",
            done_output="job done",
        )
    )
    result = _run(spec)
    assert result.status == "ended"
    assert result.detail == "command_done_output"


def test_command_waiting_output_beats_exit_zero() -> None:
    spec = CommandWaitSpec(
        **_base(argv=[_tool("printf"), "%s", "still running"], waiting_output="running")
    )
    result = _run(spec)
    assert result.status == "waiting"
    assert result.detail == "command_waiting_output"


def test_command_fail_output_marks_failed() -> None:
    spec = CommandWaitSpec(
        **_base(argv=[_tool("printf"), "%s", "job failed"], fail_output="failed")
    )
    result = _run(spec)
    assert result.status == "failed"
    assert result.detail == "command_fail_output"


def test_command_metacharacters_are_literal(tmp_path) -> None:
    marker = tmp_path / "should-not-exist"
    payload = f";touch {marker}"
    spec = CommandWaitSpec(**_base(argv=[_tool("printf"), "%s", payload], done_output=payload))
    result = _run(spec)
    assert result.status == "ended"
    assert result.detail == "command_done_output"
    assert not marker.exists()


def test_command_output_is_capped(tmp_path) -> None:
    target = tmp_path / "big.txt"
    target.write_text("x" * WAIT_COMMAND_MAX_OUTPUT_BYTES + "TAIL-MARKER", encoding="utf-8")
    spec = CommandWaitSpec(
        **_base(
            argv=[_tool("cat"), str(target)],
            mode="exit_nonzero_done",
            done_output="TAIL-MARKER",
        )
    )
    result = _run(spec)
    assert result.status == "failed"
    assert result.detail == "command_exit_zero"
    assert "TAIL-MARKER" not in result.detail


def test_command_probe_revalidates_argv() -> None:
    spec = CommandWaitSpec.model_construct(
        **_base(
            argv=["bash", "-c", "true"],
            kind="command",
            mode="exit_zero_done",
            waiting_codes=None,
            done_output=None,
            waiting_output=None,
            fail_output=None,
        )
    )
    result = _run(spec)
    assert result.status == "probe_error"
    assert result.detail == "command_not_allowed"


def test_command_duration_is_populated() -> None:
    spec = CommandWaitSpec(**_base(argv=[_tool("sleep"), "0.2"]))
    result = _run(spec)
    assert result.status == "ended"
    assert result.duration_ms >= 100


@POSIX_ONLY
def test_command_timeout_kills_process_group(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(wait_probe, "WAIT_COMMAND_TIMEOUT_S", 1.5)
    script = tmp_path / "spawn_wait.sh"
    pid_file = tmp_path / "child.pid"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 60 &\n"
        f"echo $! > '{pid_file}.tmp'\n"
        f"mv '{pid_file}.tmp' '{pid_file}'\n"
        "wait\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    result = _run(CommandWaitSpec(**_base(argv=[str(script)])))
    assert result.status == "probe_error"
    assert result.detail == "command_timeout"
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _wait_for_exit(child_pid)


@POSIX_ONLY
def test_command_exit_kills_background_grandchild(tmp_path) -> None:
    """An exiting leader must not leave a grandchild holding the pipe open."""
    script = tmp_path / "spawn_and_exit.sh"
    pid_file = tmp_path / "grandchild.pid"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 60 &\n"
        f"echo $! > '{pid_file}.tmp'\n"
        f"mv '{pid_file}.tmp' '{pid_file}'\n"
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    started = time.monotonic()
    result = _run(CommandWaitSpec(**_base(argv=[str(script)])))
    assert time.monotonic() - started < 10.0
    assert result.status == "ended"
    assert result.detail == "command_exit_zero"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _wait_for_exit(grandchild_pid)


@POSIX_ONLY
def test_command_semaphore_limits_concurrency(tmp_path) -> None:
    script = tmp_path / "hold.sh"
    script.write_text("#!/bin/sh\nsleep 0.4\n", encoding="utf-8")
    script.chmod(0o755)
    semaphore = threading.Semaphore(1)
    results: list[WaitProbeResult] = []

    def _worker(wait_id: str) -> None:
        spec = CommandWaitSpec(**_base(id=wait_id, argv=[str(script)]))
        results.append(_run(spec, semaphore=semaphore))

    threads = [
        threading.Thread(target=_worker, args=("wait-a",)),
        threading.Thread(target=_worker, args=("wait-b",)),
    ]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    elapsed = time.monotonic() - started
    assert len(results) == 2
    assert all(result.status == "ended" for result in results)
    assert elapsed >= 0.7


def test_command_env_is_filtered(monkeypatch) -> None:
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel-key-value")
    monkeypatch.setenv("SECRET_TOKEN", "synthetic-token")
    env = _filtered_probe_env()
    assert "PATH" in env
    assert "OPENAI_API_KEY" not in env
    assert "SECRET_TOKEN" not in env
    assert "sentinel-key-value" not in env.values()
    assert "synthetic-token" not in env.values()


def test_command_cannot_read_credentials(monkeypatch) -> None:
    printenv = _tool("printenv")
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel-key-value")
    spec = CommandWaitSpec(
        **_base(
            argv=[printenv, "OPENAI_API_KEY"],
            mode="exit_nonzero_done",
            done_output="sentinel-key-value",
        )
    )
    result = _run(spec)
    assert result.status == "ended"
    assert result.detail == "command_exit_nonzero"
    assert "sentinel-key-value" not in result.detail


def test_command_missing_binary_is_probe_error() -> None:
    spec = CommandWaitSpec(**_base(argv=["definitely-not-a-real-binary-123"]))
    result = _run(spec)
    assert result.status == "probe_error"
    assert result.detail == "command_start_error"


def test_command_working_directory_is_honored(tmp_path) -> None:
    (tmp_path / "marker.txt").write_text("ok", encoding="utf-8")
    spec = CommandWaitSpec(**_base(argv=[_tool("test"), "-f", "marker.txt"]))
    result = _run(spec, cwd=str(tmp_path))
    assert result.status == "ended"
    assert result.detail == "command_exit_zero"


# --- manual waits --------------------------------------------------------


def test_manual_wait_is_waiting() -> None:
    spec = ManualWaitSpec(**_base(deadline_at=int(time.time()) + 60))
    result = _run(spec)
    assert result.status == "waiting"
    assert result.detail == "manual_wait"


def test_command_probe_attaches_and_closes_windows_job_before_semaphore_release(
    monkeypatch,
) -> None:
    events: list[tuple[str, int | None]] = []

    class _FakeJob:
        def close(self) -> None:
            events.append(("job_close", None))

    class _TrackingSemaphore:
        def __init__(self) -> None:
            self._inner = threading.Semaphore(1)

        def __enter__(self) -> None:
            self._inner.acquire()
            events.append(("sem_enter", None))

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            del exc_type, exc, tb
            events.append(("sem_exit", None))
            self._inner.release()

    def attach(pid: int) -> _FakeJob:
        events.append(("job_attach", pid))
        return _FakeJob()

    monkeypatch.setattr(wait_probe, "_attach_windows_job", attach)
    result = _run(
        CommandWaitSpec(**_base(argv=[_tool("true")])),
        semaphore=_TrackingSemaphore(),  # type: ignore[arg-type]
    )
    assert result.status == "ended"
    assert [name for name, _pid in events] == ["sem_enter", "job_attach", "job_close", "sem_exit"]
    assert isinstance(events[1][1], int) and events[1][1] > 0
