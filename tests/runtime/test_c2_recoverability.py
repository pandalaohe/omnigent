"""Unit tests for mechanical C2 file-removal recoverability and execution binding."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from omnigent.runtime import c2_recoverability as runtime_c2
from omnigent.runtime.c2_recoverability import (
    C2ExecutionBinding,
    inspect_c2_recoverability,
    is_file_removal_approval,
    parse_file_removal_command,
    verify_c2_execution_binding,
)
from omnigent.server import c2_recoverability as server_c2


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Fixture Author",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture Author",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=env,
    )
    return proc.stdout.decode("utf-8").strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    return repo


def _current_umask() -> int:
    proc = subprocess.run(
        ["/bin/sh", "-c", "umask"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    )
    return int(proc.stdout.decode("ascii").strip(), 8)


def test_local_unpushed_commit_recovers_files_exec_and_symlink(tmp_path: Path) -> None:
    umask = _current_umask()
    expected_file = 0o666 & ~umask
    expected_exec = 0o777 & ~umask
    expected_dir = 0o777 & ~umask

    repo = _init_repo(tmp_path)
    target = repo / "bundle"
    target.mkdir()
    os.chmod(target, expected_dir)
    doc = target / "notes.txt"
    doc.write_text("sentinel-file-body-17\n", encoding="utf-8")
    os.chmod(doc, expected_file)
    script = target / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(script, expected_exec)
    link = target / "alias.txt"
    os.symlink("notes.txt", link)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial local commit without remote")

    report = inspect_c2_recoverability(
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf bundle",
    )
    assert report.verdict == "recoverable"
    assert report.evidence_categories == ("local_git_commit",)
    assert report.unverified_reasons == ()
    assert report.binding is not None
    serialized = json.dumps(report.to_public_summary(parent_approve_allowed=True))
    assert "sentinel-file-body-17" not in serialized
    assert "notes.txt" not in serialized

    shutil.rmtree(target)
    assert not target.exists()
    _git(repo, "checkout", "HEAD", "--", "bundle")
    assert doc.read_text(encoding="utf-8") == "sentinel-file-body-17\n"
    assert (os.lstat(doc).st_mode & 0o7777) == expected_file
    assert (os.lstat(script).st_mode & 0o7777) == expected_exec
    assert (os.lstat(target).st_mode & 0o7777) == expected_dir
    expected_gid = (
        os.lstat(repo).st_gid
        if sys.platform == "darwin" or sys.platform.startswith(("freebsd", "openbsd", "netbsd"))
        else os.getegid()
    )
    assert os.lstat(doc).st_gid == expected_gid
    assert os.lstat(script).st_gid == expected_gid
    assert os.lstat(target).st_gid == expected_gid
    assert os.readlink(link) == "notes.txt"


def test_verified_backup_and_disposable_output_without_name_guessing(tmp_path: Path) -> None:
    umask = _current_umask()
    expected_file = 0o666 & ~umask
    expected_dir = 0o777 & ~umask

    repo = tmp_path / "workspace"
    repo.mkdir()
    cache = repo / "tmp" / "cache"
    cache.mkdir(parents=True)
    os.chmod(cache, expected_dir)
    artifact = cache / "out.bin"
    artifact.write_bytes(b"generated-bytes")
    os.chmod(artifact, expected_file)

    # Temporary-looking directory names alone never establish recoverability.
    unproven = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf tmp/cache"
    )
    assert unproven.verdict == "unverified"
    assert unproven.binding is None
    assert "untracked_or_ignored_entries" in unproven.unverified_reasons

    # Host-registered disposable output root succeeds.
    disposable = inspect_c2_recoverability(
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf tmp/cache",
        disposable_roots=[str(cache)],
    )
    assert disposable.verdict == "recoverable"
    assert disposable.evidence_categories == ("disposable_task_output",)
    assert disposable.binding is not None

    # Verified backup outside the removal target succeeds and restores identically.
    backup_dir = tmp_path / "backup-copy"
    shutil.copytree(cache, backup_dir)
    os.chmod(backup_dir, expected_dir)
    os.chmod(backup_dir / "out.bin", expected_file)
    backed_up = inspect_c2_recoverability(
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf tmp/cache",
        verified_backups=[{"target_path": str(cache), "backup_path": str(backup_dir)}],
    )
    assert backed_up.verdict == "recoverable"
    assert backed_up.evidence_categories == ("verified_backup",)
    assert backed_up.binding is not None

    # A backup inside the removal target is rejected.
    inside_backup = cache / "self-backup"
    inside_backup.mkdir()
    bad_backup = inspect_c2_recoverability(
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf tmp/cache",
        verified_backups=[{"target_path": str(cache), "backup_path": str(inside_backup)}],
    )
    assert bad_backup.verdict == "unverified"
    assert "backup_missing_or_mismatch" in bad_backup.unverified_reasons


def test_file_and_nonempty_directory_permission_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    umask = _current_umask()
    expected_file = 0o666 & ~umask
    expected_exec = 0o777 & ~umask
    expected_dir = 0o777 & ~umask

    repo = _init_repo(tmp_path)
    bundle = repo / "bundle"
    bundle.mkdir()
    os.chmod(bundle, expected_dir)
    notes = bundle / "notes.txt"
    notes.write_text("tracked-content\n", encoding="utf-8")
    os.chmod(notes, expected_file)
    script = bundle / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(script, expected_exec)
    _git(repo, "add", "bundle/notes.txt", "bundle/run.sh")
    _git(repo, "commit", "-m", "seed metadata fixture")

    try:
        # Limited-read / non-default tracked file modes cannot be restored by git checkout.
        for file_mode in (0o640, 0o444, 0o600):
            os.chmod(notes, file_mode)
            rep = inspect_c2_recoverability(
                workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
            )
            assert rep.verdict == "unverified", (
                f"expected unverified for file mode {oct(file_mode)}"
            )
            assert "attribute_mismatch" in rep.unverified_reasons
        os.chmod(notes, expected_file)

        os.chmod(script, 0o750)
        rep_exec = inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
        )
        assert rep_exec.verdict == "unverified"
        assert "attribute_mismatch" in rep_exec.unverified_reasons
        os.chmod(script, expected_exec)

        # Nonempty directory modes differing from umask default fail closed.
        for dir_mode in (0o700, 0o750, 0o555):
            os.chmod(bundle, dir_mode)
            rep_dir = inspect_c2_recoverability(
                workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
            )
            assert rep_dir.verdict == "unverified", (
                f"expected unverified for dir mode {oct(dir_mode)}"
            )
            assert "attribute_mismatch" in rep_dir.unverified_reasons
        os.chmod(bundle, expected_dir)

        try:
            os.chmod(bundle, 0o2755)
            setgid_applied = bool(os.lstat(bundle).st_mode & 0o2000)
        except OSError:
            setgid_applied = False
        if setgid_applied:
            rep_sgid = inspect_c2_recoverability(
                workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
            )
            assert rep_sgid.verdict == "unverified"
            assert "attribute_mismatch" in rep_sgid.unverified_reasons
        os.chmod(bundle, expected_dir)

        # Unknown umask must return unverified.
        monkeypatch.setattr(runtime_c2, "_read_process_umask", lambda: None)
        rep_umask = inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
        )
        assert rep_umask.verdict == "unverified"
        assert "attribute_mismatch" in rep_umask.unverified_reasons
        monkeypatch.undo()

        # Non-default core.sharedRepository changes restored modes -> unverified.
        _git(repo, "config", "core.sharedRepository", "group")
        rep_shared = inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
        )
        assert rep_shared.verdict == "unverified"
        assert "attribute_mismatch" in rep_shared.unverified_reasons
        _git(repo, "config", "--unset", "core.sharedRepository")

        # Verified backup must match nonempty directory mode exactly.
        backup_dir = tmp_path / "perm-backup"
        shutil.copytree(bundle, backup_dir)
        os.chmod(bundle, 0o750)
        os.chmod(backup_dir, 0o755)
        rep_mismatch = inspect_c2_recoverability(
            workspace_root=str(repo),
            cwd=str(repo),
            command="rm -rf bundle",
            verified_backups=[{"target_path": str(bundle), "backup_path": str(backup_dir)}],
        )
        assert rep_mismatch.verdict == "unverified"
        assert "attribute_mismatch" in rep_mismatch.unverified_reasons

        os.chmod(backup_dir, 0o750)
        os.chmod(backup_dir / "notes.txt", expected_file)
        os.chmod(backup_dir / "run.sh", expected_exec)
        rep_match = inspect_c2_recoverability(
            workspace_root=str(repo),
            cwd=str(repo),
            command="rm -rf bundle",
            verified_backups=[{"target_path": str(bundle), "backup_path": str(backup_dir)}],
        )
        assert rep_match.verdict == "recoverable"
        assert rep_match.binding is not None

        # Mutating directory mode post-inspection invalidates binding.
        os.chmod(bundle, 0o700)
        _r, matched_target, _reason = verify_c2_execution_binding(
            expected_binding=rep_match.binding,
            workspace_root=str(repo),
            cwd=str(repo),
            command="rm -rf bundle",
            verified_backups=[{"target_path": str(bundle), "backup_path": str(backup_dir)}],
        )
        assert not matched_target

        os.chmod(bundle, 0o750)
        os.chmod(backup_dir, 0o700)
        _r2, matched_backup, _reason2 = verify_c2_execution_binding(
            expected_binding=rep_match.binding,
            workspace_root=str(repo),
            cwd=str(repo),
            command="rm -rf bundle",
            verified_backups=[{"target_path": str(bundle), "backup_path": str(backup_dir)}],
        )
        assert not matched_backup
    finally:
        os.chmod(bundle, expected_dir)
        os.chmod(notes, expected_file)
        os.chmod(script, expected_exec)


def test_bounded_scandir_and_git_blob_size_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    many = repo / "many"
    many.mkdir()
    max_entries = 5
    for index in range(max_entries + 15):
        (many / f"f{index:02d}.txt").write_text("x\n", encoding="utf-8")

    yielded = 0
    real_scandir = os.scandir

    class _CountingScandir:
        def __init__(self, path: str) -> None:
            self._inner = real_scandir(path)

        def __enter__(self) -> _CountingScandir:
            self._inner.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self._inner.__exit__(*args)

        def __iter__(self) -> Any:
            nonlocal yielded
            for item in self._inner:
                yielded += 1
                yield item

    monkeypatch.setattr(os, "scandir", lambda path: _CountingScandir(path))
    rep_many = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf many", max_entries=max_entries
    )
    monkeypatch.undo()
    assert rep_many.verdict == "unverified"
    assert "scan_incomplete" in rep_many.unverified_reasons
    assert yielded <= max_entries + 1

    # Oversized regular file must abort via fstat.st_size before any os.read.
    big_dir = repo / "big"
    big_dir.mkdir()
    big_file = big_dir / "large.bin"
    big_file.write_bytes(b"a" * 2048)
    _git(repo, "add", "big/large.bin")
    _git(repo, "commit", "-m", "add large fixture")

    big_ino = big_file.stat().st_ino
    target_read_calls = 0
    real_read = os.read

    def _counting_read(fd: int, n: int) -> bytes:
        nonlocal target_read_calls
        try:
            if os.fstat(fd).st_ino == big_ino:
                target_read_calls += 1
        except OSError:
            pass
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", _counting_read)
    rep_big = inspect_c2_recoverability(
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf big",
        max_bytes_hashed=512,
    )
    monkeypatch.undo()
    assert rep_big.verdict == "unverified"
    assert "scan_incomplete" in rep_big.unverified_reasons
    assert target_read_calls == 0

    # Git blob check must query cat-file -s and skip cat-file blob when over remaining budget.
    blob_oid = _git(repo, "rev-parse", "HEAD:big/large.bin")
    called_args: list[tuple[str, ...]] = []
    real_run = subprocess.run

    def _spy_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        called_args.append(tuple(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy_run)
    digest, used, err = runtime_c2._hash_git_blob(str(repo), blob_oid, 512, 5.0)
    monkeypatch.undo()
    assert digest is None
    assert used == 0
    assert err == "scan_incomplete"
    assert any("cat-file" in c and "-s" in c for c in called_args)
    assert not any("cat-file" in c and "blob" in c for c in called_args)


def test_reason_allowlist_and_bounded_server_bindings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unknown/injected reasons must never pass allowlist sanitization.
    for bad_reason in ("sk-secret-leak", "custom_reason", "raw/path"):
        assert (
            server_c2.sanitize_public_summary(
                {
                    "verdict": "unverified",
                    "evidence_categories": [],
                    "unverified_reasons": [bad_reason],
                    "target_count": 1,
                    "inspected_entries": 1,
                    "has_execution_binding": False,
                }
            )
            is None
        )
        assert (
            server_c2._sanitized_summary_from_payload(
                {
                    "verdict": "unverified",
                    "evidence_categories": [],
                    "unverified_reasons": [bad_reason],
                    "target_count": 1,
                    "inspected_entries": 1,
                },
                binding=None,
            )
            is None
        )

    now = [100.0]
    monkeypatch.setattr(server_c2, "_clock", lambda: now[0])
    binding = C2ExecutionBinding(
        command_digest="a" * 64,
        workspace_root_digest="b" * 64,
        target_tree_digest="c" * 64,
        recovery_source_digest="d" * 64,
        evidence_categories=("local_git_commit",),
    )
    server_c2._bindings.clear()
    try:
        server_c2.bind_card("sess-ttl", "eid-ttl", binding, ttl_s=1.0)
        assert server_c2.lookup_binding("sess-ttl", "eid-ttl") == binding
        now[0] += 1.5
        assert server_c2.lookup_binding("sess-ttl", "eid-ttl") is None

        cap = server_c2.MAX_BINDINGS
        for i in range(cap + 10):
            server_c2.bind_card("sess-cap", f"eid-{i}", binding, ttl_s=60.0)
        assert len(server_c2._bindings) <= cap
    finally:
        server_c2._bindings.clear()


@pytest.mark.parametrize(
    ("setup_kind", "expected_reason"),
    [
        ("modified", "uncommitted_or_modified"),
        ("staged_change", "uncommitted_or_modified"),
        ("staged_new", "uncommitted_or_modified"),
        ("untracked", "untracked_or_ignored_entries"),
        ("ignored", "untracked_or_ignored_entries"),
        ("empty_dir", "empty_untracked_directory"),
    ],
)
def test_mixed_directory_fails_closed(
    tmp_path: Path, setup_kind: str, expected_reason: str
) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    target = repo / "data"
    target.mkdir()
    committed = target / "tracked.txt"
    committed.write_text("v1\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "data/tracked.txt")
    _git(repo, "commit", "-m", "seed")

    if setup_kind == "modified":
        committed.write_text("v2\n", encoding="utf-8")
    elif setup_kind == "staged_change":
        committed.write_text("v2\n", encoding="utf-8")
        _git(repo, "add", "data/tracked.txt")
    elif setup_kind == "staged_new":
        extra = target / "staged.txt"
        extra.write_text("new\n", encoding="utf-8")
        _git(repo, "add", "data/staged.txt")
    elif setup_kind == "untracked":
        (target / "new.txt").write_text("unique\n", encoding="utf-8")
    elif setup_kind == "ignored":
        (target / "local.ignored").write_text("ignored-data\n", encoding="utf-8")
    elif setup_kind == "empty_dir":
        (target / "sub-empty").mkdir()

    report = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf data"
    )
    assert report.verdict == "unverified"
    assert report.binding is None
    assert expected_reason in report.unverified_reasons


def test_evidence_lost_special_files_filters_and_stale_bindings(tmp_path: Path) -> None:
    umask = _current_umask()
    expected_file = 0o666 & ~umask
    expected_dir = 0o777 & ~umask

    repo = _init_repo(tmp_path)
    pkg = repo / "pkg"
    pkg.mkdir()
    os.chmod(pkg, expected_dir)
    file_a = pkg / "a.txt"
    file_a.write_text("hello\n", encoding="utf-8")
    os.chmod(file_a, expected_file)
    _git(repo, "add", "pkg/a.txt")
    _git(repo, "commit", "-m", "add pkg")

    # Deleting the repo root / .git always fails with git_history_loss.
    git_dir_report = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf .git"
    )
    assert git_dir_report.verdict == "unverified"
    assert "git_history_loss" in git_dir_report.unverified_reasons

    # Nested repository fails closed.
    nested = pkg / "nested"
    nested.mkdir()
    _git(nested, "init")
    nested_report = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg"
    )
    assert nested_report.verdict == "unverified"
    assert "nested_repository" in nested_report.unverified_reasons
    shutil.rmtree(nested)

    # Filter/external payload fails closed.
    (repo / ".gitattributes").write_text("pkg/a.txt filter=lfs\n", encoding="utf-8")
    filter_report = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg"
    )
    assert filter_report.verdict == "unverified"
    assert "unverified_filter_or_external_payload" in filter_report.unverified_reasons
    (repo / ".gitattributes").unlink()

    # Special FIFO file fails closed.
    fifo = pkg / "pipe"
    os.mkfifo(fifo)
    fifo_report = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg"
    )
    assert fifo_report.verdict == "unverified"
    assert "special_file" in fifo_report.unverified_reasons
    fifo.unlink()

    # Symlink ambiguities: dangling, escaping, trailing slash.
    dangling = pkg / "dangling"
    os.symlink("does-not-exist", dangling)
    assert (
        "ambiguous_symlink"
        in inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg"
        ).unverified_reasons
    )
    dangling.unlink()

    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    escape = pkg / "escape"
    os.symlink(str(outside), escape)
    assert (
        "ambiguous_symlink"
        in inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg"
        ).unverified_reasons
    )
    escape.unlink()

    link_to_file = repo / "link_to_a"
    os.symlink("pkg/a.txt", link_to_file)
    assert (
        "ambiguous_symlink"
        in inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf link_to_a/"
        ).unverified_reasons
    )
    link_to_file.unlink()

    # Execution bit mismatch and private mode fail closed.
    os.chmod(file_a, 0o755)
    assert (
        "attribute_mismatch"
        in inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg"
        ).unverified_reasons
    )
    os.chmod(file_a, 0o600)
    assert (
        "attribute_mismatch"
        in inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg"
        ).unverified_reasons
    )
    os.chmod(file_a, expected_file)

    # Scan cap overflow fails closed.
    assert (
        "scan_incomplete"
        in inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg", max_entries=1
        ).unverified_reasons
    )

    # Establish valid binding, then verify staleness checks.
    base = inspect_c2_recoverability(workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg")
    assert base.verdict == "recoverable" and base.binding is not None

    # Target modified.
    file_a.write_text("mutated\n", encoding="utf-8")
    _r, matched, reason = verify_c2_execution_binding(
        expected_binding=base.binding,
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf pkg",
    )
    assert not matched and reason == "uncommitted_or_modified"
    file_a.write_text("hello\n", encoding="utf-8")

    # Recovery commit mutated even though file content matches.
    (repo / "other.txt").write_text("other\n", encoding="utf-8")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-m", "advance HEAD")
    _r, matched, reason = verify_c2_execution_binding(
        expected_binding=base.binding,
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf pkg",
    )
    assert not matched and reason == "recovery_source_changed"

    # Missing git loose blob object fails closed.
    blob_oid = _git(repo, "rev-parse", "HEAD:pkg/a.txt")
    blob_path = repo / ".git" / "objects" / blob_oid[:2] / blob_oid[2:]
    os.chmod(blob_path, 0o644)
    blob_path.unlink()
    missing_obj = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf pkg"
    )
    assert missing_obj.verdict == "unverified"
    assert "missing_git_object" in missing_obj.unverified_reasons


def test_scope_compound_commands_and_protected_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "ok.txt").write_text("ok\n", encoding="utf-8")
    _git(repo, "add", "ok.txt")
    _git(repo, "commit", "-m", "ok")

    for bad_cmd, expected in (
        ("rm -rf ok.txt && echo extra", "compound_action"),
        ("rm -rf ok.txt; mv ok.txt b.txt", "compound_action"),
        ("rm -rf $TARGET", "unsupported_expansion"),
        ("rm -rf *.txt", "unsupported_expansion"),
        ("chmod 644 ok.txt", "unsupported_action"),
        ("rm --no-preserve-root ok.txt", "unsupported_flags"),
    ):
        parsed, err = parse_file_removal_command(bad_cmd)
        assert parsed is None and err == expected
        report = inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command=bad_cmd
        )
        assert report.verdict == "unverified"
        assert expected in report.unverified_reasons

    # Compound command containing rm is still gated by is_file_removal_approval.
    assert is_file_removal_approval(
        {"approval_class": {"code": "C2"}, "command": "rm -rf ok.txt && echo extra"}
    )
    assert not is_file_removal_approval(
        {"approval_class": {"code": "C1"}, "command": "rm -rf ok.txt"}
    )
    assert not is_file_removal_approval(
        {"approval_class": {"code": "C2"}, "command": "chmod 644 ok.txt"}
    )

    # Protected/secret paths fail closed without revealing filenames or contents.
    for rel in (".env", "notes.secret.md", "hidden.se/item.txt", ".secrets/key.pem"):
        full = repo / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text("TOP_SECRET_SENTINEL_VALUE\n", encoding="utf-8")
        report = inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command=f"rm -rf {rel.split('/')[0]}"
        )
        assert report.verdict == "unverified"
        assert "protected_path" in report.unverified_reasons
        dump = json.dumps(report.to_public_summary(parent_approve_allowed=False))
        assert "TOP_SECRET_SENTINEL_VALUE" not in dump
        assert ".env" not in dump
        assert "notes.secret.md" not in dump
        assert "hidden.se" not in dump
        assert "key.pem" not in dump
        if "/" in rel:
            shutil.rmtree(repo / rel.split("/")[0])
        else:
            full.unlink()


def _stat_with_gid(real_st: os.stat_result, gid: int) -> os.stat_result:
    seq = list(real_st)
    seq[5] = gid
    return os.stat_result(seq)


def test_group_ownership_metadata_on_git_and_backup_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    umask = _current_umask()
    expected_file = 0o666 & ~umask
    expected_exec = 0o777 & ~umask
    expected_dir = 0o777 & ~umask

    repo = _init_repo(tmp_path)
    bundle = repo / "bundle"
    bundle.mkdir()
    os.chmod(bundle, expected_dir)
    notes = bundle / "notes.txt"
    notes.write_text("tracked-content\n", encoding="utf-8")
    os.chmod(notes, expected_file)
    script = bundle / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(script, expected_exec)
    link = bundle / "alias.txt"
    os.symlink("notes.txt", link)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "seed group ownership fixture")

    expected_git_gid = (
        os.lstat(repo).st_gid
        if sys.platform == "darwin" or sys.platform.startswith(("freebsd", "openbsd", "netbsd"))
        else os.getegid()
    )
    alt_gid = expected_git_gid + 1
    real_lstat = os.lstat

    def _spoof_gid(overrides: dict[str, int]) -> Any:
        def _wrapped(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> os.stat_result:
            st = real_lstat(path, *args, **kwargs)
            if isinstance(path, (str, os.PathLike)):
                raw = os.path.normpath(os.fspath(path))
                if raw in overrides:
                    return _stat_with_gid(st, overrides[raw])
            return st

        return _wrapped

    # Real unmocked Darwin check when parent dir group differs from process egid.
    if sys.platform == "darwin" and expected_git_gid != os.getegid():
        os.chown(notes, -1, os.getegid())
        rep_real = inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
        )
        assert rep_real.verdict == "unverified"
        assert "attribute_mismatch" in rep_real.unverified_reasons
        # Restore repo via git checkout to confirm clean baseline.
        shutil.rmtree(bundle)
        _git(repo, "checkout", "HEAD", "--", "bundle")
        os.chmod(bundle, expected_dir)
        os.chmod(notes, expected_file)
        os.chmod(script, expected_exec)

    # 1–3. Git tracked file, nonempty directory, and symlink with mismatched st_gid.
    for target_obj in (notes, bundle, link):
        raw_path = os.path.normpath(str(target_obj))
        real_parent = os.path.join(os.path.realpath(str(target_obj.parent)), target_obj.name)
        monkeypatch.setattr(os, "lstat", _spoof_gid({raw_path: alt_gid, real_parent: alt_gid}))
        rep = inspect_c2_recoverability(
            workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
        )
        monkeypatch.undo()
        assert rep.verdict == "unverified", f"git mismatch expected for {target_obj.name}"
        assert "attribute_mismatch" in rep.unverified_reasons

    # 4–6. Verified backup regular file, nonempty directory, and symlink with mismatched st_gid.
    backup_dir = tmp_path / "gid-backup"
    shutil.copytree(bundle, backup_dir, symlinks=True)
    os.chmod(backup_dir, expected_dir)
    os.chmod(backup_dir / "notes.txt", expected_file)
    os.chmod(backup_dir / "run.sh", expected_exec)
    for bak_obj in (backup_dir / "notes.txt", backup_dir, backup_dir / "alias.txt"):
        raw_bak = os.path.normpath(str(bak_obj))
        real_bak = os.path.join(os.path.realpath(str(bak_obj.parent)), bak_obj.name)
        monkeypatch.setattr(os, "lstat", _spoof_gid({raw_bak: alt_gid, real_bak: alt_gid}))
        rep = inspect_c2_recoverability(
            workspace_root=str(repo),
            cwd=str(repo),
            command="rm -rf bundle",
            verified_backups=[{"target_path": str(bundle), "backup_path": str(backup_dir)}],
        )
        monkeypatch.undo()
        assert rep.verdict == "unverified", f"backup mismatch expected for {bak_obj.name}"
        assert "attribute_mismatch" in rep.unverified_reasons

    # 7. Unrestorable group shared by target and backup (not in restorable_gids).
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        unrestorable = 99999
        overrides = {
            os.path.normpath(str(notes)): unrestorable,
            os.path.join(os.path.realpath(str(notes.parent)), notes.name): unrestorable,
            os.path.normpath(str(backup_dir / "notes.txt")): unrestorable,
            os.path.join(os.path.realpath(str(backup_dir)), "notes.txt"): unrestorable,
        }
        monkeypatch.setattr(os, "lstat", _spoof_gid(overrides))
        rep_unrestorable = inspect_c2_recoverability(
            workspace_root=str(repo),
            cwd=str(repo),
            command="rm -rf bundle",
            verified_backups=[{"target_path": str(bundle), "backup_path": str(backup_dir)}],
        )
        monkeypatch.undo()
        assert rep_unrestorable.verdict == "unverified"
        assert "attribute_mismatch" in rep_unrestorable.unverified_reasons

    # 8. Unknown group semantics fail closed.
    monkeypatch.setattr(runtime_c2, "_expected_restored_git_gid", lambda _root: None)
    rep_unknown_git = inspect_c2_recoverability(
        workspace_root=str(repo), cwd=str(repo), command="rm -rf bundle"
    )
    monkeypatch.undo()
    assert rep_unknown_git.verdict == "unverified"
    assert "attribute_mismatch" in rep_unknown_git.unverified_reasons

    monkeypatch.setattr(runtime_c2, "_restorable_gids_for_target", lambda _root, _uid: None)
    rep_unknown_bak = inspect_c2_recoverability(
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf bundle",
        verified_backups=[{"target_path": str(bundle), "backup_path": str(backup_dir)}],
    )
    monkeypatch.undo()
    assert rep_unknown_bak.verdict == "unverified"
    assert "attribute_mismatch" in rep_unknown_bak.unverified_reasons


def test_aggregate_byte_budget_across_failed_backup_and_multiple_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    umask = _current_umask()
    expected_file = 0o666 & ~umask
    expected_dir = 0o777 & ~umask

    # Case 1: Failed backup charges shared budget before subsequent Git reads.
    repo = _init_repo(tmp_path)
    bundle = repo / "bundle"
    bundle.mkdir()
    os.chmod(bundle, expected_dir)
    fa = bundle / "a.txt"
    fb = bundle / "b.txt"
    fa.write_bytes(b"a" * 400)
    fb.write_bytes(b"b" * 400)
    os.chmod(fa, expected_file)
    os.chmod(fb, expected_file)
    _git(repo, "add", "bundle/a.txt", "bundle/b.txt")
    _git(repo, "commit", "-m", "seed aggregate budget")

    bak = tmp_path / "failed-backup"
    shutil.copytree(bundle, bak)
    os.chmod(bak, expected_dir)
    os.chmod(bak / "a.txt", expected_file)
    os.chmod(bak / "b.txt", expected_file)
    (bak / "b.txt").write_bytes(b"z" * 400)

    git_blob_calls: list[tuple[str, ...]] = []
    real_run = subprocess.run
    real_popen = subprocess.Popen

    def _spy_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if "cat-file" in cmd and "blob" in cmd:
            git_blob_calls.append(tuple(cmd))
        return real_run(cmd, *args, **kwargs)

    class _SpyPopen(real_popen):  # type: ignore[misc]
        def __init__(self, cmd: list[str], *args: Any, **kwargs: Any) -> None:
            if "cat-file" in cmd and "blob" in cmd:
                git_blob_calls.append(tuple(cmd))
            super().__init__(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy_run)
    monkeypatch.setattr(subprocess, "Popen", _SpyPopen)
    rep1 = inspect_c2_recoverability(
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf bundle",
        verified_backups=[{"target_path": str(bundle), "backup_path": str(bak)}],
        max_bytes_hashed=1700,
    )
    monkeypatch.undo()
    assert rep1.verdict == "unverified"
    assert "backup_missing_or_mismatch" in rep1.unverified_reasons
    assert "scan_incomplete" in rep1.unverified_reasons
    assert not git_blob_calls

    # Case 2: Two verified backups share one aggregate byte budget.
    d1 = repo / "dir1"
    d2 = repo / "dir2"
    d1.mkdir()
    d2.mkdir()
    os.chmod(d1, expected_dir)
    os.chmod(d2, expected_dir)
    f1 = d1 / "f1.bin"
    f2 = d2 / "f2.bin"
    f1.write_bytes(b"1" * 400)
    f2.write_bytes(b"2" * 400)
    os.chmod(f1, expected_file)
    os.chmod(f2, expected_file)
    bak1 = tmp_path / "bak1"
    bak2 = tmp_path / "bak2"
    shutil.copytree(d1, bak1)
    shutil.copytree(d2, bak2)
    for bdir, fname in ((bak1, "f1.bin"), (bak2, "f2.bin")):
        os.chmod(bdir, expected_dir)
        os.chmod(bdir / fname, expected_file)

    bak2_ino = (bak2 / "f2.bin").stat().st_ino
    bak2_reads = 0
    real_read = os.read

    def _counting_read(fd: int, n: int) -> bytes:
        nonlocal bak2_reads
        try:
            if os.fstat(fd).st_ino == bak2_ino:
                bak2_reads += 1
        except OSError:
            pass
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", _counting_read)
    rep2 = inspect_c2_recoverability(
        workspace_root=str(repo),
        cwd=str(repo),
        command="rm -rf dir1 dir2",
        verified_backups=[
            {"target_path": str(d1), "backup_path": str(bak1)},
            {"target_path": str(d2), "backup_path": str(bak2)},
        ],
        max_bytes_hashed=1300,
    )
    monkeypatch.undo()
    assert rep2.verdict == "unverified"
    assert "scan_incomplete" in rep2.unverified_reasons
    assert bak2_reads == 0


def test_disposable_registry_records_clean_mktemp_and_invalidates_tampering(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    reg = runtime_c2.SessionDisposableRegistry()

    created = ws / "scratch-one"
    created.mkdir()
    # Non-mktemp or chained commands are never trusted as disposable output.
    assert (
        runtime_c2.observe_shell_created_disposable_dirs(
            "s1",
            str(ws),
            str(ws),
            "mkdir scratch-one",
            str(created),
            0,
            registry=reg,
        )
        == []
    )
    assert (
        runtime_c2.observe_shell_created_disposable_dirs(
            "s1",
            str(ws),
            str(ws),
            "mktemp -d && echo evil",
            str(created),
            0,
            registry=reg,
        )
        == []
    )
    assert (
        runtime_c2.observe_shell_created_disposable_dirs(
            "s1",
            str(ws),
            str(ws),
            "mktemp -d -p .",
            str(outside),
            0,
            registry=reg,
        )
        == []
    )
    recorded = runtime_c2.observe_shell_created_disposable_dirs(
        "s1",
        str(ws),
        str(ws),
        "mktemp -d -p .",
        str(created),
        0,
        registry=reg,
    )
    assert recorded == [os.path.realpath(created)]
    assert reg.verified_roots("s1", str(ws)) == [os.path.realpath(created)]

    # Removing and recreating the path changes (st_dev, st_ino) and invalidates the entry.
    shutil.rmtree(created)
    created.mkdir()
    assert reg.verified_roots("s1", str(ws)) == []

    # Symlink replacement is refused.
    link = ws / "scratch-link"
    os.symlink(outside, link)
    assert reg.record_created_dir("s1", str(ws), str(link)) is False
    reg.clear_session("s1")
    assert reg.verified_roots("s1", str(ws)) == []
