"""Locking and concurrency tests for the native Codex process registry."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from omnigent.harnesses.codex_native import process_registry as registry
from omnigent.native import owner_claim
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
    os.write(fd, f" {os.getpid()}\\n".encode("ascii"))
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(60)
finally:
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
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


def _seed_stale_and_live_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    include_live: bool = False,
) -> tuple[Path, list[str]]:
    reg_path = tmp_path / "registry.json"
    stale_lock = tmp_path / "stale.lock"
    live_locks: set[str] = set()
    if registry.IS_WINDOWS:
        monkeypatch.setattr(owner_claim, "_windows_boot_id", lambda: "boot-test", raising=False)
        owner_claim.write_owner_claim(tmp_path, filename="stale.lock.owner")
        marker = tmp_path / "stale.lock.owner"
        marker.write_text(
            marker.read_text(encoding="utf-8").replace(str(os.getpid()), "424242", 1),
            encoding="utf-8",
        )
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid in {111, 222})
    monkeypatch.setattr(
        registry,
        "_process_start_identity",
        lambda pid: "windows:123.5" if registry.IS_WINDOWS else f"linux:boot:{pid}",
    )
    monkeypatch.setattr(
        registry,
        "_owner_lock_held",
        lambda lock: lock in live_locks,
    )
    registry.register_codex_native_process(
        pid=111,
        pgid=111,
        session_tag="tag-stale",
        owner_lock_path=stale_lock,
        registry_path=reg_path,
    )
    if include_live:
        live_lock = tmp_path / "live.lock"
        live_locks.add(str(live_lock))
        registry.register_codex_native_process(
            pid=222,
            pgid=222,
            session_tag="tag-keep",
            owner_lock_path=live_lock,
            registry_path=reg_path,
        )
    return reg_path, [str(stale_lock)]


def test_reconcile_reaps_outside_registry_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconciliation collects under the lock and releases it before reaping processes."""
    reg_path, _ = _seed_stale_and_live_entries(tmp_path, monkeypatch)
    lock_free_during_reap: list[bool] = []

    def _reap_checking_lock(*_args: object, **_kwargs: object) -> bool:
        try:
            with registry._registry_lock(reg_path, deadline=time.monotonic() + 0.2):
                lock_free_during_reap.append(True)
        except TimeoutError:
            lock_free_during_reap.append(False)
        return True

    if registry.IS_WINDOWS:
        monkeypatch.setattr(registry, "_reap_windows_entry", _reap_checking_lock)
    else:
        monkeypatch.setattr(registry, "_process_matches_entry", lambda _entry: True)
        monkeypatch.setattr(registry, "_terminate_process_group", _reap_checking_lock)

    assert registry.reconcile_codex_native_process_registry(registry_path=reg_path) == 1
    assert lock_free_during_reap == [True]
    assert registry._read_registry(reg_path) == []


def test_reconcile_preserves_concurrent_register_during_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent registration and unregistration during reap survive the writeback merge."""
    reg_path, _ = _seed_stale_and_live_entries(tmp_path, monkeypatch, include_live=True)
    live_concurrent_lock = tmp_path / "concurrent.lock"
    concurrent_results: list[bool] = []

    def _reap_with_concurrent_writers(*_args: object, **_kwargs: object) -> bool:
        def _worker() -> None:
            ok = registry.register_codex_native_process(
                pid=333,
                pgid=333,
                session_tag="tag-concurrent",
                owner_lock_path=live_concurrent_lock,
                registry_path=reg_path,
                lock_deadline=time.monotonic() + 1.0,
            )
            registry.unregister_codex_native_process("tag-keep", registry_path=reg_path)
            concurrent_results.append(ok)

        thread = threading.Thread(target=_worker)
        thread.start()
        thread.join(timeout=2.0)
        assert not thread.is_alive(), "concurrent registry operation blocked on reconcile lock"
        return True

    if registry.IS_WINDOWS:
        monkeypatch.setattr(registry, "_reap_windows_entry", _reap_with_concurrent_writers)
    else:
        monkeypatch.setattr(registry, "_process_matches_entry", lambda _entry: True)
        monkeypatch.setattr(registry, "_terminate_process_group", _reap_with_concurrent_writers)

    assert registry.reconcile_codex_native_process_registry(registry_path=reg_path) == 1
    assert concurrent_results == [True]
    remaining = registry._read_registry(reg_path)
    assert remaining is not None
    assert [entry.session_tag for entry in remaining] == ["tag-concurrent"]


@_HANG_GUARD
@pytest.mark.parametrize("operation", ["register", "reconcile", "unregister"])
def test_registry_operations_bound_wait_and_warn_with_holder_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
) -> None:
    """Registry operations hit the bound on a stalled holder, warn with path + pid, and return."""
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
        assert str(holder_pid) in warnings[0]
        remaining = registry._read_registry(reg_path)
        assert remaining is not None
        assert [entry.session_tag for entry in remaining] == ["existing-tag"]
    finally:
        _stop_lock_holder(holder, holder_pid)


@_HANG_GUARD
@pytest.mark.skipif(not registry.IS_WINDOWS, reason="exercises Windows msvcrt lock contention")
def test_windows_msvcrt_lock_holder_respects_bound_and_logs_holder_pid(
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
        assert str(holder_pid) in warnings[0]
    finally:
        _stop_lock_holder(holder, holder_pid)


_POSIX_FLOCK_HOLDER_SCRIPT = """
import fcntl, os, pathlib, sys, time

lock_path = pathlib.Path(sys.argv[1])
ready_path = pathlib.Path(sys.argv[2])
lock_path.parent.mkdir(parents=True, exist_ok=True)
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, f" {os.getpid()}\\n".encode("ascii"))
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(60)
finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
"""


@_HANG_GUARD
@pytest.mark.posix_only
def test_posix_flock_holder_respects_bound_and_logs_holder_pid(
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
        assert str(holder_pid) in warnings[0]
        assert not reg_path.exists()
    finally:
        _stop_lock_holder(holder, holder_pid)


@_HANG_GUARD
def test_concurrent_reconcile_skips_second_sweeper_and_reaps_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent reconcilers take the sweep lock non-blocking so one stale entry reaps once."""
    reg_path, _ = _seed_stale_and_live_entries(tmp_path, monkeypatch)
    reap_entered = threading.Event()
    allow_reap_finish = threading.Event()
    reap_calls: list[str] = []
    first_result: list[int] = []
    second_result: list[int] = []

    def _blocking_reap(
        entry: registry.CodexNativeProcessEntry, *_args: object, **_k: object
    ) -> bool:
        reap_calls.append(entry.session_tag)
        reap_entered.set()
        assert allow_reap_finish.wait(timeout=5.0)
        return True

    if registry.IS_WINDOWS:
        monkeypatch.setattr(registry, "_reap_windows_entry", _blocking_reap)
    else:
        monkeypatch.setattr(registry, "_process_matches_entry", lambda _entry: True)
        monkeypatch.setattr(registry, "_terminate_process_group", _blocking_reap)

    def _first() -> None:
        first_result.append(
            registry.reconcile_codex_native_process_registry(registry_path=reg_path)
        )

    def _second() -> None:
        second_result.append(
            registry.reconcile_codex_native_process_registry(registry_path=reg_path)
        )

    t1 = threading.Thread(target=_first)
    t2 = threading.Thread(target=_second)
    t1.start()
    try:
        assert reap_entered.wait(timeout=5.0)
        t2_started = time.monotonic()
        t2.start()
        t2.join(timeout=1.5)
        assert not t2.is_alive(), "concurrent reconciler waited instead of skipping on sweep lock"
        assert time.monotonic() - t2_started < 1.0
        assert second_result == [0]
        assert reap_calls == ["tag-stale"]
    finally:
        allow_reap_finish.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

    assert not t1.is_alive()
    assert first_result == [1]
    assert reap_calls == ["tag-stale"]
    assert registry._read_registry(reg_path) == []


@_HANG_GUARD
def test_reconcile_writeback_timeout_propagates_when_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 3 writeback lock timeout propagates when raise_on_lock_timeout=True."""
    reg_path, _ = _seed_stale_and_live_entries(tmp_path, monkeypatch)
    lock_path = Path(f"{reg_path}.lock")
    holder_info: list[tuple[subprocess.Popen[str], int]] = []

    def _reap_while_holder_stalls(*_args: object, **_kwargs: object) -> bool:
        holder_info.append(_spawn_lock_holder(tmp_path, _REGISTRY_LOCK_HOLDER_SCRIPT, reg_path))
        return True

    if registry.IS_WINDOWS:
        monkeypatch.setattr(registry, "_reap_windows_entry", _reap_while_holder_stalls)
    else:
        monkeypatch.setattr(registry, "_process_matches_entry", lambda _entry: True)
        monkeypatch.setattr(registry, "_terminate_process_group", _reap_while_holder_stalls)

    monkeypatch.setattr(registry, "_REGISTRY_LOCK_TIMEOUT_S", 0.2, raising=False)
    try:
        with pytest.raises(TimeoutError) as exc_info:
            registry.reconcile_codex_native_process_registry(
                registry_path=reg_path,
                raise_on_lock_timeout=True,
            )
        assert str(lock_path) in str(exc_info.value)
        assert str(holder_info[0][1]) in str(exc_info.value)
    finally:
        for holder, holder_pid in holder_info:
            _stop_lock_holder(holder, holder_pid)
