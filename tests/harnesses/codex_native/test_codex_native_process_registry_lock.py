"""Locking tests for the native Codex process registry."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from omnigent.harnesses.codex_native import process_registry as registry
from tests._helpers.polling import poll_until

_HANG_GUARD = (
    pytest.mark.timeout(5, method="signal") if os.name == "posix" else pytest.mark.timeout(30)
)

_REPO_ROOT = str(Path(registry.__file__).resolve().parents[3])

_REGISTRY_LOCK_HOLDER_SCRIPT = """
import os, pathlib, sys, time
from omnigent.harnesses.codex_native import process_registry as registry

reg_path = pathlib.Path(sys.argv[1])
ready_path = pathlib.Path(sys.argv[2])
with registry._registry_lock(reg_path):
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(60)
"""

_MSVCRT_LOCK_HOLDER_SCRIPT = """
import msvcrt, os, pathlib, sys, time

lock_path = pathlib.Path(sys.argv[1])
ready_path = pathlib.Path(sys.argv[2])
lock_path.parent.mkdir(parents=True, exist_ok=True)
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(60)
finally:
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    os.close(fd)
"""

_POSIX_FLOCK_HOLDER_SCRIPT = """
import fcntl, os, pathlib, sys, time

lock_path = pathlib.Path(sys.argv[1])
ready_path = pathlib.Path(sys.argv[2])
lock_path.parent.mkdir(parents=True, exist_ok=True)
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(60)
finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
"""


def _spawn_lock_holder(
    tmp_path: Path,
    script: str,
    target_path: Path,
) -> tuple[subprocess.Popen[str], int]:
    ready_path = tmp_path / "holder-ready"
    env = {**os.environ, "PYTHONPATH": _REPO_ROOT}
    holder = subprocess.Popen(
        [sys.executable, "-c", script, str(target_path), str(ready_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    poll_until(
        lambda: ready_path.exists() or holder.poll() is not None,
        timeout_s=10.0,
        interval_s=0.02,
    )
    if not ready_path.exists():
        _, stderr = holder.communicate(timeout=5.0)
        pytest.fail(f"lock holder exited early ({holder.returncode}): {stderr}")
    return holder, int(ready_path.read_text(encoding="utf-8").strip())


def _stop_lock_holder(holder: subprocess.Popen[str], holder_pid: int) -> None:
    try:
        proc = psutil.Process(holder_pid)
        proc.kill()
        proc.wait(timeout=5.0)
    except psutil.Error:
        pass
    if holder.poll() is None:
        holder.kill()
    holder.wait(timeout=5.0)


@_HANG_GUARD
@pytest.mark.parametrize(
    ("operation", "warning_op"),
    [
        ("register", "registration"),
        ("reconcile", "reconciliation"),
        ("unregister", "unregistration"),
    ],
)
def test_registry_operations_bound_wait_and_warn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
    warning_op: str,
) -> None:
    """Registry operations hit the bound on a stalled holder, warn with op + path, and return."""
    reg_path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=100,
        pgid=100,
        session_tag="existing-tag",
        owner_lock_path=tmp_path / "existing.lock",
        registry_path=reg_path,
    )
    lock_path = Path(f"{reg_path}.lock")
    holder, holder_pid = _spawn_lock_holder(tmp_path, _REGISTRY_LOCK_HOLDER_SCRIPT, reg_path)
    try:
        monkeypatch.setattr(registry, "_REGISTRY_LOCK_TIMEOUT_S", 0.2, raising=False)
        with caplog.at_level(logging.WARNING, logger=registry._logger.name):
            started = time.monotonic()
            if operation == "register":
                assert (
                    registry.register_codex_native_process(
                        pid=200,
                        pgid=200,
                        session_tag="new-tag",
                        owner_lock_path=tmp_path / "new.lock",
                        registry_path=reg_path,
                    )
                    is False
                )
            elif operation == "reconcile":
                assert (
                    registry.reconcile_codex_native_process_registry(registry_path=reg_path) == 0
                )
            else:
                registry.unregister_codex_native_process("existing-tag", registry_path=reg_path)
            elapsed = time.monotonic() - started

        assert elapsed < 1.5
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and str(lock_path) in record.getMessage()
        ]
        assert len(warnings) == 1
        assert warning_op in warnings[0]
        remaining = registry._read_registry(reg_path)
        assert remaining is not None
        assert [entry.session_tag for entry in remaining] == ["existing-tag"]
    finally:
        _stop_lock_holder(holder, holder_pid)


@_HANG_GUARD
def test_registry_lock_supplied_deadline_capped_by_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supplied deadline longer than _REGISTRY_LOCK_TIMEOUT_S never extends the wait."""
    reg_path = tmp_path / "registry.json"
    holder, holder_pid = _spawn_lock_holder(tmp_path, _REGISTRY_LOCK_HOLDER_SCRIPT, reg_path)
    try:
        monkeypatch.setattr(registry, "_REGISTRY_LOCK_TIMEOUT_S", 0.2, raising=False)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            registry.register_codex_native_process(
                pid=200,
                pgid=200,
                session_tag="new-tag",
                owner_lock_path=tmp_path / "new.lock",
                registry_path=reg_path,
                lock_deadline=time.monotonic() + 12.0,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
    finally:
        _stop_lock_holder(holder, holder_pid)


@_HANG_GUARD
@pytest.mark.skipif(not registry.IS_WINDOWS, reason="exercises Windows msvcrt lock contention")
def test_windows_msvcrt_lock_holder_respects_bound_and_logs_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Windows registry lock skips within bound when another process holds msvcrt byte 0."""
    reg_path = tmp_path / "registry.json"
    lock_path = Path(f"{reg_path}.lock")
    holder, holder_pid = _spawn_lock_holder(tmp_path, _MSVCRT_LOCK_HOLDER_SCRIPT, lock_path)
    try:
        monkeypatch.setattr(registry, "_REGISTRY_LOCK_TIMEOUT_S", 0.2, raising=False)
        with caplog.at_level(logging.WARNING, logger=registry._logger.name):
            started = time.monotonic()
            registered = registry.register_codex_native_process(
                pid=200,
                pgid=200,
                session_tag="new-tag",
                owner_lock_path=tmp_path / "new.lock",
                registry_path=reg_path,
            )
            elapsed = time.monotonic() - started
        assert registered is False
        assert elapsed < 1.5
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and str(lock_path) in record.getMessage()
        ]
        assert len(warnings) == 1
        assert "registration" in warnings[0]
    finally:
        _stop_lock_holder(holder, holder_pid)


@_HANG_GUARD
@pytest.mark.skipif(not registry.IS_WINDOWS, reason="exercises Windows FileLock oplock deadline")
def test_windows_oplock_attempt_honours_remaining_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oplock break in progress during Windows open never overruns _REGISTRY_LOCK_TIMEOUT_S."""
    from filelock import _windows as filelock_windows

    reg_path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_REGISTRY_LOCK_TIMEOUT_S", 0.15, raising=False)
    monkeypatch.setattr(
        filelock_windows,
        "_nt_open",
        lambda *_args, **_kwargs: (-1, filelock_windows._STATUS_OPLOCK_BREAK_IN_PROGRESS),
    )
    started = time.monotonic()
    registered = registry.register_codex_native_process(
        pid=200,
        pgid=200,
        session_tag="oplock-tag",
        owner_lock_path=tmp_path / "new.lock",
        registry_path=reg_path,
    )
    elapsed = time.monotonic() - started
    assert registered is False
    assert elapsed < 0.35


@_HANG_GUARD
@pytest.mark.posix_only
def test_posix_flock_holder_respects_bound_and_logs_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """POSIX registry lock bounds wait when another process holds fcntl.flock(LOCK_EX)."""
    reg_path = tmp_path / "registry.json"
    lock_path = Path(f"{reg_path}.lock")
    holder, holder_pid = _spawn_lock_holder(tmp_path, _POSIX_FLOCK_HOLDER_SCRIPT, lock_path)
    try:
        monkeypatch.setattr(registry, "_REGISTRY_LOCK_TIMEOUT_S", 0.2, raising=False)
        with caplog.at_level(logging.WARNING, logger=registry._logger.name):
            started = time.monotonic()
            registered = registry.register_codex_native_process(
                pid=200,
                pgid=200,
                session_tag="new-tag",
                owner_lock_path=tmp_path / "new.lock",
                registry_path=reg_path,
            )
            elapsed = time.monotonic() - started
        assert registered is False
        assert elapsed < 1.5
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING and str(lock_path) in record.getMessage()
        ]
        assert len(warnings) == 1
        assert "registration" in warnings[0]
        assert not reg_path.exists()
    finally:
        _stop_lock_holder(holder, holder_pid)
