"""Route-level tests for ``/v1/server-folders`` endpoints via ``create_app``."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import shared_folders as shared_folders_module
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.server_config import SHARED_FOLDERS_ENV, parse_filesystem_attachment_policy
from omnigent.server.shared_folders import (
    FOLDER_SETTINGS_FILENAME,
    SharedFoldersService,
    StagedUpload,
    folder_id_for_root,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.polling import poll_until_async

_ADMIN = "admin@example.test"
_USER = "member@example.test"
_LISTED_ADMIN = "listed-admin@example.test"


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "OMNIGENT_ADMIN_CREDENTIALS_PATH",
        str(tmp_path / "data" / "admin-credentials"),
    )
    monkeypatch.delenv(SHARED_FOLDERS_ENV, raising=False)
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "")


def _build_test_app(
    db_uri: str,
    tmp_path: Path,
    *,
    shared_folders: list[str] | None = None,
    admins: list[str] | None = None,
    with_auth: bool = True,
) -> tuple[
    FastAPI,
    SqlAlchemyConversationStore,
    SqlAlchemyFileStore,
    LocalArtifactStore,
    SqlAlchemyPermissionStore | None,
]:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri) if with_auth else None
    if permission_store is not None:
        permission_store.ensure_user(_ADMIN, is_admin=True)
        permission_store.ensure_user(_USER)
        permission_store.ensure_user(_LISTED_ADMIN)

    config: dict[str, object] = {}
    if shared_folders is not None:
        config["shared_folders"] = shared_folders

    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header") if with_auth else None,
        admins=admins,
        server_config=config,
    )
    return app, conversation_store, file_store, artifact_store, permission_store


def _client(
    app: FastAPI,
    email: str | None = None,
    cookies: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    headers = {"X-Forwarded-Email": email} if email else {}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=headers,
        cookies=cookies,
    )


@pytest.mark.asyncio
async def test_unconfigured_shared_folders_returns_404_everywhere(
    db_uri: str, tmp_path: Path
) -> None:
    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=None)
    assert not (tmp_path / "data" / FOLDER_SETTINGS_FILENAME).exists()

    async with _client(app, _ADMIN) as admin:
        assert (await admin.get("/health")).status_code == 200
        routes = [
            ("GET", "/v1/server-folders"),
            ("GET", "/v1/server-folders/sf_deadbeef/entries"),
            ("GET", "/v1/server-folders/sf_deadbeef/content/file.txt"),
            ("POST", "/v1/server-folders/sf_deadbeef/upload"),
            ("POST", "/v1/server-folders/sf_deadbeef/mkdir"),
            ("POST", "/v1/server-folders/sf_deadbeef/move"),
            ("POST", "/v1/server-folders/sf_deadbeef/copy"),
            ("DELETE", "/v1/server-folders/sf_deadbeef/entries/file.txt"),
            ("GET", "/v1/server-folders/sf_deadbeef/search?q=file"),
            ("GET", "/v1/server-folders/sf_deadbeef/settings"),
            ("PUT", "/v1/server-folders/sf_deadbeef/settings"),
            ("POST", "/v1/server-folders/sf_deadbeef/import-attachment"),
        ]
        for method, path in routes:
            resp = await admin.request(method, path)
            assert resp.status_code == 404, (method, path, resp.text)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="shared folders require directory descriptors")
async def test_session_transfer_requires_admin_and_session_edit(
    db_uri: str, tmp_path: Path
) -> None:
    root = tmp_path / "shared"
    root.mkdir()
    (root / "original.bin").write_bytes(b"\xff\0")
    app, conversations, _, _, permissions = _build_test_app(
        db_uri,
        tmp_path,
        shared_folders=[str(root)],
        admins=[_LISTED_ADMIN],
    )
    assert permissions is not None
    member_session = conversations.create_conversation(title="Member session")
    listed_session = conversations.create_conversation(title="Listed admin session")
    permissions.grant(_USER, member_session.id, LEVEL_OWNER)
    permissions.grant(_LISTED_ADMIN, listed_session.id, LEVEL_EDIT)
    folder_id = folder_id_for_root(root.resolve())
    body = {
        "source": {"folder_id": folder_id, "path": "original.bin"},
        "destination": {"folder_id": folder_id, "path": "copied.bin"},
        "operation": "copy",
    }
    async with _client(app, _USER) as member:
        denied = await member.post(
            f"/v1/sessions/{member_session.id}/resources/files:transfer", json=body
        )
    assert denied.status_code == 403, denied.text
    assert not (root / "copied.bin").exists()
    async with _client(app, _LISTED_ADMIN) as listed_admin:
        denied = await listed_admin.post(
            f"/v1/sessions/{member_session.id}/resources/files:transfer", json=body
        )
        assert denied.status_code in (403, 404), denied.text
        allowed = await listed_admin.post(
            f"/v1/sessions/{listed_session.id}/resources/files:transfer", json=body
        )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json() == {"status": "done", "path": "copied.bin"}
    assert (root / "copied.bin").read_bytes() == b"\xff\0"
    assert (root / "original.bin").read_bytes() == b"\xff\0"


@pytest.mark.asyncio
async def test_configured_shared_folders_are_disabled_on_native_windows(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(shared_folders_module, "sys", SimpleNamespace(platform="win32"))
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    settings_path = data_dir / FOLDER_SETTINGS_FILENAME
    root = str(share_dir.resolve())
    original_settings = json.dumps(
        {
            "version": 1,
            "folders": {root: {"revision": 2, "hosts": {"host_one": "write"}}},
            "delete_intents": {
                "pending": {"root": root, "folder_id": folder_id_for_root(share_dir)}
            },
        }
    )
    settings_path.write_text(original_settings, encoding="utf-8")

    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=[str(share_dir)])

    async with _client(app, _ADMIN) as admin:
        assert (await admin.get("/health")).status_code == 200
        assert (await admin.get("/v1/server-folders")).status_code == 404
    assert settings_path.read_text(encoding="utf-8") == original_settings
    assert "Shared Folders are disabled on native Windows" in caplog.text
    assert "Run the server on Linux or macOS" in caplog.text


@pytest.mark.asyncio
async def test_list_route_admin_only_and_id_reveals_no_path(db_uri: str, tmp_path: Path) -> None:
    share_dir = tmp_path / "super-secret-mount-name" / "datasets"
    share_dir.mkdir(parents=True)
    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=[str(share_dir)])

    async with _client(app) as anon:
        assert (await anon.get("/v1/server-folders")).status_code == 401

    async with _client(app, _USER) as member:
        assert (await member.get("/v1/server-folders")).status_code == 403

    async with _client(app, _ADMIN, cookies={"omnigent_admin_view": "off"}) as non_admin_view:
        assert (await non_admin_view.get("/v1/server-folders")).status_code == 403

    async with _client(app, _ADMIN) as admin:
        resp = await admin.get("/v1/server-folders", params={"host_id": "host_one"})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["data"]) == 1
        item = body["data"][0]
        assert item["id"] == folder_id_for_root(share_dir.resolve())
        assert "super-secret-mount-name" not in item["id"]
        assert "datasets" not in item["id"]
        assert "/" not in item["id"]
        assert "path" not in item
        assert item["alias"] == "datasets"
        assert item["host_access"] == "none"
        assert item["other_hosts"] == "none"


@pytest.mark.asyncio
async def test_file_routes_crud_download_search_and_confinement(
    db_uri: str, tmp_path: Path
) -> None:
    share_dir = tmp_path / "shared-root"
    share_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("forbidden", encoding="utf-8")
    (share_dir / "hello.txt").write_text("hello world\n", encoding="utf-8")
    (share_dir / "binary.bin").write_bytes(b"\x00\x01\x02\x03")
    (share_dir / "evil-link").symlink_to("../outside/secret.txt")
    (share_dir / ".git").mkdir()
    (share_dir / ".git" / "config").write_text("git-internal", encoding="utf-8")

    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=[str(share_dir)])
    fid = folder_id_for_root(share_dir.resolve())

    async with _client(app, _ADMIN) as admin:
        # entries
        entries = (await admin.get(f"/v1/server-folders/{fid}/entries")).json()
        names = [e["name"] for e in entries["data"]]
        assert {"hello.txt", "binary.bin", "evil-link", ".git"}.issubset(set(names))

        # content preview (text, binary base64, ETag 304)
        text_resp = await admin.get(f"/v1/server-folders/{fid}/content/hello.txt")
        assert text_resp.status_code == 200
        assert text_resp.json()["encoding"] == "utf-8"
        assert text_resp.json()["content"] == "hello world\n"
        etag = text_resp.headers["etag"]
        assert (
            await admin.get(
                f"/v1/server-folders/{fid}/content/hello.txt",
                headers={"If-None-Match": etag},
            )
        ).status_code == 304

        bin_resp = await admin.get(f"/v1/server-folders/{fid}/content/binary.bin")
        assert bin_resp.status_code == 200
        assert bin_resp.json()["encoding"] == "base64"

        # streaming download + Range + X-Content-Type-Options
        dl = await admin.get(f"/v1/server-folders/{fid}/content/hello.txt?download=1")
        assert dl.status_code == 200
        assert dl.content == b"hello world\n"
        assert "attachment;" in dl.headers["content-disposition"]
        assert dl.headers["x-content-type-options"] == "nosniff"
        ranged = await admin.get(
            f"/v1/server-folders/{fid}/content/hello.txt?download=1",
            headers={"Range": "bytes=0-4"},
        )
        assert ranged.status_code == 206
        assert ranged.content == b"hello"

        # mkdir
        mk = await admin.post(
            f"/v1/server-folders/{fid}/mkdir",
            json={"path": "sub/deep", "parents": True},
        )
        assert mk.status_code == 201
        assert (share_dir / "sub" / "deep").is_dir()

        # upload inside nested dir
        up = await admin.post(
            f"/v1/server-folders/{fid}/upload/sub/deep",
            files={"file": ("uploaded.txt", b"streamed-data", "text/plain")},
        )
        assert up.status_code == 201
        assert up.json()["path"] == "sub/deep/uploaded.txt"
        assert (share_dir / "sub" / "deep" / "uploaded.txt").read_bytes() == b"streamed-data"

        # copy & move + rename conflict
        cp = await admin.post(
            f"/v1/server-folders/{fid}/copy",
            json={"source": "sub/deep/uploaded.txt", "destination": "sub/copied.txt"},
        )
        assert cp.status_code == 200
        mv = await admin.post(
            f"/v1/server-folders/{fid}/move",
            json={"source": "sub/copied.txt", "destination": "sub/renamed.txt"},
        )
        assert mv.status_code == 200
        conflict = await admin.post(
            f"/v1/server-folders/{fid}/move",
            json={"source": "hello.txt", "destination": "sub/renamed.txt"},
        )
        assert conflict.status_code == 409

        # search (includes matching folders, skips .git, excludes escaping symlinks)
        search_sub = await admin.get(f"/v1/server-folders/{fid}/search", params={"q": "deep"})
        assert search_sub.status_code == 200
        assert any(
            e["path"] == "sub/deep" and e["type"] == "directory" for e in search_sub.json()["data"]
        )
        search_git = await admin.get(f"/v1/server-folders/{fid}/search", params={"q": "config"})
        assert search_git.json()["data"] == []

        # search limit cap sets truncated=true
        for idx in range(5):
            (share_dir / f"cap_{idx}.txt").write_text("x", encoding="utf-8")
        capped = await admin.get(
            f"/v1/server-folders/{fid}/search", params={"q": "cap_", "limit": 2}
        )
        assert len(capped.json()["data"]) == 2
        assert capped.json()["truncated"] is True
        assert capped.json()["has_more"] is True

        # delete (non-empty refused without recursive, recursive succeeds, root refused)
        assert (await admin.delete(f"/v1/server-folders/{fid}/entries/sub")).status_code == 409
        rec_del = await admin.delete(f"/v1/server-folders/{fid}/entries/sub?recursive=true")
        assert rec_del.status_code == 200
        assert not (share_dir / "sub").exists()
        assert (await admin.delete(f"/v1/server-folders/{fid}/entries")).status_code == 400

        # confinement refusals through routes (traversal, symlinks, bad operands, dir)
        assert (await admin.get(f"/v1/server-folders/{fid}/content/evil-link")).status_code == 400
        assert (await admin.get(f"/v1/server-folders/{fid}/content")).status_code == 400
        (share_dir / "adir").mkdir()
        assert (await admin.get(f"/v1/server-folders/{fid}/content/adir")).status_code == 400
        assert (
            await admin.get(f"/v1/server-folders/{fid}/content/%2e%2e/outside/secret.txt")
        ).status_code == 400
        assert (
            await admin.post(f"/v1/server-folders/{fid}/mkdir", json={"path": ""})
        ).status_code == 400
        assert (
            await admin.post(
                f"/v1/server-folders/{fid}/move",
                json={"source": "hello.txt", "destination": "../outside/escape.txt"},
            )
        ).status_code == 400
        assert (
            await admin.post(
                f"/v1/server-folders/{fid}/copy",
                json={"source": "hello.txt", "destination": "evil-link"},
            )
        ).status_code == 400
        assert (
            await admin.post(
                f"/v1/server-folders/{fid}/upload",
                files={"file": ("../evil.txt", b"nope", "text/plain")},
            )
        ).status_code == 400


@pytest.mark.asyncio
async def test_upload_over_limit_returns_413_and_leaves_no_partial_file(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=[str(share_dir)])
    fid = folder_id_for_root(share_dir.resolve())

    # 1. Request body limit (`attachment_max_upload_bytes`) -> early / streaming 413
    monkeypatch.setattr(
        "omnigent.server.server_config.load_server_config",
        lambda: {"attachment_max_upload_bytes": 512},
    )
    async with _client(app, _ADMIN) as admin:
        resp_req = await admin.post(
            f"/v1/server-folders/{fid}/upload",
            files={"file": ("big.bin", b"x" * 1024, "application/octet-stream")},
        )
        assert resp_req.status_code == 413

    # 2. Per-file limit (`filesystem_attachment_max_bytes`) -> 413 and cleans temp file
    monkeypatch.setattr(
        "omnigent.server.server_config.load_server_config",
        lambda: {"filesystem_attachment_max_bytes": 256},
    )
    async with _client(app, _ADMIN) as admin:
        resp_file = await admin.post(
            f"/v1/server-folders/{fid}/upload",
            files={"file": ("too-big.bin", b"y" * 512, "application/octet-stream")},
        )
        assert resp_file.status_code == 413

    assert [p.name for p in share_dir.iterdir() if p.name != ".omnigent-tmp-staging"] == []
    staging_dir = share_dir / ".omnigent-tmp-staging"
    if staging_dir.exists():
        assert list(staging_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_settings_get_put_and_stale_revision_conflict(db_uri: str, tmp_path: Path) -> None:
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=[str(share_dir)])
    fid = folder_id_for_root(share_dir.resolve())

    async with _client(app, _ADMIN) as admin:
        initial = await admin.get(f"/v1/server-folders/{fid}/settings")
        assert initial.status_code == 200
        assert initial.json()["revision"] == 1

        updated = await admin.put(
            f"/v1/server-folders/{fid}/settings",
            json={
                "alias": "Team Data",
                "hosts": {"host_a": "write"},
                "other_hosts": "read",
                "revision": 1,
            },
        )
        assert updated.status_code == 200
        assert updated.json()["revision"] == 2
        assert updated.json()["alias"] == "Team Data"

        stale = await admin.put(
            f"/v1/server-folders/{fid}/settings",
            json={
                "alias": "Stale",
                "hosts": {},
                "other_hosts": "none",
                "revision": 1,
            },
        )
        assert stale.status_code == 409


@pytest.mark.asyncio
async def test_import_attachment_requires_admin_and_session_send_permission(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    (share_dir / "notes.txt").write_text("from-shared-folder", encoding="utf-8")

    # `_LISTED_ADMIN` is in config `admins` (so route admin passes), while `permission_store`
    # decides per-session `LEVEL_EDIT` access unless promoted in DB.
    app, conversation_store, file_store, artifact_store, permission_store = _build_test_app(
        db_uri,
        tmp_path,
        shared_folders=[str(share_dir)],
        admins=[_LISTED_ADMIN],
    )
    assert permission_store is not None
    member_conv = conversation_store.create_conversation(title="member-only")
    permission_store.grant(_USER, member_conv.id, LEVEL_OWNER)

    listed_conv = conversation_store.create_conversation(title="listed-editable")
    permission_store.grant(_LISTED_ADMIN, listed_conv.id, LEVEL_EDIT)

    fid = folder_id_for_root(share_dir.resolve())

    # 1. Non-admin cannot import even into a session they own.
    async with _client(app, _USER) as member:
        denied = await member.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "notes.txt", "session_id": member_conv.id},
        )
        assert denied.status_code == 403

    # 2. Listed admin without send access on target session cannot attach to it.
    async with _client(app, _LISTED_ADMIN) as listed_admin:
        no_send = await listed_admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "notes.txt", "session_id": member_conv.id},
        )
        assert no_send.status_code in (403, 404)
        assert file_store.list(member_conv.id).data == []

        # 3. Listed admin WITH LEVEL_EDIT on `listed_conv` succeeds.
        ok = await listed_admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "notes.txt", "session_id": listed_conv.id},
        )
        assert ok.status_code == 201, ok.text
        body = ok.json()
        assert body["object"] == "session.resource"
        assert body["name"] == "notes.txt"
        stored_files = file_store.list(listed_conv.id).data
        assert len(stored_files) == 1
        assert artifact_store.get(stored_files[0].id) == b"from-shared-folder"

    # 4. Missing target session returns 404.
    async with _client(app, _ADMIN) as db_admin:
        missing = await db_admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "notes.txt", "session_id": "conv_missing"},
        )
        assert missing.status_code == 404

    # 5. Server admin on member's session works when full DB admin is active, unless off.
    async with _client(app, _ADMIN, cookies={"omnigent_admin_view": "off"}) as admin_view_off:
        off_resp = await admin_view_off.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "notes.txt", "session_id": member_conv.id},
        )
        assert off_resp.status_code == 403
        assert file_store.list(member_conv.id).data == []

    # 6. Default all-types filesystem policy without live runner -> 409;
    #    explicit inline-only policy (`[]`) rejects archive (415) and oversized text (413).
    (share_dir / "archive.zip").write_bytes(b"PK\x03\x04zipdata")
    async with _client(app, _ADMIN) as admin:
        no_runner = await admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "archive.zip", "session_id": member_conv.id},
        )
        assert no_runner.status_code == 409

        inline_policy = parse_filesystem_attachment_policy([])
        monkeypatch.setattr(app.state, "filesystem_attachment_policy", lambda: inline_policy)
        bad_type = await admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "archive.zip", "session_id": member_conv.id},
        )
        assert bad_type.status_code == 415

        monkeypatch.setattr(
            "omnigent.server.server_config.load_server_config",
            lambda: {"attachment_max_text_bytes": 5},
        )
        too_big = await admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "notes.txt", "session_id": member_conv.id},
        )
        assert too_big.status_code == 413

    # 7. Overlapping config fails create_app startup cleanly.
    sub_share = share_dir / "nested"
    sub_share.mkdir()
    with pytest.raises(ValueError, match="Overlapping"):
        _build_test_app(
            db_uri,
            tmp_path / "overlap_sub",
            shared_folders=[str(share_dir), str(sub_share)],
        )

    # 8. Env fallback check: OMNIGENT_SHARED_FOLDERS activates folders when config omits key.
    env_share = tmp_path / "env-share"
    env_share.mkdir()
    monkeypatch.setenv(SHARED_FOLDERS_ENV, str(env_share))
    env_app, _, _, _, _ = _build_test_app(db_uri, tmp_path / "env_sub", shared_folders=None)
    async with _client(env_app, _ADMIN) as env_admin:
        listed = await env_admin.get("/v1/server-folders")
        assert listed.status_code == 200
        assert [item["alias"] for item in listed.json()["data"]] == ["env-share"]


@pytest.mark.asyncio
async def test_storeless_auth_view_cookie_and_import_permission_guard(
    db_uri: str,
    tmp_path: Path,
) -> None:
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    (share_dir / "note.txt").write_text("hi", encoding="utf-8")

    # Auth provider without permission_store: listed admin passes route gate, cookie off blocks it,
    # and import-attachment refuses cleanly instead of skipping session ACLs.
    app, conversation_store, file_store, _, _ = _build_test_app(
        db_uri,
        tmp_path,
        shared_folders=[str(share_dir)],
        admins=[_LISTED_ADMIN],
        with_auth=False,
    )
    conv = conversation_store.create_conversation(title="storeless-session")
    # Rebuild app carrying UnifiedAuthProvider without permission_store via direct create_app.
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts2"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    storeless_app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache2"),
        permission_store=None,
        auth_provider=UnifiedAuthProvider(source="header"),
        admins=[_LISTED_ADMIN],
        server_config={"shared_folders": [str(share_dir)]},
    )
    del app
    fid = folder_id_for_root(share_dir.resolve())

    async with _client(storeless_app, _LISTED_ADMIN) as listed:
        assert (await listed.get("/v1/server-folders")).status_code == 200
        denied_import = await listed.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "note.txt", "session_id": conv.id},
        )
        assert denied_import.status_code == 503

    async with _client(
        storeless_app,
        _LISTED_ADMIN,
        cookies={"omnigent_admin_view": "off"},
    ) as view_off:
        assert (await view_off.get("/v1/server-folders")).status_code == 403


@pytest.mark.asyncio
async def test_upload_rejects_unauth_and_origin_before_consuming_body(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=[str(share_dir)])
    fid = folder_id_for_root(share_dir.resolve())

    # Set a tiny upload cap (32 B): if auth/origin ran after body checks or multipart parsing,
    # this 2048 B body would fail with 413 instead of 401/403.
    monkeypatch.setattr(
        "omnigent.server.server_config.load_server_config",
        lambda: {"attachment_max_upload_bytes": 32},
    )
    payload = {"file": ("huge.bin", b"z" * 2048, "application/octet-stream")}

    async with _client(app, None) as anon:
        assert (
            await anon.post(f"/v1/server-folders/{fid}/upload", files=payload)
        ).status_code == 401

    async with _client(app, _USER) as member:
        assert (
            await member.post(f"/v1/server-folders/{fid}/upload", files=payload)
        ).status_code == 403

    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", "https://trusted.example")
    async with _client(app, _ADMIN) as admin:
        bad_origin = await admin.post(
            f"/v1/server-folders/{fid}/upload",
            files=payload,
            headers={"Origin": "https://evil.example"},
        )
        assert bad_origin.status_code == 403

    assert list(share_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_download_416_carries_no_store_and_nosniff_headers(
    db_uri: str,
    tmp_path: Path,
) -> None:
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    (share_dir / "tiny.txt").write_text("abc", encoding="utf-8")
    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=[str(share_dir)])
    fid = folder_id_for_root(share_dir.resolve())

    async with _client(app, _ADMIN) as admin:
        resp = await admin.get(
            f"/v1/server-folders/{fid}/content/tiny.txt?download=true",
            headers={"Range": "bytes=9999-"},
        )
        assert resp.status_code == 416
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("content-range") == "bytes */3"


@pytest.mark.asyncio
async def test_import_attachment_unifies_animated_gif_file_cap_and_growing_quota(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import BinaryIO

    from omnigent.stores.artifact_store.local import LocalArtifactStore

    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    # Two-frame GIF89a must route to filesystem delivery even when tiny.
    anim_gif = (
        b"GIF89a\x01\x00\x01\x00\x00\x00\x00"
        b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x4c\x01\x00"
        b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x4c\x01\x00"
        b";"
    )
    (share_dir / "anim.gif").write_bytes(anim_gif)
    (share_dir / "small.txt").write_text("0123456789", encoding="utf-8")
    growing_path = share_dir / "growing.bin"
    growing_path.write_bytes(b"A" * 10)
    growing2_path = share_dir / "growing2.bin"
    growing2_path.write_bytes(b"C" * 10)

    app, conversation_store, file_store, artifact_store, permission_store = _build_test_app(
        db_uri,
        tmp_path,
        shared_folders=[str(share_dir)],
    )
    assert permission_store is not None
    conv = conversation_store.create_conversation(title="unified-import")
    fid = folder_id_for_root(share_dir.resolve())

    async with _client(app, _ADMIN) as admin:
        # Animated GIF routes to filesystem (409 without runner, never inlined).
        gif_resp = await admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "anim.gif", "session_id": conv.id},
        )
        assert gif_resp.status_code == 409

        # Unified per-file cap applies to inline files too.
        monkeypatch.setattr(
            "omnigent.server.server_config.load_server_config",
            lambda: {"filesystem_attachment_max_bytes": 5},
        )
        capped = await admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "small.txt", "session_id": conv.id},
        )
        assert capped.status_code == 413

    # Bypass runtime runner check to exercise filesystem quota cap & growing-file accounting.
    async def _allow_fs(*args: object, **kwargs: object) -> None:
        del args, kwargs

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_resources.require_filesystem_attachment_support",
        _allow_fs,
    )
    monkeypatch.setattr(
        "omnigent.server.server_config.load_server_config",
        lambda: {"filesystem_attachment_max_total_bytes": 50},
    )
    real_put_stream = LocalArtifactStore.put_stream
    append_bytes = b"B" * 22
    active_path = growing_path

    def _grow_during_stream(
        store: LocalArtifactStore, key: str, fileobj: BinaryIO, *, max_bytes: int | None
    ) -> int:
        with active_path.open("ab") as fh:
            fh.write(append_bytes)
        return real_put_stream(store, key, fileobj, max_bytes=max_bytes)

    monkeypatch.setattr(LocalArtifactStore, "put_stream", _grow_during_stream)

    async with _client(app, _ADMIN) as admin:
        # Grows 10 -> 32 bytes (<= 50 byte session quota): succeeds and records actual 32 bytes.
        ok = await admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "growing.bin", "session_id": conv.id},
        )
        assert ok.status_code == 201, ok.text
        stored_files = file_store.list(conv.id).data
        assert len(stored_files) == 1
        assert stored_files[0].bytes == 32
        assert len(artifact_store.get(stored_files[0].id)) == 32

        # Second import starts at 10 B (fits remaining 18 B pre-check) then grows to 32 B during
        # put_stream: capped by remaining-byte quota (413) with no orphan blob or row kept.
        active_path = growing2_path
        too_big = await admin.post(
            f"/v1/server-folders/{fid}/import-attachment",
            json={"path": "growing2.bin", "session_id": conv.id},
        )
        assert too_big.status_code == 413
        assert len(file_store.list(conv.id).data) == 1


async def _cancel_twice_and_assert_draining(
    task: asyncio.Task[Any],
    events: list[str],
) -> None:
    """Cancel *task* twice and verify real ``drain_shielded_task`` awaits completion."""
    for _ in range(2):
        task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done()
        assert events == []


@pytest.mark.asyncio
async def test_upload_cancellation_drains_worker_and_rejects_escaping_symlink(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("keep", encoding="utf-8")
    (share_dir / "escape.txt").symlink_to(outside / "secret.txt")

    app, _, _, _, _ = _build_test_app(db_uri, tmp_path, shared_folders=[str(share_dir)])
    fid = folder_id_for_root(share_dir.resolve())

    async with _client(app, _ADMIN) as admin:
        esc = await admin.post(
            f"/v1/server-folders/{fid}/upload?overwrite=true",
            files={"file": ("escape.txt", b"overwrite", "text/plain")},
        )
        assert esc.status_code == 400
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "keep"

    write_entered = threading.Event()
    release_write = threading.Event()
    events: list[str] = []
    write_errors: list[BaseException] = []
    orig_write_chunk = StagedUpload.write_chunk
    orig_abort = SharedFoldersService.abort_upload

    def _blocking_write(self: StagedUpload, data: bytes) -> None:
        write_entered.set()
        assert release_write.wait(timeout=5.0)
        try:
            orig_write_chunk(self, data)
            events.append("write_done")
        except BaseException as exc:  # pragma: no cover
            write_errors.append(exc)
            raise

    def _recorded_abort(self: SharedFoldersService, staged: StagedUpload) -> None:
        events.append("abort")
        orig_abort(self, staged)

    monkeypatch.setattr(StagedUpload, "write_chunk", _blocking_write)
    monkeypatch.setattr(SharedFoldersService, "abort_upload", _recorded_abort)

    async with _client(app, _ADMIN) as admin:
        upload_task = asyncio.create_task(
            admin.post(
                f"/v1/server-folders/{fid}/upload",
                files={"file": ("cancelled.bin", b"payload", "application/octet-stream")},
            )
        )
        await poll_until_async(write_entered.is_set, timeout_s=5.0, interval_s=0.01)
        # Real drain_shielded_task drains worker before abort closes temp_fd, avoiding EBADF.
        await _cancel_twice_and_assert_draining(upload_task, events)
        release_write.set()
        results = await asyncio.gather(upload_task, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)

    assert events == ["write_done", "abort"]
    assert write_errors == []
    assert not (share_dir / "cancelled.bin").exists()
    assert list((share_dir / ".omnigent-tmp-staging").iterdir()) == []

    # Cancel during prepare_upload_target: handle returned by worker thread is aborted cleanly.
    monkeypatch.setattr(StagedUpload, "write_chunk", orig_write_chunk)
    prep_entered = threading.Event()
    release_prep = threading.Event()
    events.clear()
    orig_prepare = SharedFoldersService.prepare_upload_target

    def _blocking_prepare(
        self: SharedFoldersService,
        folder_id: str,
        dir_rel_path: str,
        filename: str | None,
        *,
        overwrite: bool = True,
    ) -> StagedUpload:
        prep_entered.set()
        assert release_prep.wait(timeout=5.0)
        events.append("prep_done")
        return orig_prepare(self, folder_id, dir_rel_path, filename, overwrite=overwrite)

    monkeypatch.setattr(SharedFoldersService, "prepare_upload_target", _blocking_prepare)
    async with _client(app, _ADMIN) as admin:
        prep_task = asyncio.create_task(
            admin.post(
                f"/v1/server-folders/{fid}/upload",
                files={"file": ("prep-cancel.bin", b"payload", "application/octet-stream")},
            )
        )
        await poll_until_async(prep_entered.is_set, timeout_s=5.0, interval_s=0.01)
        await _cancel_twice_and_assert_draining(prep_task, events)
        release_prep.set()
        prep_out = await asyncio.gather(prep_task, return_exceptions=True)
        assert isinstance(prep_out[0], asyncio.CancelledError)

    assert events == ["prep_done", "abort"]
    assert not (share_dir / "prep-cancel.bin").exists()
    assert list((share_dir / ".omnigent-tmp-staging").iterdir()) == []

    # Cancel during finalize_upload: finalize completes under shield cleanly.
    monkeypatch.setattr(SharedFoldersService, "prepare_upload_target", orig_prepare)
    fin_entered = threading.Event()
    release_fin = threading.Event()
    events.clear()
    orig_finalize = SharedFoldersService.finalize_upload

    def _blocking_finalize(self: SharedFoldersService, staged: StagedUpload) -> Any:
        fin_entered.set()
        assert release_fin.wait(timeout=5.0)
        res = orig_finalize(self, staged)
        events.append("fin_done")
        return res

    monkeypatch.setattr(SharedFoldersService, "finalize_upload", _blocking_finalize)
    async with _client(app, _ADMIN) as admin:
        fin_task = asyncio.create_task(
            admin.post(
                f"/v1/server-folders/{fid}/upload",
                files={"file": ("fin-cancel.bin", b"payload", "application/octet-stream")},
            )
        )
        await poll_until_async(fin_entered.is_set, timeout_s=5.0, interval_s=0.01)
        await _cancel_twice_and_assert_draining(fin_task, events)
        release_fin.set()
        fin_out = await asyncio.gather(fin_task, return_exceptions=True)
        assert isinstance(fin_out[0], asyncio.CancelledError)

    assert events == ["fin_done", "abort"]
    assert (share_dir / "fin-cancel.bin").read_bytes() == b"payload"
    assert list((share_dir / ".omnigent-tmp-staging").iterdir()) == []


@pytest.mark.asyncio
async def test_import_attachment_cancellation_during_file_create_rolls_back(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    share_dir = tmp_path / "shared"
    share_dir.mkdir()
    (share_dir / "big.bin").write_bytes(b"X" * 2048)
    (share_dir / "inline.txt").write_text("inline-body", encoding="utf-8")

    app, conversation_store, file_store, artifact_store, _ = _build_test_app(
        db_uri, tmp_path, shared_folders=[str(share_dir)]
    )
    conv = conversation_store.create_conversation(title="cancel-import")
    fid = folder_id_for_root(share_dir.resolve())

    async def _allow_fs(*args: object, **kwargs: object) -> None:
        del args, kwargs

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_resources.require_filesystem_attachment_support",
        _allow_fs,
    )

    from omnigent.server.routes.sessions import routes_resources

    entered_create = threading.Event()
    release_create = threading.Event()
    events: list[str] = []
    created_ids: list[str] = []
    orig_create = SqlAlchemyFileStore.create
    orig_delete_failed = routes_resources._delete_failed_upload

    def _blocking_create(
        self: SqlAlchemyFileStore,
        *,
        session_id: str,
        filename: str,
        bytes: int,
        content_type: str | None = None,
        file_id: str | None = None,
        source_metadata: dict[str, Any] | None = None,
    ) -> Any:
        entered_create.set()
        assert release_create.wait(timeout=5.0)
        stored = orig_create(
            self,
            session_id=session_id,
            filename=filename,
            bytes=bytes,
            content_type=content_type,
            file_id=file_id,
            source_metadata=source_metadata,
        )
        created_ids.append(stored.id)
        events.append("create_done")
        return stored

    def _recorded_delete_failed(*args: Any, **kwargs: Any) -> None:
        events.append("rollback")
        orig_delete_failed(*args, **kwargs)

    monkeypatch.setattr(SqlAlchemyFileStore, "create", _blocking_create)
    monkeypatch.setattr(routes_resources, "_delete_failed_upload", _recorded_delete_failed)

    async with _client(app, _ADMIN) as admin:
        # Force filesystem delivery via small inline cap and pause inside file_store.create.
        monkeypatch.setattr(
            "omnigent.server.server_config.load_server_config",
            lambda: {
                "attachment_max_inline_bytes": 100,
                "filesystem_attachment_max_bytes": 4096,
            },
        )
        import_task = asyncio.create_task(
            admin.post(
                f"/v1/server-folders/{fid}/import-attachment",
                json={"path": "big.bin", "session_id": conv.id},
            )
        )
        await poll_until_async(entered_create.is_set, timeout_s=5.0, interval_s=0.01)
        await _cancel_twice_and_assert_draining(import_task, events)
        release_create.set()
        outcome = await asyncio.gather(import_task, return_exceptions=True)
        assert isinstance(outcome[0], asyncio.CancelledError)

    assert events == ["create_done", "rollback"]
    assert len(created_ids) == 1
    assert file_store.list(conv.id).data == []
    assert artifact_store.local_path(created_ids[0]) is None
    assert conversation_store.list_items(conv.id).data == []

    # Inline branch: cancel during artifact_store.put drains put and deletes DB row + blob.
    monkeypatch.setattr(SqlAlchemyFileStore, "create", orig_create)
    entered_put = threading.Event()
    release_put = threading.Event()
    events.clear()
    put_keys: list[str] = []
    orig_put = LocalArtifactStore.put

    def _blocking_put(self: LocalArtifactStore, key: str, data: bytes) -> None:
        entered_put.set()
        assert release_put.wait(timeout=5.0)
        put_keys.append(key)
        orig_put(self, key, data)
        events.append("put_done")

    monkeypatch.setattr(LocalArtifactStore, "put", _blocking_put)
    async with _client(app, _ADMIN) as admin:
        inline_task = asyncio.create_task(
            admin.post(
                f"/v1/server-folders/{fid}/import-attachment",
                json={"path": "inline.txt", "session_id": conv.id},
            )
        )
        await poll_until_async(entered_put.is_set, timeout_s=5.0, interval_s=0.01)
        await _cancel_twice_and_assert_draining(inline_task, events)
        release_put.set()
        inline_out = await asyncio.gather(inline_task, return_exceptions=True)
        assert isinstance(inline_out[0], asyncio.CancelledError)

    assert events == ["put_done", "rollback"]
    assert len(put_keys) == 1
    assert file_store.list(conv.id).data == []
    assert artifact_store.local_path(put_keys[0]) is None
    assert conversation_store.list_items(conv.id).data == []
