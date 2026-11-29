"""Unit tests for the bounded, cached workspace file index."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from omnigent.workspace_file_index import (
    FileIndexCache,
    FileIndexEntry,
    _fallback_fuzzy_rank,
    _walk_local_fallback,
    build_files_index_payload,
    clear_file_index_cache,
    list_workspace_files_local,
    list_workspace_files_script,
    normalize_relative_path,
    parse_listed_files_payload,
    rank_indexed_paths,
)
from omnigent.workspace_fs import WorkspaceReader


def _make_sample_repo(root: Path) -> None:
    (root / ".gitignore").write_text("ignored_dir/\n*.log\n", encoding="utf-8")
    (root / "src" / "components").mkdir(parents=True)
    (root / "src" / "components" / "ChatFindBar.tsx").write_text("export {}\n", encoding="utf-8")
    (root / "src" / "App.tsx").write_text("export {}\n", encoding="utf-8")
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    (root / "ignored_dir").mkdir()
    (root / "ignored_dir" / "secret.txt").write_text("skip\n", encoding="utf-8")
    (root / "debug.log").write_text("skip\n", encoding="utf-8")


def test_normalize_relative_path_filters_unsafe_and_drive_paths() -> None:
    assert normalize_relative_path("./src/App.tsx", path_sep="/") == "src/App.tsx"
    assert normalize_relative_path("src\\components\\Bar.tsx", path_sep="\\") == (
        "src/components/Bar.tsx"
    )
    # On POSIX, literal backslashes (including leading) stay part of the filename.
    assert normalize_relative_path("src/a\\b.tsx", path_sep="/") == "src/a\\b.tsx"
    assert normalize_relative_path("\\leading.txt", path_sep="/") == "\\leading.txt"
    assert normalize_relative_path("/etc/passwd", path_sep="/") is None
    assert normalize_relative_path("C:/Windows/win.ini", path_sep="/") is None
    assert normalize_relative_path("C:relative.txt", path_sep="/") is None
    assert normalize_relative_path("C:\\Windows\\win.ini", path_sep="\\") is None
    assert normalize_relative_path("//server/share/file.txt", path_sep="/") is None
    assert normalize_relative_path("../escape.txt", path_sep="/") is None
    assert normalize_relative_path("a/../b.txt", path_sep="/") is None
    assert normalize_relative_path("bad\x00name.txt", path_sep="/") is None
    assert normalize_relative_path("", path_sep="/") is None


def test_list_workspace_files_local_respects_gitignore_and_bounds(tmp_path: Path) -> None:
    _make_sample_repo(tmp_path)

    entry = list_workspace_files_local(tmp_path)
    assert "src/components/ChatFindBar.tsx" in entry.paths
    assert "src/App.tsx" in entry.paths
    assert "README.md" in entry.paths
    assert ".github/workflows/ci.yml" in entry.paths
    assert "ignored_dir/secret.txt" not in entry.paths
    assert "debug.log" not in entry.paths
    assert entry.truncated is False
    assert entry.degraded is False

    capped = list_workspace_files_local(tmp_path, max_files=2)
    assert len(capped.paths) == 2
    assert capped.truncated is True


def test_list_workspace_files_script_runs_and_budgets_serialized_json(tmp_path: Path) -> None:
    _make_sample_repo(tmp_path)
    script = list_workspace_files_script(max_files=100)
    completed = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    entry = parse_listed_files_payload(completed.stdout)
    assert "src/components/ChatFindBar.tsx" in entry.paths
    assert "ignored_dir/secret.txt" not in entry.paths
    assert entry.truncated is False

    # Tight serialized JSON char budget still prints valid, parseable JSON with truncated=True.
    tight_script = list_workspace_files_script(max_files=50_000, max_json_chars=180)
    tight_run = subprocess.run(
        [sys.executable, "-I", "-c", tight_script],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert len(tight_run.stdout) < 400
    tight_entry = parse_listed_files_payload(tight_run.stdout)
    assert tight_entry.truncated is True
    assert len(tight_entry.paths) < len(entry.paths)


def test_parse_listed_files_payload_rejects_malformed_inputs() -> None:
    with pytest.raises(ValueError):
        parse_listed_files_payload("[]")
    with pytest.raises(ValueError):
        parse_listed_files_payload(
            json.dumps({"paths": "not-a-list", "truncated": False, "source": "rg"})
        )
    with pytest.raises(ValueError):
        parse_listed_files_payload(
            json.dumps({"paths": [123], "truncated": False, "source": "rg"})
        )
    with pytest.raises(ValueError):
        parse_listed_files_payload(json.dumps({"paths": [], "truncated": "false", "source": "rg"}))
    with pytest.raises(ValueError):
        parse_listed_files_payload(
            json.dumps({"paths": [], "truncated": False, "source": "bogus"})
        )
    with pytest.raises(ValueError):
        parse_listed_files_payload(json.dumps({"paths": [], "truncated": False, "source": "rg"}))
    with pytest.raises(ValueError):
        parse_listed_files_payload(
            json.dumps({"paths": [], "truncated": False, "source": "rg", "degraded": "no"})
        )


def test_git_fallback_excludes_deleted_tracked_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When rg is missing, git ls-files skips tracked files deleted from the working tree."""
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(tmp_path), check=True)
    (tmp_path / "keep.txt").write_text("alive\n", encoding="utf-8")
    (tmp_path / "gone.txt").write_text("to delete\n", encoding="utf-8")
    subprocess.run(["git", "add", "keep.txt", "gone.txt"], cwd=str(tmp_path), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(tmp_path), check=True)
    (tmp_path / "gone.txt").unlink()

    import omnigent.workspace_file_index as wfi

    real_run = wfi._run_local_bounded_nul

    def _no_rg(root, args, **kwargs):
        if args and args[0] == "rg":
            return None, False, False
        return real_run(root, args, **kwargs)

    monkeypatch.setattr(wfi, "_run_local_bounded_nul", _no_rg)
    entry = list_workspace_files_local(tmp_path)
    assert entry.source == "git"
    assert "keep.txt" in entry.paths
    assert "gone.txt" not in entry.paths


def test_walk_fallback_respects_gitignore_non_bypass_and_visit_budget(tmp_path: Path) -> None:
    _make_sample_repo(tmp_path)
    # Root contains .gitignore: walk fallback refuses to leak ignored files and flags degraded.
    paths, truncated, degraded = _walk_local_fallback(
        tmp_path, deadline=time.monotonic() + 10.0, max_files=100, max_walk_entries=1000
    )
    assert paths == []
    assert truncated is True
    assert degraded is True

    # Nested .gitignore skips only that folder while keeping visible sibling directories.
    mixed = tmp_path / "mixed"
    (mixed / "a_ignored").mkdir(parents=True)
    (mixed / "a_ignored" / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (mixed / "a_ignored" / "hidden.tmp").write_text("skip\n", encoding="utf-8")
    (mixed / "b_visible").mkdir(parents=True)
    (mixed / "b_visible" / "keep.txt").write_text("ok\n", encoding="utf-8")
    mixed_paths, mixed_trunc, mixed_degraded = _walk_local_fallback(
        mixed, deadline=time.monotonic() + 10.0, max_files=100, max_walk_entries=1000
    )
    assert mixed_paths == ["b_visible/keep.txt"]
    assert mixed_trunc is True
    assert mixed_degraded is True

    # Without .gitignore, visit budget bounds wide empty-dir trees cleanly.
    plain = tmp_path / "plain"
    plain.mkdir()
    for i in range(10):
        (plain / f"empty_{i}").mkdir()
    (plain / "hello.txt").write_text("ok\n", encoding="utf-8")
    bounded_paths, bounded_trunc, bounded_degraded = _walk_local_fallback(
        plain, deadline=time.monotonic() + 10.0, max_files=100, max_walk_entries=3
    )
    assert bounded_trunc is True
    assert bounded_degraded is False
    assert len(bounded_paths) <= 3


def test_file_index_cache_ttl_lru_and_single_flight_sync_and_async() -> None:
    cache = FileIndexCache(ttl_s=60.0, max_entries=2)
    calls = 0

    def build(name: str) -> FileIndexEntry:
        nonlocal calls
        calls += 1
        return FileIndexEntry(
            paths=(f"{name}.ts",),
            truncated=False,
            source="rg",
            created_at=time.monotonic(),
        )

    first = cache.get_or_build("k1", lambda: build("a"))
    second = cache.get_or_build("k1", lambda: build("b"))
    assert first is second
    assert calls == 1

    refreshed = cache.get_or_build("k1", lambda: build("c"), refresh=True)
    assert refreshed.paths == ("c.ts",)
    assert calls == 2

    # Concurrent sync refresh callers coalesce onto one in-flight scan.
    sync_started = threading.Event()
    sync_release = threading.Event()
    sync_calls = 0

    def slow_sync_build() -> FileIndexEntry:
        nonlocal sync_calls
        sync_calls += 1
        sync_started.set()
        sync_release.wait(timeout=5.0)
        return FileIndexEntry(
            paths=("sync.ts",), truncated=False, source="rg", created_at=time.monotonic()
        )

    results: list[FileIndexEntry] = []
    t1 = threading.Thread(
        target=lambda: results.append(cache.get_or_build("k-sync", slow_sync_build, refresh=True))
    )
    t2 = threading.Thread(
        target=lambda: results.append(cache.get_or_build("k-sync", slow_sync_build, refresh=True))
    )
    t1.start()
    assert sync_started.wait(timeout=5.0)
    t2.start()
    time.sleep(0.05)
    sync_release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert sync_calls == 1
    assert len(results) == 2
    assert results[0] is results[1]

    # Put never overwrites a fresher snapshot with a stale one.
    now = time.monotonic()
    fresh = FileIndexEntry(paths=("fresh.ts",), truncated=False, source="rg", created_at=now + 10)
    stale = FileIndexEntry(paths=("stale.ts",), truncated=False, source="rg", created_at=now)
    cache.put("k-fresh", fresh)
    assert cache.put("k-fresh", stale) is fresh

    # LRU eviction past max_entries=2 + TTL expiration.
    cache.clear()
    cache.put(
        "k1", FileIndexEntry(paths=("1.ts",), truncated=False, source="rg", created_at=100.0)
    )
    cache.put(
        "k2", FileIndexEntry(paths=("2.ts",), truncated=False, source="rg", created_at=100.0)
    )
    cache.put(
        "k3", FileIndexEntry(paths=("3.ts",), truncated=False, source="rg", created_at=100.0)
    )
    assert cache.get("k1", now=101.0) is None
    assert cache.get("k2", now=101.0) is not None
    assert cache.get("k3", now=101.0) is not None
    assert cache.get("k2", now=200.0) is None

    # Concurrent async callers (including refresh=True) coalesce onto one build.
    async_calls = 0

    async def run_async() -> None:
        nonlocal async_calls

        async def slow_build() -> FileIndexEntry:
            nonlocal async_calls
            async_calls += 1
            await asyncio.sleep(0.03)
            return FileIndexEntry(
                paths=("async.ts",),
                truncated=False,
                source="rg",
                created_at=time.monotonic(),
            )

        a, b, c = await asyncio.gather(
            cache.get_or_build_async("k-async", slow_build, refresh=True),
            cache.get_or_build_async("k-async", slow_build, refresh=True),
            cache.get_or_build_async("k-async", slow_build),
        )
        assert a is b is c

        # Canceling the first caller must not cancel a concurrent waiter or drop the cache.
        started = asyncio.Event()
        release = asyncio.Event()

        async def cancel_safe_build() -> FileIndexEntry:
            started.set()
            await release.wait()
            return FileIndexEntry(
                paths=("survived.ts",),
                truncated=False,
                source="rg",
                created_at=time.monotonic(),
            )

        leader = asyncio.create_task(cache.get_or_build_async("k-cancel", cancel_safe_build))
        await started.wait()
        waiter = asyncio.create_task(cache.get_or_build_async("k-cancel", cancel_safe_build))
        await asyncio.sleep(0)
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        release.set()
        survived = await waiter
        assert survived.paths == ("survived.ts",)
        assert cache.get("k-cancel") is survived

    asyncio.run(run_async())
    assert async_calls == 1


def test_rank_indexed_paths_fuzzy_and_fallback() -> None:
    paths = [
        "README.md",
        "web/src/components/chat/ChatFindBar.tsx",
        "web/src/shell/AppShell.tsx",
        "web/src/shell/WorkspaceFileFinder.tsx",
    ]

    listed, has_more = rank_indexed_paths(paths, None, 2)
    assert [row["path"] for row in listed] == [
        "README.md",
        "web/src/components/chat/ChatFindBar.tsx",
    ]
    assert has_more is True

    ranked, _ = rank_indexed_paths(paths, "cfbar", 10, cache_key="test-fuzzy")
    assert ranked
    assert ranked[0]["path"] == "web/src/components/chat/ChatFindBar.tsx"
    assert isinstance(ranked[0]["matched_indices"], list)

    fallback, _ = _fallback_fuzzy_rank(paths, "shell wff", 10)
    assert fallback
    assert fallback[0]["path"] == "web/src/shell/WorkspaceFileFinder.tsx"


def test_build_files_index_payload_and_workspace_reader(tmp_path: Path) -> None:
    clear_file_index_cache()
    _make_sample_repo(tmp_path)
    reader = WorkspaceReader(tmp_path)

    full = reader.files_index(limit=100)
    assert full["object"] == "list"
    paths = [row["path"] for row in full["data"]]  # type: ignore[index]
    assert "src/components/ChatFindBar.tsx" in paths
    assert "ignored_dir/secret.txt" not in paths
    assert full["total"] == len(paths)
    assert full["truncated"] is False
    assert full["degraded"] is False

    filtered = reader.files_index(query="findbar", limit=10)
    assert filtered["data"]
    assert filtered["data"][0]["path"] == "src/components/ChatFindBar.tsx"  # type: ignore[index]

    entry = FileIndexEntry(
        paths=("a.ts", "b.ts"), truncated=True, source="walk", created_at=1.0, degraded=True
    )
    payload = build_files_index_payload(entry, limit=1)
    assert payload["total"] == 2
    assert payload["has_more"] is True
    assert payload["truncated"] is True
    assert payload["degraded"] is True
    assert payload["source"] == "walk"
