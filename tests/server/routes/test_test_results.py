"""Receiver contract for host-posted test results and per-user notice policy."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection

from omnigent.errors import OmnigentError
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.server.auth import AuthProvider, UnifiedAuthProvider
from omnigent.server.routes.test_results import create_test_results_router
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.host_store import HostStore

HOST_A = "a" * 32
HOST_B = "b" * 32
HOST_MANAGED = "c" * 32
HOST_OTHER = "d" * 32
HOST_MISSING = "e" * 32
ALICE = "alice@example.com"
BOB = "bob@example.com"


class _HeaderAuthProvider(AuthProvider):
    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("x-test-user")


class _AccountsHeaderProvider(UnifiedAuthProvider):
    def __init__(self) -> None:
        super().__init__(source="header", local_single_user=False)

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("x-test-user")


class _FakeNotices:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.consumed = ["run-1"]

    async def receive(self, **kwargs: Any) -> list[str]:
        self.calls.append(kwargs)
        return self.consumed


def _app(
    db_uri: str,
    tmp_path: Path,
    *,
    provider: AuthProvider | str | None = "default",
    notices: _FakeNotices | str | None = "default",
) -> tuple[FastAPI, SqlAlchemyUserPreferencesStore, HostStore, _FakeNotices | None]:
    prefs = SqlAlchemyUserPreferencesStore(f"sqlite:///{tmp_path / 'prefs.db'}")
    hosts = HostStore(db_uri)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(request: Any, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            {"code": exc.code, "message": exc.message}, status_code=exc.http_status
        )

    app.include_router(
        create_test_results_router(
            hosts,
            auth_provider=_HeaderAuthProvider() if provider == "default" else provider,
            user_preferences_store=prefs,
        ),
        prefix="/v1",
    )
    fake = _FakeNotices() if notices == "default" else notices
    if fake is not None:
        app.state.test_run_notices = fake
    return app, prefs, hosts, fake


def _result(run: str = "run-1", **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "run": run,
        "environment_id": "fn",
        "environment_label": "Test server",
        "label": "Related tests",
        "conclusion": "failed",
        "failed_count": 2,
        "failed_first": ["tests/test_a.py::test_one"],
        "preexisting_count": 0,
        "preexisting_first": [],
        "total": 40,
        "session": "conv_1",
        "task": "T261212-ABC-001",
        "record": "review.gate.json",
        "finished_at": "2026-03-01T11:59:00+00:00",
        "expires_at": "2026-03-01T13:00:00+00:00",
    }
    body.update(overrides)
    return body


def test_post_results_accepts_owner_and_returns_consumed(db_uri: str, tmp_path: Path) -> None:
    app, _, hosts, fake = _app(db_uri, tmp_path)
    hosts.upsert_on_connect(HOST_A, "laptop", ALICE)
    assert fake is not None
    with TestClient(app) as client:
        resp = client.post(
            f"/v1/hosts/{HOST_A}/test-results",
            headers={"x-test-user": ALICE},
            json={"results": [_result()], "ignored": True},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"consumed": ["run-1"]}
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["caller"] == ALICE
    assert call["workspace_id"] == 0
    (result,) = call["results"]
    assert result.run == "run-1"
    assert result.environment_id == "fn"
    assert result.failed_first == ["tests/test_a.py::test_one"]
    assert result.session == "conv_1"
    assert result.task == "T261212-ABC-001"
    assert result.record == "review.gate.json"
    assert result.total == 40


def test_post_results_auth_and_host_ownership(db_uri: str, tmp_path: Path) -> None:
    app, _, hosts, _ = _app(db_uri, tmp_path)
    hosts.upsert_on_connect(HOST_A, "laptop", ALICE)
    with TestClient(app) as client:
        assert (
            client.post(
                f"/v1/hosts/{HOST_A}/test-results", json={"results": [_result()]}
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/v1/hosts/{HOST_A}/test-results",
                headers={"x-test-user": BOB},
                json={"results": [_result()]},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/v1/hosts/{HOST_MISSING}/test-results",
                headers={"x-test-user": ALICE},
                json={"results": [_result()]},
            ).status_code
            == 404
        )


def test_post_results_managed_host_token(db_uri: str, tmp_path: Path) -> None:
    app, _, hosts, fake = _app(db_uri, tmp_path)
    expires = int(time.time()) + 3600
    hosts.register_managed_host(
        host_id=HOST_MANAGED,
        name="sandbox",
        user_id=ALICE,
        token="tok-a",
        provider="modal",
        sandbox_id="sb-a",
        token_expires_at=expires,
    )
    hosts.register_managed_host(
        host_id=HOST_OTHER,
        name="other",
        user_id=BOB,
        token="tok-b",
        provider="modal",
        sandbox_id="sb-b",
        token_expires_at=expires,
    )
    assert fake is not None
    with TestClient(app) as client:
        accepted = client.post(
            f"/v1/hosts/{HOST_MANAGED}/test-results",
            headers={MANAGED_HOST_TOKEN_HEADER: "tok-a"},
            json={"results": [_result()]},
        )
        assert accepted.status_code == 200, accepted.text
        assert fake.calls[-1]["caller"] == ALICE
        assert (
            client.post(
                f"/v1/hosts/{HOST_MANAGED}/test-results",
                headers={MANAGED_HOST_TOKEN_HEADER: "wrong"},
                json={"results": [_result()]},
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/v1/hosts/{HOST_OTHER}/test-results",
                headers={MANAGED_HOST_TOKEN_HEADER: "tok-a"},
                json={"results": [_result()]},
            ).status_code
            == 401
        )


def test_post_results_single_user_without_auth_provider(db_uri: str, tmp_path: Path) -> None:
    app, _, hosts, fake = _app(db_uri, tmp_path, provider=None)
    hosts.upsert_on_connect(HOST_A, "laptop", "local")
    assert fake is not None
    with TestClient(app) as client:
        resp = client.post(
            f"/v1/hosts/{HOST_A}/test-results",
            json={"results": [_result()]},
        )
    assert resp.status_code == 200, resp.text
    assert fake.calls[-1]["caller"] is None


def test_post_results_validates_batch_and_returns_503_without_receiver(
    db_uri: str, tmp_path: Path
) -> None:
    app, _, hosts, _ = _app(db_uri, tmp_path)
    hosts.upsert_on_connect(HOST_A, "laptop", ALICE)
    with TestClient(app) as client:
        too_many = client.post(
            f"/v1/hosts/{HOST_A}/test-results",
            headers={"x-test-user": ALICE},
            json={"results": [_result(f"r{i}") for i in range(33)]},
        )
        assert too_many.status_code == 422
        bad = client.post(
            f"/v1/hosts/{HOST_A}/test-results",
            headers={"x-test-user": ALICE},
            json={"results": [_result(conclusion="maybe")]},
        )
        assert bad.status_code == 422
        negative = client.post(
            f"/v1/hosts/{HOST_A}/test-results",
            headers={"x-test-user": ALICE},
            json={"results": [_result(failed_count=-1)]},
        )
        assert negative.status_code == 422

    bare, _, bare_hosts, _ = _app(db_uri, tmp_path, notices=None)
    bare_hosts.upsert_on_connect(HOST_A, "laptop", ALICE)
    with TestClient(bare) as client:
        unavailable = client.post(
            f"/v1/hosts/{HOST_A}/test-results",
            headers={"x-test-user": ALICE},
            json={"results": [_result()]},
        )
        assert unavailable.status_code == 503


def test_me_test_notices_roundtrip_and_validation(db_uri: str, tmp_path: Path) -> None:
    app, prefs, _, _ = _app(db_uri, tmp_path)
    with TestClient(app) as client:
        assert client.get("/v1/me/test-notices").status_code == 401
        headers = {"x-test-user": ALICE}
        initial = client.get("/v1/me/test-notices", headers=headers)
        assert initial.status_code == 200
        assert initial.json() == {"v": 1, "environments": {}}

        saved = client.put(
            "/v1/me/test-notices",
            headers=headers,
            json={"v": 1, "environments": {"fn": "all", "hds": "off"}},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json() == {"v": 1, "environments": {"fn": "all", "hds": "off"}}
        assert client.get("/v1/me/test-notices", headers=headers).json() == saved.json()
        row, unreadable = prefs.read_test_notices(ALICE)
        assert not unreadable
        assert row == {"v": 1, "environments": {"fn": "all", "hds": "off"}}

        assert (
            client.put(
                "/v1/me/test-notices",
                headers=headers,
                json={"v": 1, "environments": {"fn": "sometimes"}},
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/v1/me/test-notices",
                headers=headers,
                json={"v": 1, "environments": {}, "extra": True},
            ).status_code
            == 422
        )
        assert client.get("/v1/me/test-notices", headers=headers).json() == saved.json()


def test_accounts_mode_put_requires_existing_account(db_uri: str, tmp_path: Path) -> None:
    provider = _AccountsHeaderProvider()
    app, _, _, _ = _app(db_uri, tmp_path, provider=provider)
    provider._source = "accounts"
    with TestClient(app) as client:
        headers = {"x-test-user": "ghost@example.com"}
        assert client.get("/v1/me/test-notices", headers=headers).json() == {
            "v": 1,
            "environments": {},
        }
        refused = client.put(
            "/v1/me/test-notices",
            headers=headers,
            json={"v": 1, "environments": {"fn": "off"}},
        )
        assert refused.status_code == 401
