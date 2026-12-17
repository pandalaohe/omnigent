"""Browser-private blind credential requests and per-user source settings."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import time
from collections import Counter
from collections.abc import Callable, Coroutine
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnigent.entities import Conversation
from omnigent.entities.conversation import MessageData
from omnigent.errors import OmnigentError
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import AuthProvider, UnifiedAuthProvider
from omnigent.server.blind_secret_sources import (
    BlindSecretSources,
    SourceCandidate,
    SourceFailure,
    SourceKind,
    SourceSettings,
)
from omnigent.server.browser_approval import browser_action_user, browser_approval_supported
from omnigent.server.mcp_registry import ADMIN_KEY_PROVIDER_PREFIX, McpRegistry
from omnigent.server.routes._auth_helpers import is_session_owner
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes.mcp_registry_admin import _valid_secret_value, _valid_service_url
from omnigent.server.schemas import MAX_MCP_REGISTRY_SERVICES
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.stores.blind_secret_store import (
    LEASE_SECONDS,
    BlindRequest,
    BlindRequestConflict,
    BlindRequestStore,
    CredentialTarget,
    Selection,
)
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError
from omnigent.stores.mcp_service_store import (
    BlindCredentialCompletion,
    CredentialWriteOp,
    ServiceCapacityError,
    ServiceConflictError,
    StoredMcpService,
    mcp_service_revision,
)

_NO_STORE = {"Cache-Control": "no-store"}
_MAX_BODY = 96_000
_INVOCATION = re.compile(r"^[a-zA-Z0-9_-]{16,96}$")
_SOURCE_CODES = {
    "locked",
    "unauthorized",
    "not_found",
    "unavailable",
    "timeout",
    "rate_limited",
    "stale",
}


class BlindRouteFailure(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code


class _BlindRoute(APIRoute):
    """The common request-validation and failure boundary never reflects request data."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def call(request: Request) -> Response:
            try:
                response = await handler(request)
            except BlindRouteFailure as exc:
                response = JSONResponse({"error": exc.code}, status_code=exc.status)
            except HTTPException as exc:
                code = {401: "unauthorized", 403: "forbidden", 404: "not_found"}.get(
                    exc.status_code, "invalid_input"
                )
                response = JSONResponse(
                    {"error": code},
                    status_code=exc.status_code,
                    headers={
                        key: value
                        for key, value in (exc.headers or {}).items()
                        if key.lower() == "x-omnigent-auth-recovery"
                    },
                )
            except OmnigentError as exc:
                code = {401: "unauthorized", 403: "forbidden"}.get(exc.http_status, "unavailable")
                response = JSONResponse({"error": code}, status_code=exc.http_status)
            except (ValidationError, SecretTooLargeError):
                response = JSONResponse({"error": "invalid_input"}, status_code=422)
            except (BlindRequestConflict, ServiceConflictError, ServiceCapacityError):
                response = JSONResponse({"error": "stale"}, status_code=409)
            except SourceFailure as exc:
                response = JSONResponse(
                    {"error": exc.code if exc.code in _SOURCE_CODES else "unavailable"},
                    status_code=409,
                )
            except Exception:  # noqa: BLE001 - a vendor or DB exception may contain a value
                response = JSONResponse({"error": "unavailable"}, status_code=503)
            response.headers["Cache-Control"] = _NO_STORE["Cache-Control"]
            return response

        return call


class _Create(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invocation: str = Field(pattern=_INVOCATION)
    input_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    cancel_generation: int = Field(ge=0, strict=True)
    native_grant: str | None = Field(None, max_length=2048, repr=False)
    service_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    title: str | None = Field(None, max_length=80)
    url: str | None = Field(None, max_length=2048)
    tools: list[str] | None = Field(None, max_length=64)
    timeout_seconds: int = Field(default=600, ge=60, le=3600, strict=True)


class _Search(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=200)


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str | None = Field(default=None, max_length=16_000, repr=False)
    selection: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{24}$")
    decline: bool = Field(default=False, strict=True)


class _Configure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: SourceSettings
    value: str = Field(min_length=1, max_length=16_000, repr=False)
    expected_revision: str | None = Field(pattern=r"^[0-9a-f]{32}$")


async def _body[Model: BaseModel](request: Request, model: type[Model]) -> Model:
    require_json_content_type(request)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > _MAX_BODY:
            raise BlindRouteFailure(413, "invalid_input")
        data.extend(chunk)
    try:
        return model.model_validate_json(data)
    finally:
        data.clear()


def _request_id(invocation: str) -> str:
    if _INVOCATION.fullmatch(invocation) is None:
        raise BlindRouteFailure(404, "not_found")
    return invocation


def _native_turn_signing_key(auth: AuthProvider | None) -> bytes | None:
    if isinstance(auth, UnifiedAuthProvider) and (key := auth.host_terminal_signing_secret):
        return hmac.digest(key, b"omnigent:blind-credential-turn:v1", hashlib.sha256)
    return None


def mint_blind_native_turn(
    auth: AuthProvider | None, conv: Conversation, actor: str | None
) -> str | None:
    """Bind a native web input to its authenticated author before it enters the queue."""
    key = _native_turn_signing_key(auth)
    if not actor or key is None:
        return None
    return jwt.encode(
        {
            "sub": actor,
            "session": conv.id,
            "generation": conv.cancel_generation,
            "jti": secrets.token_hex(16),
            "exp": int(time.time()) + 3600,
        },
        key,
        algorithm="HS256",
    )


def _native_turn_actor(auth: AuthProvider | None, conv: Conversation, grant: str) -> str | None:
    key = _native_turn_signing_key(auth)
    if key is None:
        return None
    try:
        claims = jwt.decode(grant, key, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.InvalidTokenError:
        return None
    if claims.get("session") != conv.id or claims.get("generation") != conv.cancel_generation:
        return None
    actor = claims["sub"]
    return actor if isinstance(actor, str) else None


def blind_credentials_available(
    registry: McpRegistry | None,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> bool:
    if registry is None or registry.service_store is None or registry.store is None:
        return False
    location = registry.service_store.storage_location
    return (
        browser_approval_supported(auth_provider)
        and permission_store is not None
        and permission_store.storage_location == location
        and registry.store.storage_location == location
        and conversation_store.storage_location == location
        and (
            conversation_store.conversation_storage_location or conversation_store.storage_location
        )
        == location
    )


def create_blind_credential_router(
    registry: McpRegistry,
    *,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> APIRouter:
    router = APIRouter(route_class=_BlindRoute, include_in_schema=False)
    service_store = registry.service_store
    credential_store = registry.store
    if service_store is None or credential_store is None or permission_store is None:
        return router
    if not blind_credentials_available(
        registry, auth_provider, permission_store, conversation_store
    ):
        return router
    store = BlindRequestStore(service_store.storage_location)
    sources = BlindSecretSources(credential_store)

    async def admin(actor: str) -> None:
        if not await asyncio.to_thread(permission_store.is_admin, actor):
            raise BlindRouteFailure(403, "forbidden")

    async def conversation(session_id: str) -> Conversation:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or conv.archived:
            raise BlindRouteFailure(404, "not_found")
        return conv

    async def runner(request: Request, session_id: str) -> Conversation:
        conv = await conversation(session_id)
        token = request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER, "").strip()
        if not token or not conv.runner_id or token_bound_runner_id(token) != conv.runner_id:
            raise BlindRouteFailure(403, "forbidden")
        return conv

    async def turn_actor(conv: Conversation, value: _Create) -> str:
        if conv.cancel_generation != value.cancel_generation:
            raise BlindRequestConflict
        if value.native_grant is not None:
            actor = _native_turn_actor(auth_provider, conv, value.native_grant)
        else:
            item = await asyncio.to_thread(conversation_store.get_item, conv.id, value.input_id)
            if item is None or not isinstance(item.data, MessageData) or item.data.role != "user":
                raise BlindRouteFailure(403, "forbidden")
            actor = item.created_by
        if not actor:
            raise BlindRouteFailure(403, "forbidden")
        if not await asyncio.to_thread(
            is_session_owner,
            actor,
            conv,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ):
            raise BlindRouteFailure(403, "forbidden")
        await admin(actor)
        return actor

    async def browser(request: Request, *, mutating: bool, session_id: str | None = None) -> str:
        actor = browser_action_user(request, auth_provider, mutating=mutating)
        await admin(actor)
        if session_id is not None:
            conv = await conversation(session_id)
            if not await asyncio.to_thread(
                is_session_owner,
                actor,
                conv,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ):
                raise BlindRouteFailure(404, "not_found")
        return actor

    async def owned_card(session_id: str, card_id: str, actor: str) -> BlindRequest:
        card = await asyncio.to_thread(store.get, session_id)
        if card is None or card.id != card_id or card.actor != actor:
            raise BlindRouteFailure(404, "not_found")
        return card

    async def resolve_target(value: _Create) -> CredentialTarget:
        service_id = value.service_id
        if "__" in service_id or service_id == FACTORY_MCP_SERVICE:
            raise BlindRouteFailure(422, "invalid_input")
        current = await asyncio.to_thread(service_store.get, service_id)
        credential_revision = await asyncio.to_thread(
            service_store.credential_revision, f"{ADMIN_KEY_PROVIDER_PREFIX}{service_id}"
        )
        if current is not None:
            if current.auth != "api_key" or any(
                arg is not None for arg in (value.title, value.url, value.tools)
            ):
                raise BlindRouteFailure(409, "stale")
            if _valid_service_url(current.url, allow_http=False) or urlsplit(current.url).query:
                raise BlindRouteFailure(422, "invalid_input")
            return CredentialTarget(
                service_id=service_id,
                title=current.title,
                destination=current.url,
                revision=mcp_service_revision(current),
                credential_revision=credential_revision,
            )
        if (
            registry.file_service(service_id) is not None
            or value.url is None
            or value.title is None
            or value.tools is None
        ):
            raise BlindRouteFailure(404, "not_found")
        title, url = value.title.strip(), value.url.strip()
        tools = list(dict.fromkeys(tool.strip() for tool in value.tools if tool.strip()))
        if (
            not title
            or not tools
            or any(len(tool) > 150 for tool in tools)
            or _valid_service_url(url, allow_http=False)
            or urlsplit(url).query
        ):
            raise BlindRouteFailure(422, "invalid_input")
        draft = StoredMcpService(id=service_id, title=title, url=url, auth="api_key", tools=tools)
        return CredentialTarget(
            service_id=service_id,
            title=title,
            destination=url,
            revision=None,
            credential_revision=credential_revision,
            draft=draft.model_dump(mode="json"),
        )

    @router.post("/sessions/{session_id}/blind-secrets")
    async def create_card(request: Request, session_id: str):
        conv = await runner(request, session_id)
        runner_id = conv.runner_id
        assert runner_id is not None
        value = await _body(request, _Create)
        actor = await turn_actor(conv, value)
        previous = await asyncio.to_thread(store.get, session_id)
        now = int(time.time())
        if (
            previous is not None
            and previous.actor == actor
            and previous.matches(runner_id, value.invocation)
        ):
            return {"status": previous.outcome(now) or "pending"}
        if previous is not None and (
            receipt := previous.receipt(runner_id, value.invocation, now)
        ):
            return {"status": receipt}
        target = await resolve_target(value)
        now = int(time.time())
        card = BlindRequest(
            id=secrets.token_urlsafe(18),
            actor=actor,
            runner_id=runner_id,
            invocation=value.invocation,
            cancel_generation=value.cancel_generation,
            expires_at=now + value.timeout_seconds,
            lease_until=now + LEASE_SECONDS,
            target=target,
        )
        card = await asyncio.to_thread(store.create, session_id, card)
        status = (
            card.outcome(now)
            if card.matches(runner_id, value.invocation)
            else card.receipt(runner_id, value.invocation, now)
        )
        return {"status": status or "pending"}

    @router.post("/sessions/{session_id}/blind-secrets/status/{invocation}")
    async def runner_status(request: Request, session_id: str, invocation: str):
        conv = await runner(request, session_id)
        runner_id = conv.runner_id
        assert runner_id is not None
        invocation = _request_id(invocation)
        state = await asyncio.to_thread(store.keepalive, session_id, runner_id, invocation)
        return {"status": state or "pending"}

    @router.delete("/sessions/{session_id}/blind-secrets/status/{invocation}")
    async def runner_cancel(request: Request, session_id: str, invocation: str):
        conv = await runner(request, session_id)
        card = await asyncio.to_thread(store.get, session_id)
        invocation = _request_id(invocation)
        if card is not None and card.runner_id == conv.runner_id and card.invocation == invocation:
            state = await asyncio.to_thread(
                store.close, session_id, card.id, card.actor, "timed_out"
            )
            return JSONResponse({"status": state})
        if card is not None and conv.runner_id is not None:
            if state := card.receipt(conv.runner_id, invocation, int(time.time())):
                return JSONResponse({"status": state})
        return Response(status_code=204)

    @router.get("/sessions/{session_id}/blind-secrets/pending")
    async def pending(request: Request, session_id: str):
        actor = await browser(request, mutating=False, session_id=session_id)
        card = await asyncio.to_thread(store.get, session_id)
        if card is None or card.actor != actor or card.outcome(int(time.time())) is not None:
            return {"request": None}
        return {
            "request": {
                "id": card.id,
                "title": card.target.title,
                "destination": card.target.destination,
                "expires_at": card.expires_at,
            }
        }

    @router.post("/sessions/{session_id}/blind-secrets/{card_id}/search")
    async def search(request: Request, session_id: str, card_id: str):
        actor = await browser(request, mutating=True, session_id=session_id)
        card = await owned_card(session_id, card_id, actor)
        if card.outcome(int(time.time())) is not None:
            raise BlindRequestConflict
        body = await _body(request, _Search)
        query = body.query.strip()
        if len(query) < 2:
            return {"items": [], "errors": {}}
        items, errors = await sources.search(actor, query)
        per_source: Counter[SourceKind] = Counter()
        visible_items = []
        for item in items:
            if len(item.item_id) <= 256 and per_source[item.kind] < 8:
                visible_items.append(item)
                per_source[item.kind] += 1
        handles = await asyncio.to_thread(
            store.add_selections,
            session_id,
            card.id,
            actor,
            [
                Selection(kind=item.kind, item_id=item.item_id, revision=item.revision)
                for item in visible_items
            ],
        )
        return {
            "items": [
                {"kind": item.kind, "title": item.title, "handle": handle}
                for item, handle in zip(visible_items, handles, strict=True)
            ],
            "errors": {kind: code for kind, code in errors.items() if code in _SOURCE_CODES},
        }

    @router.post("/sessions/{session_id}/blind-secrets/{card_id}/answer")
    async def answer(request: Request, session_id: str, card_id: str):
        actor = await browser(request, mutating=True, session_id=session_id)
        card = await owned_card(session_id, card_id, actor)
        if outcome := card.outcome(int(time.time())):
            return {"status": outcome}
        body = await _body(request, _Answer)
        if sum((body.value is not None, body.selection is not None, body.decline)) != 1:
            raise BlindRouteFailure(422, "invalid_input")
        if body.decline:
            return {
                "status": await asyncio.to_thread(
                    store.close, session_id, card_id, actor, "declined"
                )
            }
        submission, selection = await asyncio.to_thread(
            store.begin_submission, session_id, card_id, actor, body.selection
        )
        try:
            target = card.target
            provider = f"{ADMIN_KEY_PROVIDER_PREFIX}{target.service_id}"
            if target.draft is None:
                record = await asyncio.to_thread(service_store.get, target.service_id)
                if record is None or mcp_service_revision(record) != target.revision:
                    raise BlindRequestConflict
            else:
                record = StoredMcpService.model_validate(target.draft)
            if (
                await asyncio.to_thread(service_store.credential_revision, provider)
                != target.credential_revision
            ):
                raise BlindRequestConflict

            value = body.value
            if selection is not None:
                value = await sources.fetch(
                    actor,
                    SourceCandidate(
                        kind=selection.kind,
                        item_id=selection.item_id,
                        title="",
                        revision=selection.revision,
                    ),
                )
            if value is None or _valid_secret_value(value):
                raise BlindRouteFailure(422, "invalid_input")

            await asyncio.to_thread(
                service_store.upsert_with_credentials,
                record,
                actor=actor,
                require_admin=True,
                if_absent=target.revision is None,
                file_service_ids=registry.file_service_ids(),
                max_services=MAX_MCP_REGISTRY_SERVICES,
                cipher=credential_store._cipher,
                credential_ops=[
                    CredentialWriteOp(
                        provider,
                        "upsert",
                        {"secret": value},
                        metadata={"bound_url": target.destination},
                    )
                ],
                blind_completion=BlindCredentialCompletion(
                    session_id, card_id, actor, submission, selection_handle=body.selection
                ),
            )
        except BaseException:
            with suppress(Exception):
                await asyncio.to_thread(store.release_submission, session_id, submission)
            raise
        # The persisted receipt is authoritative if catalog refresh is interrupted.
        with suppress(Exception):
            await asyncio.to_thread(registry.reload_from_store)
        return {"status": "saved"}

    @router.get("/me/blind-secret-sources")
    async def list_sources(request: Request):
        actor = await browser(request, mutating=False)
        return {"sources": await sources.list_connections(actor)}

    @router.post("/me/blind-secret-sources")
    async def configure_source(request: Request):
        actor = await browser(request, mutating=True)
        body = await _body(request, _Configure)
        source = await sources.configure(
            actor, body.settings, body.value, expected_revision=body.expected_revision
        )
        return {"status": "saved", "source": source}

    @router.delete("/me/blind-secret-sources/{kind}", status_code=204)
    async def remove_source(request: Request, kind: SourceKind):
        actor = await browser(request, mutating=True)
        revision = request.headers.get("if-match", "")
        if re.fullmatch(r'"[0-9a-f]{32}"', revision) is None:
            raise BlindRouteFailure(422, "invalid_input")
        await sources.remove(actor, kind, revision[1:-1])
        return Response(status_code=204)

    @router.post("/me/blind-secret-sources/{kind}/test")
    async def test_source(request: Request, kind: SourceKind):
        actor = await browser(request, mutating=True)
        await sources.test(actor, kind)
        return {"status": "connected"}

    return router
