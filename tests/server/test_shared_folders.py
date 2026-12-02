"""Unit tests for confinement, atomic writes, ownership seam, and settings revisions."""

from __future__ import annotations

import os
import stat
from concurrent.futures import ThreadPoolExecutor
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


def test_concurrent_same_name_atomic_writes_leave_no_partial_file(tmp_path: Path) -> None:
    service, fid, root, _ = _service_with_root(tmp_path)
    payload_a = b"A" * 262_144
    payload_b = b"B" * 262_144

    def _write_upload(payload: bytes) -> None:
        folder, rel_dest, temp_path, dest_path, _ = service.prepare_upload_target(
            fid, "", "shared.bin", overwrite=True
        )
        with temp_path.open("wb") as fh:
            for offset in range(0, len(payload), 16_384):
                fh.write(payload[offset : offset + 16_384])
            fh.flush()
        service.finalize_upload(folder, rel_dest, temp_path, dest_path)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(_write_upload, payload_a if index % 2 == 0 else payload_b)
            for index in range(16)
        ]
        for fut in futures:
            fut.result()

    final_bytes = (root / "shared.bin").read_bytes()
    assert final_bytes in (payload_a, payload_b)
    # No lingering temp files left behind.
    assert [p.name for p in root.iterdir()] == ["shared.bin"]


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
    folder, rel_dest, temp_path, dest_path, _ = service_root.prepare_upload_target(
        fid_root, "nested", "data.txt"
    )
    temp_path.write_bytes(b"payload")
    mode_before = stat.S_IMODE(os.lstat(temp_path).st_mode)
    service_root.finalize_upload(folder, rel_dest, temp_path, dest_path)
    assert chown_calls_root == [(temp_path, expected_stat.st_uid, expected_stat.st_gid)]
    assert stat.S_IMODE(os.lstat(dest_path).st_mode) == mode_before

    # copy applies root uid:gid to new copied dir + file.
    chown_calls_root.clear()
    service_root.copy(fid_root, "nested", "nested-copy")
    copied_targets = [path for path, uid, gid in chown_calls_root]
    assert root_dir.resolve() / "nested-copy" in copied_targets
    assert root_dir.resolve() / "nested-copy" / "child" in copied_targets
    assert any(
        uid == expected_stat.st_uid and gid == expected_stat.st_gid
        for _, uid, gid in chown_calls_root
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
