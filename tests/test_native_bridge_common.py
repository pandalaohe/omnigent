"""Tests for the shared native-bridge owner-pid marker + orphan prune."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.inner.native_attachments import attachment_cache_dir, materialize_attachment
from omnigent.native import native_bridge_common


def test_write_owner_pid_marker_records_current_pid(tmp_path: Path) -> None:
    """The marker names the process that prepared the dir (owner-pid invariant)."""
    native_bridge_common.write_owner_pid_marker(tmp_path)
    marker = tmp_path / native_bridge_common.OWNER_PID_FILENAME
    assert marker.read_text(encoding="utf-8").strip() == str(os.getpid())


def test_write_owner_pid_marker_swallows_missing_dir(tmp_path: Path) -> None:
    """A best-effort write into a missing dir never raises (crash-time safety)."""
    # No exception even though the target dir does not exist.
    native_bridge_common.write_owner_pid_marker(tmp_path / "does-not-exist")


def test_prune_removes_dead_keeps_live_and_unmarked(tmp_path: Path) -> None:
    """Only provably-dead-owner dirs are pruned; live + unmarked survive."""
    root = tmp_path / "bridge-root"
    root.mkdir()

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    dead_dir = root / "deadowner"
    dead_dir.mkdir()
    (dead_dir / native_bridge_common.OWNER_PID_FILENAME).write_text(
        str(dead.pid), encoding="utf-8"
    )

    live_dir = root / "liveowner"
    live_dir.mkdir()
    (live_dir / native_bridge_common.OWNER_PID_FILENAME).write_text(
        str(os.getpid()), encoding="utf-8"
    )

    unmarked_dir = root / "unmarked"
    unmarked_dir.mkdir()

    attachment = {
        "type": "input_file",
        "filename": "bundle.zip",
        "file_data": "data:application/zip;base64,UEsDBA==",
    }
    for bridge_dir in (dead_dir, live_dir, unmarked_dir):
        assert materialize_attachment(attachment, bridge_dir) is not None

    pruned = native_bridge_common.prune_orphaned_dirs(root)

    assert pruned == 1
    assert not dead_dir.exists()
    assert live_dir.exists()
    assert unmarked_dir.exists()
    # The cache outlives the runner: a resumed transcript still reads it.
    assert attachment_cache_dir(dead_dir).exists()
    assert attachment_cache_dir(live_dir).exists()
    assert attachment_cache_dir(unmarked_dir).exists()


def _write_file(
    directory: Path,
    *,
    expired: bool,
    retention_seconds: int = native_bridge_common.ATTACHMENT_CACHE_RETENTION_SECONDS,
) -> Path:
    """Write one file in *directory*, backdated past *retention_seconds* when *expired*."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "bundle.zip"
    path.write_bytes(b"PK")
    if expired:
        old = time.time() - retention_seconds - 60
        os.utime(path, (old, old))
    return path


def test_orphan_sweep_leaves_linked_directory_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridges"
    root.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    (target / native_bridge_common.OWNER_PID_FILENAME).write_text("999999", encoding="utf-8")
    runtime_file = target / "server.json"
    runtime_file.write_text("{}", encoding="utf-8")
    link = root / "linked"
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    assert (
        native_bridge_common.prune_orphaned_dirs(
            root,
            should_prune=lambda _: False,
            on_keep=lambda bridge: (bridge / runtime_file.name).unlink(),
        )
        == 0
    )
    assert runtime_file.exists()
    assert link.is_symlink()


def test_prune_expired_attachment_caches_removes_only_expired_attachment_dirs(
    tmp_path: Path,
) -> None:
    """Expired bridge and session dirs go; fresh, other and symlinked ones stay."""
    attachments = tmp_path / "attachments"
    expired = attachments / ("a" * 32)
    fresh = attachments / ("b" * 32)
    session_dir = attachments / ("s-" + "c" * 32)
    fresh_session_dir = attachments / ("s-" + "f" * 32)
    other = attachments / "not-a-cache"
    _write_file(expired, expired=True)
    _write_file(fresh, expired=False)
    _write_file(session_dir / "file_1", expired=True)
    _write_file(fresh_session_dir / "file_1", expired=False)
    _write_file(other, expired=True)
    target_file = _write_file(tmp_path / "elsewhere", expired=True)
    link = attachments / ("d" * 32)
    link.symlink_to(target_file.parent, target_is_directory=True)

    removed = native_bridge_common.prune_expired_attachment_caches(attachments)

    assert removed == 2
    assert not expired.exists()
    assert not session_dir.exists()
    assert fresh.exists()
    assert fresh_session_dir.exists()
    assert other.exists()
    assert link.is_symlink()
    assert target_file.exists()


def test_prune_expired_attachment_caches_skips_a_dir_being_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired dir is kept while materialize_attachment holds its lock."""
    from omnigent.inner import native_attachments

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    bridge_dir = tmp_path / "bridge"
    busy = attachment_cache_dir(bridge_dir)
    expired_file = _write_file(busy, expired=True)
    real_into_cache = native_attachments._materialize_into_cache
    swept_mid_write: list[int] = []

    def _sweep_then_place(attachments_dir: Path, filename: str, raw_bytes: bytes) -> Path | None:
        swept_mid_write.append(
            native_bridge_common.prune_expired_attachment_caches(attachments_dir.parent)
        )
        return real_into_cache(attachments_dir, filename, raw_bytes)

    monkeypatch.setattr(native_attachments, "_materialize_into_cache", _sweep_then_place)
    placed = materialize_attachment(
        {
            "type": "input_file",
            "filename": "fresh.zip",
            "file_data": "data:application/zip;base64,UEsDBA==",
        },
        bridge_dir,
    )

    assert swept_mid_write == [0]
    assert placed is not None and placed.exists()
    assert expired_file.exists()


def test_prune_expired_attachment_caches_missing_dir_returns_zero(tmp_path: Path) -> None:
    """A never-created attachments dir is a no-op, not an error."""
    assert native_bridge_common.prune_expired_attachment_caches(tmp_path / "never-created") == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_reap_sweeps_expired_attachment_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """The automatic sweep expires attachments only with the host's opt-in."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", list)
    if enabled:
        (tmp_path / "config.yaml").write_text("host:\n  native_history_cleanup: true\n")
    cache = tmp_path / "data" / "attachments" / ("e" * 32)
    _write_file(cache, expired=True)

    assert native_bridge_common.reap_orphaned_native_bridge_dirs() == int(enabled)
    assert cache.exists() is not enabled


def test_prune_ignores_non_dir_entries_and_bad_markers(tmp_path: Path) -> None:
    """A stray file and an unparseable marker are left untouched (conservative)."""
    root = tmp_path / "bridge-root"
    root.mkdir()
    (root / "stray-file").write_text("not a dir", encoding="utf-8")
    bad = root / "badmarker"
    bad.mkdir()
    (bad / native_bridge_common.OWNER_PID_FILENAME).write_text("not-an-int", encoding="utf-8")

    assert native_bridge_common.prune_orphaned_dirs(root) == 0
    assert (root / "stray-file").exists()
    assert bad.exists()


def test_prune_missing_root_returns_zero(tmp_path: Path) -> None:
    """A never-created bridge root is a no-op, not an error."""
    assert native_bridge_common.prune_orphaned_dirs(tmp_path / "never-created") == 0


def test_prune_retains_entry_when_eligibility_check_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing retention check keeps that dir and does not stop the sweep."""
    root = tmp_path / "bridge-root"
    failing_dir = root / "failing"
    eligible_dir = root / "eligible"
    for bridge_dir in (failing_dir, eligible_dir):
        bridge_dir.mkdir(parents=True)
        (bridge_dir / native_bridge_common.OWNER_PID_FILENAME).write_text(
            "999999", encoding="utf-8"
        )
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    def _should_prune(bridge_dir: Path) -> bool:
        if bridge_dir == failing_dir:
            raise OSError("unreadable activity timestamp")
        return True

    assert native_bridge_common.prune_orphaned_dirs(root, should_prune=_should_prune) == 1
    assert failing_dir.exists()
    assert not eligible_dir.exists()


def test_prune_retains_entry_reclaimed_during_eligibility_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement runner refreshing owner.pid wins over an in-flight sweep."""
    root = tmp_path / "bridge-root"
    bridge_dir = root / "reclaimed"
    bridge_dir.mkdir(parents=True)
    marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    marker.write_text("999999", encoding="utf-8")
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    def _reclaim(_bridge_dir: Path) -> bool:
        marker.write_text(str(os.getpid()), encoding="utf-8")
        return True

    assert native_bridge_common.prune_orphaned_dirs(root, should_prune=_reclaim) == 0
    assert bridge_dir.exists()


def test_orphan_retention_expired_uses_newest_nested_file(tmp_path: Path) -> None:
    """A recent nested file keeps the dir; aging it lets retention expire."""
    bridge_dir = tmp_path / "bridge-root" / "held"
    nested = bridge_dir / "nested"
    nested.mkdir(parents=True)
    marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    marker.write_text("999999", encoding="utf-8")
    recent = nested / "session.json"
    recent.write_text("fresh", encoding="utf-8")
    aged_at = time.time() - native_bridge_common.ORPHAN_RETENTION_SECONDS - 60
    os.utime(marker, (aged_at, aged_at))

    assert native_bridge_common.orphan_retention_expired(bridge_dir) is False

    os.utime(recent, (aged_at, aged_at))

    assert native_bridge_common.orphan_retention_expired(bridge_dir) is True


@pytest.mark.parametrize("age_days,expired", [(0, False), (29, False), (31, True)])
def test_empty_bridge_retention_uses_directory_age(
    tmp_path: Path, age_days: int, expired: bool
) -> None:
    """A newly prepared empty bridge survives; an empty bridge past 30 days expires."""
    bridge_dir = tmp_path / "empty"
    bridge_dir.mkdir()
    modified = time.time() - age_days * 24 * 60 * 60
    os.utime(bridge_dir, (modified, modified))
    assert native_bridge_common.orphan_retention_expired(bridge_dir) is expired


def test_attachment_caches_keep_70_day_retention_while_bridges_expire_at_30_days(
    tmp_path: Path,
) -> None:
    """40-day attachment caches stay (70 d rule) while 40-day bridges expire (30 d rule)."""
    assert native_bridge_common.ORPHAN_RETENTION_SECONDS == 30 * 24 * 60 * 60
    assert native_bridge_common.ATTACHMENT_CACHE_RETENTION_SECONDS == 70 * 24 * 60 * 60

    forty_days_ago = time.time() - 40 * 24 * 60 * 60
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    marker = bridge / native_bridge_common.OWNER_PID_FILENAME
    marker.write_text("999999", encoding="utf-8")
    os.utime(marker, (forty_days_ago, forty_days_ago))
    assert native_bridge_common.orphan_retention_expired(bridge) is True

    attachments = tmp_path / "attachments"
    cache_40d = attachments / ("1" * 32)
    cache_40d.mkdir(parents=True)
    f40 = cache_40d / "img.png"
    f40.write_bytes(b"png")
    os.utime(f40, (forty_days_ago, forty_days_ago))

    cache_71d = attachments / ("2" * 32)
    _write_file(cache_71d, expired=True)

    outside = tmp_path / "outside-target"
    outside.mkdir()
    outside_file = outside / "keep.txt"
    outside_file.write_text("keep", encoding="utf-8")
    os.utime(outside_file, (time.time() - 90 * 24 * 60 * 60,) * 2)
    symlink_child = attachments / ("3" * 32)
    symlink_child.symlink_to(outside, target_is_directory=True)

    removed = native_bridge_common.prune_expired_attachment_caches(attachments)
    assert removed == 1
    assert cache_40d.exists()
    assert not cache_71d.exists()
    assert symlink_child.is_symlink() and outside_file.exists()


def test_prune_unmarked_dirs_follow_the_retention_policy(tmp_path: Path) -> None:
    """Without a marker the retention policy alone decides; bad markers stay put."""
    root = tmp_path / "bridge-root"
    accepted = root / "accepted"
    rejected = root / "rejected"
    bad = root / "badmarker"
    for bridge_dir in (accepted, rejected, bad):
        bridge_dir.mkdir(parents=True)
    (bad / native_bridge_common.OWNER_PID_FILENAME).write_text("not-an-int", encoding="utf-8")
    seen: list[str] = []

    def _should_prune(bridge_dir: Path) -> bool:
        seen.append(bridge_dir.name)
        return bridge_dir == accepted

    assert native_bridge_common.prune_orphaned_dirs(root, should_prune=_should_prune) == 1
    assert sorted(seen) == ["accepted", "rejected"]
    assert not accepted.exists()
    assert rejected.exists()
    assert bad.exists()


def test_prune_retains_unmarked_entry_adopted_during_eligibility_check(tmp_path: Path) -> None:
    """A runner writing owner.pid while the retention check runs keeps the dir."""
    root = tmp_path / "bridge-root"
    bridge_dir = root / "adopted"
    bridge_dir.mkdir(parents=True)

    def _adopt(_bridge_dir: Path) -> bool:
        native_bridge_common.write_owner_pid_marker(bridge_dir)
        return True

    assert native_bridge_common.prune_orphaned_dirs(root, should_prune=_adopt) == 0
    assert bridge_dir.exists()
    assert (bridge_dir / native_bridge_common.OWNER_PID_FILENAME).exists()


def test_reap_invokes_prune_for_every_native_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dynamic sweep calls each native agent's module-level prune once."""
    agents = (
        SimpleNamespace(key="claude"),
        SimpleNamespace(key="codex"),
        SimpleNamespace(key="antigravity"),
        SimpleNamespace(key="opencode"),
    )
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    called: list[str] = []

    def _recorder(key: str, count: int):
        def _prune() -> int:
            called.append(key)
            return count

        return _prune

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs",
        _recorder("claude", 1),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.prune_orphaned_bridge_dirs", _recorder("codex", 2)
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.bridge.prune_orphaned_bridge_dirs",
        _recorder("antigravity", 3),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.opencode_native.bridge.prune_orphaned_bridge_dirs",
        _recorder("opencode", 4),
    )

    total = native_bridge_common.reap_orphaned_native_bridge_dirs(expire_history=True)

    assert set(called) == {"claude", "codex", "antigravity", "opencode"}
    assert total == 1 + 2 + 3 + 4


def test_reap_skips_agents_without_a_prune_and_bad_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agents whose module lacks a prune (or does not import) are skipped."""
    agents = (
        SimpleNamespace(key="pi"),  # module exists, no prune_orphaned_bridge_dirs
        SimpleNamespace(key="not_a_real_harness"),  # import fails
        SimpleNamespace(key="claude"),  # the one real pruner
    )
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    called: list[str] = []

    def _claude_prune() -> int:
        called.append("claude")
        return 5

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs", _claude_prune
    )

    total = native_bridge_common.reap_orphaned_native_bridge_dirs(expire_history=True)

    assert called == ["claude"]
    assert total == 5


def test_reap_isolates_a_failing_pruner(monkeypatch: pytest.MonkeyPatch) -> None:
    """One harness's prune raising must not abort the sweep of the others."""
    agents = (SimpleNamespace(key="codex"), SimpleNamespace(key="claude"))
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    def _boom() -> int:
        raise RuntimeError("boom")

    def _ok() -> int:
        return 7

    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge.prune_orphaned_bridge_dirs", _boom)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs", _ok)

    # codex raises but is swallowed; claude still runs and its count is returned.
    assert native_bridge_common.reap_orphaned_native_bridge_dirs(expire_history=True) == 7


def test_reap_isolates_a_module_that_raises_on_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bridge module raising a non-ImportError at import time is skipped,
    never propagated — a broken transitive import must not crash startup."""
    agents = (SimpleNamespace(key="broken"), SimpleNamespace(key="claude"))
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    real_import = native_bridge_common.importlib.import_module

    def _fake_import(name: str, *args: object, **kwargs: object):
        if name == "omnigent.broken_native_bridge":
            raise RuntimeError("boom at import time")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(native_bridge_common.importlib, "import_module", _fake_import)

    called: list[str] = []

    def _claude_prune() -> int:
        called.append("claude")
        return 3

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs", _claude_prune
    )

    # The broken module's import RuntimeError is swallowed; claude still runs.
    assert native_bridge_common.reap_orphaned_native_bridge_dirs(expire_history=True) == 3
    assert called == ["claude"]


def test_reap_logs_an_unavailable_harness_below_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A harness whose bridge cannot import is unavailable, not a session error.

    Several bridges import ``sqlite3`` at module scope, so an interpreter built
    without ``_sqlite3`` cannot import them at all. Skipping them is the sweep's
    documented behaviour, and reporting a documented skip at ERROR made
    maintenance housekeeping read as a mid-session failure.
    """
    agents = (SimpleNamespace(key="unavailable"), SimpleNamespace(key="claude"))
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    real_import = native_bridge_common.importlib.import_module

    def _fake_import(name: str, *args: object, **kwargs: object):
        if name == "omnigent.harnesses.unavailable_native.bridge":
            raise ModuleNotFoundError("No module named '_sqlite3'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(native_bridge_common.importlib, "import_module", _fake_import)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs", lambda: 3
    )

    with caplog.at_level(logging.DEBUG, logger=native_bridge_common.__name__):
        assert native_bridge_common.reap_orphaned_native_bridge_dirs(expire_history=True) == 3

    records = [r for r in caplog.records if "unavailable_native" in r.getMessage()]
    assert records, "the skipped harness must still be reported"
    assert [r.levelno for r in records] == [logging.WARNING]


def test_reap_still_errors_on_a_module_that_raises_on_import(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A bridge that imports and then raises is a defect, and keeps its ERROR."""
    agents = (SimpleNamespace(key="broken"),)
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    real_import = native_bridge_common.importlib.import_module

    def _fake_import(name: str, *args: object, **kwargs: object):
        if name == "omnigent.harnesses.broken_native.bridge":
            raise RuntimeError("boom at import time")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(native_bridge_common.importlib, "import_module", _fake_import)

    with caplog.at_level(logging.DEBUG, logger=native_bridge_common.__name__):
        assert native_bridge_common.reap_orphaned_native_bridge_dirs(expire_history=True) == 0

    records = [r for r in caplog.records if "broken_native" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.ERROR]


_NATIVE_BRIDGE_HARNESSES = pytest.mark.parametrize(
    ("harness", "dirname"),
    [
        ("antigravity_native", "antigravity-native"),
        ("codex_native", "codex-native"),
        ("opencode_native", "opencode-native"),
        ("pi_native", "pi-native"),
    ],
)


def _run_python(
    code: str, *, cwd: Path | None, data_dir: str | None, home: Path | None = None
) -> str:
    """Run *code* in a fresh interpreter with *cwd* and ``OMNIGENT_DATA_DIR``.

    :param code: Python source passed to ``-c``.
    :param cwd: Working directory of the child, or ``None`` to inherit it.
    :param data_dir: ``OMNIGENT_DATA_DIR`` for the child, or ``None`` to unset it.
    :param home: Home directory for the child, or ``None`` to inherit it.
    :returns: The child's stripped stdout.
    """
    repo_root = Path(__file__).resolve().parents[1]
    pythonpath = os.pathsep.join(filter(None, [str(repo_root), os.environ.get("PYTHONPATH")]))
    env = {**os.environ, "PYTHONPATH": pythonpath}
    env.pop("OMNIGENT_DATA_DIR", None)
    if data_dir is not None:
        env["OMNIGENT_DATA_DIR"] = data_dir
    if home is not None:
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def _bridge_root_code(harness: str) -> str:
    """Return child code that prints *harness*'s import-time bridge root."""
    return f"from omnigent.harnesses.{harness} import bridge; print(bridge._BRIDGE_ROOT)"


@_NATIVE_BRIDGE_HARNESSES
def test_bridge_root_follows_the_configured_data_dir(
    tmp_path: Path, harness: str, dirname: str
) -> None:
    """Two instances with their own data dir never share, or sweep, one bridge root."""
    root = _run_python(_bridge_root_code(harness), cwd=None, data_dir=str(tmp_path))

    assert Path(root).is_absolute()
    assert Path(root) == tmp_path / dirname


@_NATIVE_BRIDGE_HARNESSES
def test_bridge_root_defaults_to_the_home_omnigent_dir(
    tmp_path: Path, harness: str, dirname: str
) -> None:
    """With no data dir override, a single instance keeps ``~/.omnigent/<harness>-native``."""
    home = tmp_path / "home"
    home.mkdir()

    root = _run_python(_bridge_root_code(harness), cwd=None, data_dir=None, home=home)

    assert Path(root) == home / ".omnigent" / dirname


@_NATIVE_BRIDGE_HARNESSES
def test_bridge_root_anchors_a_relative_data_dir_in_the_launch_directory(
    tmp_path: Path, harness: str, dirname: str
) -> None:
    """A relative data dir becomes absolute against the host's working directory."""
    launch_dir = tmp_path / "launch"
    launch_dir.mkdir()

    root = _run_python(_bridge_root_code(harness), cwd=launch_dir, data_dir="state")

    # The child's cwd is the real path, so compare against the resolved launch dir.
    assert Path(root).is_absolute()
    assert Path(root) == launch_dir.resolve() / "state" / dirname


@_NATIVE_BRIDGE_HARNESSES
def test_relay_in_another_workspace_accepts_the_runner_bridge_dir(
    tmp_path: Path, harness: str, dirname: str
) -> None:
    """The pinned data dir lets a relay started in the workspace find the runner's bridge."""
    launch_dir = tmp_path / "launch"
    workspace = tmp_path / "workspace"
    launch_dir.mkdir()
    workspace.mkdir()

    runner_root, pinned_data_dir = _run_python(
        f"from omnigent.harnesses.{harness} import bridge\n"
        "from omnigent.native import native_bridge_common\n"
        "print(bridge._BRIDGE_ROOT)\n"
        "print(native_bridge_common.native_bridge_data_dir())",
        cwd=launch_dir,
        data_dir="state",
    ).splitlines()
    assert Path(pinned_data_dir) == launch_dir.resolve() / "state"

    # The relay runs in the session's workspace with only the pinned data dir.
    relay_root = _run_python(
        f"from pathlib import Path\n"
        f"from omnigent.harnesses.{harness} import bridge\n"
        "from omnigent.harnesses.claude_native import bridge as relay\n"
        f"relay._trusted_parent_for_bridge_dir(Path({str(Path(runner_root) / 'sess')!r}))\n"
        "print(bridge._BRIDGE_ROOT)",
        cwd=workspace,
        data_dir=pinned_data_dir,
    )

    assert Path(relay_root) == Path(runner_root) == launch_dir.resolve() / "state" / dirname
