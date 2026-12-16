from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import replace
from io import BytesIO
from threading import Event
from time import monotonic
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from omnigent.db.db_models import workspace_scope
from omnigent.server import blind_bitwarden, blind_secret_sources
from omnigent.server.blind_secret_sources import BlindSecretSources, SourceFailure, SourceSettings
from omnigent.stores.credential_store.local_cipher import LocalSecretCipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore

_USER = "owner@example.test"
_TOKEN = "fake-source-token"
_VALUE = "fake-selected-value"
_BASE = "https://source.example.test:8443"
_ORGANIZATION = "11111111-1111-4111-8111-111111111111"
_PROJECT = "22222222-2222-4222-8222-222222222222"
_BITWARDEN_ITEM = "33333333-3333-4333-8333-333333333333"
_OTHER_PROJECT = "44444444-4444-4444-8444-444444444444"
_CONNECT_VAULT = "v" * 26
_CONNECT_ITEM = "i" * 26
_OTHER_VAULT = "w" * 26


@pytest.fixture
def sources(db_uri: str) -> BlindSecretSources:
    return BlindSecretSources(CredentialStore(db_uri, LocalSecretCipher(b"f" * 32)))


@pytest.fixture
def fake_http(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str, dict[str, str]]] = []
    routes: dict[tuple[str, str], Any] = {}

    class Response(BytesIO):
        def __init__(self, status, payload):
            self.status = status
            if not isinstance(payload, bytes):
                payload = json.dumps(payload).encode()
            super().__init__(payload)

        def getheader(self, _name, default):
            return default

    class Connection:
        def __init__(self, host, port, *, timeout, context):
            assert host == "source.example.test"
            assert port == 8443
            assert timeout > 0
            assert context.check_hostname
            self.sock = None

        def connect(self):
            self.sock = SimpleNamespace(shutdown=lambda _mode: None)

        def request(self, method, path, *, headers):
            calls.append((method, path, headers))
            self.handler = routes[(method, path)]

        def getresponse(self):
            status, payload = self.handler() if callable(self.handler) else self.handler
            return Response(status, payload)

        def close(self):
            pass

    monkeypatch.setattr(blind_secret_sources.http.client, "HTTPSConnection", Connection)
    return calls, routes


def _connect_settings(**kwargs: Any) -> SourceSettings:
    return SourceSettings(kind="onepassword", base_url=_BASE, scope=_CONNECT_VAULT, **kwargs)


def _vault_settings() -> SourceSettings:
    return SourceSettings(kind="vault", base_url=_BASE, mount="team/kv", scope="workspace/keys")


def _bitwarden_settings() -> SourceSettings:
    return SourceSettings(
        kind="bitwarden", base_url=_BASE, scope=_PROJECT, organization_id=_ORGANIZATION
    )


def _overview(item_id=_CONNECT_ITEM, vault=_CONNECT_VAULT):
    return {"id": item_id, "title": "Example item", "vault": {"id": vault}}


@pytest.mark.parametrize(
    "origin",
    (
        "http://source.example.test",
        "https://owner@source.example.test",
        "https://source.example.test/a/../b",
        "https://source.example.test/%2e%2e",
        "https://source.example.test/?",
        "https://source.example.test/#",
        "https://source.example.test\\other.example.test",
        "https://source.example.test:65536",
        "\nhttps://source.example.test",
    ),
)
def test_unsafe_origins_are_rejected(origin: str) -> None:
    with pytest.raises(ValidationError):
        SourceSettings(kind="onepassword", base_url=origin, scope=_CONNECT_VAULT)


@pytest.mark.parametrize(
    "extra",
    (
        {"scope": "folder/../other", "mount": "kv"},
        {"scope": "folder//other", "mount": "kv"},
        {"scope": "folder", "mount": "../kv"},
        {"scope": "folder", "mount": "kv", "token": _TOKEN},
        {"scope": "folder", "mount": "kv", "field": "\nfield"},
        {"scope": "folder"},
    ),
)
def test_vault_rejects_unscoped_settings(extra: dict[str, str]) -> None:
    with pytest.raises(ValidationError) as exc:
        SourceSettings.model_validate({"kind": "vault", "base_url": _BASE, **extra})
    assert _TOKEN not in str(exc.value)


def test_verified_private_origin_and_defaults() -> None:
    settings = SourceSettings(
        kind="vault", base_url="https://[::1]:8200/", scope="team", mount="kv"
    )
    assert settings.base_url == "https://[::1]:8200"
    assert settings.field == "value"
    assert _connect_settings().field == "password"


@pytest.mark.parametrize("allowed", [True, False])
def test_bitwarden_tunnel_dials_only_the_allowed_endpoint(monkeypatch, allowed):
    deadline = monotonic() + 3
    configured = ("source.example.test", 8443)
    authority = b"source.example.test:8443" if allowed else b"other.example.test:8443"
    dials = []
    client, inbound = socket.socketpair()
    upstream, peer = socket.socketpair()

    def open_upstream(destination, *, timeout):
        assert timeout > 0
        dials.append(destination)
        return upstream

    monkeypatch.setattr(blind_bitwarden.socket, "create_connection", open_upstream)
    with (
        client,
        inbound,
        upstream,
        peer,
        blind_bitwarden._DestinationTunnel(
            (_BASE + "/api", _BASE + "/identity"), deadline
        ) as tunnel,
    ):
        client.sendall(
            b"CONNECT "
            + authority
            + b" HTTP/1.1\r\nProxy-Authorization: "
            + tunnel.authorization
            + b"\r\n\r\n"
        )
        client.shutdown(socket.SHUT_WR)
        blind_bitwarden._Connect(inbound, None, tunnel)
        client.settimeout(1)
        expected_status = b"200" if allowed else b"403"
        assert client.recv(4096).startswith(b"HTTP/1.1 " + expected_status)
        assert dials == ([configured] if allowed else [])


async def test_connect_lists_titles_and_fetches_only_the_selected_field(sources, fake_http):
    calls, routes = fake_http
    list_path = f"/v1/vaults/{_CONNECT_VAULT}/items"
    item_path = f"{list_path}/{_CONNECT_ITEM}"
    routes["GET", list_path] = (200, [_overview(), _overview("x" * 26, _OTHER_VAULT)])
    settings = await sources.configure(_USER, _connect_settings(), _TOKEN)
    assert settings == {
        "kind": "onepassword",
        "base_url": _BASE,
        "scope": _CONNECT_VAULT,
        "field": "password",
        "configured": True,
        "revision": settings["revision"],
    }
    assert await sources.list_connections(_USER) == [settings]
    assert await sources.test(_USER, "onepassword") is None
    assert await sources.search(_USER, "") == ([], {})
    candidates, errors = await sources.search(_USER, "eXample")
    assert not errors
    (candidate,) = candidates
    assert candidate.title == "Example item"
    assert candidate.item_id == _CONNECT_ITEM
    assert [call[:2] for call in calls] == [("GET", list_path)] * 2
    assert all(call[2]["Authorization"] == f"Bearer {_TOKEN}" for call in calls)

    item = {
        **_overview(),
        "fields": [
            {"id": "other", "value": "fake-other-value"},
            {"id": "password", "label": "password", "value": _VALUE},
        ],
    }
    routes["GET", item_path] = (200, item)
    assert await sources.fetch(_USER, candidate) == _VALUE
    assert calls[-1][:2] == ("GET", item_path)

    item["fields"].append({"id": "custom", "label": "password", "value": "fake-conflict"})
    with pytest.raises(SourceFailure, match=r"^not_found$"):
        await sources.fetch(_USER, candidate)
    routes["GET", item_path] = (200, {**item, "vault": {"id": _OTHER_VAULT}})
    with pytest.raises(SourceFailure, match=r"^not_found$"):
        await sources.fetch(_USER, candidate)


async def test_vault_limits_listing_and_fetching_to_encoded_scope(sources, fake_http):
    calls, routes = fake_http
    metadata = "/v1/team/kv/metadata/workspace/keys"
    data = "/v1/team/kv/data/workspace/keys"
    routes["LIST", metadata] = (
        200,
        {"data": {"keys": ["child/", "../", "%2e%2e", "unexpected/escape", "root name"]}},
    )
    routes["LIST", f"{metadata}/child"] = (200, {"data": {"keys": ["selected name"]}})
    routes["GET", f"{data}/child/selected%20name"] = (
        200,
        {"data": {"data": {"value": _VALUE, "other": "fake-other-value"}}},
    )
    await sources.configure(_USER, _vault_settings(), _TOKEN)
    assert await sources.test(_USER, "vault") is None
    assert [call[:2] for call in calls] == [("LIST", metadata)]
    candidates, errors = await sources.search(_USER, "name")
    assert not errors
    assert [item.title for item in candidates] == ["root name", "child/selected name"]
    assert [call[:2] for call in calls] == [
        ("LIST", metadata),
        ("LIST", metadata),
        ("LIST", f"{metadata}/child"),
    ]
    assert await sources.fetch(_USER, candidates[1]) == _VALUE
    assert calls[-1][:2] == ("GET", f"{data}/child/selected%20name")
    assert all(call[2]["X-Vault-Token"] == _TOKEN for call in calls)

    with pytest.raises(SourceFailure, match=r"^not_found$"):
        await sources.fetch(_USER, replace(candidates[0], item_id="../../outside"))
    assert len(calls) == 4


async def test_bitwarden_propagates_a_safe_transport_failure(sources, monkeypatch):
    monkeypatch.setattr(blind_secret_sources, "sdk_operation", lambda *_: {"error": "unavailable"})
    await sources.configure(_USER, _bitwarden_settings(), _TOKEN)
    with pytest.raises(SourceFailure, match=r"^unavailable$"):
        await sources.test(_USER, "bitwarden")


async def test_bitwarden_lists_identifiers_and_rechecks_project(sources, monkeypatch):
    calls = []
    selected = {
        "id": _BITWARDEN_ITEM,
        "organization_id": _ORGANIZATION,
        "project_id": _PROJECT,
        "value": _VALUE,
    }

    def sdk(base_url, organization, token, item_id, deadline):
        assert base_url == _BASE
        assert token == _TOKEN and deadline > monotonic()
        if item_id is not None:
            calls.append(("get", item_id))
            return {"item": selected}
        calls.append(("list", organization))
        return {
            "items": [
                {
                    "id": _BITWARDEN_ITEM,
                    "organization_id": _ORGANIZATION,
                    "project_ids": [project],
                    "key": key,
                }
                for project, key in [(_OTHER_PROJECT, "Outside item"), (_PROJECT, "Example item")]
            ]
        }

    monkeypatch.setattr(blind_secret_sources, "sdk_operation", sdk)
    await sources.configure(_USER, _bitwarden_settings(), _TOKEN)
    candidates, errors = await sources.search(_USER, "item")
    assert not errors
    (candidate,) = candidates
    assert candidate.title == "Example item"
    assert calls == [("list", _ORGANIZATION)]
    assert await sources.fetch(_USER, candidate) == _VALUE
    assert calls[-1] == ("get", _BITWARDEN_ITEM)

    selected["project_id"] = _OTHER_PROJECT
    with pytest.raises(SourceFailure, match=r"^not_found$"):
        await sources.fetch(_USER, candidate)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (307, "unavailable"),
        (401, "unauthorized"),
        (404, "not_found"),
        (423, "locked"),
        (429, "rate_limited"),
    ],
)
async def test_search_returns_fixed_partial_failures(sources, fake_http, status, expected):
    calls, routes = fake_http
    routes["GET", f"/v1/vaults/{_CONNECT_VAULT}/items"] = (
        status,
        {"message": "fake-provider-error", "token": _TOKEN},
    )
    routes["LIST", "/v1/team/kv/metadata/workspace/keys"] = (200, {"data": {"keys": ["example"]}})
    await sources.configure(_USER, _connect_settings(), _TOKEN)
    await sources.configure(_USER, _vault_settings(), _TOKEN)

    candidates, failures = await sources.search(_USER, "example")
    assert [item.kind for item in candidates] == ["vault"]
    assert failures == {"onepassword": expected}
    assert len(calls) == 2
    if status == 429:
        with pytest.raises(SourceFailure, match=r"^rate_limited$"):
            await sources.test(_USER, "onepassword")
        assert len(calls) == 2


async def test_oversize_body_and_provider_exception_are_closed(sources, fake_http, monkeypatch):
    _calls, routes = fake_http
    list_path = f"/v1/vaults/{_CONNECT_VAULT}/items"
    routes["GET", list_path] = (200, b"[" + b" " * 100)
    monkeypatch.setattr(blind_secret_sources, "_MAX_HTTP_BYTES", 64)
    await sources.configure(_USER, _connect_settings(), _TOKEN)
    with pytest.raises(SourceFailure, match=r"^unavailable$"):
        await sources.test(_USER, "onepassword")

    def fail():
        raise TimeoutError("fake-provider-detail")

    routes["GET", list_path] = fail
    with pytest.raises(SourceFailure, match=r"^timeout$") as exc:
        await sources.test(_USER, "onepassword")
    assert exc.value.__cause__ is None


async def test_workspace_owner_and_revisions_isolate_handles(sources, fake_http):
    calls, routes = fake_http
    list_path = f"/v1/vaults/{_CONNECT_VAULT}/items"
    routes["GET", list_path] = (200, [_overview()])
    with workspace_scope(1):
        await sources.configure(_USER, _connect_settings(), _TOKEN)
        (candidate,), _errors = await sources.search(_USER, "example")
        assert not await sources.is_current("other@example.test", candidate)
    with workspace_scope(2):
        await sources.configure(_USER, _connect_settings(), "fake-other-workspace-token")
        assert not await sources.is_current(_USER, candidate)
        with pytest.raises(SourceFailure, match=r"^stale$"):
            await sources.fetch(_USER, candidate)
    with workspace_scope(1):
        assert await sources.is_current(_USER, candidate)
        with pytest.raises(SourceFailure, match=r"^stale$"):
            await sources.configure(_USER, _connect_settings(), "fake-stale-write")
        await sources.configure(
            _USER, _connect_settings(), "fake-replaced-token", expected_revision=candidate.revision
        )
        with pytest.raises(SourceFailure, match=r"^stale$"):
            await sources.fetch(_USER, candidate)
        (replacement,), _errors = await sources.search(_USER, "example")
        with pytest.raises(SourceFailure, match=r"^stale$"):
            await sources.remove(_USER, "onepassword", candidate.revision)
        await sources.remove(_USER, "onepassword", replacement.revision)
        assert not await sources.is_current(_USER, replacement)
        assert await sources.list_connections(_USER) == []
    assert [call[:2] for call in calls] == [("GET", list_path), ("GET", list_path)]


async def test_replacement_during_remote_fetch_discards_value(sources, fake_http):
    _calls, routes = fake_http
    list_path = f"/v1/vaults/{_CONNECT_VAULT}/items"
    routes["GET", list_path] = (200, [_overview()])
    started, release = Event(), Event()

    def return_value():
        started.set()
        assert release.wait(4)
        return 200, {**_overview(), "fields": [{"id": "password", "value": _VALUE}]}

    routes["GET", f"{list_path}/{_CONNECT_ITEM}"] = return_value
    await sources.configure(_USER, _connect_settings(), _TOKEN)
    (candidate,), _errors = await sources.search(_USER, "example")
    fetch = asyncio.create_task(sources.fetch(_USER, candidate))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        await sources.configure(
            _USER, _connect_settings(), "fake-replaced-token", expected_revision=candidate.revision
        )
    finally:
        release.set()
    with pytest.raises(SourceFailure, match=r"^stale$"):
        await fetch
