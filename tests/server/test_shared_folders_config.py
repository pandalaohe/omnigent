"""Tests for ``shared_folders`` server config parsing and startup settings reconciliation."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omnigent.server.server_config import SHARED_FOLDERS_ENV, resolve_shared_folders
from omnigent.server.shared_folders import SharedFoldersService, folder_id_for_root


def test_empty_config_and_env_yields_no_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SHARED_FOLDERS_ENV, raising=False)
    assert resolve_shared_folders({}) == ()


def test_config_list_and_multiline_parsing_with_canonicalization(tmp_path: Path) -> None:
    dir_a = tmp_path / "alpha"
    dir_b = tmp_path / "beta"
    dir_a.mkdir()
    dir_b.mkdir()
    link_b = tmp_path / "beta-link"
    link_b.symlink_to(dir_b)

    from_list = resolve_shared_folders({"shared_folders": [str(dir_a), str(link_b)]})
    assert from_list == (dir_a.resolve(), dir_b.resolve())

    from_multiline = resolve_shared_folders({"shared_folders": f"\n  {dir_a}  \n\n  {dir_b}\n"})
    assert from_multiline == (dir_a.resolve(), dir_b.resolve())


def test_env_fallback_and_explicit_empty_config_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dir_a = tmp_path / "share-a"
    dir_b = tmp_path / "share-b"
    dir_a.mkdir()
    dir_b.mkdir()
    monkeypatch.setenv(SHARED_FOLDERS_ENV, f"{dir_a}:{dir_b}:")

    assert resolve_shared_folders({}) == (dir_a.resolve(), dir_b.resolve())
    assert resolve_shared_folders({"shared_folders": []}) == ()


@pytest.mark.parametrize(
    "bad_value",
    [
        "relative/path",
        ["/tmp/ok", "still-relative"],
        ["/tmp/bad\x00path"],
        [123],
        {"path": "/tmp/nope"},
    ],
)
def test_invalid_shared_folders_entries_raise_clear_error(
    bad_value: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHARED_FOLDERS_ENV, raising=False)
    with pytest.raises(ValueError):
        resolve_shared_folders({"shared_folders": bad_value})


def test_file_root_fails_startup(tmp_path: Path) -> None:
    regular = tmp_path / "not-a-dir.txt"
    regular.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        resolve_shared_folders({"shared_folders": [str(regular)]})


def test_duplicate_roots_including_symlink_fail_startup(tmp_path: Path) -> None:
    dir_a = tmp_path / "datasets"
    dir_a.mkdir()
    alias = tmp_path / "datasets-alias"
    alias.symlink_to(dir_a)

    with pytest.raises(ValueError, match="Duplicate"):
        resolve_shared_folders({"shared_folders": [str(dir_a), str(dir_a)]})

    with pytest.raises(ValueError, match="Duplicate"):
        resolve_shared_folders({"shared_folders": [str(dir_a), str(alias)]})


def test_overlapping_roots_fail_startup_in_both_directions(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    child = parent / "sub"
    child.mkdir(parents=True)
    symlink_child = tmp_path / "linked-sub"
    symlink_child.symlink_to(child)

    with pytest.raises(ValueError, match="Overlapping"):
        resolve_shared_folders({"shared_folders": [str(parent), str(child)]})

    with pytest.raises(ValueError, match="Overlapping"):
        resolve_shared_folders({"shared_folders": [str(child), str(parent)]})

    with pytest.raises(ValueError, match="Overlapping"):
        resolve_shared_folders({"shared_folders": [str(parent), str(symlink_child)]})


def test_startup_drops_removed_roots_voids_intents_and_readd_starts_at_none(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    root_a = tmp_path / "alpha"
    root_b = tmp_path / "beta"
    root_a.mkdir()
    root_b.mkdir()

    service = SharedFoldersService([root_a, root_b], data_dir=data_dir)
    fid_a = folder_id_for_root(root_a.resolve())
    fid_b = folder_id_for_root(root_b.resolve())
    service.update_settings(
        fid_a,
        alias="Custom Alpha",
        hosts={"host_1": "write"},
        other_hosts="read",
        expected_revision=1,
        updated_by="admin@example.com",
    )

    # Inject pending delete intents for both folders to check pruning on removal.
    payload = json.loads(service.settings_path.read_text(encoding="utf-8"))
    payload["delete_intents"] = {
        "del_a": {"root": str(root_a.resolve()), "folder_id": fid_a},
        "del_b": {"root": str(root_b.resolve()), "folder_id": fid_b},
    }
    service.settings_path.write_text(json.dumps(payload), encoding="utf-8")

    # Restart without root_a: settings and delete intent for root_a are dropped; root_b stays.
    service_without_a = SharedFoldersService([root_b], data_dir=data_dir)
    stored = json.loads(service_without_a.settings_path.read_text(encoding="utf-8"))
    assert str(root_a.resolve()) not in stored["folders"]
    assert str(root_b.resolve()) in stored["folders"]
    assert "del_a" not in stored["delete_intents"]
    assert "del_b" in stored["delete_intents"]

    # Re-add root_a: starts cleanly at other_hosts="none", empty hosts, default alias, rev 1.
    service_readded = SharedFoldersService([root_a, root_b], data_dir=data_dir)
    fresh_a = service_readded.get_settings(fid_a)
    assert fresh_a.alias == "alpha"
    assert fresh_a.hosts == {}
    assert fresh_a.other_hosts == "none"
    assert fresh_a.revision == 1


def test_unconfigured_startup_does_not_create_settings_file_when_absent(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    service = SharedFoldersService([], data_dir=data_dir)
    assert not service.is_configured
    assert not service.settings_path.exists()


def test_case_insensitive_alias_and_overlap_fail_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    share = tmp_path / "ShareDir"
    nested = share / "Nested"
    nested.mkdir(parents=True)

    # On case-insensitive filesystems (e.g. macOS APFS), mixed-case aliases resolve to the
    # same inode immediately; verify directly when present, and also verify inode matching
    # deterministically via os.stat on case-sensitive filesystems.
    alias_same = tmp_path / "sharedir"
    alias_nested = alias_same / "nested"
    if alias_same.exists():
        with pytest.raises(ValueError, match="Duplicate"):
            resolve_shared_folders({"shared_folders": [str(share), str(alias_same)]})
        with pytest.raises(ValueError, match="Overlapping"):
            resolve_shared_folders({"shared_folders": [str(share), str(alias_nested)]})

    other = tmp_path / "OtherMount"
    other.mkdir()
    other_resolved = str(other.resolve())
    real_stat = os.stat
    share_stat = real_stat(share)

    def _alias_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if (
            not args
            and not kwargs
            and isinstance(path, (str, os.PathLike))
            and os.fspath(path) == other_resolved
        ):
            return share_stat
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type,call-overload]

    monkeypatch.setattr(os, "stat", _alias_stat)
    with pytest.raises(ValueError, match="Duplicate"):
        resolve_shared_folders({"shared_folders": [str(share), str(other)]})


def test_disabled_startup_preserves_malformed_settings_file(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    settings_file = data_dir / "shared_folders.json"
    corrupt_payload = "{not valid json"
    settings_file.write_text(corrupt_payload, encoding="utf-8")

    service = SharedFoldersService([], data_dir=data_dir)
    assert not service.is_configured
    assert settings_file.read_text(encoding="utf-8") == corrupt_payload

    root = tmp_path / "share"
    root.mkdir()
    with pytest.raises(RuntimeError):
        SharedFoldersService([root], data_dir=data_dir)
    assert settings_file.read_text(encoding="utf-8") == corrupt_payload
