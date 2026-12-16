"""Blind credential routes with signed fake browser sessions and an isolated database."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.blind_secret_sources import SourceCandidate
from omnigent.server.mcp_registry import ADMIN_KEY_PROVIDER_PREFIX, McpRegistry, McpRegistryConfig
from omnigent.server.oidc import mint_session_token
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.server.routes.blind_secret import mint_blind_native_turn
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.blind_secret_store import BlindRequestStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.credential_store.local_cipher import LocalSecretCipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.mcp_service_store import McpServiceStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.proactive_agent_settings_store import WORKSPACE_SETTINGS_USER

_OWNER = "owner@example.test"
_OTHER = "other@example.test"
_SESSION = "79b22ebd2309e48fdeb450c65611d51b"
_BASE = f"/v1/sessions/{_SESSION}/blind-secrets"
_URL = "https://search.example.test/mcp"
_BINDING = "fake-blind-credential-runner-binding"
_INVOCATION = "fake-blind-invocation-1"
_INPUT = "4" * 32
_MARKER = "fake-blind-key-manual-only"


@pytest.fixture
def blind_app(db_uri, tmp_path):
    cfg = AccountsConfig(
        cookie_secret=b"fake-blind-browser-signing-test-key",
        session_ttl_hours=8,
        base_url="https://server.example.test",
        init_admin_password=None,
        invite_ttl_seconds=60,
        magic_ttl_seconds=60,
    )
    auth = UnifiedAuthProvider("accounts", accounts_config=cfg)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(
        conversation_id=_SESSION,
        runner_id=token_bound_runner_id(_BINDING),
        labels={_TURN_ACTOR_LABEL: _OTHER},
    )
    conversations.append(
        _SESSION,
        [
            NewConversationItem(
                type="message",
                response_id="fake-response",
                data=MessageData(role="user", content=[]),
                stable_id=_INPUT,
                created_by=_OWNER,
            )
        ],
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    accounts = SqlAlchemyAccountStore(db_uri)
    for actor in (_OWNER, _OTHER):
        accounts.create_user_with_password(actor, "fake-test-password-hash", is_admin=True)
        permissions.grant(actor, _SESSION, LEVEL_OWNER)

    store = CredentialStore(db_uri, LocalSecretCipher(b"x" * 32))
    services = McpServiceStore(db_uri)
    registry = McpRegistry(
        McpRegistryConfig(services=[]), store, service_store=services, state_secret=""
    )
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "agent-cache"),
        runner_tunnel_tokens=frozenset({_BINDING}),
        auth_provider=auth,
        account_store=accounts,
        permission_store=permissions,
        mcp_registry=registry,
    )

    def browser(actor):
        account = accounts.get_user(actor)
        assert account is not None
        cookie = mint_session_token(
            actor,
            cfg.cookie_secret,
            120,
            "accounts",
            browser_session=True,
            account_generation=account.account_generation,
        )
        return {"Cookie": f"{cfg.session_cookie_name}={cookie}", "Origin": cfg.base_url}

    return app, store, services, browser, conversations, auth


async def _open(client, invocation=_INVOCATION, *, rotate=False):
    body = {
        "invocation": invocation,
        "service_id": "search",
        "input_id": _INPUT,
        "cancel_generation": 0,
    }
    if not rotate:
        body.update({"url": _URL, "title": "Search", "tools": ["query"]})
    return await client.post(_BASE, json=body, headers={RUNNER_TUNNEL_TOKEN_HEADER: _BINDING})


@pytest.mark.asyncio
async def test_bound_browser_answer_writes_only_to_mcp_and_returns_status(
    blind_app, db_uri, caplog
):
    app, credentials, services, browser, _, _ = blind_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="https://server.example.test"
    ) as client:
        info = await client.get("/v1/info")
        assert info.json()["features"]["blind_credentials"] is True
        assert (await _open(client)).json() == {"status": "pending"}
        # A shared admin can own this fixture session but cannot answer this actor's card.
        assert (await client.get(f"{_BASE}/pending", headers=browser(_OTHER))).json() == {
            "request": None
        }
        assert (await client.get(f"{_BASE}/pending")).status_code == 401
        preview = await client.get(f"{_BASE}/pending", headers=browser(_OWNER))
        card = preview.json()["request"]
        assert card["destination"] == _URL
        assert preview.headers["Cache-Control"] == "no-store"
        answer_url = f"{_BASE}/{card['id']}/answer"
        rejected = await client.post(
            answer_url, json={"value": _MARKER, "extra": _MARKER}, headers=browser(_OWNER)
        )
        assert rejected.status_code == 422 and _MARKER not in rejected.text
        outsider = await client.post(answer_url, json={"value": _MARKER}, headers=browser(_OTHER))
        assert outsider.status_code == 404
        wrong_origin = browser(_OWNER) | {"Origin": "https://other.example.test"}
        assert (
            await client.post(answer_url, json={"value": _MARKER}, headers=wrong_origin)
        ).status_code == 403

        replies = await asyncio.gather(
            *[
                client.post(answer_url, json={"value": _MARKER}, headers=browser(_OWNER))
                for _ in range(2)
            ]
        )
        assert sorted(reply.status_code for reply in replies) in ([200, 200], [200, 409])
        assert all(_MARKER not in reply.text for reply in replies)
        result = await client.post(
            f"{_BASE}/status/{_INVOCATION}", headers={RUNNER_TUNNEL_TOKEN_HEADER: _BINDING}
        )
        assert result.json() == {"status": "saved"}
        assert (await _open(client)).json() == {"status": "saved"}

        assert services.get("search").url == _URL
        saved = credentials.get(
            WORKSPACE_SETTINGS_USER, f"{ADMIN_KEY_PROVIDER_PREFIX}search", with_secret=True
        )
        assert saved.secret == {"secret": _MARKER}
        assert saved.metadata == {"bound_url": _URL}
        registry = app.state.mcp_registry
        assert registry.admin_key_secret("search", expected_url=_URL) == _MARKER
        assert (
            registry.admin_key_secret("search", expected_url="https://other.example.test") is None
        )
        assert _MARKER not in BlindRequestStore(db_uri).get(_SESSION).model_dump_json()
        assert _MARKER not in caplog.text

        assert (await _open(client, "fake-blind-invocation-2", rotate=True)).json() == {
            "status": "pending"
        }
        assert (await _open(client)).json() == {"status": "saved"}
        prompt = (await client.get(f"{_BASE}/pending", headers=browser(_OWNER))).json()["request"]
        result = await client.post(
            f"{_BASE}/{prompt['id']}/answer", json={"decline": True}, headers=browser(_OWNER)
        )
        assert result.json() == {"status": "declined"}
        assert (
            credentials.get(
                WORKSPACE_SETTINGS_USER, f"{ADMIN_KEY_PROVIDER_PREFIX}search", with_secret=True
            ).secret
            == saved.secret
        )


@pytest.mark.asyncio
async def test_binding_change_and_expired_request_leave_credential_unwritten(blind_app, db_uri):
    app, credentials, services, browser, conversations, _ = blind_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="https://server.example.test"
    ) as client:
        assert (await _open(client)).json() == {"status": "pending"}
        card = (await client.get(f"{_BASE}/pending", headers=browser(_OWNER))).json()["request"]
        conversations.clear_runner_id(_SESSION)
        conversations.set_runner_id(
            _SESSION, token_bound_runner_id("fake-different-runner-binding")
        )
        reply = await client.post(
            f"{_BASE}/{card['id']}/answer", json={"value": _MARKER}, headers=browser(_OWNER)
        )
        assert reply.status_code == 409
        conversations.clear_runner_id(_SESSION)
        conversations.set_runner_id(_SESSION, token_bound_runner_id(_BINDING))
        assert (
            BlindRequestStore(db_uri).close(_SESSION, card["id"], _OWNER, "timed_out")
            == "timed_out"
        )
        expired = await client.post(
            f"{_BASE}/{card['id']}/answer", json={"value": _MARKER}, headers=browser(_OWNER)
        )
        assert expired.json() == {"status": "timed_out"}
        assert services.get("search") is None
        assert (
            credentials.get(WORKSPACE_SETTINGS_USER, f"{ADMIN_KEY_PROVIDER_PREFIX}search") is None
        )


@pytest.mark.asyncio
async def test_native_grant_uses_the_authenticated_input_author(blind_app):
    app, _, _, browser, conversations, auth = blind_app
    conv = conversations.get_conversation(_SESSION)
    grant = mint_blind_native_turn(auth, conv, _OWNER)
    assert grant is not None
    body = {
        "service_id": "search",
        "url": _URL,
        "title": "Search",
        "tools": ["query"],
        "input_id": "5" * 32,
        "invocation": _INVOCATION,
        "cancel_generation": 0,
    }
    runner_headers = {RUNNER_TUNNEL_TOKEN_HEADER: _BINDING}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="https://server.example.test"
    ) as client:
        invalid = await client.post(
            _BASE, json={**body, "native_grant": "invalid-grant"}, headers=runner_headers
        )
        assert invalid.status_code == 403
        valid = await client.post(
            _BASE, json={**body, "native_grant": grant}, headers=runner_headers
        )
        assert valid.json() == {"status": "pending"}
        assert (await client.get(f"{_BASE}/pending", headers=browser(_OWNER))).json()["request"]
        assert (await client.get(f"{_BASE}/pending", headers=browser(_OTHER))).json() == {
            "request": None
        }


@pytest.mark.asyncio
async def test_runner_receives_only_status_after_a_single_title_selection(blind_app, monkeypatch):
    app, credentials, _, browser, _, _ = blind_app
    fetches = []
    fetch_started = asyncio.Event()
    permit_fetch = asyncio.Event()
    candidate = SourceCandidate("vault", "fake-item", "Search key", "fake-source-rev")

    async def search(_self, actor, query):
        assert (actor, query) == (_OWNER, "Search")
        return [candidate], {}

    async def fetch(_self, actor, selection):
        assert actor == _OWNER
        assert (selection.kind, selection.item_id, selection.revision) == (
            candidate.kind,
            candidate.item_id,
            candidate.revision,
        )
        fetches.append(selection.item_id)
        fetch_started.set()
        await permit_fetch.wait()
        return _MARKER

    monkeypatch.setattr("omnigent.server.routes.blind_secret.BlindSecretSources.search", search)
    monkeypatch.setattr("omnigent.server.routes.blind_secret.BlindSecretSources.fetch", fetch)
    credentials.upsert(
        _OWNER,
        "blind_secret_source:vault",
        secret={"token": "fake-source-token"},
        metadata={"revision": candidate.revision},
    )
    transport = httpx.ASGITransport(app)
    submitted = asyncio.Event()

    async def observe_card(response: httpx.Response) -> None:
        if response.request.url.path == _BASE:
            submitted.set()

    async with (
        httpx.AsyncClient(transport=transport, base_url="https://server.example.test") as web,
        httpx.AsyncClient(
            transport=transport,
            base_url="https://server.example.test",
            headers={RUNNER_TUNNEL_TOKEN_HEADER: _BINDING},
            event_hooks={"response": [observe_card]},
        ) as runner,
    ):
        task = asyncio.create_task(
            execute_tool(
                tool_name="request_secret",
                arguments=json.dumps(
                    {"service_id": "search", "url": _URL, "title": "Search", "tools": ["query"]}
                ),
                conversation_id=_SESSION,
                server_client=runner,
                call_id="fake-dispatched-call",
                credential_turn=(_INPUT, 0, None),
            )
        )
        try:
            await asyncio.wait_for(submitted.wait(), timeout=15)
            card = (await web.get(f"{_BASE}/pending", headers=browser(_OWNER))).json()["request"]
            assert card is not None
            path = f"{_BASE}/{card['id']}"
            titles = await web.post(
                f"{path}/search", json={"query": "Search"}, headers=browser(_OWNER)
            )
            assert not fetches
            assert _MARKER not in titles.text and candidate.item_id not in titles.text
            (title,) = titles.json()["items"]
            answer = asyncio.create_task(
                web.post(
                    f"{path}/answer", json={"selection": title["handle"]}, headers=browser(_OWNER)
                )
            )
            try:
                await asyncio.wait_for(fetch_started.wait(), timeout=4)
                duplicate = await web.post(
                    f"{path}/answer", json={"selection": title["handle"]}, headers=browser(_OWNER)
                )
                assert duplicate.status_code == 409
            finally:
                permit_fetch.set()
            reply = await answer
            assert reply.json() == {"status": "saved"}
            assert json.loads(await task) == {"status": "saved"}
            assert fetches == [candidate.item_id]
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
