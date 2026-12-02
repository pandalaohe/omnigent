"""Unit tests for confinement, atomic writes, ownership seam, and settings revisions."""

from __future__ import annotations

import builtins
import errno
import io
import os
import stat
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import shared_folders as shared_folders_mod
from omnigent.server.shared_folders import SharedFoldersService, folder_id_for_root


def _service_with_root(
    tmp_path: Path,
    *,
    is_root: bool = False,
    chown_calls: list[tuple[Path, int, int]] | None = None,
) -> tuple[SharedFoldersService, str, Path, Path]:
    data_dir = tmp_path / "data"
    root = tmp_path / "share"
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    (outside / "secret.txt").write_text("top-secret", encoding="utf-8")

    def _record_chown(path: Path, uid: int, gid: int) -> None:
        if chown_calls is not None:
            chown_calls.append((path, uid, gid))

    service = SharedFoldersService(
        [root],
        data_dir=data_dir,
        is_root_fn=lambda: is_root,
        chown_fn=_record_chown,
    )
    return service, folder_id_for_root(root.resolve()), root, outside


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        ".",
        "..",
        "../outside/secret.txt",
        "sub/../../outside/secret.txt",
        "/etc/passwd",
        "/opt/work/omnigent/fork/wt/secret.txt",
        "sub\\file.txt",
        "a\x00b",
        "C:\\Windows\\win.ini",
    ],
)
def test_confinement_rejects_traversal_absolute_and_root_targets(
    tmp_path: Path,
    bad_path: str,
) -> None:
    service, fid, root, _ = _service_with_root(tmp_path)
    (root / "sub").mkdir()

    for call in (
        lambda: service.read_content(fid, bad_path),
        lambda: service.delete_entry(fid, bad_path),
        lambda: service.mkdir(fid, bad_path),
        lambda: service.move(fid, bad_path, "dest.txt"),
        lambda: service.copy(fid, bad_path, "dest.txt"),
    ):
        with pytest.raises(OmnigentError) as exc_info:
            call()
        assert exc_info.value.code == ErrorCode.INVALID_INPUT


def test_symlinks_confined_inside_root_allowed_and_escaping_refused(tmp_path: Path) -> None:
    service, fid, root, outside = _service_with_root(tmp_path)
    inside_dir = root / "inside"
    inside_dir.mkdir()
    (inside_dir / "note.txt").write_text("hello-inside", encoding="utf-8")

    # Confined symlink (relative inside root) works for content, entries, move source, copy.
    (root / "good-dir").symlink_to("inside")
    (root / "good-file").symlink_to("inside/note.txt")
    assert service.read_content(fid, "good-file").content == "hello-inside"
    page = service.list_entries(fid, "good-dir")
    assert [e.name for e in page.data] == ["note.txt"]

    # Escaping symlinks (abs, rel, dangling external, 2-hop backlink, symlink-to-root) refuse.
    (root / "evil-abs").symlink_to(outside / "secret.txt")
    (root / "evil-rel").symlink_to("../outside/secret.txt")
    (root / "evil-dir").symlink_to(outside)
    (root / "evil-dangling").symlink_to("../outside/missing.txt")
    backlink = outside / "backlink"
    backlink.symlink_to(inside_dir)
    (root / "evil-twohop").symlink_to("../outside/backlink")
    (root / "loop-root").symlink_to(".")

    for escaping in (
        "evil-abs",
        "evil-rel",
        "evil-dir/secret.txt",
        "evil-dangling",
        "evil-twohop/note.txt",
        "loop-root",
    ):
        with pytest.raises(OmnigentError) as exc_info:
            service.read_content(fid, escaping)
        assert exc_info.value.code == ErrorCode.INVALID_INPUT

    for escaping_target in ("evil-abs", "evil-dir", "evil-dangling", "loop-root"):
        with pytest.raises(OmnigentError) as exc_info:
            service.delete_entry(fid, escaping_target)
        assert exc_info.value.code == ErrorCode.INVALID_INPUT


def test_move_and_copy_check_both_operands_and_refuse_conflicts(tmp_path: Path) -> None:
    service, fid, root, outside = _service_with_root(tmp_path)
    (root / "a.txt").write_text("alpha", encoding="utf-8")
    (root / "b.txt").write_text("beta", encoding="utf-8")
    (root / "evil-dir").symlink_to(outside)
    sub = root / "sub"
    sub.mkdir()
    (sub / "escape").symlink_to(outside / "secret.txt")

    # Bad destination operand refuses without mutating source.
    for op in (service.move, service.copy):
        with pytest.raises(OmnigentError) as exc_info:
            op(fid, "a.txt", "evil-dir/out.txt")
        assert exc_info.value.code == ErrorCode.INVALID_INPUT
        with pytest.raises(OmnigentError) as exc_info:
            op(fid, "a.txt", "../outside/out.txt")
        assert exc_info.value.code == ErrorCode.INVALID_INPUT
        with pytest.raises(OmnigentError) as exc_info:
            op(fid, "a.txt", "")
        assert exc_info.value.code == ErrorCode.INVALID_INPUT
    assert (root / "a.txt").read_text(encoding="utf-8") == "alpha"

    # Copying a directory containing an escaping symlink refuses before creating destination.
    with pytest.raises(OmnigentError) as exc_info:
        service.copy(fid, "sub", "sub-copy")
    assert exc_info.value.code == ErrorCode.INVALID_INPUT
    assert not (root / "sub-copy").exists()

    # Rename onto an existing file fails with 409 CONFLICT and leaves both untouched.
    with pytest.raises(OmnigentError) as exc_info:
        service.move(fid, "a.txt", "b.txt")
    assert exc_info.value.code == ErrorCode.CONFLICT
    assert (root / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert (root / "b.txt").read_text(encoding="utf-8") == "beta"


def test_paused_atomic_overwrite_and_no_clobber_fail_mode(tmp_path: Path) -> None:
    service, fid, root, _ = _service_with_root(tmp_path)
    old_payload = b"OLD-" + (b"A" * 16_384)
    new_payload = b"NEW-" + (b"B" * 16_384)
    (root / "shared.bin").write_bytes(old_payload)

    # Pause an overwrite after staging bytes before atomic publish: reader still sees old intact
    # bytes, never partial new data.
    staged = service.prepare_upload_target(fid, "", "shared.bin", overwrite=True)
    staged.write_chunk(new_payload[:8192])
    assert (root / "shared.bin").read_bytes() == old_payload
    assert service.read_content(fid, "shared.bin").bytes == len(old_payload)
    staged.write_chunk(new_payload[8192:])
    assert (root / "shared.bin").read_bytes() == old_payload

    entry, created = service.finalize_upload(staged)
    assert created is False
    assert entry.bytes == len(new_payload)
    assert (root / "shared.bin").read_bytes() == new_payload
    assert sorted(p.name for p in root.iterdir()) == [".omnigent-tmp-staging", "shared.bin"]
    assert stat.S_IMODE((root / ".omnigent-tmp-staging").stat().st_mode) == 0o700
    assert list((root / ".omnigent-tmp-staging").iterdir()) == []
    assert [e.name for e in service.list_entries(fid).data] == ["shared.bin"]

    # Concurrent no-clobber race (`overwrite=False`): second request arriving at commit fails 409
    # without clobbering the winning file.
    first = service.prepare_upload_target(fid, "", "race.txt", overwrite=False)
    second = service.prepare_upload_target(fid, "", "race.txt", overwrite=False)
    first.write_chunk(b"winner")
    second.write_chunk(b"loser")
    _, first_created = service.finalize_upload(first)
    assert first_created is True
    with pytest.raises(OmnigentError) as exc_info:
        service.finalize_upload(second)
    assert exc_info.value.code == ErrorCode.CONFLICT
    assert (root / "race.txt").read_bytes() == b"winner"
    assert sorted(p.name for p in root.iterdir()) == [
        ".omnigent-tmp-staging",
        "race.txt",
        "shared.bin",
    ]
    assert list((root / ".omnigent-tmp-staging").iterdir()) == []


def test_root_ownership_seam_copies_root_uid_gid_without_changing_mode_bits(
    tmp_path: Path,
) -> None:
    chown_calls_root: list[tuple[Path, int, int]] = []
    service_root, fid_root, root_dir, _ = _service_with_root(
        tmp_path / "as_root",
        is_root=True,
        chown_calls=chown_calls_root,
    )
    expected_stat = os.stat(root_dir)

    # mkdir (single + parents) applies root uid:gid to every new dir; mode stays default umask.
    service_root.mkdir(fid_root, "nested/child", parents=True)
    assert chown_calls_root == [
        (root_dir.resolve() / "nested", expected_stat.st_uid, expected_stat.st_gid),
        (root_dir.resolve() / "nested" / "child", expected_stat.st_uid, expected_stat.st_gid),
    ]
    expected_dir_mode = stat.S_IMODE(os.lstat(root_dir / "nested").st_mode)
    assert stat.S_IMODE(os.lstat(root_dir / "nested" / "child").st_mode) == expected_dir_mode

    # Upload applies ownership to the staged temp file before atomic replace and keeps mode bits.
    chown_calls_root.clear()
    staged_top = service_root.prepare_upload_target(fid_root, "nested", "data.txt")
    staged_top.write_chunk(b"payload")
    mode_before = stat.S_IMODE(os.lstat(staged_top.temp_path).st_mode)
    service_root.finalize_upload(staged_top)
    assert chown_calls_root == [(staged_top.temp_path, expected_stat.st_uid, expected_stat.st_gid)]
    assert stat.S_IMODE(os.lstat(staged_top.dest_path).st_mode) == mode_before

    staged_deep = service_root.prepare_upload_target(fid_root, "nested/child", "deep.txt")
    staged_deep.write_chunk(b"deep-payload")
    service_root.finalize_upload(staged_deep)
    expected_child_file_mode = stat.S_IMODE(
        os.lstat(root_dir / "nested" / "child" / "deep.txt").st_mode
    )

    # Copy applies root uid:gid to EVERY created dir and file in the published tree cleanly.
    chown_calls_root.clear()
    service_root.copy(fid_root, "nested", "nested-copy")
    assert len(chown_calls_root) == 4
    assert all(
        uid == expected_stat.st_uid and gid == expected_stat.st_gid
        for _, uid, gid in chown_calls_root
    )
    assert {
        path.name
        for path, _, _ in chown_calls_root
        if path.name in {"child", "data.txt", "deep.txt"}
    } == {
        "child",
        "data.txt",
        "deep.txt",
    }
    copied_root = root_dir / "nested-copy"
    assert stat.S_IMODE(os.lstat(copied_root).st_mode) == expected_dir_mode
    assert stat.S_IMODE(os.lstat(copied_root / "child").st_mode) == expected_dir_mode
    assert stat.S_IMODE(os.lstat(copied_root / "data.txt").st_mode) == mode_before
    assert (
        stat.S_IMODE(os.lstat(copied_root / "child" / "deep.txt").st_mode)
        == expected_child_file_mode
    )

    # Non-root never calls chown.
    chown_calls_user: list[tuple[Path, int, int]] = []
    service_user, fid_user, _, _ = _service_with_root(
        tmp_path / "as_user",
        is_root=False,
        chown_calls=chown_calls_user,
    )
    service_user.mkdir(fid_user, "plain/child", parents=True)
    assert chown_calls_user == []


def test_settings_update_revision_conflict_refused(tmp_path: Path) -> None:
    service, fid, _, _ = _service_with_root(tmp_path)
    updated = service.update_settings(
        fid,
        alias="Shared",
        hosts={"host_a": "read"},
        other_hosts="none",
        expected_revision=1,
        updated_by="admin@example.com",
    )
    assert updated.revision == 2

    with pytest.raises(OmnigentError) as exc_info:
        service.update_settings(
            fid,
            alias="Stale",
            hosts={"host_a": "write"},
            other_hosts="none",
            expected_revision=1,
            updated_by="admin@example.com",
        )
    assert exc_info.value.code == ErrorCode.CONFLICT
    assert service.get_settings(fid).alias == "Shared"


def test_confinement_does_not_fold_case(tmp_path: Path) -> None:
    service, fid, root, _ = _service_with_root(tmp_path)
    (root / "UpperCase").mkdir()
    (root / "UpperCase" / "Readme.TXT").write_text("exact-case", encoding="utf-8")
    (root / "link-mixed").symlink_to("UpperCase/Readme.TXT")

    # Component resolution preserves case segments exactly and returns real entry names.
    page = service.list_entries(fid, "UpperCase")
    assert [entry.name for entry in page.data] == ["Readme.TXT"]
    content = service.read_content(fid, "link-mixed")
    assert content.content == "exact-case"


def test_symlink_dotdot_resolution_follows_filesystem_order(tmp_path: Path) -> None:
    service, fid, root, _ = _service_with_root(tmp_path)
    deep = root / "deep"
    target = deep / "target"
    target.mkdir(parents=True)
    (deep / "sibling.txt").write_text("in-deep", encoding="utf-8")
    (root / "top.txt").write_text("at-root", encoding="utf-8")
    (root / "link_dir").symlink_to("deep/target")
    # Lexical collapsing would turn `link_dir/..` into root, missing `deep`.
    (root / "via_link").symlink_to("link_dir/../sibling.txt")
    (root / "escape_via_link").symlink_to("link_dir/../../../etc/passwd")
    (root / "file_dotdot").symlink_to("top.txt/..")

    assert service.read_content(fid, "via_link").content == "in-deep"
    for bad in ("escape_via_link", "file_dotdot"):
        with pytest.raises(OmnigentError) as exc_info:
            service.read_content(fid, bad)
        assert exc_info.value.code == ErrorCode.INVALID_INPUT


def test_copy_directory_replace_empty_incompatible_and_partial_cleanup(tmp_path: Path) -> None:
    fail_on_second_file = False
    chown_count = 0
    root_dir = tmp_path / "share"
    root_dir.mkdir(parents=True)

    def _flaky_chown(path: Path, uid: int, gid: int) -> None:
        nonlocal chown_count
        del path, uid, gid
        chown_count += 1
        if fail_on_second_file and chown_count >= 3:
            raise OSError("simulated ownership failure mid-copy")

    service = SharedFoldersService(
        [root_dir],
        data_dir=tmp_path / "data",
        is_root_fn=lambda: True,
        chown_fn=_flaky_chown,
    )
    fid = folder_id_for_root(root_dir.resolve())

    (root_dir / "src").mkdir()
    (root_dir / "src" / "one.txt").write_text("1", encoding="utf-8")
    (root_dir / "src" / "two.txt").write_text("2", encoding="utf-8")
    (root_dir / "empty_dst").mkdir()
    (root_dir / "full_dst").mkdir()
    (root_dir / "full_dst" / "keep.txt").write_text("keep", encoding="utf-8")
    (root_dir / "file_dst").write_text("regular", encoding="utf-8")

    # Replace onto an empty directory succeeds cleanly.
    _, _, entry = service.copy(fid, "src", "empty_dst", on_conflict="replace")
    assert entry.type == "directory"
    assert (root_dir / "empty_dst" / "one.txt").read_text(encoding="utf-8") == "1"

    # Incompatible replacements return 409 CONFLICT.
    for target in ("full_dst", "file_dst"):
        with pytest.raises(OmnigentError) as exc_info:
            service.copy(fid, "src", target, on_conflict="replace")
        assert exc_info.value.code == ErrorCode.CONFLICT

    # Failure mid-copy cleans up staging without leaving a partial destination directory.
    fail_on_second_file = True
    chown_count = 0
    with pytest.raises(OSError, match="simulated ownership failure"):
        service.copy(fid, "src", "aborted_dst")
    assert not (root_dir / "aborted_dst").exists()
    assert not any(
        p.name.startswith(".omnigent-tmp-") and p.name != ".omnigent-tmp-staging"
        for p in root_dir.iterdir()
    )
    assert list((root_dir / ".omnigent-tmp-staging").iterdir()) == []


def test_fifo_nonblocking_rejected_and_recursive_delete_confined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, fid, root, outside = _service_with_root(tmp_path)
    os.mkfifo(root / "pipe.fifo")
    with pytest.raises(OmnigentError) as exc_info:
        service.read_content(fid, "pipe.fifo")
    assert exc_info.value.code == ErrorCode.INVALID_INPUT

    folder_to_del = root / "victim"
    (folder_to_del / "nested").mkdir(parents=True)
    (folder_to_del / "nested" / "payload.bin").write_bytes(b"abcde")
    (folder_to_del / "escape-dir-link").symlink_to(outside)
    (folder_to_del / "escape-file-link").symlink_to(outside / "secret.txt")
    result = service.delete_entry(fid, "victim", recursive=True)
    assert result.bytes_deleted == 5
    assert result.entries_deleted == 5
    assert not folder_to_del.exists()
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "top-secret"

    # Inject rename at item.stat() boundary to prove post-stat verify precedes os.unlink.
    moving = root / "moving_victim"
    (moving / "inner").mkdir(parents=True)
    (moving / "inner" / "keep.txt").write_text("stay", encoding="utf-8")
    moved_dst = outside / "moved_victim"
    orig_scandir = shared_folders_mod.os.scandir
    stat_moved = False

    class _StatTriggerEntry:
        def __init__(self, wrapped: os.DirEntry[str]) -> None:
            self._wrapped = wrapped

        @property
        def name(self) -> str:
            return self._wrapped.name

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            nonlocal stat_moved
            st = self._wrapped.stat(follow_symlinks=follow_symlinks)
            if self._wrapped.name == "keep.txt" and moving.exists():
                stat_moved = True
                os.rename(moving, moved_dst)
            return st

    class _HookedScandir:
        def __init__(self, fd: int) -> None:
            self._cm = orig_scandir(fd)

        def __enter__(self) -> Iterator[Any]:
            return (_StatTriggerEntry(entry) for entry in self._cm.__enter__())

        def __exit__(self, *args: Any) -> Any:
            return self._cm.__exit__(*args)

    monkeypatch.setattr(shared_folders_mod.os, "scandir", _HookedScandir)
    with pytest.raises(OmnigentError) as esc_exc:
        service.delete_entry(fid, "moving_victim", recursive=True)
    monkeypatch.undo()
    assert esc_exc.value.code == ErrorCode.INVALID_INPUT
    assert stat_moved
    assert (moved_dst / "inner" / "keep.txt").read_text(encoding="utf-8") == "stay"

    # Inject rename at rmdir's _lstat_at boundary to prove post-identity verify precedes os.rmdir.
    empty_moving = root / "empty_moving"
    (empty_moving / "leaf").mkdir(parents=True)
    empty_moved = outside / "empty_moved"
    orig_lstat_at = shared_folders_mod._lstat_at
    lstat_moved = False

    def _move_after_rmdir_lstat(dir_fd: int, name: str) -> os.stat_result:
        nonlocal lstat_moved
        st = orig_lstat_at(dir_fd, name)
        if name == "leaf" and empty_moving.exists():
            lstat_moved = True
            os.rename(empty_moving, empty_moved)
        return st

    monkeypatch.setattr(shared_folders_mod, "_lstat_at", _move_after_rmdir_lstat)
    with pytest.raises(OmnigentError) as rmdir_exc:
        service.delete_entry(fid, "empty_moving", recursive=True)
    monkeypatch.undo()
    assert rmdir_exc.value.code == ErrorCode.INVALID_INPUT
    assert lstat_moved
    assert (empty_moved / "leaf").is_dir()


def test_search_excludes_git_base_symlink_and_dedups_real_dir(tmp_path: Path) -> None:
    service, fid, root, _ = _service_with_root(tmp_path)
    git_dir = root / "repo" / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "config").write_text("core", encoding="utf-8")
    (root / "git_alias").symlink_to("repo/.git")
    (root / "git_file_alias").symlink_to("repo/.git/config")
    worktree_dir = root / "worktree"
    worktree_dir.mkdir()
    (worktree_dir / ".git").write_text("gitdir: ../repo/.git/worktrees/wt\n", encoding="utf-8")

    z_dir = root / "z_real"
    z_dir.mkdir()
    (z_dir / "needle.txt").write_text("ok", encoding="utf-8")
    (root / "a_link").symlink_to("z_real")
    (root / "shared_target.txt").write_text("shared", encoding="utf-8")
    (root / "b_file_link.txt").symlink_to("shared_target.txt")
    (root / "c_file_link.txt").symlink_to("shared_target.txt")

    assert service.search_entries(fid, "repo/.git", query="config").data == ()
    assert service.search_entries(fid, "git_alias", query="config").data == ()
    assert service.search_entries(fid, query="config").data == ()
    assert service.search_entries(fid, query=".git").data == ()

    hits = service.search_entries(fid, query="needle.txt")
    assert [item.path for item in hits.data] == ["a_link/needle.txt"]
    dedup_file_hits = service.search_entries(fid, query=".txt")
    assert [item.path for item in dedup_file_hits.data] == [
        "a_link/needle.txt",
        "b_file_link.txt",
    ]
    # Unmatched file aliases must not claim the target inode before query filtering.
    exact_real_hits = service.search_entries(fid, query="shared_target.txt")
    assert [item.path for item in exact_real_hits.data] == ["shared_target.txt"]


def test_upload_overwrite_rejects_escaping_symlink_and_vanishing_dest_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, fid, root, outside = _service_with_root(tmp_path)
    (root / "bad-link.txt").symlink_to(outside / "secret.txt")

    with pytest.raises(OmnigentError) as exc_info:
        service.prepare_upload_target(fid, "", "bad-link.txt", overwrite=True)
    assert exc_info.value.code == ErrorCode.INVALID_INPUT

    # Escaping leaf symlink appearing mid-upload is rejected at finalize_upload.
    staged = service.prepare_upload_target(fid, "", "swapped.txt", overwrite=True)
    staged.write_chunk(b"fresh")
    (root / "swapped.txt").symlink_to(outside / "secret.txt")
    with pytest.raises(OmnigentError) as fin_exc:
        service.finalize_upload(staged)
    assert fin_exc.value.code == ErrorCode.INVALID_INPUT
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "top-secret"

    # Retargeted parent directory symlink mid-upload is detected at finalize_upload.
    (root / "dir_a").mkdir()
    (root / "dir_b").mkdir()
    (root / "link_dir").symlink_to("dir_a")
    staged_parent = service.prepare_upload_target(fid, "link_dir", "note.txt", overwrite=True)
    staged_parent.write_chunk(b"note")
    (root / "link_dir").unlink()
    (root / "link_dir").symlink_to("dir_b")
    with pytest.raises(OmnigentError) as p_exc:
        service.finalize_upload(staged_parent)
    assert p_exc.value.code == ErrorCode.CONFLICT
    assert not (root / "dir_a" / "note.txt").exists()
    assert not (root / "dir_b" / "note.txt").exists()

    # Exercise link collision (FileExistsError) -> vanish before lstat -> retry -> created=True.
    vanish_target = root / "vanish.txt"
    vanish_target.write_text("old", encoding="utf-8")
    staged_vanish = service.prepare_upload_target(fid, "", "vanish.txt", overwrite=True)
    staged_vanish.write_chunk(b"replacement")
    orig_os_link = shared_folders_mod.os.link
    link_attempts = 0

    def _collide_then_vanish(
        src: Any,
        dst: Any,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal link_attempts
        if dst == "vanish.txt":
            link_attempts += 1
            try:
                orig_os_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            except FileExistsError:
                if link_attempts == 1 and vanish_target.exists():
                    vanish_target.unlink()
                raise
            return
        orig_os_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(shared_folders_mod.os, "link", _collide_then_vanish)
    entry, created = service.finalize_upload(staged_vanish)
    assert link_attempts == 2
    assert created is True
    assert entry.bytes == len(b"replacement")
    assert vanish_target.read_bytes() == b"replacement"
    monkeypatch.undo()

    # Staging directory is blocked by internal prefix (case-insensitive) and inode.
    for bad_stg in (".omnigent-tmp-staging", ".OMNIGENT-TMP-STAGING"):
        with pytest.raises(OmnigentError) as stg_exc:
            service.list_entries(fid, bad_stg)
        assert stg_exc.value.code == ErrorCode.INVALID_INPUT

    # Even if staging dir inode is given an ordinary name on disk, its inode stays isolated.
    staging_path = root / ".omnigent-tmp-staging"
    renamed_staging = root / "renamed_staging"
    staging_path.rename(renamed_staging)
    try:
        assert all(item.name != "renamed_staging" for item in service.list_entries(fid).data)
        with pytest.raises(OmnigentError) as ren_exc:
            service.list_entries(fid, "renamed_staging")
        assert ren_exc.value.code == ErrorCode.INVALID_INPUT
    finally:
        renamed_staging.rename(staging_path)

    # Nested mount simulation: stage directly in dst parent, even with read-only mount root.
    mnt_dir = root / "nested_mnt"
    mnt_sub = mnt_dir / "work_sub"
    mnt_replace = mnt_dir / "replace_sub"
    mnt_tamper = mnt_dir / "tamper_sub"
    mnt_late = mnt_dir / "late_sub"
    mnt_walk = mnt_dir / "walk_sub"
    mnt_race = mnt_dir / "race_sub"
    mnt_discard = mnt_dir / "discard_sub"
    mnt_sub.mkdir(parents=True)
    mnt_replace.mkdir(parents=True)
    mnt_tamper.mkdir(parents=True)
    mnt_late.mkdir(parents=True)
    mnt_walk.mkdir(parents=True)
    mnt_race.mkdir(parents=True)
    mnt_discard.mkdir(parents=True)
    mnt_src = root / "src_tree"
    mnt_src.mkdir()
    (mnt_src / "file.txt").write_text("hello-mnt", encoding="utf-8")
    mnt_late_ino = os.stat(mnt_late).st_ino
    submount_inos = {
        os.stat(mnt_dir).st_ino,
        os.stat(mnt_sub).st_ino,
        os.stat(mnt_replace).st_ino,
        os.stat(mnt_tamper).st_ino,
        mnt_late_ino,
        os.stat(mnt_walk).st_ino,
        os.stat(mnt_race).st_ino,
        os.stat(mnt_discard).st_ino,
    }
    orig_fstat = shared_folders_mod.os.fstat

    def _submount_fstat(fd: int) -> os.stat_result:
        st = orig_fstat(fd)
        if st.st_ino in submount_inos:
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev + 999, *st[3:]))
        return st

    monkeypatch.setattr(shared_folders_mod.os, "fstat", _submount_fstat)
    os.chmod(mnt_dir, 0o555)
    try:
        mnt_upload = service.prepare_upload_target(fid, "nested_mnt/work_sub", "up.txt")
        mnt_upload.write_chunk(b"on-mount")
        assert mnt_upload.temp_path.parent == (mnt_sub.resolve() / ".omnigent-tmp-staging")
        service.finalize_upload(mnt_upload)
        assert (mnt_sub / "up.txt").read_bytes() == b"on-mount"
        assert not (mnt_sub / ".omnigent-tmp-staging").exists()

        service.copy(fid, "src_tree/file.txt", "nested_mnt/work_sub/copied.txt")
        assert (mnt_sub / "copied.txt").read_text(encoding="utf-8") == "hello-mnt"
        assert not (mnt_sub / ".omnigent-tmp-staging").exists()

        service.copy(fid, "src_tree", "nested_mnt/work_sub/copied_dir")
        assert (mnt_sub / "copied_dir" / "file.txt").read_text(encoding="utf-8") == "hello-mnt"
        assert not (mnt_sub / ".omnigent-tmp-staging").exists()
    finally:
        os.chmod(mnt_dir, 0o755)

    # Emptied destination subdirectories on the nested mount can be deleted or replaced.
    service.delete_entry(fid, "nested_mnt/work_sub/up.txt")
    service.delete_entry(fid, "nested_mnt/work_sub/copied.txt")
    service.delete_entry(fid, "nested_mnt/work_sub/copied_dir", recursive=True)
    service.delete_entry(fid, "nested_mnt/work_sub", recursive=False)
    assert not mnt_sub.exists()

    rep_up = service.prepare_upload_target(fid, "nested_mnt/replace_sub", "temp.txt")
    rep_up.write_chunk(b"tmp")
    service.finalize_upload(rep_up)
    service.delete_entry(fid, "nested_mnt/replace_sub/temp.txt")
    assert not (mnt_replace / ".omnigent-tmp-staging").exists()
    service.copy(fid, "src_tree", "nested_mnt/replace_sub", on_conflict="replace")
    assert (mnt_replace / "file.txt").read_text(encoding="utf-8") == "hello-mnt"

    # Identity guard: displaced staging stays inside root so identity check alone rejects decoy.
    tamper_up = service.prepare_upload_target(fid, "nested_mnt/tamper_sub", "t.txt")
    tamper_stg_id = tamper_up.staging_dir_id
    assert tamper_stg_id is not None and tamper_stg_id in service._staging_ids()
    real_tamper_stg = mnt_tamper / ".omnigent-tmp-staging"
    swapped_stg = root / "swapped_staging"
    real_tamper_stg.rename(swapped_stg)
    real_tamper_stg.mkdir()
    service.abort_upload(tamper_up)
    assert real_tamper_stg.is_dir()
    assert swapped_stg.is_dir()
    assert tamper_stg_id in service._staging_ids()

    # Late anchor escape: moving anchor outside root during _lstat_at aborts before rmdir.
    late_up = service.prepare_upload_target(fid, "nested_mnt/late_sub", "l.txt")
    late_stg_id = late_up.staging_dir_id
    assert late_stg_id is not None and late_stg_id in service._staging_ids()
    moved_late = outside / "moved_late_sub"
    orig_retire_lstat = shared_folders_mod._lstat_at
    retire_lstat_moved = False

    def _move_anchor_after_lstat(dir_fd: int, name: str) -> os.stat_result:
        nonlocal retire_lstat_moved
        st = orig_retire_lstat(dir_fd, name)
        if (
            name == ".omnigent-tmp-staging"
            and orig_fstat(dir_fd).st_ino == mnt_late_ino
            and mnt_late.exists()
        ):
            retire_lstat_moved = True
            os.rename(mnt_late, moved_late)
        return st

    monkeypatch.setattr(shared_folders_mod, "_lstat_at", _move_anchor_after_lstat)
    service.abort_upload(late_up)
    monkeypatch.undo()
    assert retire_lstat_moved
    assert (moved_late / ".omnigent-tmp-staging").is_dir()
    assert late_stg_id in service._staging_ids()

    # Walk-window swap: replacing staging entry during ancestry walk is caught before rmdir.
    monkeypatch.setattr(shared_folders_mod.os, "fstat", _submount_fstat)
    walk_up = service.prepare_upload_target(fid, "nested_mnt/walk_sub", "w.txt")
    walk_stg_id = walk_up.staging_dir_id
    assert walk_stg_id is not None and walk_stg_id in service._staging_ids()
    walk_stg = mnt_walk / ".omnigent-tmp-staging"
    walk_swapped = root / "walk_swapped"
    orig_verify_walk = shared_folders_mod._verify_dir_beneath_root
    swapped_in_walk = False

    def _swap_during_walk(dir_fd: int, root_id: tuple[int, int]) -> None:
        nonlocal swapped_in_walk
        orig_verify_walk(dir_fd, root_id)
        if orig_fstat(dir_fd).st_ino == walk_stg_id[1] and walk_stg.exists():
            swapped_in_walk = True
            walk_stg.rename(walk_swapped)
            walk_stg.mkdir()

    monkeypatch.setattr(shared_folders_mod, "_verify_dir_beneath_root", _swap_during_walk)
    service.abort_upload(walk_up)
    monkeypatch.undo()
    assert swapped_in_walk
    assert walk_stg.is_dir()
    assert walk_swapped.is_dir()
    assert walk_stg_id in service._staging_ids()

    # Microsecond swap inside rmdir: decoy removed, original staging still linked -> keep ID.
    monkeypatch.setattr(shared_folders_mod.os, "fstat", _submount_fstat)
    race_up = service.prepare_upload_target(fid, "nested_mnt/race_sub", "r.txt")
    race_stg_id = race_up.staging_dir_id
    assert race_stg_id is not None and race_stg_id in service._staging_ids()
    race_stg = mnt_race / ".omnigent-tmp-staging"
    race_escaped = root / "race_escaped"
    orig_rmdir = shared_folders_mod.os.rmdir
    swapped_before_rmdir = False

    def _swap_right_at_rmdir(path: Any, *, dir_fd: int | None = None) -> None:
        nonlocal swapped_before_rmdir
        if path == ".omnigent-tmp-staging" and race_stg.exists():
            swapped_before_rmdir = True
            race_stg.rename(race_escaped)
            race_stg.mkdir()
        orig_rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(shared_folders_mod.os, "rmdir", _swap_right_at_rmdir)
    service.abort_upload(race_up)
    monkeypatch.undo()
    assert swapped_before_rmdir
    assert not race_stg.exists()
    assert race_escaped.is_dir()
    assert race_stg_id in service._staging_ids()

    # Positive kernel unlink proof (Linux st_nlink == 0 after rmdir) discards the staging ID.
    monkeypatch.setattr(shared_folders_mod.os, "fstat", _submount_fstat)
    discard_up = service.prepare_upload_target(fid, "nested_mnt/discard_sub", "d.txt")
    discard_stg_id = discard_up.staging_dir_id
    assert discard_stg_id is not None and discard_stg_id in service._staging_ids()
    discard_stg = mnt_discard / ".omnigent-tmp-staging"

    def _linux_unlinked_fstat(fd: int) -> os.stat_result:
        st = _submount_fstat(fd)
        if st.st_ino == discard_stg_id[1] and not discard_stg.exists():
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, 0, *st[4:]))
        return st

    monkeypatch.setattr(shared_folders_mod.os, "fstat", _linux_unlinked_fstat)
    service.abort_upload(discard_up)
    monkeypatch.undo()
    assert not discard_stg.exists()
    assert discard_stg_id not in service._staging_ids()


def test_bind_mount_same_dev_distinct_mnt_id_stages_locally_and_mkdir_races_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chown_calls: list[tuple[Path, int, int]] = []
    service, fid, root, _ = _service_with_root(tmp_path, is_root=True, chown_calls=chown_calls)
    bind_dir = root / "nested_bind"
    bind_sub = bind_dir / "sub"
    bind_sub.mkdir(parents=True)
    bind_inos = {os.stat(bind_dir).st_ino, os.stat(bind_sub).st_ino}
    orig_fstat = os.fstat
    orig_open = builtins.open

    def _fdinfo_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, str) and file.startswith("/proc/self/fdinfo/"):
            fd = int(file.rsplit("/", 1)[1])
            mnt_id = 902 if orig_fstat(fd).st_ino in bind_inos else 101
            return io.StringIO(f"pos:\t0\nflags:\t02000000\nmnt_id:\t{mnt_id}\n")
        return orig_open(file, *args, **kwargs)

    monkeypatch.setattr(shared_folders_mod.sys, "platform", "linux")
    monkeypatch.setattr(builtins, "open", _fdinfo_open)

    staged = service.prepare_upload_target(fid, "nested_bind/sub", "bind.txt")
    staged.write_chunk(b"same-dev-bind")
    assert staged.temp_path.parent == (bind_sub.resolve() / ".omnigent-tmp-staging")
    service.finalize_upload(staged)
    assert (bind_sub / "bind.txt").read_bytes() == b"same-dev-bind"
    assert not (bind_sub / ".omnigent-tmp-staging").exists()
    monkeypatch.undo()

    # mkdir(parents=True): replacing just-created child with staging inode blocks chown.
    root_prep = service.prepare_upload_target(fid, "", "seed.txt")
    root_prep.write_chunk(b"seed")
    service.finalize_upload(root_prep)
    root_staging = root / ".omnigent-tmp-staging"
    assert root_staging.is_dir()
    orig_mkdir = shared_folders_mod.os.mkdir

    def _swap_created_child(path: Any, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        orig_mkdir(path, mode, dir_fd=dir_fd)
        if path == "b" and dir_fd is not None:
            os.rmdir("b", dir_fd=dir_fd)
            root_staging.rename(root / "a" / "b")

    monkeypatch.setattr(shared_folders_mod.os, "mkdir", _swap_created_child)
    chown_calls.clear()
    with pytest.raises(OmnigentError) as mk_exc:
        service.mkdir(fid, "a/b/c", parents=True)
    monkeypatch.undo()
    assert mk_exc.value.code == ErrorCode.INVALID_INPUT
    assert all(p.name != "b" for p, _, _ in chown_calls)
    (root / "a" / "b").rename(root_staging)

    # mkdir(parents=True): failure in os.fstat after opening child closes the child fd.
    orig_open_dir_fd = shared_folders_mod._open_dir_fd
    orig_mkdir_fstat = shared_folders_mod.os.fstat
    opened_child_fds: list[int] = []

    def _tracked_open_dir(
        path_or_name: Any, *, dir_fd: int | None = None, follow_symlinks: bool = False
    ) -> int:
        fd = orig_open_dir_fd(path_or_name, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if path_or_name == "z":
            opened_child_fds.append(fd)
        return fd

    def _fail_child_fstat(fd: int) -> os.stat_result:
        if fd in opened_child_fds:
            raise OSError(5, "injected fstat error")
        return orig_mkdir_fstat(fd)

    monkeypatch.setattr(shared_folders_mod, "_open_dir_fd", _tracked_open_dir)
    monkeypatch.setattr(shared_folders_mod.os, "fstat", _fail_child_fstat)
    with pytest.raises(OSError):
        service.mkdir(fid, "x/z/w", parents=True)
    monkeypatch.undo()
    assert len(opened_child_fds) == 1
    with pytest.raises(OSError) as fd_exc:
        os.fstat(opened_child_fds[0])
    assert fd_exc.value.errno == errno.EBADF


def test_cross_instance_settings_cas_uses_shared_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "share"
    root.mkdir()
    data_dir = tmp_path / "data"
    svc1 = SharedFoldersService([root], data_dir=data_dir)
    svc2 = SharedFoldersService([root], data_dir=data_dir)
    fid = folder_id_for_root(root.resolve())

    events: list[str] = []
    svc1_inside_lock = threading.Event()
    release_svc1 = threading.Event()
    t2_waiting_flock = threading.Event()
    t1_id: int | None = None
    t2_id: int | None = None

    orig_read_1 = svc1._read_storage_unlocked
    orig_read_2 = svc2._read_storage_unlocked
    orig_atomic_write = shared_folders_mod.atomic_write_json
    assert shared_folders_mod._fcntl is not None
    flock_mod = shared_folders_mod._fcntl
    orig_flock = flock_mod.flock

    def _observed_flock(fd: int, op: int) -> None:
        is_t2_ex = t2_id is not None and threading.get_ident() == t2_id and op == flock_mod.LOCK_EX
        if is_t2_ex:
            events.append("t2_wait_flock")
            t2_waiting_flock.set()
        orig_flock(fd, op)
        if is_t2_ex:
            events.append("t2_got_flock")

    def _observed_write(path: Path, payload: Any) -> None:
        orig_atomic_write(path, payload)
        if t1_id is not None and threading.get_ident() == t1_id:
            events.append("t1_write")

    def _paused_read_1() -> tuple[dict[str, Any], bool]:
        events.append("t1_read")
        result = orig_read_1()
        svc1_inside_lock.set()
        assert release_svc1.wait(timeout=5.0)
        return result

    def _tracked_read_2() -> tuple[dict[str, Any], bool]:
        events.append("t2_read")
        return orig_read_2()

    monkeypatch.setattr(shared_folders_mod._fcntl, "flock", _observed_flock)
    monkeypatch.setattr(shared_folders_mod, "atomic_write_json", _observed_write)
    monkeypatch.setattr(svc1, "_read_storage_unlocked", _paused_read_1)
    monkeypatch.setattr(svc2, "_read_storage_unlocked", _tracked_read_2)

    errors: list[BaseException] = []
    results: list[int] = []

    def _run_1() -> None:
        nonlocal t1_id
        t1_id = threading.get_ident()
        try:
            updated = svc1.update_settings(
                fid,
                alias="First",
                hosts={},
                other_hosts="read",
                expected_revision=1,
                updated_by="admin@example.test",
            )
            results.append(updated.revision)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def _run_2() -> None:
        nonlocal t2_id
        t2_id = threading.get_ident()
        try:
            svc2.update_settings(
                fid,
                alias="Stale",
                hosts={},
                other_hosts="none",
                expected_revision=1,
                updated_by="admin@example.test",
            )
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_run_1)
    t1.start()
    assert svc1_inside_lock.wait(timeout=5.0)

    t2 = threading.Thread(target=_run_2)
    t2.start()
    assert t2_waiting_flock.wait(timeout=5.0)
    assert "t2_got_flock" not in events
    assert "t2_read" not in events

    release_svc1.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert results == [2]
    assert events == ["t1_read", "t2_wait_flock", "t1_write", "t2_got_flock", "t2_read"]
    assert len(errors) == 1
    assert isinstance(errors[0], OmnigentError)
    assert errors[0].code == ErrorCode.CONFLICT
    assert svc2.get_settings(fid).alias == "First"
    assert svc2.get_settings(fid).revision == 2
