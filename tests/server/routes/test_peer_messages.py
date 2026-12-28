"""Route tests for session peer messaging.

Builds the full app with the ``session_peer_messaging`` flag on (or off),
two runner-bound sessions, and a fake ``post_event_impl`` that records
inline-delivery calls and returns scripted shapes. Covers every
disposition row, the four order-sensitive precedences, closed detection,
native failure mapping, ``wait_seconds``, guard concurrency, the relay
depth hold and rate delays, reply detection, and the GET / action routes.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.db.utils import generate_agent_id, now_epoch
from omnigent.entities import SessionPeerMessage
from omnigent.entities.conversation import Conversation, MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runtime import pending_elicitations
from omnigent.sdk_peer_delivery import SDK_PEER_CAPABILITY, sdk_attempt
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes.sessions import routes_peer as peer_module
from omnigent.server.routes.sessions.routes_peer import (
    PEER_HOLD_LIFETIME,
    PEER_PAIR_LIMIT,
    PEER_QUEUE_LIFETIME,
    PEER_SENDER_LIMIT,
    PeerSendRequest,
    format_peer_envelope,
    has_older_undelivered,
    register_peer_routes,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

AGENT_ID = generate_agent_id()
ALICE = "alice@example.com"
BOB = "bob@example.com"


@pytest.mark.parametrize("runner_status", ["buffered", "accepted"])
async def test_native_peer_buffer_is_uncertain_until_transcript_acceptance(
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    runner_status: str,
) -> None:
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import SessionEventInput

    receiver = peer_env["receiver"]
    monkeypatch.setattr(
        orchestration, "_native_terminal_runtime", lambda _: ("Claude", None, "claude-native")
    )
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(202, json={"status": runner_status})
        ),
    ) as runner:
        body = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": "peer request"}],
                "peer_message_id": "a" * 32,
            },
        )
        if runner_status == "buffered":
            with pytest.raises(HTTPException, match="buffered"):
                await orchestration._forward_native_terminal_message(
                    runner, receiver.id, receiver, body
                )
        else:
            await orchestration._forward_native_terminal_message(
                runner, receiver.id, receiver, body
            )
        # A human follow-up keeps the normal pending-input behavior.
        body.data.pop("peer_message_id")
        await orchestration._forward_native_terminal_message(runner, receiver.id, receiver, body)


async def test_claim_capable_buffered_peer_stays_uncertain_through_delivery(
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import SessionEventInput

    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    monkeypatch.setattr(
        orchestration, "_native_terminal_runtime", lambda _: ("Claude", None, "claude-native")
    )
    peer_content = [{"type": "input_text", "text": "peer request"}]
    web_content = [{"type": "input_text", "text": "web follow-up"}]
    peer_pending = pending_inputs.record(receiver.id, peer_content, peer_message_id="a" * 32)
    web_pending = pending_inputs.record(receiver.id, web_content)
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                202, json={"status": "buffered"}, headers={"X-Omnigent-Pending-Input-Claim": "1"}
            )
        ),
    ) as runner:
        try:
            with pytest.raises(HTTPException, match="buffered") as raised:
                await orchestration._forward_native_terminal_message(
                    runner,
                    receiver.id,
                    receiver,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": peer_content,
                            "peer_message_id": "a" * 32,
                        },
                    ),
                    input_delivery=pending_inputs.delivery_attributes_for(
                        receiver.id, peer_pending
                    ),
                )
            assert pending_inputs.runner_lease_remaining(receiver.id, peer_pending) is not None
            # The peer layer still sees an unconfirmed delivery and keeps the record.
            fake.error = raised.value
            result = await peer_env["app"].state.peer_send(
                sender=sender,
                receiver_id=receiver.id,
                text=f"buffered-{uuid.uuid4().hex}",
                correlation_id=None,
            )
            assert result["disposition"] == "queued", result
            assert result["reason"] == "uncertain"
            stored = peer_env["peer_store"].get(result["peer_id"])
            assert stored is not None and stored.state == "delivering"
            # A plain web input on the same runner keeps the ordinary accepted path.
            assert await orchestration._forward_native_terminal_message(
                runner,
                receiver.id,
                receiver,
                SessionEventInput(type="message", data={"role": "user", "content": web_content}),
                input_delivery=pending_inputs.delivery_attributes_for(receiver.id, web_pending),
            )
            # A system input that waits for confirmation still reports it unconfirmed.
            with pytest.raises(orchestration._NativeDeliveryUncertain):
                await orchestration._forward_native_terminal_message(
                    runner,
                    receiver.id,
                    receiver,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": "[System: note]"}],
                            "confirm_delivery": True,
                        },
                    ),
                )
        finally:
            fake.error = None
            pending_inputs.resolve(receiver.id, peer_pending)
            pending_inputs.resolve(receiver.id, web_pending)


def _real_claude_dispatch(
    peer_env: dict[str, Any],
    runner: httpx.AsyncClient,
    receiver_id: str,
) -> Callable[[str, Any], Awaitable[dict[str, Any]]]:
    """The receiver's native dispatch and the response the events route builds from it."""
    from omnigent.server.routes._sessions import orchestration

    async def _dispatch(session_id: str, body: Any) -> dict[str, Any]:
        if session_id != receiver_id:
            # A back-notice to the sender.
            return {"queued": True, "item_id": "notice"}
        conv = peer_env["conv_store"].get_conversation(session_id)
        result = await orchestration._dispatch_session_event_to_runner_impl(
            session_id,
            conv,
            body,
            peer_env["conv_store"],
            runner,
            agent_name=None,
            file_store=None,
            artifact_store=None,
            native_terminal_ready=True,
        )
        response: dict[str, Any] = {"queued": True, "forwarded": result.forwarded}
        if result.native_receipt_pending:
            response["native_receipt_pending"] = True
        if result.pending_id is not None:
            response["pending_id"] = result.pending_id
        return response

    return _dispatch


async def _mirror_runner_event(
    peer_env: dict[str, Any], receiver: Conversation, event: dict[str, Any]
) -> bool:
    """Persist the CLI's mirror of a forwarded copy as the external-item route does."""
    from omnigent.runtime import pending_inputs
    from omnigent.server import peer_sweeper
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import SessionEventInput

    # A text match only identifies the bubble. Require the claimed paste receipt too.
    assert (
        pending_inputs.mark_lifecycle(
            receiver.id,
            pending_id=event["pending_id"],
            delivery_attempt_id=event["delivery_attempt_id"],
            stage="native_turn_completed",
            input_received=True,
        )
        == event["pending_id"]
    )
    item_id, replayed = await orchestration._persist_external_conversation_item(
        receiver.id,
        receiver,
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {"role": "user", "content": event["content"]},
                "response_id": f"resp-{uuid.uuid4().hex}",
            },
        ),
        peer_env["conv_store"],
    )
    assert item_id is not None and not replayed
    return await asyncio.to_thread(
        peer_sweeper.settle_from_mirrored_envelope,
        peer_env["peer_store"],
        peer_env["conv_store"],
        receiver.id,
        item_id,
    )


def _claim_runner_event(
    peer_env: dict[str, Any], receiver: Conversation, event: dict[str, Any]
) -> None:
    """The runner's paste claim, as the claim route grants and records it."""
    from omnigent.runtime import pending_inputs
    from omnigent.server import peer_sweeper

    assert pending_inputs.claim_runner_input(
        receiver.id, event["pending_id"], "paste", expected_attempt_id=event["delivery_attempt_id"]
    )
    peer_id = pending_inputs.peer_message_id_for(receiver.id, event["pending_id"])
    assert peer_id is not None
    assert peer_sweeper.mark_peer_copy_claimed(
        peer_env["peer_store"], receiver.id, peer_id, event["delivery_attempt_id"]
    )


def _delivery_errors(peer_env: dict[str, Any], receiver: Conversation) -> list[Any]:
    return [
        item
        for item in peer_env["conv_store"].list_items(receiver.id).data
        if item.type == "error"
    ]


@pytest.mark.parametrize("finished_first", ["failure", "mirror"])
async def test_accepted_claude_peer_copy_keeps_the_outcome_that_landed_before_the_reply(
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    finished_first: str,
) -> None:
    """A failure or mirror that removes the entry before the 202 is read decides the record."""
    from omnigent.runtime import pending_inputs, session_stream
    from omnigent.server.peer_sweeper import _RECONCILE_GRACE_S
    from omnigent.server.routes._sessions import orchestration

    receiver = _native_receiver(monkeypatch, peer_env, harness_override="claude-native")
    monkeypatch.setattr(
        orchestration, "_native_terminal_runtime", lambda _: ("Claude", None, "claude-native")
    )
    events: list[dict[str, Any]] = []

    async def _runner(request: httpx.Request) -> httpx.Response:
        event = json.loads(request.content)
        events.append(event)
        # The runner's paste task claims before its 202 reaches the server.
        _claim_runner_event(peer_env, receiver, event)
        if finished_first == "failure":
            # Claude refused the pasted prompt (e.g. a prompt hook) and is idle again.
            assert await orchestration._settle_lost_runner_input(
                peer_env["conv_store"],
                receiver.id,
                event["pending_id"],
                "native_input_refused",
                claim_outcome=False,
                expected_attempt_id=event["delivery_attempt_id"],
            )
        else:
            assert await _mirror_runner_event(peer_env, receiver, event)
        return httpx.Response(
            202, json={"status": "accepted"}, headers={"X-Omnigent-Pending-Input-Claim": "1"}
        )

    runner = httpx.AsyncClient(base_url="http://runner", transport=httpx.MockTransport(_runner))
    peer_env["fake"].dispatch = _real_claude_dispatch(peer_env, runner, receiver.id)
    try:
        result = await peer_env["app"].state.peer_send(
            sender=peer_env["sender"],
            receiver_id=receiver.id,
            text=f"accepted-{uuid.uuid4().hex}",
            correlation_id=None,
        )
        assert len(events) == 1
        assert not pending_inputs.holds_peer_message(receiver.id, result["peer_id"])
        stored = peer_env["peer_store"].get(result["peer_id"])
        assert stored is not None
        sweeper = peer_env["app"].state.peer_sweeper
        after_grace = int(time.time()) + _RECONCILE_GRACE_S + 1
        if finished_first == "mirror":
            # The sender's result follows the record the mirror already settled.
            assert result["disposition"] == "delivered", result
            assert stored.state == "delivered"
            await sweeper._reconcile_stale_delivering(after_grace)
            assert peer_env["peer_store"].get(stored.id).state == "delivered"
            return
        assert (result["disposition"], result["reason"]) == ("queued", "uncertain")
        assert stored.state == "delivering"
        monkeypatch.setitem(
            cast(Any, sessions_module._session_status_cache), receiver.id, "running"
        )
        await sweeper._reconcile_stale_delivering(after_grace)
        assert peer_env["peer_store"].get(stored.id).state == "delivering"
        monkeypatch.setitem(cast(Any, sessions_module._session_status_cache), receiver.id, "idle")
        await sweeper._reconcile_stale_delivering(after_grace)
        await sweeper._reconcile_stale_delivering(after_grace)
        # A claimed copy ends once, with its one card; it is never resent.
        ended = peer_env["peer_store"].get(stored.id)
        assert (ended.state, ended.reason) == ("failed", "delivery_uncertain")
        assert len(_delivery_errors(peer_env, receiver)) == 1
        assert len(events) == 1
    finally:
        peer_env["fake"].dispatch = None
        await runner.aclose()
        for task in list(orchestration._runner_input_lease_tasks):
            task.cancel()
        for pending_id in pending_inputs.pending_ids(receiver.id):
            pending_inputs.resolve(receiver.id, pending_id)
        session_stream.close(receiver.id)


@pytest.mark.parametrize("ending", ["lost-before-claim", "lease-expired-after-claim"])
async def test_claude_peer_copy_without_a_mirror_is_resent_only_if_never_claimed(
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
) -> None:
    """A pasted copy whose runner dropped before the mirror is not delivered a second time."""
    from omnigent.runtime import pending_inputs, session_stream
    from omnigent.server.peer_sweeper import _RECONCILE_GRACE_S
    from omnigent.server.routes._sessions import orchestration

    receiver = _native_receiver(monkeypatch, peer_env, harness_override="claude-native")
    monkeypatch.setattr(
        orchestration, "_native_terminal_runtime", lambda _: ("Claude", None, "claude-native")
    )
    events: list[dict[str, Any]] = []

    def _runner(request: httpx.Request) -> httpx.Response:
        events.append(json.loads(request.content))
        return httpx.Response(
            202, json={"status": "accepted"}, headers={"X-Omnigent-Pending-Input-Claim": "1"}
        )

    runner = httpx.AsyncClient(base_url="http://runner", transport=httpx.MockTransport(_runner))
    peer_env["fake"].dispatch = _real_claude_dispatch(peer_env, runner, receiver.id)
    try:
        result = await peer_env["app"].state.peer_send(
            sender=peer_env["sender"],
            receiver_id=receiver.id,
            text=f"run-once-{uuid.uuid4().hex}",
            correlation_id=None,
        )
        assert (result["disposition"], result["reason"]) == ("queued", "uncertain")
        (event,) = events
        pending_id = event["pending_id"]
        if ending == "lost-before-claim":
            # The runner exits before its claim; the next queue snapshot lacks the copy.
            await orchestration._reconcile_runner_input_leases(
                peer_env["conv_store"],
                receiver.id,
                {"active_pending_ids": [], "queued_pending_ids": []},
                {pending_id},
            )
        else:
            # Claude ran the pasted copy, then the runner dropped before its mirror.
            _claim_runner_event(peer_env, receiver, event)
            expired = time.time() + pending_inputs._CLAIMED_INPUT_TIMEOUT_S + 1
            monkeypatch.setattr(pending_inputs, "_now", lambda: expired)
            await orchestration._watch_runner_input_lease(
                peer_env["conv_store"], receiver.id, pending_id
            )
        assert not pending_inputs.holds_peer_message(receiver.id, result["peer_id"])
        monkeypatch.setitem(cast(Any, sessions_module._session_status_cache), receiver.id, "idle")
        await peer_env["app"].state.peer_sweeper._reconcile_stale_delivering(
            int(time.time()) + _RECONCILE_GRACE_S + 1
        )
        ended = peer_env["peer_store"].get(result["peer_id"])
        assert ended is not None
        if ending == "lost-before-claim":
            # Never claimed: the copy provably did not reach Claude and may go again.
            assert ended.state == "pending"
        else:
            assert (ended.state, ended.reason) == ("failed", "delivery_uncertain")
            (error,) = _delivery_errors(peer_env, receiver)
            assert error.data.model_dump()["code"] == "native_input_delivery_uncertain"
        assert len(events) == 1
    finally:
        peer_env["fake"].dispatch = None
        await runner.aclose()
        for task in list(orchestration._runner_input_lease_tasks):
            task.cancel()
        for pending_id in pending_inputs.pending_ids(receiver.id):
            pending_inputs.resolve(receiver.id, pending_id)
        session_stream.close(receiver.id)


@pytest.mark.parametrize(
    ("runner_status", "claim_capable"),
    [("accepted", True), ("accepted", False), ("buffered", True)],
    ids=["accepted", "old-runner", "buffered"],
)
async def test_claude_peer_copy_mirror_releases_the_pair_at_once(
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    runner_status: str,
    claim_capable: bool,
) -> None:
    """The first copy's mirror settles it at once, so the next same-pair send goes straight out."""
    from omnigent.runtime import pending_inputs, session_stream
    from omnigent.server.routes._sessions import orchestration

    receiver = _native_receiver(monkeypatch, peer_env, harness_override="claude-native")
    monkeypatch.setattr(
        orchestration, "_native_terminal_runtime", lambda _: ("Claude", None, "claude-native")
    )
    headers = {"X-Omnigent-Pending-Input-Claim": "1"} if claim_capable else {}
    events: list[dict[str, Any]] = []

    def _runner(request: httpx.Request) -> httpx.Response:
        events.append(json.loads(request.content))
        return httpx.Response(202, json={"status": runner_status}, headers=headers)

    runner = httpx.AsyncClient(base_url="http://runner", transport=httpx.MockTransport(_runner))
    peer_env["fake"].dispatch = _real_claude_dispatch(peer_env, runner, receiver.id)

    async def _send(text: str) -> dict[str, Any]:
        return await peer_env["app"].state.peer_send(
            sender=peer_env["sender"], receiver_id=receiver.id, text=text, correlation_id=None
        )

    try:
        first = await _send(f"first-{uuid.uuid4().hex}")
        first_record = peer_env["peer_store"].get(first["peer_id"])
        assert first_record is not None
        if claim_capable:
            # The reply only says the runner has it (or holds it); the mirror settles it,
            # seconds later rather than after the sweeper's 120 s grace.
            assert (first["disposition"], first["reason"]) == ("queued", "uncertain")
            assert first_record.state == "delivering"
            assert pending_inputs.holds_peer_message(receiver.id, first_record.id)
            _claim_runner_event(peer_env, receiver, events[0])
            assert await _mirror_runner_event(peer_env, receiver, events[0])
            assert peer_env["peer_store"].get(first_record.id).state == "delivered"
        else:
            assert first["disposition"] == "delivered", first
            assert first_record.state == "delivered"
        second = await _send(f"second-{uuid.uuid4().hex}")
        # Forwarded on the spot, not queued behind the first record.
        assert len(events) == 2
        second_record = peer_env["peer_store"].get(second["peer_id"])
        assert second_record is not None
        assert second_record.state == ("delivering" if claim_capable else "delivered")
    finally:
        peer_env["fake"].dispatch = None
        await runner.aclose()
        for task in list(orchestration._runner_input_lease_tasks):
            task.cancel()
        for pending_id in pending_inputs.pending_ids(receiver.id):
            pending_inputs.resolve(receiver.id, pending_id)
        session_stream.close(receiver.id)


async def test_claimed_peer_copy_whose_reply_was_lost_waits_for_its_mirror(
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy the runner claimed before its 202 was lost is not reported delivered."""
    from omnigent.runtime import pending_inputs, session_stream
    from omnigent.server.routes._sessions import orchestration

    receiver = _native_receiver(monkeypatch, peer_env, harness_override="claude-native")
    monkeypatch.setattr(
        orchestration, "_native_terminal_runtime", lambda _: ("Claude", None, "claude-native")
    )
    events: list[dict[str, Any]] = []

    def _runner(request: httpx.Request) -> httpx.Response:
        event = json.loads(request.content)
        events.append(event)
        _claim_runner_event(peer_env, receiver, event)
        raise httpx.ReadTimeout("reply lost", request=request)

    runner = httpx.AsyncClient(base_url="http://runner", transport=httpx.MockTransport(_runner))
    peer_env["fake"].dispatch = _real_claude_dispatch(peer_env, runner, receiver.id)
    try:
        result = await peer_env["app"].state.peer_send(
            sender=peer_env["sender"],
            receiver_id=receiver.id,
            text=f"reply-lost-{uuid.uuid4().hex}",
            correlation_id=None,
        )
        assert (result["disposition"], result["reason"]) == ("queued", "uncertain"), result
        stored = peer_env["peer_store"].get(result["peer_id"])
        assert stored is not None
        assert (stored.state, stored.reason) == (
            "delivering",
            f"native_claimed:{events[0]['delivery_attempt_id']}",
        )
        assert await _mirror_runner_event(peer_env, receiver, events[0])
        assert peer_env["peer_store"].get(stored.id).state == "delivered"
        assert len(events) == 1
    finally:
        peer_env["fake"].dispatch = None
        await runner.aclose()
        for task in list(orchestration._runner_input_lease_tasks):
            task.cancel()
        for pending_id in pending_inputs.pending_ids(receiver.id):
            pending_inputs.resolve(receiver.id, pending_id)
        session_stream.close(receiver.id)


async def test_failed_re_read_keeps_an_uncertain_send_trackable(
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a confirmed delivered record upgrades the result; a read error does not."""
    from omnigent.runtime import pending_inputs, session_stream
    from omnigent.server.routes._sessions import orchestration

    receiver = _native_receiver(monkeypatch, peer_env, harness_override="claude-native")
    monkeypatch.setattr(
        orchestration, "_native_terminal_runtime", lambda _: ("Claude", None, "claude-native")
    )
    events: list[dict[str, Any]] = []
    fail_reads = {"next": False}
    original_get = SqlAlchemyPeerMessageStore.get

    def _get(self: SqlAlchemyPeerMessageStore, peer_id: str) -> SessionPeerMessage | None:
        if fail_reads["next"]:
            fail_reads["next"] = False
            raise RuntimeError("peer store unavailable")
        return original_get(self, peer_id)

    monkeypatch.setattr(SqlAlchemyPeerMessageStore, "get", _get)

    def _runner(request: httpx.Request) -> httpx.Response:
        events.append(json.loads(request.content))
        fail_reads["next"] = True
        return httpx.Response(
            202, json={"status": "accepted"}, headers={"X-Omnigent-Pending-Input-Claim": "1"}
        )

    runner = httpx.AsyncClient(base_url="http://runner", transport=httpx.MockTransport(_runner))
    peer_env["fake"].dispatch = _real_claude_dispatch(peer_env, runner, receiver.id)
    text = f"re-read-{uuid.uuid4().hex}"
    try:
        result = await peer_env["app"].state.peer_send(
            sender=peer_env["sender"], receiver_id=receiver.id, text=text, correlation_id=None
        )
        assert not fail_reads["next"]
        assert (result["disposition"], result["reason"]) == ("queued", "uncertain"), result
        stored = peer_env["peer_store"].get(result["peer_id"])
        assert stored is not None
        assert stored.state == "delivering"
        # The uncertain verdict keeps the reservation: an identical resend is not forwarded.
        await peer_env["app"].state.peer_send(
            sender=peer_env["sender"], receiver_id=receiver.id, text=text, correlation_id=None
        )
        assert len(events) == 1
    finally:
        peer_env["fake"].dispatch = None
        await runner.aclose()
        for task in list(orchestration._runner_input_lease_tasks):
            task.cancel()
        for pending_id in pending_inputs.pending_ids(receiver.id):
            pending_inputs.resolve(receiver.id, pending_id)
        session_stream.close(receiver.id)


def _build_peer_app(
    *,
    conversation_store: SqlAlchemyConversationStore,
    permission_store: SqlAlchemyPermissionStore | None,
    agent_store: SqlAlchemyAgentStore | None,
    peer_message_store: SqlAlchemyPeerMessageStore,
    post_event_impl: Any,
    liveness_lookup: Any,
    feature_flags: Any,
    runner_tunnel_tokens: frozenset[str] | None = None,
    runner_router: Any = None,
) -> FastAPI:
    """A minimal app hosting only the peer routes, wired via ``register_peer_routes``.

    F1 removed the module-level test seams (``_POST_EVENT_IMPL_OVERRIDE`` /
    ``_LIVENESS_OVERRIDE``); fakes are injected through
    ``register_peer_routes``'s own parameters instead, on a small app built
    directly rather than through ``create_app`` (which hardwires the real
    liveness/delivery wiring that these tests need to fake).
    """
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return await request_validation_exception_handler(request, exc)

    router = APIRouter()
    app.state.peer_send = register_peer_routes(
        router,
        post_event_impl=post_event_impl,
        conversation_store=conversation_store,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header"),
        liveness_lookup=liveness_lookup,
        runner_tunnel_tokens=runner_tunnel_tokens,
        feature_flags=feature_flags,
        peer_message_store=peer_message_store,
        runner_router=runner_router,
        agent_store=agent_store,
        app_state=app.state,
    ).send
    app.include_router(router, prefix="/v1")
    return app


def _headers(user: str | None = None, token: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if user is not None:
        headers["X-Forwarded-Email"] = user
    if token is not None:
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = token
    return headers


def _runner_pair() -> tuple[str, str]:
    token = secrets.token_hex(16)
    return token, token_bound_runner_id(token)


class _FakePostEvent:
    """Recording ``post_event_impl`` with a scripted outcome."""

    def __init__(self, outcome: dict[str, Any] | None = None) -> None:
        self.outcome: dict[str, Any] = outcome or {
            "queued": True,
            "forwarded": True,
            "delivery_outcome": "steered",
            "item_id": "item_1",
        }
        self.calls: list[dict[str, Any]] = []
        self.error: BaseException | None = None
        self.dispatch: Callable[[str, Any], Awaitable[dict[str, Any]]] | None = None

    async def __call__(self, request: Any, session_id: str, body: Any, **_kwargs: Any) -> Any:
        self.calls.append({"session_id": session_id, "type": body.type, "data": body.data})
        if self.error is not None:
            raise self.error
        if self.dispatch is not None:
            return await self.dispatch(session_id, body)
        return dict(self.outcome)


@pytest.fixture()
def peer_env(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> dict[str, Any]:
    """App with flag on, two owned sessions, fake inline delivery, test client pieces."""
    sdk_steering = getattr(request, "param", False)
    agent_store = SqlAlchemyAgentStore(db_uri)
    agent_store.create(agent_id=AGENT_ID, name="test-agent", bundle_location="test:///bundle")
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    peer_store = SqlAlchemyPeerMessageStore(db_uri)
    for user in (ALICE, BOB):
        perm_store.ensure_user(user)
    sender_token, sender_runner = _runner_pair()
    receiver_token, receiver_runner = _runner_pair()
    sender = conv_store.create_conversation(
        title="sender", agent_id=AGENT_ID, runner_id=sender_runner
    )
    receiver = conv_store.create_conversation(
        title="receiver",
        agent_id=AGENT_ID,
        runner_id=receiver_runner,
        harness_override="codex" if sdk_steering else None,
    )
    perm_store.grant(ALICE, sender.id, LEVEL_OWNER)
    perm_store.grant(ALICE, receiver.id, LEVEL_OWNER)
    fake = _FakePostEvent()
    post_kwargs: list[dict[str, Any]] = []
    offline_ids: set[str] = set()
    host_online_ids: set[str] = set()
    peer_module._PEER_ADMISSION._pair_sends.clear()
    peer_module._PEER_ADMISSION._sender_sends.clear()
    peer_module._PEER_ADMISSION._pair_texts.clear()

    async def _fake_post_event_impl(
        request: Any, session_id: str, body: Any, **kwargs: Any
    ) -> Any:
        post_kwargs.append(kwargs)
        return await fake(request, session_id, body)

    async def _fake_runner_client(
        session_id: str, runner_router: Any = None, **kwargs: Any
    ) -> None:
        del session_id, runner_router, kwargs
        return

    def _scripted_liveness(ids: list[str]) -> dict[str, Any]:
        from omnigent.server.routes.sessions import SessionLiveness

        return {
            sid: SessionLiveness(
                runner_online=sid not in offline_ids,
                host_online=True if sid in host_online_ids else None,
            )
            for sid in ids
        }

    monkeypatch.setattr(sessions_module, "_get_runner_client", _fake_runner_client)
    monkeypatch.setattr(peer_module, "_get_runner_client", _fake_runner_client)
    features = "session_peer_messaging"
    runner_router = None
    if sdk_steering:
        features += ",sdk_peer_steering"
        runner_router = SimpleNamespace(
            runner_has_capability=lambda runner_id, capability: (
                runner_id == receiver_runner and capability == SDK_PEER_CAPABILITY
            ),
        )
    app = _build_peer_app(
        conversation_store=conv_store,
        permission_store=perm_store,
        agent_store=agent_store,
        peer_message_store=peer_store,
        post_event_impl=_fake_post_event_impl,
        liveness_lookup=_scripted_liveness,
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        runner_router=runner_router,
    )
    return {
        "app": app,
        "fake": fake,
        "post_kwargs": post_kwargs,
        "sdk_steering": sdk_steering,
        "offline_ids": offline_ids,
        "host_online_ids": host_online_ids,
        "sender": sender,
        "receiver": receiver,
        "sender_token": sender_token,
        "receiver_token": receiver_token,
        "conv_store": conv_store,
        "peer_store": peer_store,
        "perm_store": perm_store,
    }


def _null_runner_client() -> Any:
    async def _none(*_args: Any, **_kwargs: Any) -> None:
        return None

    return _none


@pytest_asyncio.fixture()
async def peer_client(peer_env: dict[str, Any]) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client wired to the peer-messaging app."""
    transport = httpx.ASGITransport(app=peer_env["app"])
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _send(
    peer_env: dict[str, Any],
    receiver_id: str,
    sender_id: str,
    token: str,
    text: str = "hello",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "method": "POST",
        "url": f"/v1/sessions/{receiver_id}/peer-messages",
        "json": {"sender_session_id": sender_id, "text": text, **extra},
        "headers": _headers(ALICE, token),
    }


def _mirror_envelope(
    peer_env: dict[str, Any],
    record: SessionPeerMessage,
    *,
    conversation_id: str,
    text: str = "peer body",
) -> None:
    """Append one record's real envelope to a conversation as user input."""
    envelope = format_peer_envelope(
        sender_session_id=record.sender_session_id,
        sender_title="Sender",
        sender_agent_name=None,
        sender_project_id=None,
        ref=record.ref,
        peer_id=record.id,
        text=text,
    )
    peer_env["conv_store"].append(
        conversation_id,
        [
            NewConversationItem(
                type="message",
                response_id=f"resp-{uuid.uuid4().hex}",
                data=MessageData(role="user", content=[{"type": "input_text", "text": envelope}]),
            )
        ],
    )


def _seed_trigger_depth(peer_env: dict[str, Any], depth: int) -> SessionPeerMessage:
    """Seed a delivered record whose envelope is the sender's latest input."""
    sender = peer_env["sender"]
    record = peer_env["peer_store"].create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=peer_env["receiver"].id,
            receiver_session_id=sender.id,
            ref=f"trigger-{uuid.uuid4().hex}",
            text="trigger",
            state="delivered",
            relay_depth=depth,
            created_at=1,
            expires_at=2,
        )
    )
    _mirror_envelope(peer_env, record, conversation_id=sender.id, text="trigger body")
    return record


def _native_receiver(
    monkeypatch: pytest.MonkeyPatch,
    peer_env: dict[str, Any],
    *,
    kind: str = "default",
    parent_id: str | None = None,
    harness: str = "claude-native",
    cached_status: str | None = None,
    wrapper: str | None = None,
    harness_override: str | None = None,
) -> Conversation:
    """A native terminal receiver, optionally a dispatched child or a mirror."""
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    receiver = conv_store.create_conversation(
        kind=kind,
        title=f"nat-{uuid.uuid4().hex[:6]}",
        agent_id=AGENT_ID,
        runner_id="rst",
        parent_conversation_id=parent_id,
        labels={WRAPPER_LABEL_KEY: wrapper} if wrapper is not None else None,
        harness_override=harness_override,
    )
    peer_env["perm_store"].grant(ALICE, receiver.id, LEVEL_OWNER)
    monkeypatch.setattr(
        peer_module, "_is_native_terminal_session", lambda conv: conv.id == receiver.id
    )

    async def _present_runner_client(
        session_id: str, runner_router: Any = None, **kwargs: Any
    ) -> Any:
        del session_id, runner_router, kwargs
        return object()

    monkeypatch.setattr(peer_module, "_get_runner_client", _present_runner_client)

    async def _ready_ok(runner_client: Any, session_id: str, conv: Any, **kwargs: Any) -> Any:
        del runner_client, session_id, conv, kwargs
        from omnigent.server.routes.sessions import _NativeTerminalEnsureOutcome

        return _NativeTerminalEnsureOutcome(error=None)

    monkeypatch.setattr(peer_module, "_ensure_native_terminal_ready", _ready_ok)
    monkeypatch.setattr(
        peer_module, "_native_terminal_runtime", lambda conv: ("Claude", "model", harness)
    )
    if cached_status is not None:
        monkeypatch.setitem(
            cast(Any, sessions_module._session_status_cache), receiver.id, cached_status
        )
    # A confirmed native forward (item id with a pending id is the failure shape).
    peer_env["fake"].outcome = {"queued": True, "pending_id": "pending_1"}
    return receiver


def _steerable_receiver(
    monkeypatch: pytest.MonkeyPatch,
    peer_env: dict[str, Any],
    *,
    harness: str = "claude-native",
    cached_status: str = "running",
) -> Conversation:
    """A native receiver that reads steerable: mid-turn + a steerable harness."""
    return _native_receiver(monkeypatch, peer_env, harness=harness, cached_status=cached_status)


def _owned_parent(peer_env: dict[str, Any], *, title: str = "parent") -> Conversation:
    """Create an owned top-level session to parent a child receiver."""
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    parent = conv_store.create_conversation(
        title=f"{title}-{uuid.uuid4().hex[:6]}", agent_id=AGENT_ID, runner_id="rpar"
    )
    peer_env["perm_store"].grant(ALICE, parent.id, LEVEL_OWNER)
    return parent


def _queued_record(
    peer_env: dict[str, Any],
    *,
    sender_id: str,
    receiver_id: str,
) -> SessionPeerMessage:
    """Seed an older queued record to clear the per-pair FIFO for a send."""
    now = int(time.time())
    return peer_env["peer_store"].create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=sender_id,
            receiver_session_id=receiver_id,
            ref=f"older-{uuid.uuid4().hex}",
            text="older",
            state="queued",
            created_at=now - 10,
            expires_at=now + 3600,
        )
    )


# ── envelope ────────────────────────────────────────────────────────


def test_envelope_pins_header_and_body() -> None:
    """The envelope carries sender identity, ref, the record id, then the body."""
    envelope = format_peer_envelope(
        sender_session_id="sess1",
        sender_title='My "quoted" title',
        sender_agent_name="Claude",
        sender_project_id="proj9",
        ref="corr1",
        peer_id="peer1",
        text="do the thing",
    )
    assert envelope == (
        "[Peer message from session sess1 msg=peer1 "
        "\"My 'quoted' title\" (Claude · proj9) ref=corr1]\n\n"
        "do the thing"
    )


def test_envelope_strips_closed_marker_and_omits_project() -> None:
    """Closed title markers never leak; project renders only when set."""
    envelope = format_peer_envelope(
        sender_session_id="s",
        sender_title="researcher:auth:closed:conv_abc123",
        sender_agent_name=None,
        sender_project_id=None,
        ref="r",
        peer_id="peer2",
        text="hi",
    )
    assert '"researcher:auth"' in envelope.split("\n")[0]
    assert "(session)" in envelope.split("\n")[0]
    assert "msg=peer2" in envelope.split("\n")[0]


# ── happy path ──────────────────────────────────────────────────────


async def test_delivered_inline_when_idle(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Idle receiver: inline delivery, delivered record, envelope content."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    kwargs = _send(peer_env, receiver.id, sender.id, peer_env["sender_token"])
    resp = await peer_client.post(kwargs["url"], json=kwargs["json"], headers=kwargs["headers"])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["disposition"] == "delivered"
    assert body["ref"]
    assert body["peer_id"]
    assert body["receiver"]["id"] == receiver.id
    assert body["receiver"]["runner_online"] is True
    assert len(fake.calls) == 1
    assert fake.calls[0]["session_id"] == receiver.id
    text = fake.calls[0]["data"]["content"][0]["text"]
    assert text.startswith(f"[Peer message from session {sender.id}")
    assert f"ref={body['ref']}" in text
    stored = peer_env["peer_store"].get(body["peer_id"])
    assert stored is not None
    assert stored.state == "delivered"


async def test_malformed_body_is_422(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Empty text and oversized correlation ids are rejected as malformed."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": ""},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 422
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": "hi", "correlation_id": "x" * 65},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 422


async def test_unknown_receiver_is_404(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """An unknown receiver id 404s."""
    sender = peer_env["sender"]
    resp = await peer_client.post(
        "/v1/sessions/0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f/peer-messages",
        json={"sender_session_id": sender.id, "text": "hi"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 404


async def test_token_bound_to_other_runner_is_401(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A tunnel token for another runner is rejected as unauthenticated."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": "hi"},
        headers=_headers(ALICE, peer_env["receiver_token"]),
    )
    assert resp.status_code == 401


async def test_unknown_sender_is_401(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """An unknown sender session id 401s (no session to bind the token to)."""
    receiver = peer_env["receiver"]
    token, _ = _runner_pair()
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={
            "sender_session_id": "1e1e1e1e1e1e1e1e1e1e1e1e1e1e1e1e",
            "text": "hi",
        },
        headers=_headers(ALICE, token),
    )
    assert resp.status_code == 401


# ── order-sensitive precedences ─────────────────────────────────────


async def _flag_off_client(db_uri: str) -> httpx.AsyncClient:
    fake = _FakePostEvent()

    async def _fake_post_event_impl(
        request: Any, session_id: str, body: Any, **kwargs: Any
    ) -> Any:
        del kwargs
        return await fake(request, session_id, body)

    app = _build_peer_app(
        conversation_store=SqlAlchemyConversationStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        agent_store=SqlAlchemyAgentStore(db_uri),
        peer_message_store=SqlAlchemyPeerMessageStore(db_uri),
        post_event_impl=_fake_post_event_impl,
        liveness_lookup=lambda ids: {},
        feature_flags=resolve_feature_flags({}),
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_flag_off_before_auth(peer_env: dict[str, Any], db_uri: str) -> None:
    """Flag off answers refused(feature_disabled) even with a bad token."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    async with await _flag_off_client(db_uri) as c:
        resp = await c.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": "hi"},
            headers={"X-Forwarded-Email": ALICE},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["disposition"] == "refused"
    assert resp.json()["reason"] == "feature_disabled"


async def test_not_same_owner_before_is_subagent(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Ownership refusal wins over the sub-agent check."""
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    perm_store: SqlAlchemyPermissionStore = peer_env["perm_store"]
    parent = conv_store.create_conversation(
        title="other-parent", agent_id=AGENT_ID, runner_id="rx"
    )
    perm_store.grant(BOB, parent.id, LEVEL_OWNER)
    child = conv_store.create_conversation(
        title="child", agent_id=AGENT_ID, parent_conversation_id=parent.id
    )
    resp = await peer_client.post(
        f"/v1/sessions/{child.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": "hi"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["reason"] == "not_same_owner"
    # F7: ownership isn't established yet, so the response carries no
    # receiver summary (title/agent/status would leak to an unrelated sender).
    assert "receiver" not in resp.json()


async def test_is_subagent_same_owner(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A same-owner child that is not a reachable native child is refused."""
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    parent = conv_store.create_conversation(title="p2", agent_id=AGENT_ID)
    child = conv_store.create_conversation(
        title="child2", agent_id=AGENT_ID, parent_conversation_id=parent.id
    )
    peer_env["perm_store"].grant(ALICE, parent.id, LEVEL_OWNER)
    resp = await peer_client.post(
        f"/v1/sessions/{child.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": "hi"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["reason"] == "is_subagent"


@pytest.mark.parametrize(
    ("harness", "disposition"),
    [
        ("claude-native", "delivered"),
        ("codex-native", "queued"),
        ("pi-native", "queued"),
        ("antigravity-native", "queued"),
        ("sdk", "is_subagent"),
    ],
    ids=["claude-native", "codex-native", "pi-native", "antigravity-native", "sdk"],
)
async def test_dispatched_child_harness_gate(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    disposition: str,
) -> None:
    """Dispatched native children receive; SDK children remain refused."""
    sender = peer_env["sender"]
    parent = _owned_parent(peer_env)
    child = _native_receiver(
        monkeypatch, peer_env, kind="sub_agent", parent_id=parent.id, harness=harness
    )
    resp = await peer_client.post(
        f"/v1/sessions/{child.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"g-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    if disposition in {"delivered", "queued"}:
        assert body["disposition"] == disposition, resp.text
        assert len(peer_env["fake"].calls) == 1
    else:
        assert body["reason"] == disposition, resp.text
        assert peer_env["fake"].calls == []


async def test_child_native_runtime_read_error_is_refused(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native runtime read error refuses rather than admitting an
    unreachable child."""
    sender = peer_env["sender"]
    parent = _owned_parent(peer_env)
    child = _native_receiver(monkeypatch, peer_env, kind="sub_agent", parent_id=parent.id)

    def _raise(conv: Conversation) -> tuple[str, str, str]:
        raise OmnigentError("native runtime read failed", code=ErrorCode.INTERNAL_ERROR)

    monkeypatch.setattr(peer_module, "_native_terminal_runtime", _raise)
    resp = await peer_client.post(
        f"/v1/sessions/{child.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"r-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["reason"] == "is_subagent", resp.text
    assert peer_env["fake"].calls == []


async def test_sibling_child_sender_is_not_refused(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sibling of the receiver (same parent) sends without a family refusal."""
    parent = _owned_parent(peer_env)
    child = _native_receiver(monkeypatch, peer_env, kind="sub_agent", parent_id=parent.id)
    sibling_token, sibling_runner = _runner_pair()
    sibling = peer_env["conv_store"].create_conversation(
        kind="sub_agent",
        title=f"sib-{uuid.uuid4().hex[:6]}",
        agent_id=AGENT_ID,
        parent_conversation_id=parent.id,
        runner_id=sibling_runner,
    )
    resp = await peer_client.post(
        f"/v1/sessions/{child.id}/peer-messages",
        json={"sender_session_id": sibling.id, "text": f"s-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, sibling_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["disposition"] == "delivered", resp.text


async def test_parent_owned_mirror_child_is_refused(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native mirror child routes input through its parent: refused."""
    sender = peer_env["sender"]
    parent = _owned_parent(peer_env)
    mirror = _native_receiver(
        monkeypatch,
        peer_env,
        kind="sub_agent",
        parent_id=parent.id,
        wrapper="claude-code-native-ui-subagent",
    )
    resp = await peer_client.post(
        f"/v1/sessions/{mirror.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"m-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["reason"] == "is_subagent"
    assert peer_env["fake"].calls == []


async def test_reply_to_a_child_thread_is_delivered(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply on a thread the child started reaches it and marks the record."""
    sender = peer_env["sender"]
    parent = _owned_parent(peer_env)
    child = _native_receiver(monkeypatch, peer_env, kind="sub_agent", parent_id=parent.id)
    ref = f"thread-{uuid.uuid4().hex}"
    original = peer_env["peer_store"].create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=child.id,
            receiver_session_id=sender.id,
            ref=ref,
            text="question",
            state="delivered",
            created_at=now_epoch() - 1,
            accepted_at=now_epoch(),
            expires_at=now_epoch() + 300,
        )
    )
    resp = await peer_client.post(
        f"/v1/sessions/{child.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"a-{uuid.uuid4().hex}",
            "correlation_id": ref,
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    body = resp.json()
    assert body["disposition"] == "delivered", resp.text
    assert body["reply_to"] == original.id
    replied = peer_env["peer_store"].get(original.id)
    assert replied is not None
    # A native pending id is not proof that the terminal accepted the reply.
    assert replied.replied_at is None


@pytest.mark.parametrize("harness", ["claude-native", "pi-native", "antigravity-native"])
async def test_busy_steerable_child_receiver_queues(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    """A busy steerable child queues; the same top-level receiver delivers."""
    sender = peer_env["sender"]
    parent = _owned_parent(peer_env)
    child = _native_receiver(
        monkeypatch,
        peer_env,
        kind="sub_agent",
        parent_id=parent.id,
        cached_status="running",
        harness=harness,
    )
    resp = await peer_client.post(
        f"/v1/sessions/{child.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"q-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "queued", resp.text
    assert peer_env["fake"].calls == []

    top = _steerable_receiver(monkeypatch, peer_env)
    resp = await peer_client.post(
        f"/v1/sessions/{top.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"t-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "delivered", resp.text
    assert len(peer_env["fake"].calls) == 1


async def test_duplicate_before_closed(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """The duplicate guard fires before the closed check."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    token = peer_env["sender_token"]
    first = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": "same text here"},
        headers=_headers(ALICE, token),
    )
    assert first.json()["disposition"] == "delivered", first.text
    peer_env["conv_store"].set_labels(receiver.id, {"omnigent.closed": "true"})
    try:
        admitted_text = f"close-then-{uuid.uuid4().hex}"
        admitted = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": admitted_text},
            headers=_headers(ALICE, token),
        )
        assert admitted.json()["disposition"] == "failed", admitted.text
        assert admitted.json()["reason"] == "closed"
        second = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": "same text here"},
            headers=_headers(ALICE, token),
        )
        assert second.status_code == 200, second.text
        assert second.json()["disposition"] == "dropped"
        assert second.json()["reason"] == "duplicate"
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"omnigent.closed": "false"})


async def test_hold_before_offline(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A hold-policy receiver stores held even when its runner is offline."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "hold"})
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"hold-me-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["disposition"] == "held"
        stored = peer_env["peer_store"].get(resp.json()["peer_id"])
        assert stored is not None
        assert stored.state == "held"
        assert stored.expires_at - stored.created_at == PEER_HOLD_LIFETIME
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


async def test_closed_before_hold(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """F5: closed wins over the hold policy — never stores a held record."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    peer_env["conv_store"].set_labels(
        receiver.id, {"peer_inbound": "hold", "omnigent.closed": "true"}
    )
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"closed-hold-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["disposition"] == "failed"
        assert resp.json()["reason"] == "closed"
        assert peer_env["fake"].calls == []
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


# ── dispositions ────────────────────────────────────────────────────


async def test_receiver_refuses_policy(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """peer_inbound=refuse answers refused(receiver_refuses), nothing stored."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "refuse"})
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"n-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "refused"
        assert resp.json()["reason"] == "receiver_refuses"
        assert resp.json()["peer_id"] is None
        assert fake.calls == []
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


async def test_reply_exemption_delivers_on_own_thread(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A refusing session still receives an answer on a thread it started."""
    refusing = peer_env["receiver"]
    replier = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    peer_env["conv_store"].set_labels(refusing.id, {"peer_inbound": "refuse"})
    try:
        cid = f"thread-{uuid.uuid4().hex}"
        started = await peer_client.post(
            f"/v1/sessions/{replier.id}/peer-messages",
            json={
                "sender_session_id": refusing.id,
                "text": f"q-{uuid.uuid4().hex}",
                "correlation_id": cid,
            },
            headers=_headers(ALICE, peer_env["receiver_token"]),
        )
        assert started.json()["disposition"] == "delivered", started.text
        reply = await peer_client.post(
            f"/v1/sessions/{refusing.id}/peer-messages",
            json={
                "sender_session_id": replier.id,
                "text": f"a-{uuid.uuid4().hex}",
                "correlation_id": cid,
            },
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert reply.json()["disposition"] == "delivered", reply.text
        assert reply.json()["reason"] is None
        assert len(fake.calls) == 2
    finally:
        peer_env["conv_store"].set_labels(refusing.id, {"peer_inbound": "accept"})


async def test_reply_exemption_needs_an_explicit_correlation(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """An uncorrelated message is still refused by the same receiver."""
    refusing = peer_env["receiver"]
    replier = peer_env["sender"]
    peer_env["conv_store"].set_labels(refusing.id, {"peer_inbound": "refuse"})
    try:
        cid = f"thread-{uuid.uuid4().hex}"
        started = await peer_client.post(
            f"/v1/sessions/{replier.id}/peer-messages",
            json={
                "sender_session_id": refusing.id,
                "text": f"q-{uuid.uuid4().hex}",
                "correlation_id": cid,
            },
            headers=_headers(ALICE, peer_env["receiver_token"]),
        )
        assert started.json()["disposition"] == "delivered", started.text
        resp = await peer_client.post(
            f"/v1/sessions/{refusing.id}/peer-messages",
            json={"sender_session_id": replier.id, "text": f"a-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "refused"
        assert resp.json()["reason"] == "receiver_refuses"
    finally:
        peer_env["conv_store"].set_labels(refusing.id, {"peer_inbound": "accept"})


async def test_reply_exemption_refuses_a_correlation_older_than_the_ttl(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A correlation outside the refuser's undelivered ttl does not exempt."""
    refusing = peer_env["receiver"]
    replier = peer_env["sender"]
    peer_env["conv_store"].set_labels(refusing.id, {"peer_inbound": "refuse"})
    peer_env["peer_store"].create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=refusing.id,
            receiver_session_id=replier.id,
            ref="thread-old",
            text="old",
            state="delivered",
            created_at=int(time.time()) - 90_000,
            expires_at=0,
        )
    )
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{refusing.id}/peer-messages",
            json={
                "sender_session_id": replier.id,
                "text": f"a-{uuid.uuid4().hex}",
                "correlation_id": "thread-old",
            },
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "refused"
        assert resp.json()["reason"] == "receiver_refuses"
    finally:
        peer_env["conv_store"].set_labels(refusing.id, {"peer_inbound": "accept"})


@pytest.mark.parametrize(
    "close",
    [
        {"labels": {"omnigent.closed": "true"}},
        {"title": "work:closed:conv_deadbeef"},
        {"archived": True},
    ],
    ids=["label", "title-marker", "archived_at"],
)
async def test_closed_variants_fail(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any], close: dict[str, Any]
) -> None:
    """Closed by label, title marker, or archived_at all fail(closed)."""
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    conv = conv_store.create_conversation(
        title=close.get("title", f"closed-{uuid.uuid4().hex[:6]}"),
        agent_id=AGENT_ID,
        runner_id="rc",
    )
    peer_env["perm_store"].grant(ALICE, conv.id, LEVEL_OWNER)
    if "labels" in close:
        conv_store.set_labels(conv.id, close["labels"])
    if close.get("archived"):
        conv_store.update_conversation(conv.id, archived=True)
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{conv.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"c-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["disposition"] == "failed"
        assert resp.json()["reason"] == "closed"
        assert peer_env["fake"].calls == []
    finally:
        if "labels" in close:
            conv_store.set_labels(conv.id, {"omnigent.closed": "false"})
        if close.get("archived"):
            conv_store.update_conversation(conv.id, archived=False)


async def test_runner_unavailable_maps_offline(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """OmnigentError(RUNNER_UNAVAILABLE) from delivery maps to failed(offline)."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    fake.error = OmnigentError("gone", code=ErrorCode.RUNNER_UNAVAILABLE)
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"e-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "failed"
        assert resp.json()["reason"] == "offline"
        stored = peer_env["peer_store"].get(resp.json()["peer_id"])
        assert stored is not None and stored.state == "failed"
    finally:
        fake.error = None


async def test_other_omnigent_error_returns_queued_uncertain(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A lost delivery response is uncertain: queued to the sender, the
    record stays ``delivering`` for the sweeper's marker reconciliation."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    fake.error = OmnigentError("boom", code=ErrorCode.INTERNAL_ERROR)
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"e2-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        body = resp.json()
        assert body["disposition"] == "queued"
        assert body["reason"] == "uncertain"
        stored = peer_env["peer_store"].get(body["peer_id"])
        assert stored is not None and stored.state == "delivering"
    finally:
        fake.error = None


async def test_uncertain_delivery_keeps_the_duplicate_guard(
    peer_env: dict[str, Any],
) -> None:
    """An uncertain result may have landed, so an identical retry still drops."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    text = f"uncertain-{uuid.uuid4().hex}"
    fake.error = OmnigentError("boom", code=ErrorCode.INTERNAL_ERROR)
    try:
        first = await peer_env["app"].state.peer_send(
            sender=sender, receiver_id=receiver.id, text=text, correlation_id=None
        )
    finally:
        fake.error = None
    assert first["disposition"] == "queued", first
    assert first["reason"] == "uncertain"
    second = await peer_env["app"].state.peer_send(
        sender=sender, receiver_id=receiver.id, text=text, correlation_id=None
    )
    assert second["disposition"] == "dropped", second
    assert second["reason"] == "duplicate"


async def test_certain_failure_lets_the_duplicate_retry_through(
    peer_env: dict[str, Any],
) -> None:
    """A definite failure (nothing forwarded) frees the retry."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    text = f"offline-{uuid.uuid4().hex}"
    fake.error = OmnigentError("gone", code=ErrorCode.RUNNER_UNAVAILABLE)
    try:
        first = await peer_env["app"].state.peer_send(
            sender=sender, receiver_id=receiver.id, text=text, correlation_id=None
        )
    finally:
        fake.error = None
    assert first["disposition"] == "failed", first
    assert first["reason"] == "offline"
    second = await peer_env["app"].state.peer_send(
        sender=sender, receiver_id=receiver.id, text=text, correlation_id=None
    )
    assert second["disposition"] == "delivered", second


async def test_native_item_id_without_pending_id_is_not_ready(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native persisted-failure shape is definite: failed, nothing forwarded."""
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    native = conv_store.create_conversation(title="native-recv", agent_id=AGENT_ID, runner_id="rn")
    peer_env["perm_store"].grant(ALICE, native.id, LEVEL_OWNER)
    monkeypatch.setattr(peer_module, "_is_native_terminal_session", lambda _conv: True)

    async def _present_runner_client(
        session_id: str, runner_router: Any = None, **kwargs: Any
    ) -> Any:
        del session_id, runner_router, kwargs
        return object()

    monkeypatch.setattr(peer_module, "_get_runner_client", _present_runner_client)

    async def _ready_ok(runner_client: Any, session_id: str, conv: Any, **kwargs: Any) -> Any:
        del runner_client, session_id, conv, kwargs
        from omnigent.server.routes.sessions import _NativeTerminalEnsureOutcome

        return _NativeTerminalEnsureOutcome(error=None)

    monkeypatch.setattr(peer_module, "_ensure_native_terminal_ready", _ready_ok)
    peer_env["fake"].outcome = {"queued": True, "item_id": "item_fail"}
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{native.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"n-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        body = resp.json()
        assert body["disposition"] == "failed", resp.text
        assert body["reason"] == "not_ready"
        stored = peer_env["peer_store"].get(body["peer_id"])
        assert stored is not None and stored.state == "failed"
    finally:
        peer_env["fake"].outcome = {"queued": True, "item_id": "item_1"}


@pytest.mark.parametrize(
    "harness",
    ["sdk", "native"],
    ids=["sdk-receiver", "native-receiver"],
)
async def test_wait_seconds_offline_receiver(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    """Offline receiver: wait 0 fails, wait 30 stores pending."""
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    target = conv_store.create_conversation(
        title=f"off-{harness}", agent_id=AGENT_ID, runner_id="roff"
    )
    peer_env["perm_store"].grant(ALICE, target.id, LEVEL_OWNER)
    peer_env["offline_ids"].add(target.id)
    if harness == "native":
        monkeypatch.setattr(peer_module, "_is_native_terminal_session", lambda _conv: True)
    else:
        monkeypatch.setattr(peer_module, "_is_native_terminal_session", lambda _conv: False)
    monkeypatch.setattr(
        peer_module,
        "_get_runner_client",
        _null_runner_client(),
    )
    text0 = f"w0-{uuid.uuid4().hex}"
    resp = await peer_client.post(
        f"/v1/sessions/{target.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": text0},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "failed", resp.text
    assert resp.json()["reason"] == "offline"
    text30 = f"w30-{uuid.uuid4().hex}"
    resp = await peer_client.post(
        f"/v1/sessions/{target.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": text30, "wait_seconds": 30},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "pending", resp.text
    assert resp.json()["reason"] == "offline"
    stored = peer_env["peer_store"].get(resp.json()["peer_id"])
    assert stored is not None and stored.state == "pending"
    assert stored.expires_at - stored.created_at == 30


async def test_busy_receiver_queues_without_delivery(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A mid-turn receiver gets a queued record and no inline delivery."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    sessions_module._session_status_cache[receiver.id] = "running"
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"b-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "queued", resp.text
        assert fake.calls == []
        stored = peer_env["peer_store"].get(resp.json()["peer_id"])
        assert stored is not None and stored.state == "queued"
        assert stored.expires_at - stored.created_at == PEER_QUEUE_LIFETIME
    finally:
        sessions_module._session_status_cache.pop(receiver.id, None)


async def test_busy_recheck_after_record_creation_queues_same_record(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """X1: a turn starting during the delivering record's own creation must
    not reach ``_deliver`` — the busy re-check runs after the record exists
    and transitions that same record to ``queued`` instead of a second one.
    """
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    peer_store: Any = peer_env["peer_store"]
    real_create = peer_store.create

    def _create_then_go_busy(record: Any) -> Any:
        created = real_create(record)
        sessions_module._session_status_cache[receiver.id] = "running"
        return created

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(peer_store, "create", _create_then_go_busy)
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"br-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
    finally:
        monkeypatch.undo()
        sessions_module._session_status_cache.pop(receiver.id, None)
    assert resp.json()["disposition"] == "queued", resp.text
    assert fake.calls == [], "a turn starting during record creation reached _deliver"
    records = peer_store.list_for_session(receiver.id, None, 50)
    assert len(records) == 1, f"expected exactly one record, got {len(records)}"
    assert records[0].id == resp.json()["peer_id"]
    assert records[0].state == "queued"


async def test_busy_recheck_keeps_a_copy_claimed_meanwhile_delivering(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A delayed busy re-check does not queue a record another copy's runner claimed."""
    from omnigent.server.peer_sweeper import mark_peer_copy_claimed

    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    peer_store: Any = peer_env["peer_store"]
    real_claim = peer_store.claim_oldest
    mark = "native_claimed:" + "d" * 32

    def _claim_then_stall(peer_id: str, *args: Any, **kwargs: Any) -> bool:
        claimed = real_claim(peer_id, *args, **kwargs)
        # While the re-check stalls, the sweeper re-sent the copy and its runner claimed it.
        assert mark_peer_copy_claimed(peer_store, receiver.id, peer_id, "d" * 32)
        sessions_module._session_status_cache[receiver.id] = "running"
        return claimed

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(peer_store, "claim_oldest", _claim_then_stall)
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"bc-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
    finally:
        monkeypatch.undo()
        sessions_module._session_status_cache.pop(receiver.id, None)
    assert resp.status_code == 200, resp.text
    assert fake.calls == []
    stored = peer_store.get(resp.json()["peer_id"])
    assert stored is not None
    # The winner can still retry its claim and the mirror can still settle it.
    assert (stored.state, stored.reason) == ("delivering", mark)


async def test_busy_recheck_child_is_queued_not_steered(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that goes busy during the delivering record's creation queues
    at the recheck: a child never reads steerable, so it is not steered."""
    sender = peer_env["sender"]
    parent = _owned_parent(peer_env)
    child = _native_receiver(monkeypatch, peer_env, kind="sub_agent", parent_id=parent.id)
    fake: _FakePostEvent = peer_env["fake"]
    peer_store: Any = peer_env["peer_store"]
    real_create = peer_store.create

    def _create_then_go_busy(record: Any) -> Any:
        created = real_create(record)
        sessions_module._session_status_cache[child.id] = "running"
        return created

    monkeypatch.setattr(peer_store, "create", _create_then_go_busy)
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{child.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"brc-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
    finally:
        sessions_module._session_status_cache.pop(child.id, None)
    assert resp.json()["disposition"] == "queued", resp.text
    assert fake.calls == [], "a child went busy but the message was steered"


async def test_steerable_claude_native_receiver_delivers_inline(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A busy claude-native receiver takes the message without interrupting."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"steer-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "delivered", resp.text
    assert len(fake.calls) == 1
    stored = peer_env["peer_store"].get(resp.json()["peer_id"])
    assert stored is not None and stored.state == "delivered"


@pytest.mark.parametrize("harness", ["claude-native", "antigravity-native"])
async def test_steerable_receiver_queues_behind_older_same_sender_record(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    """Per-pair FIFO: this sender's older undelivered record wins."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env, harness=harness)
    _queued_record(peer_env, sender_id=sender.id, receiver_id=receiver.id)
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"fifo-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "queued", resp.text
    assert fake.calls == []


async def test_older_record_from_another_sender_does_not_block_steering(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FIFO is per pair: another sender's queued record never blocks this one."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)
    _queued_record(peer_env, sender_id=uuid.uuid4().hex, receiver_id=receiver.id)
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"fifo-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "delivered", resp.text
    assert len(fake.calls) == 1


async def test_older_pair_record_behind_other_senders_still_blocks_steering(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sender-scoped lookup finds the pair record behind 60 newer others."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)
    _queued_record(peer_env, sender_id=sender.id, receiver_id=receiver.id)
    now = int(time.time())
    for index in range(60):
        peer_env["peer_store"].create(
            SessionPeerMessage(
                id=uuid.uuid4().hex,
                sender_session_id=uuid.uuid4().hex,
                receiver_session_id=receiver.id,
                ref=f"other-{index}",
                text="other",
                state="queued",
                created_at=now + 1 + index,
                expires_at=now + 3600,
            )
        )
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"fifo-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "queued", resp.text
    assert fake.calls == []


def test_has_older_undelivered_finds_oldest_behind_55_newer_same_pair(
    peer_env: dict[str, Any],
) -> None:
    """The per-pair FIFO lookup finds the oldest record, not the newest page."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    store = peer_env["peer_store"]
    now = int(time.time())
    store.create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=sender.id,
            receiver_session_id=receiver.id,
            ref="oldest",
            text="oldest",
            state="delivering",
            created_at=now - 100,
            expires_at=now + 3600,
        )
    )
    fillers = [
        store.create(
            SessionPeerMessage(
                id=uuid.uuid4().hex,
                sender_session_id=sender.id,
                receiver_session_id=receiver.id,
                ref=f"new-{index}",
                text="new",
                state="queued",
                created_at=now - 55 + index,
                expires_at=now + 3600,
            )
        )
        for index in range(55)
    ]
    oldest_queued = fillers[0]
    assert has_older_undelivered(
        store, sender.id, receiver.id, oldest_queued.created_at, oldest_queued.id
    )
    assert not has_older_undelivered(store, sender.id, receiver.id, now - 200, None)


async def test_older_delivering_record_blocks_steering(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-flight delivering record holds this pair's newer message."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)
    now = int(time.time())
    peer_env["peer_store"].create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=sender.id,
            receiver_session_id=receiver.id,
            ref=f"inflight-{uuid.uuid4().hex}",
            text="inflight",
            state="delivering",
            created_at=now - 10,
            expires_at=now + 3600,
        )
    )
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"fifo-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "queued", resp.text
    assert fake.calls == []


@pytest.mark.parametrize("harness", ["claude-native", "antigravity-native"])
async def test_blocking_pending_elicitation_keeps_receiver_queued(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    """A dialog / approval owns the input: the receiver stays busy."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env, harness=harness)
    pending_elicitations.record_publish(
        receiver.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit-block",
            "params": {"message": "Approve?"},
        },
    )
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"el-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "queued", resp.text
        assert fake.calls == []
    finally:
        pending_elicitations.reset_for_tests()


async def test_async_question_card_still_steers(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An async question card never blocks the turn; the message steers."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)
    pending_elicitations.record_publish(
        receiver.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit-async",
            "params": {"async_kind": "question", "message": "Which color?"},
        },
    )
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"el-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "delivered", resp.text
        assert len(fake.calls) == 1
    finally:
        pending_elicitations.reset_for_tests()


async def test_persisted_elicitation_count_above_local_keeps_receiver_queued(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count recorded elsewhere means a dialog this replica cannot classify."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)
    peer_env["conv_store"].set_pending_elicitation_count(receiver.id, 1)
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"el-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "queued", resp.text
    assert fake.calls == []


@pytest.mark.parametrize("harness", ["codex-native", "pi-native", "antigravity-native"])
@pytest.mark.parametrize("cached_status", ["idle", "running"])
async def test_native_running_receiver_waits_for_native_receipt(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    cached_status: str,
) -> None:
    """The runner gets the peer input while the native receipt stays durable."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(
        monkeypatch, peer_env, harness=harness, cached_status=cached_status
    )
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"cx-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "queued", resp.text
    assert resp.json()["reason"] == "uncertain"
    assert len(fake.calls) == 1
    peer_id = resp.json()["peer_id"]
    record = peer_env["peer_store"].get(peer_id)
    assert record is not None and record.state == "delivering"
    assert record.reason is not None and record.reason.startswith("native_attempt:")
    assert fake.calls[0]["data"]["stable_id"] == record.reason.removeprefix("native_attempt:")
    assert fake.calls[0]["data"]["peer_message_id"] == peer_id
    assert peer_module._record_to_dict(record)["reason"] == "awaiting_native_receipt"
    duplicate = await peer_env["app"].state.peer_send(
        sender=sender,
        receiver_id=receiver.id,
        text=record.text,
        correlation_id=None,
        peer_id=peer_id,
    )
    assert duplicate["reason"] == "awaiting_native_receipt"
    assert peer_module._record_to_dict(replace(record, state="delivered"))["reason"] is None


async def test_sdk_running_receiver_queues_without_opt_in(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default-off SDK steering preserves the queued behavior."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    monkeypatch.setitem(cast(Any, sessions_module._session_status_cache), receiver.id, "running")
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"sdk-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "queued", resp.text
    assert fake.calls == []


async def test_pi_rpc_idle_delivers_and_busy_queues(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without SDK peer opt-in Pi RPC delivers idle and queues busy."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    peer_env["conv_store"].update_conversation(receiver.id, harness_override="pi")
    fake: _FakePostEvent = peer_env["fake"]
    monkeypatch.setitem(cast(Any, sessions_module._session_status_cache), receiver.id, "running")
    busy = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"busy-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert busy.json()["disposition"] == "queued", busy.text
    assert fake.calls == []

    monkeypatch.setitem(cast(Any, sessions_module._session_status_cache), receiver.id, "idle")
    # A second sender avoids the first sender's queued per-pair FIFO head.
    other_token, other_runner = _runner_pair()
    other = peer_env["conv_store"].create_conversation(
        title="other sender", agent_id=AGENT_ID, runner_id=other_runner
    )
    peer_env["perm_store"].grant(ALICE, other.id, LEVEL_OWNER)
    idle = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": other.id, "text": f"idle-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, other_token),
    )
    assert idle.json()["disposition"] == "delivered", idle.text
    assert len(fake.calls) == 1


@pytest.mark.parametrize("harness", ["codex", "claude-sdk", "pi"])
@pytest.mark.parametrize(
    "gate",
    [
        "ready",
        "missing_capability",
        "missing_pi_capability",
        "flag_off",
        "approval",
        "child",
        "idle_child",
        "busy_child",
    ],
)
async def test_sdk_peer_steering_requires_live_capability_and_input_gate(
    peer_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, harness: str, gate: str
) -> None:
    from omnigent.server.routes.sessions import SessionLiveness

    receiver, sender = peer_env["receiver"], peer_env["sender"]
    conv_store = peer_env["conv_store"]
    conv_store.update_conversation(receiver.id, harness_override=harness)
    if gate in {"child", "idle_child", "busy_child"}:
        receiver = conv_store.create_conversation(
            title="child",
            agent_id=AGENT_ID,
            runner_id=receiver.runner_id,
            parent_conversation_id=sender.id,
            kind="sub_agent",
            harness_override=harness,
            labels={WRAPPER_LABEL_KEY: "claude-code-native-ui-subagent"}
            if gate == "child"
            else {},
        )
    monkeypatch.setitem(
        cast(Any, sessions_module._session_status_cache),
        receiver.id,
        "idle" if gate == "idle_child" else "running",
    )

    class Router:
        def runner_has_capability(self, runner_id: str, capability: str) -> bool:
            if gate == "missing_pi_capability" and capability == "pi_rpc_peer_receipts_v1":
                return False
            return gate != "missing_capability" or capability != SDK_PEER_CAPABILITY

    app = _build_peer_app(
        conversation_store=conv_store,
        permission_store=peer_env["perm_store"],
        agent_store=None,
        peer_message_store=peer_env["peer_store"],
        post_event_impl=peer_env["fake"],
        liveness_lookup=lambda ids: {
            sid: SessionLiveness(runner_online=True, host_online=True) for sid in ids
        },
        feature_flags=resolve_feature_flags(
            {
                "OMNIGENT_FEATURES": "session_peer_messaging"
                + (",sdk_peer_steering" if gate != "flag_off" else "")
            }
        ),
        runner_router=Router(),
    )
    if gate == "approval":
        pending_elicitations.record_publish(
            receiver.id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "approval",
                "params": {"message": "Approve?"},
            },
        )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/v1/sessions/{receiver.id}/peer-messages",
                json={"sender_session_id": sender.id, "text": "sdk input"},
                headers=_headers(ALICE, peer_env["sender_token"]),
            )
        assert response.status_code == 200, response.text
        if gate == "child" or (gate in {"idle_child", "busy_child"} and harness != "pi"):
            assert response.json()["disposition"] == "refused"
            assert peer_env["fake"].calls == []
            return
        record = peer_env["peer_store"].get(response.json()["peer_id"])
        assert response.json()["disposition"] == "queued"
        if gate in {"ready", "idle_child"} or (
            gate == "missing_pi_capability" and harness != "pi"
        ):
            assert record.state == "delivering"
            assert sdk_attempt(record.reason)[1] == "wait"
            assert peer_env["fake"].calls[0]["data"]["peer_delivery"] == {
                "peer_id": record.id,
                "attempt_id": sdk_attempt(record.reason)[0],
            }
            assert record.reason not in str(response.json())
        else:
            assert record.state == "queued"
            assert peer_env["fake"].calls == []
    finally:
        pending_elicitations.reset_for_tests()


async def test_inline_uncertain_leaves_record_delivering(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An HTTP failure from the post returns queued/uncertain and leaves the
    record ``delivering`` for the sweeper's marker reconciliation."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)
    fake.error = HTTPException(status_code=502, detail="gateway lost the response")
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"unc-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
    finally:
        fake.error = None
    body = resp.json()
    assert body["disposition"] == "queued", resp.text
    assert body["reason"] == "uncertain"
    stored = peer_env["peer_store"].get(body["peer_id"])
    assert stored is not None and stored.state == "delivering"


async def test_relaunchable_receiver_delivers_inline(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """R3-B: a dead runner on a live host is relaunchable, not offline.

    ``runner_online=False`` with ``host_online=True`` skips the native
    readiness probe and, idle, delivers inline — same as an online receiver.
    """
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    fake: _FakePostEvent = peer_env["fake"]
    peer_env["offline_ids"].add(receiver.id)
    peer_env["host_online_ids"].add(receiver.id)
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"relaunch-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "delivered", resp.text
        assert len(fake.calls) == 1
    finally:
        peer_env["offline_ids"].discard(receiver.id)
        peer_env["host_online_ids"].discard(receiver.id)


async def test_unroutable_runner_treated_as_dead_for_delivery(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F5: a native runner no replica can route to is dead for delivery.

    Scripted liveness reads ``runner_online=True`` (the ``runner_last_seen``
    stamp outlives an ungraceful death for ``RUNNER_LIVENESS_TTL_S``), but
    ``_get_runner_client`` returns ``None``. On a live host the send must
    deliver through the events path (which relaunches), reporting
    ``runner_online False``; with the host down it must fail offline.
    """
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    target = conv_store.create_conversation(
        title="dead-runner", agent_id=AGENT_ID, runner_id="rdead"
    )
    peer_env["perm_store"].grant(ALICE, target.id, LEVEL_OWNER)
    # Liveness still reads runner_online=True (stale stamp); the host is live.
    peer_env["host_online_ids"].add(target.id)
    monkeypatch.setattr(peer_module, "_is_native_terminal_session", lambda _conv: True)
    monkeypatch.setattr(peer_module, "_get_runner_client", _null_runner_client())
    peer_env["fake"].outcome = {"queued": True, "pending_id": "pending_1"}
    try:
        resp = await peer_client.post(
            f"/v1/sessions/{target.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"f5-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "delivered", resp.text
        assert resp.json()["receiver"]["runner_online"] is False
        # Host down too: the same unroutable runner is offline, not relaunchable.
        peer_env["host_online_ids"].discard(target.id)
        resp = await peer_client.post(
            f"/v1/sessions/{target.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"f5b-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "failed", resp.text
        assert resp.json()["reason"] == "offline"
        assert resp.json()["receiver"]["runner_online"] is False
    finally:
        peer_env["host_online_ids"].discard(target.id)
        peer_env["fake"].outcome = {"queued": True, "item_id": "item_1"}


# ── guards ──────────────────────────────────────────────────────────


async def test_concurrent_identical_sends_admit_once(
    peer_env: dict[str, Any],
) -> None:
    """Two identical concurrent sends: one admitted, one dropped(duplicate).

    The sends run as bare coroutines on one loop (not ASGI requests, which
    ``asyncio.to_thread`` store calls serialize per thread), so admission
    under the sender lock is truly concurrent.
    """
    from fastapi import Request

    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    text = f"dup-{uuid.uuid4().hex}"
    scope_base: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 50000),
        "headers": [
            (b"x-forwarded-email", ALICE.encode()),
            (
                RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(),
                peer_env["sender_token"].encode(),
            ),
        ],
    }

    async def _one() -> dict[str, Any]:
        scope = dict(scope_base, path=f"/sessions/{receiver.id}/peer-messages")
        scope["app"] = peer_env["app"]
        request = Request(scope)
        routes = [
            r
            for r in peer_env["app"].routes
            if getattr(r, "path", "") == "/v1/sessions/{receiver_id}/peer-messages"
        ]
        assert routes, "peer send route not mounted"
        body = PeerSendRequest(sender_session_id=sender.id, text=text)
        return await routes[0].endpoint(request, receiver.id, body)

    first, second = await asyncio.gather(_one(), _one())
    dispositions = sorted([first["disposition"], second["disposition"]])
    assert dispositions == ["delivered", "dropped"], [first, second]
    dropped = first if first["disposition"] == "dropped" else second
    assert dropped["reason"] == "duplicate"


async def test_same_text_other_correlation_both_admitted(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Identical text on different threads is not a duplicate."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    text = f"two-threads-{uuid.uuid4().hex}"
    for correlation in ("thread-a", "thread-b"):
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={
                "sender_session_id": sender.id,
                "text": text,
                "correlation_id": correlation,
            },
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "delivered", resp.text


async def test_duplicate_past_window_drops_while_first_is_pending(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Past the window, an identical resend drops while the first is undelivered."""
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    target = conv_store.create_conversation(
        title=f"late-dup-{uuid.uuid4().hex[:6]}", agent_id=AGENT_ID, runner_id="rlate"
    )
    peer_env["perm_store"].grant(ALICE, target.id, LEVEL_OWNER)
    peer_env["offline_ids"].add(target.id)
    text = f"late-dup-{uuid.uuid4().hex}"

    first = await peer_client.post(
        f"/v1/sessions/{target.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": text, "wait_seconds": 30},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert first.json()["disposition"] == "pending", first.text
    peer_id = first.json()["peer_id"]

    admission = peer_module._PEER_ADMISSION
    key = (sender.id, target.id, "", admission.normalize_text(text))
    seen_at, bound = admission._pair_texts[key]
    assert bound == peer_id
    admission._pair_texts[key] = (seen_at - peer_module.PEER_DUP_WINDOW - 1, bound)

    still_pending = await peer_client.post(
        f"/v1/sessions/{target.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": text, "wait_seconds": 30},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert still_pending.json()["disposition"] == "dropped", still_pending.text
    assert still_pending.json()["reason"] == "duplicate"

    peer_env["peer_store"].transition(peer_id, "delivered", None, ("pending",))
    admitted = await peer_client.post(
        f"/v1/sessions/{target.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": text, "wait_seconds": 30},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert admitted.json()["disposition"] == "pending", admitted.text
    assert admitted.json()["peer_id"] != peer_id


async def test_wait_seconds_capped_at_the_undelivered_ttl(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """An over-long wait is capped at the owner's undelivered-message lifetime."""
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    target = conv_store.create_conversation(
        title=f"cap-{uuid.uuid4().hex[:6]}", agent_id=AGENT_ID, runner_id="rcap"
    )
    peer_env["perm_store"].grant(ALICE, target.id, LEVEL_OWNER)
    peer_env["offline_ids"].add(target.id)
    resp = await peer_client.post(
        f"/v1/sessions/{target.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"cap-{uuid.uuid4().hex}",
            "wait_seconds": 10_000_000,
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.json()["disposition"] == "pending", resp.text
    record = peer_env["peer_store"].get(resp.json()["peer_id"])
    assert record is not None
    assert record.expires_at - record.created_at == 86400


async def test_seven_distinct_concurrent_sends_delay_the_seventh(
    peer_env: dict[str, Any],
) -> None:
    """T14/T14b: the seventh send in the pair window is queued with a rate
    delay, and a backlog to one receiver does not delay another."""
    from fastapi import Request

    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    target = conv_store.create_conversation(
        title=f"burst-{uuid.uuid4().hex[:6]}", agent_id=AGENT_ID, runner_id="rb"
    )
    peer_env["perm_store"].grant(ALICE, target.id, LEVEL_OWNER)
    routes = [
        r
        for r in peer_env["app"].routes
        if getattr(r, "path", "") == "/v1/sessions/{receiver_id}/peer-messages"
    ]
    assert routes, "peer send route not mounted"

    async def _one(i: int) -> dict[str, Any]:
        scope: dict[str, Any] = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("test", 50000),
            "path": f"/sessions/{target.id}/peer-messages",
            "headers": [
                (b"x-forwarded-email", ALICE.encode()),
                (
                    RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(),
                    peer_env["sender_token"].encode(),
                ),
            ],
        }
        scope["app"] = peer_env["app"]
        request = Request(scope)
        body = PeerSendRequest(sender_session_id=sender.id, text=f"burst-{i}-{uuid.uuid4().hex}")
        return await routes[0].endpoint(request, target.id, body)

    results = await asyncio.gather(*[_one(i) for i in range(PEER_PAIR_LIMIT + 1)])
    delivered = [r for r in results if r["disposition"] == "delivered"]
    delayed = [r for r in results if r["disposition"] == "queued"]
    assert len(delivered) == PEER_PAIR_LIMIT, results
    assert len(delayed) == 1, results
    assert delayed[0]["reason"] == "rate_delay"
    delayed_record = peer_env["peer_store"].get(delayed[0]["peer_id"])
    first_record = peer_env["peer_store"].get(delivered[0]["peer_id"])
    assert delayed_record is not None and delayed_record.not_before is not None
    assert first_record is not None
    assert delayed_record.not_before >= first_record.created_at + 59

    other = conv_store.create_conversation(
        title=f"other-{uuid.uuid4().hex[:6]}", agent_id=AGENT_ID, runner_id="rb"
    )
    peer_env["perm_store"].grant(ALICE, other.id, LEVEL_OWNER)
    elsewhere = await peer_env["app"].state.peer_send(
        sender=sender,
        receiver_id=other.id,
        text=f"elsewhere-{uuid.uuid4().hex}",
        correlation_id=None,
    )
    assert elsewhere["disposition"] == "delivered"
    elsewhere_record = peer_env["peer_store"].get(elsewhere["peer_id"])
    assert elsewhere_record is not None and elsewhere_record.not_before is None


async def test_no_cap_on_records_sharing_one_ref(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """T1: 40 sends on one correlation id all store; none is refused."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    ref = f"thread-{uuid.uuid4().hex}"
    dispositions = []
    for index in range(40):
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={
                "sender_session_id": sender.id,
                "text": f"thread message {index} {uuid.uuid4().hex}",
                "correlation_id": ref,
                "wait_seconds": 600,
            },
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.status_code == 200, resp.text
        dispositions.append(resp.json()["disposition"])
    assert set(dispositions) <= {"delivered", "queued"}, dispositions
    assert "refused" not in dispositions
    assert peer_env["peer_store"].count_for_ref(ref) == 40


async def test_rate_delay_on_pending_path(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """T14c: the seventh send to an offline receiver is pending with the
    wait shifted out by the rate delay, and still stores its depth."""
    receiver = peer_env["receiver"]
    sender = peer_env["sender"]
    peer_env["offline_ids"].add(receiver.id)
    try:
        for index in range(PEER_PAIR_LIMIT):
            resp = await peer_client.post(
                f"/v1/sessions/{receiver.id}/peer-messages",
                json={
                    "sender_session_id": sender.id,
                    "text": f"offline {index} {uuid.uuid4().hex}",
                    "wait_seconds": 600,
                },
                headers=_headers(ALICE, peer_env["sender_token"]),
            )
            assert resp.json()["disposition"] == "pending", resp.text
        resp = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={
                "sender_session_id": sender.id,
                "text": f"offline last {uuid.uuid4().hex}",
                "wait_seconds": 120,
            },
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert resp.json()["disposition"] == "pending", resp.text
        record = peer_env["peer_store"].get(resp.json()["peer_id"])
        assert record is not None
        assert record.not_before is not None
        assert record.relay_depth == 1
        # expires_at is now + wait + ceil(delay); not_before is the rounded
        # wall deadline, so the two differ by the wait (rounding aside).
        assert abs(record.expires_at - record.not_before - 120) <= 2
    finally:
        peer_env["offline_ids"].discard(receiver.id)


# ── reply detection ─────────────────────────────────────────────────


async def test_reply_detection_with_correlation_id(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A reverse send with correlation_id=<ref> marks the original replied."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    first = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"q-{uuid.uuid4().hex}",
            "correlation_id": f"q-{uuid.uuid4().hex}",
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert first.json()["disposition"] == "delivered", first.text
    original_id = first.json()["peer_id"]
    original_ref = first.json()["ref"]
    reply = await peer_client.post(
        f"/v1/sessions/{sender.id}/peer-messages",
        json={
            "sender_session_id": receiver.id,
            "text": f"a-{uuid.uuid4().hex}",
            "correlation_id": original_ref,
        },
        headers=_headers(ALICE, peer_env["receiver_token"]),
    )
    assert reply.json()["disposition"] == "delivered", reply.text
    assert reply.json().get("reply_to") == original_id
    updated = peer_env["peer_store"].get(original_id)
    assert updated is not None
    assert updated.reply_peer_id == reply.json()["peer_id"]
    assert updated.replied_at is not None
    polled = await peer_client.get(
        f"/v1/peer-messages/{original_id}?wait_for_reply=true",
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert polled.json()["confirmed_reply"]["peer_id"] == updated.reply_peer_id
    peer_env["perm_store"].grant(BOB, sender.id, LEVEL_READ)
    limited = await peer_client.get(
        f"/v1/peer-messages/{original_id}?wait_for_reply=true", headers=_headers(BOB)
    )
    assert limited.status_code == 200
    assert limited.json()["reply_peer_id"] is None
    assert "confirmed_reply" not in limited.json()


@pytest.mark.parametrize("outcome", ["queued", "buffered", "started", "unconfirmed", None])
async def test_forwarded_without_runner_acceptance_cannot_override_refusal(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any], outcome: str | None
) -> None:
    sender, receiver = peer_env["sender"], peer_env["receiver"]
    peer_env["fake"].outcome = {"forwarded": True, "delivery_outcome": outcome}
    sent = await peer_client.request(
        **_send(peer_env, receiver.id, sender.id, peer_env["sender_token"])
    )
    peer_id = sent.json()["peer_id"]
    assert peer_env["peer_store"].get(peer_id).accepted_at is None
    peer_env["conv_store"].set_labels(sender.id, {"peer_inbound": "refuse"})
    reply = await peer_client.request(
        **_send(peer_env, sender.id, receiver.id, peer_env["receiver_token"], in_reply_to=peer_id)
    )
    assert reply.json()["reason"] == "invalid_reply"
    assert len(peer_env["fake"].calls) == 1


async def test_live_scope_blocks_new_child_initiative_before_dispatch(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    parent = _owned_parent(peer_env)
    token, runner = _runner_pair()
    child = peer_env["conv_store"].create_conversation(
        kind="sub_agent",
        title="child",
        agent_id=AGENT_ID,
        parent_conversation_id=parent.id,
        runner_id=runner,
    )
    target = peer_env["receiver"]
    settings = {"crossTreeInitiator": "parent"}
    peer_env["app"].state.user_preferences_store = SimpleNamespace(
        get=lambda owner: {"settings": {"session_collab": settings}}
    )
    refused = await peer_client.request(**_send(peer_env, target.id, child.id, token))
    assert refused.json()["reason"] == "outside_message_reach"
    assert not peer_env["fake"].calls
    settings["crossTreeInitiator"] = "child"
    allowed = await peer_client.request(**_send(peer_env, target.id, child.id, token))
    assert allowed.json()["disposition"] == "delivered"
    assert len(peer_env["fake"].calls) == 1


async def test_reply_detection_without_correlation_id(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """An uncorrelated reverse send starts its own topic."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    first = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"q2-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert first.json()["disposition"] == "delivered", first.text
    reply = await peer_client.post(
        f"/v1/sessions/{sender.id}/peer-messages",
        json={"sender_session_id": receiver.id, "text": f"a2-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["receiver_token"]),
    )
    assert "reply_to" not in reply.json()
    assert peer_env["peer_store"].get(first.json()["peer_id"]).reply_peer_id is None


# ── GET + action ────────────────────────────────────────────────────


async def test_get_list_action_404_when_flag_off(db_uri: str) -> None:
    """F8: GET record, GET list and POST action all 404 when the flag is off."""
    async with await _flag_off_client(db_uri) as c:
        got = await c.get(
            "/v1/peer-messages/deadbeefdeadbeefdeadbeefdeadbeef",
            headers=_headers(ALICE, None),
        )
        assert got.status_code == 404, got.text
        listed = await c.get(
            "/v1/sessions/deadbeefdeadbeefdeadbeefdeadbeef/peer-messages",
            headers=_headers(ALICE, None),
        )
        assert listed.status_code == 404, listed.text
        acted = await c.post(
            "/v1/sessions/deadbeefdeadbeefdeadbeefdeadbeef/peer-messages/"
            "deadbeefdeadbeefdeadbeefdeadbeef/action",
            json={"action": "release"},
            headers=_headers(ALICE, None),
        )
        assert acted.status_code == 404, acted.text


async def test_get_record_by_sender_runner_and_user(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """GET succeeds for the sender's runner token and for a READ user."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    sent = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"g-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    peer_id = sent.json()["peer_id"]
    got = await peer_client.get(
        f"/v1/peer-messages/{peer_id}",
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert got.status_code == 200, got.text
    assert got.json()["peer_id"] == peer_id
    assert got.json()["state"] == "delivered"
    got_user = await peer_client.get(f"/v1/peer-messages/{peer_id}", headers=_headers(ALICE, None))
    assert got_user.status_code == 200, got_user.text
    stranger = await peer_client.get(f"/v1/peer-messages/{peer_id}", headers=_headers(BOB, None))
    assert stranger.status_code == 404, stranger.text


async def test_list_receiver_records(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """GET /sessions/{id}/peer-messages lists the receiver's held records."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "hold"})
    try:
        sent = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"h-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        assert sent.json()["disposition"] == "held"
        listed = await peer_client.get(
            f"/v1/sessions/{receiver.id}/peer-messages?state=held",
            headers=_headers(ALICE, None),
        )
        assert listed.status_code == 200, listed.text
        assert sent.json()["peer_id"] in [r["peer_id"] for r in listed.json()["data"]]
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


@pytest.mark.parametrize("claim_stage", ["readiness", "terminal_lookup", "unclaimed"])
async def test_swept_legacy_peer_checks_the_record_without_refreshing_its_age(
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    claim_stage: str,
) -> None:
    from omnigent.server.peer_sweeper import mark_peer_copy_claimed
    from omnigent.stores.peer_message_store import sqlalchemy_store

    receiver = _native_receiver(monkeypatch, peer_env, harness_override="claude-native")
    record = _queued_record(peer_env, sender_id=peer_env["sender"].id, receiver_id=receiver.id)
    store: SqlAlchemyPeerMessageStore = peer_env["peer_store"]
    sweeper = peer_env["app"].state.peer_sweeper
    sweeper._app = peer_env["app"]
    now = int(time.time())
    write_time = now
    attempt_id = "a" * 32
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: write_time)

    async def true_state(*_args: Any, **_kwargs: Any) -> tuple[str, bool]:
        nonlocal write_time
        current = store.get(record.id)
        assert current is not None
        if current.state == "delivering":
            # Time passed after claim_oldest, while the sweeper rechecked readiness.
            write_time = now + 20
            if claim_stage == "readiness":
                assert mark_peer_copy_claimed(store, receiver.id, record.id, attempt_id)
        return "idle", True

    def resolve_terminal_type(_conv: Conversation) -> bool:
        if claim_stage == "terminal_lookup":
            assert mark_peer_copy_claimed(store, receiver.id, record.id, attempt_id)
        return True

    monkeypatch.setattr(sweeper, "_true_state", true_state)
    monkeypatch.setattr(peer_module, "_is_native_terminal_session", resolve_terminal_type)
    peer_env["fake"].error = HTTPException(502)
    await sweeper._process_due(record, now)

    stored = store.get(record.id)
    assert stored is not None and stored.state == "delivering"
    if claim_stage != "unclaimed":
        assert stored.reason == f"native_claimed:{attempt_id}"
        assert not peer_env["fake"].calls
    else:
        assert len(peer_env["fake"].calls) == 1
        assert stored.updated_at == now


async def test_held_claimed_record_is_not_released_for_a_resend(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Hold and release keep a copy a runner may already have pasted from forwarding."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    now = int(time.time())
    mark = "native_claimed:" + "c" * 32
    record = peer_env["peer_store"].create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=sender.id,
            receiver_session_id=receiver.id,
            ref="ref-held-claimed",
            text="claimed copy",
            state="queued",
            reason=mark,
            created_at=now,
            updated_at=now,
            expires_at=now + 3600,
        )
    )
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "hold"})
    try:
        sweeper = peer_env["app"].state.peer_sweeper
        sweeper._app = peer_env["app"]
        await sweeper._process_due(record, now)
        held = peer_env["peer_store"].get(record.id)
        assert held is not None
        assert (held.state, held.reason) == ("held", mark)
        released = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages/{record.id}/action",
            json={"action": "release"},
            headers=_headers(ALICE, None),
        )
        assert released.status_code == 409, released.text
        after = peer_env["peer_store"].get(record.id)
        assert after is not None
        assert (after.state, after.reason) == ("held", mark)
        await sweeper._process_due(after, now)
        assert [call for call in peer_env["fake"].calls if call["session_id"] == receiver.id] == []
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


async def test_action_release_and_refuse_with_409(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Release moves held→pending; refuse of a released record 409s."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "hold"})
    try:
        sent = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"a-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        peer_id = sent.json()["peer_id"]
        released = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages/{peer_id}/action",
            json={"action": "release"},
            headers=_headers(ALICE, None),
        )
        assert released.status_code == 200, released.text
        assert released.json()["state"] == "pending"
        assert released.json()["reason"] == "released"
        again = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages/{peer_id}/action",
            json={"action": "release"},
            headers=_headers(ALICE, None),
        )
        assert again.status_code == 409
        refused = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages/{peer_id}/action",
            json={"action": "refuse"},
            headers=_headers(ALICE, None),
        )
        assert refused.status_code == 200, refused.text
        assert refused.json()["state"] == "refused_by_user"
        stale = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages/{peer_id}/action",
            json={"action": "refuse"},
            headers=_headers(ALICE, None),
        )
        assert stale.status_code == 409
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


async def test_action_refuse_marks_notice_owed(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refuse CAS durably marks the record's back-notice owed."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "hold"})
    try:
        sent = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"r-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        peer_id = sent.json()["peer_id"]
        sweeper = peer_env["app"].state.peer_sweeper

        async def _no_notify(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(sweeper, "notify", _no_notify)
        refused = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages/{peer_id}/action",
            json={"action": "refuse"},
            headers=_headers(ALICE, None),
        )
        assert refused.status_code == 200, refused.text
        stored = peer_env["peer_store"].get(peer_id)
        assert stored is not None
        assert stored.notice_owed_at is not None
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


async def test_action_denied_without_edit(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A READ-only user cannot release or refuse held records."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "hold"})
    try:
        sent = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"d-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        peer_env["perm_store"].grant(BOB, receiver.id, LEVEL_READ)
        denied = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages/{sent.json()['peer_id']}/action",
            json={"action": "release"},
            headers=_headers(BOB, None),
        )
        assert denied.status_code in (403, 404), denied.text
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


async def test_action_denied_for_unrelated_user(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A user with no grant at all cannot act on held records."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "hold"})
    try:
        sent = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages",
            json={"sender_session_id": sender.id, "text": f"d2-{uuid.uuid4().hex}"},
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
        denied = await peer_client.post(
            f"/v1/sessions/{receiver.id}/peer-messages/{sent.json()['peer_id']}/action",
            json={"action": "refuse"},
            headers=_headers(BOB, None),
        )
        assert denied.status_code in (403, 404), denied.text
    finally:
        peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "accept"})


async def test_send_denied_for_unrelated_user(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A user without EDIT on the receiver cannot drive the send."""
    sender = peer_env["sender"]
    receiver = peer_env["receiver"]
    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"u-{uuid.uuid4().hex}"},
        headers=_headers(BOB, peer_env["sender_token"]),
    )
    assert resp.status_code in (403, 404), resp.text


async def test_relay_depth_limit_holds(
    peer_env: dict[str, Any],
) -> None:
    """T11: a depth-31 agent send is held(relay_limit)."""
    sender, receiver = peer_env["sender"], peer_env["receiver"]
    _seed_trigger_depth(peer_env, 30)
    result = await peer_env["app"].state.peer_send(
        sender=sender,
        receiver_id=receiver.id,
        text=f"relay hop {uuid.uuid4().hex}",
        correlation_id=None,
    )
    assert result["disposition"] == "held"
    assert result["reason"] == "relay_limit"
    held_record = peer_env["peer_store"].get(result["peer_id"])
    assert held_record is not None
    assert held_record.state == "held"
    assert held_record.relay_depth == 31


async def test_release_resets_relay_depth(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """T12: release writes depth 0; the receiver's next send is depth 1."""
    sender, receiver = peer_env["sender"], peer_env["receiver"]
    _seed_trigger_depth(peer_env, 30)
    held = await peer_env["app"].state.peer_send(
        sender=sender,
        receiver_id=receiver.id,
        text=f"relay hop {uuid.uuid4().hex}",
        correlation_id=None,
    )
    assert held["disposition"] == "held"

    released = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages/{held['peer_id']}/action",
        json={"action": "release"},
        headers=_headers(ALICE, None),
    )
    assert released.status_code == 200, released.text
    assert released.json()["state"] == "pending"
    released_record = peer_env["peer_store"].get(held["peer_id"])
    assert released_record is not None
    assert released_record.relay_depth == 0

    # Stand in for the sweeper's delivery: the released record settles and
    # its envelope becomes the receiver's latest input.
    peer_env["peer_store"].transition(held["peer_id"], "delivered", None, ("pending",))
    _mirror_envelope(peer_env, released_record, conversation_id=receiver.id, text="relay hop")

    response = await peer_client.post(
        f"/v1/sessions/{sender.id}/peer-messages",
        json={
            "sender_session_id": receiver.id,
            "text": f"reply {uuid.uuid4().hex}",
        },
        headers=_headers(ALICE, peer_env["receiver_token"]),
    )
    assert response.json()["disposition"] == "delivered", response.text
    next_record = peer_env["peer_store"].get(response.json()["peer_id"])
    assert next_record is not None
    assert next_record.relay_depth == 1


async def test_rate_delay_sender_budget_never_holds(peer_env: dict[str, Any]) -> None:
    """T16: the 61st send from one sender is queued, not held or refused."""
    sender = peer_env["sender"]
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    receivers = []
    for index in range(11):
        receiver = conv_store.create_conversation(
            title=f"budget-{index}", agent_id=AGENT_ID, runner_id="rb"
        )
        peer_env["perm_store"].grant(ALICE, receiver.id, LEVEL_OWNER)
        receivers.append(receiver)
    send = peer_env["app"].state.peer_send
    first_created: int | None = None
    for index in range(PEER_SENDER_LIMIT):
        result = await send(
            sender=sender,
            receiver_id=receivers[index % len(receivers)].id,
            text=f"budget-{index}-{uuid.uuid4().hex}",
            correlation_id=None,
        )
        assert result["disposition"] == "delivered", result
        if first_created is None:
            first_created = peer_env["peer_store"].get(result["peer_id"]).created_at
    result = await send(
        sender=sender,
        receiver_id=receivers[0].id,
        text=f"budget-last-{uuid.uuid4().hex}",
        correlation_id=None,
    )
    assert result["disposition"] == "queued", result
    assert result["reason"] == "rate_delay"
    record = peer_env["peer_store"].get(result["peer_id"])
    assert record is not None
    assert record.not_before is not None
    assert first_created is not None
    assert record.not_before >= first_created + 598


async def test_rate_delay_deadline_rounds_wall_clock(
    peer_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """T16b: not_before rounds the whole wall deadline, not just the delay."""
    sender, receiver = peer_env["sender"], peer_env["receiver"]

    class _FrozenTime:
        wall = 1000.90
        mono = 1000.90

        def time(self) -> float:
            return self.wall

        def monotonic(self) -> float:
            return self.mono

    frozen = _FrozenTime()
    monkeypatch.setattr(peer_module, "time", frozen)
    send = peer_env["app"].state.peer_send
    for index in range(PEER_PAIR_LIMIT):
        delivered = await send(
            sender=sender, receiver_id=receiver.id, text=f"round-{index}", correlation_id=None
        )
        assert delivered["disposition"] == "delivered", delivered
    frozen.wall = 1001.95
    frozen.mono = 1001.95
    delayed = await send(
        sender=sender, receiver_id=receiver.id, text="round-last", correlation_id=None
    )
    assert delayed["disposition"] == "queued", delayed
    assert delayed["reason"] == "rate_delay"
    record = peer_env["peer_store"].get(delayed["peer_id"])
    assert record is not None and record.not_before is not None
    assert record.not_before >= 1061


async def test_peer_id_returns_existing_without_delivery(peer_env: dict[str, Any]) -> None:
    sender, receiver = peer_env["sender"], peer_env["receiver"]
    peer_id = uuid.uuid4().hex
    send = peer_env["app"].state.peer_send
    first = await send(
        sender=sender,
        receiver_id=receiver.id,
        text="one",
        correlation_id=None,
        peer_id=peer_id,
    )
    second = await send(
        sender=sender,
        receiver_id=receiver.id,
        text="other",
        correlation_id=None,
        peer_id=peer_id,
    )
    assert first["peer_id"] == peer_id
    assert second == {
        "disposition": "existing",
        "peer_id": peer_id,
        "ref": first["ref"],
        "state": "delivered",
        "reason": None,
    }
    assert len(peer_env["fake"].calls) == 1


async def test_deferred_until_sets_queued_expiry(peer_env: dict[str, Any]) -> None:
    sender, receiver = peer_env["sender"], peer_env["receiver"]
    sessions_module._session_status_cache[receiver.id] = "running"
    try:
        expiry = 2_000_000_000
        result = await peer_env["app"].state.peer_send(
            sender=sender,
            receiver_id=receiver.id,
            text="queued deferred",
            correlation_id=None,
            deferred_until=expiry,
        )
    finally:
        sessions_module._session_status_cache.pop(receiver.id, None)
    assert result["disposition"] == "queued"
    assert peer_env["peer_store"].get(result["peer_id"]).expires_at == expiry
    peer_env["offline_ids"].add(receiver.id)
    pending = await peer_env["app"].state.peer_send(
        sender=sender,
        receiver_id=receiver.id,
        text="offline deferred",
        correlation_id=None,
        deferred_until=expiry,
    )
    assert pending["disposition"] == "pending"
    assert peer_env["peer_store"].get(pending["peer_id"]).expires_at == expiry


async def test_side_chat_receiver_refused(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY

    sender, receiver = peer_env["sender"], peer_env["receiver"]
    peer_env["conv_store"].set_labels(receiver.id, {SIDE_CHAT_LABEL_KEY: "true"})
    response = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": "hello"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert response.json()["reason"] == "side_chat"
    assert peer_env["fake"].calls == []


async def test_not_forwarded_fails_inline(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    sender, receiver = peer_env["sender"], peer_env["receiver"]
    peer_env["fake"].outcome = {"queued": True, "item_id": "failed-item", "forwarded": False}
    response = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": "failure"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    result = response.json()
    assert result["disposition"] == "failed"
    assert result["reason"] == "not_forwarded"
    assert peer_env["peer_store"].get(result["peer_id"]).state == "failed"


@pytest.mark.parametrize("peer_env", [False, True], indirect=True, ids=["inline", "sdk"])
@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (
            "The recovered runner did not finish session initialization.",
            "init_failed: The recovered runner did not finish initialization.",
        ),
        (
            "The runner did not accept this session's saved inference configuration",
            "init_failed: The runner did not accept saved inference settings.",
        ),
    ],
    ids=["initialization-incomplete", "saved-inference-rejected"],
)
async def test_strict_init_failure_rejected(
    peer_env: dict[str, Any], message: str, reason: str
) -> None:
    sender, receiver = peer_env["sender"], peer_env["receiver"]
    peer_env["fake"].error = OmnigentError(
        message,
        code=ErrorCode.RUNNER_UNAVAILABLE,
    )
    send = peer_env["app"].state.peer_send
    peer_id = uuid.uuid4().hex
    result = await send(
        sender=sender,
        receiver_id=receiver.id,
        text="strict",
        correlation_id=None,
        peer_id=peer_id,
        require_init_success=True,
    )
    assert result["disposition"] == "failed"
    assert result["peer_id"] == peer_id
    assert result["reason"] == reason
    stored = peer_env["peer_store"].get(peer_id)
    assert (stored.state, stored.reason) == ("failed", reason)
    assert peer_env["post_kwargs"][-1]["require_init_success"] is True

    retry = await send(
        sender=sender,
        receiver_id=receiver.id,
        text="strict",
        correlation_id=None,
        peer_id=peer_id,
        require_init_success=True,
    )
    assert retry == {
        "disposition": "existing",
        "peer_id": peer_id,
        "ref": result["ref"],
        "state": "failed",
        "reason": reason,
    }
    assert len(peer_env["fake"].calls) == 1
    if peer_env["sdk_steering"]:
        assert peer_env["fake"].calls[0]["data"]["peer_delivery"]["peer_id"] == peer_id


@pytest.mark.parametrize("peer_env", [True], indirect=True, ids=["sdk"])
async def test_sdk_runner_unavailable_requeues(peer_env: dict[str, Any]) -> None:
    peer_env["fake"].error = OmnigentError("Runner unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
    result = await peer_env["app"].state.peer_send(
        sender=peer_env["sender"],
        receiver_id=peer_env["receiver"].id,
        text="retryable",
        correlation_id=None,
    )
    assert result["disposition"] == "queued"
    stored = peer_env["peer_store"].get(result["peer_id"])
    assert stored.state == "queued"
    attempt_id = peer_env["fake"].calls[0]["data"]["peer_delivery"]["attempt_id"]
    assert sdk_attempt(stored.reason) == (attempt_id, "refused")


# ── succession redirect ─────────────────────────────────────────────


def _successor(peer_env: dict[str, Any], *, title: str, owner: str = ALICE) -> Any:
    """Create an owned top-level session for a succession chain."""
    conv_store: SqlAlchemyConversationStore = peer_env["conv_store"]
    conv = conv_store.create_conversation(title=title, agent_id=AGENT_ID, runner_id="rsucc")
    peer_env["perm_store"].grant(owner, conv.id, LEVEL_OWNER)
    return conv


async def test_redirected_send_reaches_the_successor(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """A send to ``old`` is recorded and delivered to ``new``."""
    sender = peer_env["sender"]
    old = _successor(peer_env, title="old")
    new = _successor(peer_env, title="new")
    peer_env["conv_store"].set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
    resp = await peer_client.post(
        f"/v1/sessions/{old.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"r-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    body = resp.json()
    assert resp.status_code == 200, resp.text
    assert body["disposition"] == "delivered", resp.text
    assert body["redirected_to"] == new.id
    assert body["receiver"]["id"] == new.id
    assert peer_env["fake"].calls[0]["session_id"] == new.id
    stored = peer_env["peer_store"].get(body["peer_id"])
    assert stored is not None
    assert stored.receiver_session_id == new.id


async def test_redirect_follows_a_two_hop_chain(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """``old -> mid -> end`` resolves to the end, not the intermediate."""
    sender = peer_env["sender"]
    old = _successor(peer_env, title="hop-old")
    mid = _successor(peer_env, title="hop-mid")
    end = _successor(peer_env, title="hop-end")
    conv_store = peer_env["conv_store"]
    conv_store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: mid.id})
    conv_store.set_labels(mid.id, {SUCCEEDED_BY_LABEL_KEY: end.id})
    resp = await peer_client.post(
        f"/v1/sessions/{old.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"r2-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    body = resp.json()
    assert body["disposition"] == "delivered", resp.text
    assert body["redirected_to"] == end.id
    assert peer_env["fake"].calls[0]["session_id"] == end.id


async def test_redirect_loop_is_refused(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """An A <-> B cycle redirects nowhere and does not hang."""
    sender = peer_env["sender"]
    a = _successor(peer_env, title="loop-a")
    b = _successor(peer_env, title="loop-b")
    conv_store = peer_env["conv_store"]
    conv_store.set_labels(a.id, {SUCCEEDED_BY_LABEL_KEY: b.id})
    conv_store.set_labels(b.id, {SUCCEEDED_BY_LABEL_KEY: a.id})
    resp = await peer_client.post(
        f"/v1/sessions/{a.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"loop-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    body = resp.json()
    assert body["disposition"] == "refused", resp.text
    assert "redirected_to" not in body
    assert not peer_env["fake"].calls


async def test_redirect_refuses_when_the_final_target_is_archived(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """The archived check runs on the resolved target, with redirected_to."""
    sender = peer_env["sender"]
    old = _successor(peer_env, title="arch-old")
    new = _successor(peer_env, title="arch-new")
    conv_store = peer_env["conv_store"]
    conv_store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
    conv_store.update_conversation(new.id, archived=True)
    resp = await peer_client.post(
        f"/v1/sessions/{old.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"arch-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    body = resp.json()
    assert body["disposition"] == "failed", resp.text
    assert body["reason"] == "closed"
    assert body["redirected_to"] == new.id
    assert peer_env["fake"].calls == []


async def test_redirect_refuses_on_the_final_targets_owner(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Ownership is enforced on the final target, not the addressed session."""
    sender = peer_env["sender"]
    old = _successor(peer_env, title="own-old")
    new = _successor(peer_env, title="own-new", owner=BOB)
    peer_env["conv_store"].set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
    resp = await peer_client.post(
        f"/v1/sessions/{old.id}/peer-messages",
        json={"sender_session_id": sender.id, "text": f"own-{uuid.uuid4().hex}"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    body = resp.json()
    assert body["disposition"] == "refused", resp.text
    assert body["reason"] == "not_same_owner"
    assert body["redirected_to"] == new.id
    assert peer_env["fake"].calls == []


async def test_redirected_reply_marks_the_successor_thread(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any]
) -> None:
    """Reply matching runs against the final receiver, not the addressed id."""
    sender = peer_env["sender"]
    old = _successor(peer_env, title="reply-old")
    new = _successor(peer_env, title="reply-new")
    peer_env["conv_store"].set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
    thread = f"thread-{uuid.uuid4().hex}"
    earlier = peer_env["peer_store"].create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=new.id,
            receiver_session_id=sender.id,
            ref=thread,
            text="question",
            state="delivered",
            created_at=now_epoch() - 1,
            accepted_at=now_epoch(),
            expires_at=now_epoch() + 300,
        )
    )
    resp = await peer_client.post(
        f"/v1/sessions/{old.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"answer-{uuid.uuid4().hex}",
            "correlation_id": thread,
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    body = resp.json()
    assert body["disposition"] == "delivered", resp.text
    assert body["reply_to"] == earlier.id
    replied = peer_env["peer_store"].get(earlier.id)
    assert replied is not None
    assert replied.replied_at is not None


@pytest.mark.parametrize("mode", ["off", "subagents", "all"])
async def test_archived_peer_send_restrictions_preserve_other_modes(
    peer_client: httpx.AsyncClient, peer_env: dict[str, Any], db_uri: str, mode: str
) -> None:
    """Only All changes the existing archived-send refusal and blocks archived redirects."""
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore

    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    peer_env["app"].state.user_preferences_store = preferences
    preferences.patch_namespace(ALICE, "session_collab", {"sessionRestrictions": mode})
    receiver = peer_env["receiver"]
    peer_env["conv_store"].update_conversation(receiver.id, archived=True)
    response = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": peer_env["sender"].id, "text": "continue"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    if mode == "all":
        assert response.status_code == 403, response.text
        assert "handover" in response.text
    else:
        assert response.status_code == 200, response.text
        assert response.json()["disposition"] == "failed"
        assert response.json()["reason"] == "closed"
    assert peer_env["fake"].calls == []
    successor = _successor(peer_env, title="active-successor")
    peer_env["conv_store"].set_labels(receiver.id, {SUCCEEDED_BY_LABEL_KEY: successor.id})
    redirected = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={"sender_session_id": peer_env["sender"].id, "text": "continue successor"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    if mode == "all":
        assert redirected.status_code == 403, redirected.text
        assert peer_env["fake"].calls == []
    else:
        assert redirected.status_code == 200, redirected.text
        assert redirected.json()["redirected_to"] == successor.id


async def test_peer_delivery_queue_waits_for_idle_even_when_steerable(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit ``delivery='queue'`` never steers a steerable receiver; sweeper waits for idle."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)

    resp = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"queue-next-{uuid.uuid4().hex}",
            "delivery": "queue",
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["disposition"] == "queued"
    assert fake.calls == []

    sweeper = peer_env["app"].state.peer_sweeper
    sweeper._app = peer_env["app"]
    record = peer_env["peer_store"].get(body["peer_id"])
    assert record is not None

    # Still steerable (running): sweeper must NOT deliver a queue-mode record.
    await sweeper._process_due(record, now_epoch())
    assert fake.calls == []
    assert peer_env["peer_store"].get(record.id).state == "queued"

    # Once idle: sweeper delivers it with delivery_mode='queue'.
    monkeypatch.setitem(cast(Any, sessions_module._session_status_cache), receiver.id, "idle")
    await sweeper._process_due(peer_env["peer_store"].get(record.id), now_epoch())
    assert len(fake.calls) == 1
    assert fake.calls[0]["data"].get("delivery_mode") == "queue"
    assert peer_env["peer_store"].get(record.id).state == "delivered"


async def test_peer_delivery_steer_boundary_and_refusal_reasons(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit ``delivery='steer'`` delivers only to a steerable turn and refuses otherwise."""
    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]

    # 1. Idle receiver -> refused: no_active_turn.
    idle_receiver = peer_env["receiver"]
    resp_idle = await peer_client.post(
        f"/v1/sessions/{idle_receiver.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"steer-idle-{uuid.uuid4().hex}",
            "delivery": "steer",
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp_idle.status_code == 200, resp_idle.text
    assert resp_idle.json()["disposition"] == "refused"
    assert resp_idle.json()["reason"] == "no_active_turn"
    assert fake.calls == []

    # 2. Offline receiver with wait_seconds > 0 -> refused: offline (never parked pending).
    peer_env["offline_ids"].add(idle_receiver.id)
    try:
        resp_offline = await peer_client.post(
            f"/v1/sessions/{idle_receiver.id}/peer-messages",
            json={
                "sender_session_id": sender.id,
                "text": f"steer-off-{uuid.uuid4().hex}",
                "delivery": "steer",
                "wait_seconds": 60,
            },
            headers=_headers(ALICE, peer_env["sender_token"]),
        )
    finally:
        peer_env["offline_ids"].discard(idle_receiver.id)
    assert resp_offline.json()["disposition"] == "refused"
    assert resp_offline.json()["reason"] == "offline"
    assert fake.calls == []

    # 3. Busy non-steerable receiver -> refused: harness_unsupported.
    busy_non_steerable = peer_env["conv_store"].create_conversation(
        title="acp-peer", agent_id=AGENT_ID, runner_id="r_acp"
    )
    peer_env["perm_store"].grant(ALICE, busy_non_steerable.id, LEVEL_OWNER)
    monkeypatch.setitem(
        cast(Any, sessions_module._session_status_cache), busy_non_steerable.id, "running"
    )
    resp_unsup = await peer_client.post(
        f"/v1/sessions/{busy_non_steerable.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"steer-unsup-{uuid.uuid4().hex}",
            "delivery": "steer",
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp_unsup.json()["disposition"] == "refused"
    assert resp_unsup.json()["reason"] == "harness_unsupported"
    assert fake.calls == []

    # 4. Steerable receiver -> delivered inline with delivery_mode='steer'.
    steerable = _steerable_receiver(monkeypatch, peer_env)
    resp_ok = await peer_client.post(
        f"/v1/sessions/{steerable.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"steer-ok-{uuid.uuid4().hex}",
            "delivery": "steer",
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert resp_ok.status_code == 200, resp_ok.text
    assert resp_ok.json()["disposition"] == "delivered"
    assert len(fake.calls) == 1
    assert fake.calls[0]["data"].get("delivery_mode") == "steer"


async def test_peer_queue_mode_survives_hold_and_release(
    peer_client: httpx.AsyncClient,
    peer_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit ``delivery='queue'`` stays idle-only even after receiver hold -> user release."""
    from omnigent.sdk_peer_delivery import sdk_attempt, sdk_attempt_delivery, sdk_attempt_reason

    # Verify SDK attempt reason preserves queue / steer tags cleanly within String(64).
    att_id = "a" * 32
    q_reason = sdk_attempt_reason(att_id, "refused", released=True, delivery="queue")
    assert len(q_reason) <= 64
    assert sdk_attempt(q_reason) == (att_id, "refused")
    assert sdk_attempt_delivery(q_reason) == "queue"
    s_reason = sdk_attempt_reason(att_id, "refused", released=True, delivery="steer")
    assert len(s_reason) <= 64
    assert sdk_attempt(s_reason) == (att_id, "refused")
    assert sdk_attempt_delivery(s_reason) == "steer"

    sender = peer_env["sender"]
    fake: _FakePostEvent = peer_env["fake"]
    receiver = _steerable_receiver(monkeypatch, peer_env)
    peer_env["conv_store"].set_labels(receiver.id, {"peer_inbound": "hold"})

    held = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages",
        json={
            "sender_session_id": sender.id,
            "text": f"held-queue-{uuid.uuid4().hex}",
            "delivery": "queue",
        },
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert held.status_code == 200, held.text
    assert held.json()["disposition"] == "held"
    peer_id = held.json()["peer_id"]

    released = await peer_client.post(
        f"/v1/sessions/{receiver.id}/peer-messages/{peer_id}/action",
        json={"action": "release"},
        headers=_headers(ALICE, peer_env["sender_token"]),
    )
    assert released.status_code == 200, released.text
    rec = peer_env["peer_store"].get(peer_id)
    assert rec is not None and rec.state == "pending"

    sweeper = peer_env["app"].state.peer_sweeper
    sweeper._app = peer_env["app"]
    # Receiver is still steerable (running): sweeper must keep waiting for idle!
    await sweeper._process_due(rec, now_epoch())
    assert fake.calls == []
    assert peer_env["peer_store"].get(peer_id).state == "pending"

    # Once idle: sweeper delivers with delivery_mode='queue'.
    monkeypatch.setitem(cast(Any, sessions_module._session_status_cache), receiver.id, "idle")
    await sweeper._process_due(peer_env["peer_store"].get(peer_id), now_epoch())
    assert len(fake.calls) == 1
    assert fake.calls[0]["data"].get("delivery_mode") == "queue"
