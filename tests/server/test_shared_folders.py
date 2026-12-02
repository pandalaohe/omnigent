"""Unit tests for confinement, atomic writes, ownership seam, and settings revisions."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from omnigent.errors import ErrorCode, OmnigentError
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
    assert [p.name for p in root.iterdir()] == ["shared.bin"]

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
    assert sorted(p.name for p in root.iterdir()) == ["race.txt", "shared.bin"]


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

    # Copy applies root uid:gid to EVERY new dir and EVERY staged file before publishing tree.
    chown_calls_root.clear()
    service_root.copy(fid_root, "nested", "nested-copy")
    assert len(chown_calls_root) == 4
    assert all(
        uid == expected_stat.st_uid and gid == expected_stat.st_gid
        for _, uid, gid in chown_calls_root
    )
    # 2 dirs (`staging_root` and `staging_root/child`) + 2 staged temp files inside those dirs.
    dir_chowns = [
        path
        for path, _, _ in chown_calls_root
        if path.name.startswith(".omnigent-tmp-dir-") or path.name == "child"
    ]
    file_chowns = [
        path
        for path, _, _ in chown_calls_root
        if path.name.startswith(".omnigent-tmp-")
        and not path.name.startswith(".omnigent-tmp-dir-")
    ]
    assert len(dir_chowns) == 2
    staging_roots = [path for path in dir_chowns if path.name.startswith(".omnigent-tmp-dir-")]
    assert len(staging_roots) == 1
    assert any(path.name == "child" and path.parent == staging_roots[0] for path in dir_chowns)
    assert len(file_chowns) == 2
    assert {path.parent.name for path in file_chowns} == {staging_roots[0].name, "child"}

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
    assert not any(p.name.startswith(".omnigent-tmp-") for p in root_dir.iterdir())


def test_fifo_nonblocking_rejected_and_recursive_delete_confined(tmp_path: Path) -> None:
    service, fid, root, outside = _service_with_root(tmp_path)
    os.mkfifo(root / "pipe.fifo")
    with pytest.raises(OmnigentError) as exc_info:
        service.read_content(fid, "pipe.fifo")
    assert exc_info.value.code == ErrorCode.INVALID_INPUT

    folder_to_del = root / "victim"
    (folder_to_del / "nested").mkdir(parents=True)
    (folder_to_del / "nested" / "payload.bin").write_bytes(b"abcde")
    (folder_to_del / "good-link").symlink_to("../outside-placeholder")
    result = service.delete_entry(fid, "victim", recursive=True)
    assert result.bytes_deleted == 5
    assert result.entries_deleted == 4
    assert not folder_to_del.exists()
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "top-secret"


def test_search_excludes_git_base_symlink_and_dedups_real_dir(tmp_path: Path) -> None:
    service, fid, root, _ = _service_with_root(tmp_path)
    git_dir = root / "repo" / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "config").write_text("core", encoding="utf-8")
    (root / "git_alias").symlink_to("repo/.git")

    z_dir = root / "z_real"
    z_dir.mkdir()
    (z_dir / "needle.txt").write_text("ok", encoding="utf-8")
    (root / "a_link").symlink_to("z_real")

    assert service.search_entries(fid, "repo/.git", query="config").data == ()
    assert service.search_entries(fid, "git_alias", query="config").data == ()
    assert service.search_entries(fid, query="config").data == ()

    hits = service.search_entries(fid, query="needle.txt")
    assert [item.path for item in hits.data] == ["a_link/needle.txt"]


def test_cross_instance_settings_cas_uses_shared_lock(tmp_path: Path) -> None:
    root = tmp_path / "share"
    root.mkdir()
    data_dir = tmp_path / "data"
    svc1 = SharedFoldersService([root], data_dir=data_dir)
    svc2 = SharedFoldersService([root], data_dir=data_dir)
    fid = folder_id_for_root(root.resolve())

    svc1.update_settings(
        fid,
        alias="First",
        hosts={},
        other_hosts="read",
        expected_revision=1,
        updated_by="admin@example.test",
    )
    with pytest.raises(OmnigentError) as exc_info:
        svc2.update_settings(
            fid,
            alias="Stale",
            hosts={},
            other_hosts="none",
            expected_revision=1,
            updated_by="admin@example.test",
        )
    assert exc_info.value.code == ErrorCode.CONFLICT
    assert svc2.get_settings(fid).revision == 2
