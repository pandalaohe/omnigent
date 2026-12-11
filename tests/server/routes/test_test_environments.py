"""Reporter snapshots through the server's test-environments route."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from time import time
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.auth import LEVEL_READ, RESERVED_USER_PUBLIC
from tests.server.helpers import create_test_session

_URL = "/v1/test-environments"
_NOW = 1_800_000_000.0
_DAY = 24 * 60 * 60
_OWNER = {"X-Forwarded-Email": "owner@example.test"}
_OTHER = {"X-Forwarded-Email": "other@example.test"}

pytestmark = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW") or os.scandir not in os.supports_fd,
    reason="snapshot reads require no-follow directory descriptors",
)


@pytest.fixture(autouse=True)
def snapshot_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "unused"))
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    return tmp_path


def _directory(root: Path) -> Path:
    return root / "run" / "test-environments.d"


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _run(rank: int | None = None, **fields: Any) -> dict[str, Any]:
    return {
        "id": str(rank or "active"),
        "label": "Run tests",
        **(
            {"status": "running", "started_at": _iso(_NOW - 120)}
            if rank is None
            else {"status": "queued", "rank": rank}
        ),
        **fields,
    }


def _snapshot(*, expires_at: float = _NOW + 60, **fields: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "environment": {"id": "header-id", "label": "Test pool"},
        "generated_at": _iso(expires_at - 120),
        "expires_at": _iso(expires_at),
        "running": [],
        "queued": [],
        **fields,
    }


def _write(root: Path, name: str, payload: dict[str, Any]) -> Path:
    path = _directory(root) / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_displays_fresh_counts_and_ignores_extra_keys(
    client: httpx.AsyncClient, snapshot_root: Path
) -> None:
    link = {"label": "Details", "url": "https://results.example.test/run", "extra": True}
    _write(
        snapshot_root,
        "ci",
        _snapshot(
            expires_at=time() + 60,
            running=[_run(link=link, unknown=True)] * 3,
            queued=[_run(rank, task="task-a") for rank in range(1, 7)],
            new_field={"any": "value"},
        ),
    )
    _write(snapshot_root, "empty", _snapshot(expires_at=time() + 60, environment={}))

    response = await client.get(_URL)
    assert response.status_code == 200, response.text
    snapshot, empty = response.json()["environments"]
    assert (snapshot["id"], snapshot["label"], snapshot["state"]) == ("ci", "Test pool", "live")
    assert (snapshot["running"], snapshot["queued"]) == (3, 6)
    assert snapshot["runs"][0] == {
        "id": "active",
        "label": "Run tests",
        "status": "running",
        "rank": None,
        "started_at": _iso(_NOW - 120),
        "task": None,
        "session": None,
        "link": {"label": link["label"], "url": link["url"]},
    }
    assert [row["rank"] for row in snapshot["runs"][3:]] == list(range(1, 7))
    assert (empty["id"], empty["label"], empty["state"]) == ("empty", "empty", "live")
    assert (empty["running"], empty["queued"], empty["runs"]) == (0, 0, [])


@pytest.mark.asyncio
async def test_authentication_and_session_projection(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    snapshot_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_client.headers.update(_OWNER)
    session = await create_test_session(auth_client, name="report-owner")
    del auth_client.headers["X-Forwarded-Email"]
    session_id = session["id"]
    store = auth_app.state.conversation_store
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=session_id)
    grandchild = store.create_conversation(kind="sub_agent", parent_conversation_id=child.id)
    public = store.create_conversation()
    permissions = auth_app.state.permission_store
    permissions.grant(RESERVED_USER_PUBLIC, public.id, LEVEL_READ)
    batch_grants = Mock(wraps=permissions.list_for_sessions)
    monkeypatch.setattr(permissions, "list_for_sessions", batch_grants)
    _write(
        snapshot_root,
        "ci",
        _snapshot(
            expires_at=time() + 60,
            running=[_run(session=session_id)],
            queued=[
                _run(1, session=f"conv_{session_id}"),
                _run(2, session="invalid-session"),
                _run(3, session="a" * 32),
                _run(4, session=grandchild.id),
                _run(5, session=public.id),
            ],
        ),
    )

    anonymous = await auth_client.get(_URL)
    assert anonymous.status_code == 401, anonymous.text
    for headers, expected in [
        (_OTHER, [None, None]),
        (_OWNER, [session_id, f"conv_{session_id}"]),
        (_OTHER, [None, None]),
    ]:
        response = await auth_client.get(_URL, headers=headers)
        assert response.status_code == 200, response.text
        (snapshot,) = response.json()["environments"]
        assert (snapshot["running"], snapshot["queued"]) == (1, 5)
        assert [row["session"] for row in snapshot["runs"]] == [
            *expected,
            None,
            None,
            grandchild.id if headers == _OWNER else None,
            public.id,
        ]
        assert batch_grants.call_count == 2
        batch_grants.reset_mock()


@pytest.mark.asyncio
async def test_bad_snapshots_and_expiry_fail_open(
    client: httpx.AsyncClient, snapshot_root: Path
) -> None:
    now = time()
    stale = _snapshot(expires_at=now - 300, running=[_run()])
    _write(snapshot_root, "stale", stale)
    _write(snapshot_root, "expired", _snapshot(expires_at=now - 25 * 60 * 60))
    directory = _directory(snapshot_root)
    (directory / "broken.json").write_text("{", encoding="utf-8")
    (directory / "oversized.json").write_bytes(b" " * (70 * 1024))
    (directory / "directory.json").mkdir()
    (directory / "link.json").symlink_to(directory / "stale.json")
    old = directory / "old.json"
    old.write_text("{", encoding="utf-8")
    os.utime(old, (now - _DAY - 60, now - _DAY - 60))

    response = await client.get(_URL)
    assert response.status_code == 200, response.text
    rows = response.json()["environments"]
    assert [row["id"] for row in rows] == ["broken", "directory", "link", "oversized", "stale"]
    for row in rows:
        assert row["state"] == "stale"
        assert (row["running"], row["queued"], row["runs"]) == (0, 0, [])
        if row["id"] == "stale":
            assert row["reported_at"] == stale["generated_at"]
            assert row["label"] == "Test pool"
        else:
            assert row["reported_at"] is None
            assert row["label"] == row["id"]


def test_bounds_the_snapshot_and_run_lists(snapshot_root: Path) -> None:
    from omnigent.server.test_environments import read_test_environments

    for index in reversed(range(18)):
        _write(
            snapshot_root,
            f"pool-{index:02}",
            _snapshot(
                running=[_run(id=str(value)) for value in range(201)],
                queued=[_run(rank) for rank in range(1, 203)],
            )
            if index == 0
            else _snapshot(),
        )
    rows = read_test_environments(snapshot_root, now=_NOW)
    assert [row.id for row in rows] == [f"pool-{index:02}" for index in range(16)]
    first = rows[0]
    assert (first.running, first.queued, len(first.runs)) == (201, 202, 400)
    assert first.runs[199].id == "199"
    assert first.runs[-1].rank == 200


@pytest.mark.parametrize("component", ["run", "test-environments.d"])
def test_does_not_follow_snapshot_directory_symlinks(snapshot_root: Path, component: str) -> None:
    from omnigent.server.test_environments import read_test_environments

    _write(snapshot_root, "ci", _snapshot())
    path = snapshot_root / "run" if component == "run" else _directory(snapshot_root)
    moved = path.with_name("moved")
    path.rename(moved)
    path.symlink_to(moved, target_is_directory=True)

    assert read_test_environments(snapshot_root, now=_NOW) == []


def test_unsupported_directory_capabilities_do_not_open_files(
    snapshot_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import test_environments

    _write(snapshot_root, "ci", _snapshot())
    monkeypatch.setattr(test_environments, "_SUPPORTS_DIR_FD", False)
    read = Mock(wraps=test_environments._read_bounded_regular_file)
    monkeypatch.setattr(test_environments, "_read_bounded_regular_file", read)

    assert test_environments.read_test_environments(snapshot_root, now=_NOW) == []
    read.assert_not_called()


def test_cache_observes_expiry_and_replacement(snapshot_root: Path) -> None:
    from omnigent.server.test_environments import read_test_environments

    path = _write(snapshot_root, "ci", _snapshot())
    assert read_test_environments(snapshot_root, now=_NOW)[0].state == "live"
    assert read_test_environments(snapshot_root, now=_NOW + 60)[0].state == "stale"
    assert read_test_environments(snapshot_root, now=_NOW + 60 + _DAY) == []

    replacement = path.with_suffix(".tmp")
    replacement.write_text(
        json.dumps(
            _snapshot(queued=[_run(1, link={"label": "Bad", "url": "javascript:void(0)"})])
        ),
        encoding="utf-8",
    )
    replacement.replace(path)
    (fresh,) = read_test_environments(snapshot_root, now=_NOW)
    assert fresh.queued == 1
    assert fresh.runs[0].link is None

    path.unlink()
    assert read_test_environments(snapshot_root, now=_NOW) == []
