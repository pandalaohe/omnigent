"""Scoped credential sources for the interactive secret request."""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import socket
import ssl
import unicodedata
from collections import OrderedDict, deque
from contextlib import suppress
from dataclasses import dataclass, field
from threading import Timer
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Self, TypeGuard
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from omnigent.server.blind_bitwarden import sdk_operation
from omnigent.stores.credential_store.sqlalchemy_store import CredentialRevisionConflict

if TYPE_CHECKING:
    from collections.abc import Callable

    from omnigent.entities import ProviderConnection
    from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore


SourceKind = Literal["bitwarden", "onepassword", "vault"]
SourceStatus = Literal[
    "locked", "unauthorized", "not_found", "unavailable", "timeout", "rate_limited", "stale"
]
_SOURCE_KINDS: tuple[SourceKind, ...] = ("bitwarden", "onepassword", "vault")
_STORE_PREFIX = "blind_secret_source:"
_MAX_ITEMS = 2_000
_MAX_RESULTS = 25
_MAX_FOLDERS = 16
_MAX_PATH_LENGTH = 512
_MAX_TITLE_LENGTH = 160
_MAX_QUERY_LENGTH = 128
_MAX_TOKEN_LENGTH = 8_192
_MAX_VALUE_BYTES = 16_384
_MAX_HTTP_BYTES = 1_048_576
_MAX_IN_FLIGHT = 8
_REQUEST_SECONDS = 8.0
_RATE_LIMIT_BACKOFF = 15.0
_CONNECT_ID = re.compile(r"[a-z0-9]{26}")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_HOST = re.compile(r"(?:[A-Za-z0-9_.-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]{1,5})?")
_VISIBLE_ASCII = re.compile(r"[!-~]+")
_HTTP_FAILURES: dict[int, SourceStatus] = {
    401: "unauthorized",
    403: "unauthorized",
    404: "not_found",
    408: "timeout",
    423: "locked",
    429: "rate_limited",
    504: "timeout",
}


class SourceFailure(Exception):
    def __init__(self, code: SourceStatus) -> None:
        self.code = code
        super().__init__(code)


def _uuid(value: str) -> str:
    if not _UUID.fullmatch(value):
        raise ValueError("expected a UUID")
    return str(UUID(value))


def _path_segment(value: str) -> bool:
    return (
        0 < len(value) <= 128
        and value not in {".", ".."}
        and not set(value).intersection("/\\%")
        and not any(unicodedata.category(char).startswith("C") for char in value)
    )


def _path_parts(value: str) -> tuple[str, ...]:
    if len(value) > _MAX_PATH_LENGTH:
        raise ValueError("invalid source path")
    parts = tuple(value.split("/"))
    if not all(map(_path_segment, parts)):
        raise ValueError("invalid source path")
    return parts


class SourceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    kind: SourceKind
    base_url: str = Field(min_length=1, max_length=512)
    scope: str = Field(min_length=1, max_length=_MAX_PATH_LENGTH)
    organization_id: str | None = Field(default=None, max_length=36)
    mount: str | None = Field(default=None, max_length=_MAX_PATH_LENGTH)
    field: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("base_url")
    @classmethod
    def _https_origin(cls, value: str) -> str:
        try:
            parts = urlsplit(value)
            if (
                not value.isascii()
                or any(ord(char) <= 32 or ord(char) >= 127 for char in value)
                or parts.scheme != "https"
                or not _HOST.fullmatch(parts.netloc)
                or not parts.hostname
                or parts.port == 0
                or parts.path not in {"", "/"}
                or "?" in value
                or "#" in value
            ):
                raise ValueError
        except ValueError:
            raise ValueError("expected a verified HTTPS origin") from None
        return f"https://{parts.netloc.lower()}"

    @model_validator(mode="after")
    def _source_scope(self) -> Self:
        if self.kind == "bitwarden":
            if self.organization_id is None or self.mount is not None or self.field is not None:
                raise ValueError("Bitwarden requires an organization and project")
            object.__setattr__(self, "organization_id", _uuid(self.organization_id))
            object.__setattr__(self, "scope", _uuid(self.scope))
        elif self.kind == "onepassword":
            if self.organization_id is not None or self.mount is not None:
                raise ValueError("1Password Connect does not use an organization or mount")
            if not _CONNECT_ID.fullmatch(self.scope):
                raise ValueError("expected a 1Password Connect vault ID")
            object.__setattr__(self, "field", self.field or "password")
        else:
            if self.mount is None or self.organization_id is not None:
                raise ValueError("Vault requires a mount and folder")
            _path_parts(self.mount)
            _path_parts(self.scope)
            object.__setattr__(self, "field", self.field or "value")

        if self.field is not None and (
            self.field != self.field.strip()
            or any(unicodedata.category(char).startswith("C") for char in self.field)
        ):
            raise ValueError("invalid source field")
        return self


@dataclass(frozen=True)
class SourceCandidate:
    kind: SourceKind
    item_id: str = field(repr=False)
    title: str = field(repr=False)
    revision: str


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SourceFailure("unavailable")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list) or len(value) > _MAX_ITEMS:
        raise SourceFailure("unavailable")
    return value


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SourceFailure("unavailable")
    return result


def _secret_value(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise SourceFailure("not_found")
    if len(value) > _MAX_VALUE_BYTES or len(value.encode("utf-8")) > _MAX_VALUE_BYTES:
        raise SourceFailure("unavailable")
    return value


def _display_title(title: str) -> str:
    return "".join(
        " " if unicodedata.category(char).startswith("C") else char
        for char in title[:_MAX_TITLE_LENGTH]
    ).strip()


def _valid_token(token: object) -> TypeGuard[str]:
    return (
        isinstance(token, str)
        and len(token) <= _MAX_TOKEN_LENGTH
        and bool(_VISIBLE_ASCII.fullmatch(token))
    )


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise SourceFailure("timeout")
    return remaining


def _interrupt_socket(active_socket: socket.socket) -> None:
    with suppress(OSError):
        active_socket.shutdown(socket.SHUT_RDWR)


def _read_json(
    settings: SourceSettings,
    token: str,
    method: str,
    path: tuple[str, ...],
    deadline: float,
) -> Any:
    """Use a direct TLS connection without proxy, redirect, cookie or tracing hooks."""
    origin = urlsplit(settings.base_url)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    connection = http.client.HTTPSConnection(
        origin.hostname or "",
        origin.port,
        timeout=_remaining(deadline),
        context=context,
    )
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if settings.kind == "onepassword":
        headers["Authorization"] = f"Bearer {token}"
    else:
        headers["X-Vault-Token"] = token
    timer = None
    try:
        connection.connect()
        if connection.sock is None:
            raise SourceFailure("unavailable")
        # An idle socket timeout alone permits a peer to prolong header reads.
        timer = Timer(_remaining(deadline), _interrupt_socket, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        connection.request(
            method, "/" + "/".join(quote(part, safe="") for part in path), headers=headers
        )
        with connection.getresponse() as response:
            _remaining(deadline)
            if response.status != 200:
                raise SourceFailure(_HTTP_FAILURES.get(response.status, "unavailable"))
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise SourceFailure("unavailable")
            body = bytearray()
            while True:
                _remaining(deadline)
                chunk = response.read1(min(65_536, _MAX_HTTP_BYTES + 1 - len(body)))
                if not chunk:
                    _remaining(deadline)
                    return json.loads(body, object_pairs_hook=_unique_json_object)
                body.extend(chunk)
                if len(body) > _MAX_HTTP_BYTES:
                    raise SourceFailure("unavailable")
    except TimeoutError:
        raise SourceFailure("timeout") from None
    except (http.client.HTTPException, OSError, ValueError, RecursionError):
        if monotonic() >= deadline:
            raise SourceFailure("timeout") from None
        raise SourceFailure("unavailable") from None
    finally:
        if timer is not None:
            timer.cancel()
        connection.close()


def _connect_list(settings: SourceSettings, token: str, deadline: float) -> list[tuple[str, str]]:
    path = ("v1", "vaults", settings.scope, "items")
    payload = _read_json(settings, token, "GET", path, deadline)
    items = []
    for raw_item in _array(payload):
        item = _object(raw_item)
        item_id, title = item.get("id"), item.get("title")
        if (
            isinstance(item_id, str)
            and _CONNECT_ID.fullmatch(item_id)
            and isinstance(title, str)
            and _object(item.get("vault")).get("id") == settings.scope
        ):
            items.append((item_id, title))
    return items


def _connect_fetch(settings: SourceSettings, token: str, item_id: str, deadline: float) -> str:
    if not _CONNECT_ID.fullmatch(item_id):
        raise SourceFailure("not_found")
    path = ("v1", "vaults", settings.scope, "items", item_id)
    item = _object(_read_json(settings, token, "GET", path, deadline))
    if item.get("id") != item_id or _object(item.get("vault")).get("id") != settings.scope:
        raise SourceFailure("not_found")
    matches = []
    for raw_field in _array(item.get("fields")):
        item_field = _object(raw_field)
        if settings.field in (item_field.get("id"), item_field.get("label")):
            matches.append(item_field)
    if len(matches) != 1:
        raise SourceFailure("not_found")
    return _secret_value(matches[0].get("value"))


def _vault_route(settings: SourceSettings, operation: str, *parts: str) -> tuple[str, ...]:
    mount = _path_parts(settings.mount or "")
    scope = _path_parts(settings.scope)
    return ("v1", *mount, operation, *scope, *parts)


def _vault_list(
    settings: SourceSettings, token: str, deadline: float, *, root_only: bool = False
) -> list[tuple[str, str]]:
    folders: deque[tuple[str, ...]] = deque([()])
    visited: set[tuple[str, ...]] = {()}
    items = []
    while folders:
        folder = folders.popleft()
        try:
            data = _read_json(
                settings, token, "LIST", _vault_route(settings, "metadata", *folder), deadline
            )
        except SourceFailure as exc:
            if folder and exc.code in {"not_found", "unauthorized"}:
                continue
            raise
        for key in _array(_object(_object(data).get("data")).get("keys")):
            if not isinstance(key, str) or not _path_segment(key.removesuffix("/")):
                continue
            relative = (*folder, key.removesuffix("/"))
            item_path = "/".join(relative)
            if len(item_path) > _MAX_PATH_LENGTH:
                continue
            if not key.endswith("/"):
                items.append((item_path, item_path))
                if len(items) >= _MAX_ITEMS:
                    return items
            elif not root_only and len(visited) < _MAX_FOLDERS and relative not in visited:
                visited.add(relative)
                folders.append(relative)
    return items


def _vault_fetch(settings: SourceSettings, token: str, item_id: str, deadline: float) -> str:
    try:
        path = _vault_route(settings, "data", *_path_parts(item_id))
    except ValueError:
        raise SourceFailure("not_found") from None
    data = _read_json(settings, token, "GET", path, deadline)
    record = _object(_object(_object(data).get("data")).get("data"))
    return _secret_value(record.get(settings.field or "value"))


def _bitwarden_secrets(
    settings: SourceSettings, token: str, deadline: float, *, item_id: str | None = None
) -> dict[str, object]:
    _remaining(deadline)
    result = sdk_operation(
        settings.base_url, settings.organization_id or "", token, item_id, deadline
    )
    if "error" in result:
        for status in _HTTP_FAILURES.values():
            if status == result["error"]:
                raise SourceFailure(status)
        raise SourceFailure("unavailable")
    return result


def _bitwarden_list(
    settings: SourceSettings, token: str, deadline: float
) -> list[tuple[str, str]]:
    response = _bitwarden_secrets(settings, token, deadline)
    items = []
    for raw in _array(response.get("items")):
        item = _object(raw)
        if (
            str(item.get("organization_id")) == settings.organization_id
            and settings.scope in {str(project) for project in _array(item.get("project_ids"))}
            and isinstance(item.get("key"), str)
        ):
            items.append((_uuid(str(item.get("id"))), item["key"]))
    return items


def _bitwarden_fetch(settings: SourceSettings, token: str, item_id: str, deadline: float) -> str:
    try:
        item_id = _uuid(item_id)
    except ValueError:
        raise SourceFailure("not_found") from None
    response = _bitwarden_secrets(settings, token, deadline, item_id=item_id)
    item = _object(response.get("item"))
    if (
        str(item.get("id")) != item_id
        or str(item.get("organization_id")) != settings.organization_id
        or str(item.get("project_id")) != settings.scope
    ):
        raise SourceFailure("not_found")
    return _secret_value(item.get("value"))


_LIST = {"bitwarden": _bitwarden_list, "onepassword": _connect_list, "vault": _vault_list}
_FETCH = {"bitwarden": _bitwarden_fetch, "onepassword": _connect_fetch, "vault": _vault_fetch}


class BlindSecretSources:
    """One configured source per workspace, user and kind."""

    def __init__(self, store: CredentialStore) -> None:
        self._store = store
        self._in_flight: set[asyncio.Task[Any]] = set()
        self._throttled: OrderedDict[str, float] = OrderedDict()

    async def _storage[Result](
        self, operation: Callable[..., Result], *args: Any, **kwargs: Any
    ) -> Result:
        try:
            return await asyncio.to_thread(operation, *args, **kwargs)
        except CredentialRevisionConflict:
            raise
        except Exception:  # noqa: BLE001 - the store can surface driver-specific errors
            raise SourceFailure("unavailable") from None

    def _provider_finished(self, task: asyncio.Task[Any]) -> None:
        self._in_flight.discard(task)
        if not task.cancelled():
            task.exception()

    async def _provider[Result](
        self, revision: str, operation: Callable[[float], Result]
    ) -> Result:
        now = monotonic()
        if self._throttled.get(revision, 0) > now:
            raise SourceFailure("rate_limited")
        if len(self._in_flight) >= _MAX_IN_FLIGHT:
            raise SourceFailure("unavailable")
        worker = asyncio.create_task(asyncio.to_thread(operation, now + _REQUEST_SECONDS))
        self._in_flight.add(worker)
        worker.add_done_callback(self._provider_finished)
        try:
            return await asyncio.wait_for(asyncio.shield(worker), _REQUEST_SECONDS)
        except SourceFailure as exc:
            if exc.code == "rate_limited":
                self._throttled[revision] = monotonic() + _RATE_LIMIT_BACKOFF
                self._throttled.move_to_end(revision)
                if len(self._throttled) > 256:
                    self._throttled.popitem(last=False)
            raise
        except TimeoutError:
            raise SourceFailure("timeout") from None
        except Exception:  # noqa: BLE001 - a provider error may include credential material
            raise SourceFailure("unavailable") from None

    @staticmethod
    def _settings(row: ProviderConnection, kind: SourceKind) -> tuple[SourceSettings, str]:
        try:
            settings = SourceSettings.model_validate(row.metadata["settings"])
            revision = row.metadata["revision"]
            if settings.kind == kind and isinstance(revision, str) and revision:
                return settings, revision
        except (KeyError, ValueError):
            pass
        raise SourceFailure("unavailable")

    async def _connection(
        self, user_id: str, kind: SourceKind, expected_revision: str | None = None
    ) -> tuple[SourceSettings, str, str]:
        row = await self._storage(self._store.get, user_id, _STORE_PREFIX + kind, with_secret=True)
        if row is None:
            raise SourceFailure("stale" if expected_revision is not None else "not_found")
        settings, revision = self._settings(row, kind)
        if expected_revision is not None and revision != expected_revision:
            raise SourceFailure("stale")
        token = (row.secret or {}).get("token")
        if not _valid_token(token):
            raise SourceFailure("locked")
        return settings, revision, token

    async def list_connections(self, user_id: str) -> list[dict[str, Any]]:
        rows = await self._storage(self._store.list_for_user, user_id)
        result = []
        for kind in _SOURCE_KINDS:
            for row in rows:
                if row.provider == _STORE_PREFIX + kind:
                    settings, revision = self._settings(row, kind)
                    result.append(
                        {
                            **settings.model_dump(exclude_none=True),
                            "configured": True,
                            "revision": revision,
                        }
                    )
                    break
        return result

    async def configure(
        self,
        user_id: str,
        settings: SourceSettings,
        token: str,
        *,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        if not _valid_token(token):
            raise SourceFailure("unauthorized")
        public_settings = settings.model_dump(exclude_none=True)
        revision = uuid4().hex
        try:
            await self._storage(
                self._store.upsert,
                user_id,
                _STORE_PREFIX + settings.kind,
                secret={"token": token},
                metadata={"settings": public_settings, "revision": revision},
                expect_metadata=("revision", expected_revision),
            )
        except CredentialRevisionConflict:
            raise SourceFailure("stale") from None
        return {**public_settings, "configured": True, "revision": revision}

    async def remove(self, user_id: str, kind: SourceKind, expected_revision: str) -> None:
        removed = await self._storage(
            self._store.delete_if_metadata_matches,
            user_id,
            _STORE_PREFIX + kind,
            metadata_key="revision",
            expected_value=expected_revision,
        )
        if not removed:
            raise SourceFailure("stale")

    async def _is_current(self, user_id: str, kind: SourceKind, revision: str) -> bool:
        row = await self._storage(self._store.get, user_id, _STORE_PREFIX + kind)
        return row is not None and row.metadata.get("revision") == revision

    async def is_current(self, user_id: str, candidate: SourceCandidate) -> bool:
        return await self._is_current(user_id, candidate.kind, candidate.revision)

    async def test(self, user_id: str, kind: SourceKind) -> None:
        settings, revision, token = await self._connection(user_id, kind)
        if kind == "vault":
            await self._provider(
                revision, lambda deadline: _vault_list(settings, token, deadline, root_only=True)
            )
        else:
            await self._provider(revision, lambda deadline: _LIST[kind](settings, token, deadline))
        if not await self._is_current(user_id, kind, revision):
            raise SourceFailure("stale")

    async def _search_source(
        self, user_id: str, kind: SourceKind, query: str
    ) -> list[SourceCandidate]:
        settings, revision, token = await self._connection(user_id, kind)
        items = await self._provider(
            revision, lambda deadline: _LIST[kind](settings, token, deadline)
        )
        if not await self._is_current(user_id, kind, revision):
            raise SourceFailure("stale")
        result = []
        seen: set[str] = set()
        for item_id, title in items:
            title = _display_title(title)
            if title and query in title.casefold() and item_id not in seen:
                seen.add(item_id)
                result.append(SourceCandidate(kind, item_id, title, revision))
                if len(result) >= _MAX_RESULTS:
                    break
        return result

    async def search(
        self, user_id: str, query: str
    ) -> tuple[list[SourceCandidate], dict[SourceKind, str]]:
        if len(query) > _MAX_QUERY_LENGTH or not (query := query.strip().casefold()):
            return [], {}
        rows = await self._storage(self._store.list_for_user, user_id)
        configured = {row.provider for row in rows}
        kinds = [kind for kind in _SOURCE_KINDS if _STORE_PREFIX + kind in configured]

        async def search_kind(
            kind: SourceKind,
        ) -> tuple[list[SourceCandidate], SourceStatus | None]:
            try:
                return await self._search_source(user_id, kind, query), None
            except SourceFailure as exc:
                return [], exc.code

        results = await asyncio.gather(*(search_kind(kind) for kind in kinds))
        candidates = []
        failures: dict[SourceKind, str] = {}
        for kind, (items, status) in zip(kinds, results, strict=True):
            candidates.extend(items)
            if status is not None:
                failures[kind] = status
        return candidates, failures

    async def fetch(self, user_id: str, candidate: SourceCandidate) -> str:
        kind = candidate.kind
        settings, revision, token = await self._connection(user_id, kind, candidate.revision)
        value = await self._provider(
            revision, lambda deadline: _FETCH[kind](settings, token, candidate.item_id, deadline)
        )
        if not await self.is_current(user_id, candidate):
            raise SourceFailure("stale")
        return value
