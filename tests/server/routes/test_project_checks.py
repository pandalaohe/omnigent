"""Project check settings and CI observations at the product HTTP entry points."""

from __future__ import annotations

import datetime as dt
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import github_pr_status, session_pull_requests
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.check_handback import _Scope
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.session_pull_request_store import PullRequestReport

_OWNER = "owner@example.test"
_HEADER = {"X-Forwarded-Email": _OWNER}


@pytest.fixture
def checks_app(db_uri: str, tmp_path: Path) -> tuple[FastAPI, str, str, str]:
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        project_store=projects,
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(source="header"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "check_handbacks"}),
    )
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Checks", _OWNER)
    parent = conversations.create_conversation(title="Review", project_id=project_id)
    original = conversations.create_conversation(
        title="Build",
        project_id=project_id,
        agent_id="a" * 32,
        host_id="b" * 32,
        workspace="/opt/work/build",
    )
    for session in (parent, original):
        permissions.grant(_OWNER, session.id, LEVEL_OWNER)
    return app, project_id, original.id, parent.id


async def _failure(client: httpx.AsyncClient, path: str, original: str) -> dict:
    response = await client.post(
        f"{path}/observations",
        json={
            "original_session_id": original,
            "check_key": "build",
            "attempt": "run-1",
            "sequence": 1,
            "revision": "e" * 40,
            "outcome": "failed",
            "title": "Build failed",
            "url": "https://ci.example.test/build/42",
            "excerpt": "Build ended with exit 1",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("mode", ["now", "daily"])
@pytest.mark.parametrize("target", ["original", "new_session", "child"])
async def test_project_checks_arrange_both_times_and_all_receivers(
    checks_app: tuple[FastAPI, str, str, str],
    mode: str,
    target: str,
) -> None:
    app, project, original, parent = checks_app
    path = f"/v1/projects/{project}/checks"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_HEADER
    ) as client:
        failure = await _failure(client, path, original)
        assert failure["status"] == "pending" and failure["target_session_id"] is None
        assert await _failure(client, path, original) == failure
        saved_route = {"mode": mode, "target": target}
        if mode == "daily":
            saved_route.update(local_time="08:30", timezone="Asia/Taipei")
        if target == "child":
            saved_route["parent_session_id"] = parent
        arranged = await client.put(
            f"{path}/{failure['id']}/arrangement",
            json={
                "version": failure["version"],
                "arrangement": saved_route,
                "save_default": True,
            },
        )
        assert arranged.status_code == 200, arranged.text
        assert arranged.json()["status"] == "scheduled"
        inbox = await client.get(path)
        assert inbox.status_code == 200, inbox.text
        packet = inbox.json()
        assert len(packet["checks"]) == 1
        assert packet["checks"][0]["due_at"] is not None
        assert packet["defaults"]["ci"]["target"] == target
        blocked = await client.get(path, headers={"X-Forwarded-Email": "other@example.test"})
        assert blocked.status_code == 404
        cleared = await client.put(f"{path}/defaults/ci", json={"arrangement": None})
        assert cleared.status_code == 204
        packet = (await client.get(path)).json()
        assert "ci" not in packet["defaults"]
        assert packet["checks"][0]["status"] == "scheduled"


async def test_saving_a_default_does_not_authorize_a_cold_wake(
    checks_app: tuple[FastAPI, str, str, str],
) -> None:
    app, project, original, _ = checks_app
    path = f"/v1/projects/{project}/checks"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_HEADER
    ) as client:
        failure = await _failure(client, path, original)
        response = await client.post(
            f"{path}/{failure['id']}/wake", json={"version": failure["version"]}
        )
        assert response.status_code == 409
        assert (await client.get(path)).json()["checks"][0]["status"] == "pending"


async def test_linked_pr_watch_creates_a_pending_check_without_a_turn(
    checks_app: tuple[FastAPI, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, project, original, _ = checks_app
    path = f"/v1/projects/{project}/checks"
    url = "https://github.com/example/repository/pull/5"
    pr_store = session_pull_requests.open_store(app.state.conversation_store)
    assert pr_store is not None
    pr_store.attach(
        original,
        PullRequestReport(
            url=url,
            provider="github",
            host="github.com",
            repository="example/repository",
            number=5,
            relationship="attached",
            first_seen_at=1,
            last_seen_at=1,
        ),
    )
    service = app.state.check_handbacks

    async def read_snapshot(
        owner: str | None, location: str, *, fresh: bool
    ) -> github_pr_status.GitHubCheckSnapshot:
        assert fresh is False
        assert owner == _OWNER and location == url
        return github_pr_status.GitHubCheckSnapshot(
            "e" * 40,
            (
                github_pr_status.GitHubCheck(
                    "ci/test", "53", "Pipeline timed out", "timed_out", url
                ),
            ),
        )

    monkeypatch.setattr(service, "_snapshot", read_snapshot)
    before = app.state.conversation_store.get_conversation(original).next_position
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=_HEADER,
    ) as client:
        unrelated = await client.post(
            f"{path}/watches",
            json={
                "url": "https://github.com/example/repository/pull/6",
                "original_session_id": original,
            },
        )
        assert unrelated.status_code == 404
        watch = await client.post(
            f"{path}/watches", json={"url": url, "original_session_id": original}
        )
        assert watch.status_code == 201, watch.text
        await service._poll(_Scope(0, project, _OWNER, watch.json()["id"]))
        (check,) = (await client.get(path)).json()["checks"]
        assert (check["source"], check["outcome"], check["status"]) == (
            "github",
            "timed_out",
            "pending",
        )
        assert app.state.conversation_store.get_conversation(original).next_position == before


async def test_scheduled_handoff_exposes_held_and_delivered_receipts(
    checks_app: tuple[FastAPI, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import check_handback_delivery

    app, project, original, _ = checks_app
    path = f"/v1/projects/{project}/checks"
    service = app.state.check_handbacks
    dispatches: list[str] = []

    async def deliver(_app: FastAPI, **arguments: Any) -> SimpleNamespace:
        assert arguments["original_session_id"] == original
        assert arguments["target"] == "original"
        if not arguments["allow_cold"]:
            return SimpleNamespace(status="held", reason="cold_original", session_id=None)
        assert await arguments["admit"]() is True
        dispatches.append(arguments["delivery_id"])
        return SimpleNamespace(status="delivered", reason=None, session_id=original)

    monkeypatch.setattr(check_handback_delivery, "deliver_check_handback", deliver)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=_HEADER,
    ) as client:
        failure = await _failure(client, path, original)
        assert service.store.due_deliveries(2**31) == []
        base = f"{path}/{failure['id']}"
        arranged = await client.put(
            f"{base}/arrangement",
            json={
                "version": failure["version"],
                "arrangement": {"mode": "now", "target": "original"},
            },
        )
        assert arranged.status_code == 200, arranged.text
        (row,) = service.store.due_deliveries(2**31)
        await service._dispatch(_Scope(*row))
        (held,) = (await client.get(path)).json()["checks"]
        assert held["status"] == "held" and held["reason"] == "cold_original"
        assert dispatches == []
        consent = await client.post(f"{base}/wake", json={"version": held["version"]})
        assert consent.status_code == 200, consent.text
        (wake,) = service.store.due_deliveries(2**31)
        await service._dispatch(_Scope(*wake))
        (finished,) = (await client.get(path)).json()["checks"]
        assert finished["status"] == "delivered" and finished["target_session_id"] == original
        assert len(dispatches) == 1 and service.store.due_deliveries(2**31) == []


async def test_live_only_delivery_reaches_the_bound_runner_once(
    checks_app: tuple[FastAPI, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import check_handback_delivery

    app, project, original, _ = checks_app
    path = f"/v1/projects/{project}/checks"
    service = app.state.check_handbacks
    posts = []
    status = "cold"

    async def live_head(_state: Any, **_arguments: Any) -> Any:
        return check_handback_delivery._Head(head_sha="e" * 40)

    def runner(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/sessions/{original}/check-handback"
        if request.method == "GET":
            return httpx.Response(200, json={"status": status})
        posts.append(request)
        return httpx.Response(202, json={"delivery_outcome": "started"})

    monkeypatch.setattr(check_handback_delivery, "_live_head_check", live_head)
    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner.test"
        ) as bound,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_HEADER
        ) as client,
    ):
        app.state.check_handback_runner_client = lambda *_: bound
        failure = await _failure(client, path, original)
        base = f"{path}/{failure['id']}"
        for expected in ("held", "delivered"):
            result = await client.put(
                f"{base}/arrangement",
                json={
                    "version": failure["version"],
                    "arrangement": {"mode": "now", "target": "original"},
                },
            )
            assert result.status_code == 200, result.text
            (row,) = service.store.due_deliveries(2**31)
            await service._dispatch(_Scope(*row))
            (failure,) = (await client.get(path)).json()["checks"]
            assert failure["status"] == expected, failure
            if expected == "held":
                assert failure["reason"] == "cold_original" and not posts
            status = "ready"
        assert len(posts) == 1 and service.store.due_deliveries(2**31) == []


async def test_schedule_preview_and_saved_time_use_the_same_dst_rule(
    checks_app: tuple[FastAPI, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import project_checks

    now = int(dt.datetime(2026, 3, 8, 6, tzinfo=dt.UTC).timestamp())
    expected = int(dt.datetime(2026, 3, 8, 7, tzinfo=dt.UTC).timestamp())
    monkeypatch.setattr(project_checks, "time", SimpleNamespace(time=lambda: now))
    app, project, original, _ = checks_app
    path = f"/v1/projects/{project}/checks"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_HEADER
    ) as client:
        timing = {"local_time": "02:30", "timezone": "America/New_York"}
        preview = await client.get(f"{path}/schedule-preview", params=timing)
        assert preview.status_code == 200, preview.text
        assert preview.json() == {"due_at": expected}
        failure = await _failure(client, path, original)
        saved = await client.put(
            f"{path}/{failure['id']}/arrangement",
            json={
                "version": failure["version"],
                "arrangement": {"mode": "daily", "target": "original", **timing},
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["due_at"] == expected


async def test_share_during_warm_probe_prevents_the_delivery(
    checks_app: tuple[FastAPI, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from omnigent.server import check_handback_delivery

    app, project, original, _ = checks_app
    path = f"/v1/projects/{project}/checks"
    service = app.state.check_handbacks

    async def live_head(_state: Any, **_arguments: Any) -> Any:
        return check_handback_delivery._Head(head_sha="e" * 40)

    async def runner(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        await asyncio.to_thread(
            app.state.permission_store.grant, "reader@example.test", original, LEVEL_READ
        )
        return httpx.Response(200, json={"status": "ready"})

    monkeypatch.setattr(check_handback_delivery, "_live_head_check", live_head)
    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner.test"
        ) as bound,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_HEADER
        ) as client,
    ):
        app.state.check_handback_runner_client = lambda *_: bound
        failure = await _failure(client, path, original)
        result = await client.put(
            f"{path}/{failure['id']}/arrangement",
            json={
                "version": failure["version"],
                "arrangement": {"mode": "now", "target": "original"},
            },
        )
        assert result.status_code == 200, result.text
        (pending,) = service.store.due_deliveries(2**31)
        await service._dispatch(_Scope(*pending))
        (current,) = (await client.get(path)).json()["checks"]
        assert (current["status"], current["reason"]) == ("held", "admission_denied")


def test_evidence_links_drop_recognizable_secrets_in_the_retained_path() -> None:
    from urllib.parse import quote

    from omnigent.server.check_handback_models import evidence_url

    synthetic = "github_pat_" + "x" * 82
    for path in (synthetic, quote("Authorization: Bearer " + synthetic, safe="")):
        assert evidence_url(f"https://ci.example.test/{path}") is None
    assert evidence_url("https://ci.example.test/run/42?a=hidden#fragment") == (
        "https://ci.example.test/run/42"
    )
