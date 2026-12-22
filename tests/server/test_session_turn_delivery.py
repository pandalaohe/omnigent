"""Server-written turns on sessions without a managed host: saved once, delivered in order,
with the session access projects confer."""

from __future__ import annotations

import asyncio
import threading
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import Headers

from omnigent.entities import MessageData, NewConversationItem
from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT
from omnigent.runtime import pending_inputs
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.host_registry import HostRegistry
from omnigent.server.permissions import project_session_levels
from omnigent.server.routes._sessions import orchestration
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import (
    STARTUP_LABEL,
    ManagedStartupInputs,
    StartupInputContext,
    deliver_turn,
    wake_session_drain,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner
from tests.server.test_factory_lifecycle import client_for as client_for

RUNNER = "runner-1"


async def _settled(inputs: ManagedStartupInputs) -> None:
    await poll_until_async(lambda: not inputs._drains, timeout_s=5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recovery",
    ["reconnect", "restart", "restart-no-receipt", "stop-restart-no-receipt"],
)
@pytest.mark.parametrize("host_id", [None, "e" * 32], ids=["no-host", "reconnecting-host"])
async def test_a_turn_is_saved_once_and_delivered_in_order_where_its_runner_is(
    db_uri: str,
    host_id: str | None,
    recovery: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped = recovery.startswith("stop")
    managed_recovery = stopped and host_id is not None
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        agent_id=uuid.uuid4().hex,
        runner_id=RUNNER,
        host_id=host_id,
        workspace="/workspace" if host_id else None,
    )
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    sent: list[str] = []

    async def dispatch(
        context: StartupInputContext, session_id: str, event: SessionEventInput
    ) -> dict[str, bool | str]:
        assert await context.claim(conversations, session_id)
        sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    inputs.dispatch = dispatch
    elsewhere = SimpleNamespace(state=SimpleNamespace(tunnel_registry={}))
    here = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    first, second = "a" * 32, "b" * 32
    # A server without the session's runner saves nothing.
    assert (
        await deliver_turn(elsewhere, inputs, session, "One", user_id=None, stable_id=first)
        is None
    )
    assert conversations.list_pending_inputs(session.id) == []
    try:
        for text, stable_id in (("One", first), ("One, retried", first), ("Two", second)):
            assert await deliver_turn(
                here, inputs, session, text, user_id=None, stable_id=stable_id
            )
        await _settled(inputs)
        assert await deliver_turn(elsewhere, inputs, session, "One", user_id=None, stable_id=first)
        entered = asyncio.Event()

        async def wait_before_submission(*_: Any) -> dict[str, bool | str]:
            entered.set()
            await asyncio.Future()
            return {"queued": True}

        inputs.dispatch = wait_before_submission
        assert await deliver_turn(
            here, inputs, session, "Cancelled", user_id=None, stable_id="e" * 32
        )
        await asyncio.wait_for(entered.wait(), timeout=5)
        await inputs.cancel(session.id)
        inputs.dispatch = dispatch
        assert await deliver_turn(
            here, inputs, session, "After Stop", user_id=None, stable_id="f" * 32
        )
        await _settled(inputs)
        submitted = asyncio.Event()

        async def delay_receipt(context, session_id, event):
            await dispatch(context, session_id, event)
            if event.data["content"][0]["text"] == "Submitted":
                # Stop commits while the runner's acknowledgement is still in flight.
                conversations.set_labels(session_id, {STARTUP_LABEL: "cancelled"})
            submitted.set()
            return {"pending_id": "delayed"}

        inputs.dispatch = delay_receipt
        delayed_id = "1" * 32
        assert await deliver_turn(
            here, inputs, session, "Submitted", user_id=None, stable_id=delayed_id
        )
        await asyncio.wait_for(submitted.wait(), timeout=5)
        await poll_until_async(lambda: not inputs._deliveries, timeout_s=5)
        assert conversations.get_labels(session.id, (STARTUP_LABEL,)) == {
            STARTUP_LABEL: "cancelled"
        }
        await inputs.cancel(session.id)
        inputs.dispatch = dispatch
        assert await deliver_turn(
            here, inputs, session, "After receipt", user_id=None, stable_id="2" * 32
        )
        queued, failed = await inputs.snapshot(session.id)
        assert len(queued) == 1 and queued[0]["content"][0]["text"] == "After receipt"
        assert failed == []
        assert sent[-1] == "Submitted"
        conversations.append(
            session.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="received",
                    stable_id=delayed_id,
                    replaces_pending_id=delayed_id,
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "Submitted"}]
                    ),
                )
            ],
        )
        await _settled(inputs)
        submitted.clear()
        inputs.dispatch = delay_receipt
        assert await deliver_turn(
            here, inputs, session, "Before disconnect", user_id=None, stable_id="3" * 32
        )
        await asyncio.wait_for(submitted.wait(), timeout=5)
        if stopped:
            await inputs.cancel(session.id)
        assert await deliver_turn(
            here, inputs, session, "After reconnect", user_id=None, stable_id="4" * 32
        )
        here.state.tunnel_registry.pop(RUNNER)
        await _settled(inputs)
        if "restart" in recovery:
            await inputs.shutdown()
            inputs = ManagedStartupInputs(conversations, HostRegistry())
        expire_receipt = asyncio.Event()
        if recovery.endswith("no-receipt"):
            expire = inputs._expire_unconfirmed

            async def expire_after_signal(
                session_id: str, item_id: str, pending_id: str, **kwargs: Any
            ) -> None:
                await expire_receipt.wait()
                await expire(session_id, item_id, pending_id, **kwargs)

            monkeypatch.setattr(inputs, "_expire_unconfirmed", expire_after_signal)
            monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
        inputs.dispatch = dispatch
        # A replica without the runner cannot resume either accepted turn.
        inputs.runner_changed(here, RUNNER)
        assert not inputs._runner_workers
        here.state.tunnel_registry[RUNNER] = object()
        if managed_recovery:
            await inputs._recover_session(here, session.id, SimpleNamespace(host_id=host_id))
        else:
            inputs.runner_changed(here, RUNNER)
            await poll_until_async(lambda: bool(inputs._drains), timeout_s=5)
        assert sent[-1] == "Before disconnect"
        if recovery.endswith("no-receipt"):
            await poll_until_async(lambda: bool(inputs._receipt_watches), timeout_s=5)
            if not managed_recovery:
                inputs.runner_changed(here, RUNNER)
            inputs._watch_receipt(session.id, "3" * 32)
            assert len(inputs._receipt_watches) == 1
            expire_receipt.set()
        else:
            conversations.append(
                session.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="received-again",
                        stable_id="3" * 32,
                        replaces_pending_id="3" * 32,
                        data=MessageData(
                            role="user",
                            content=[{"type": "input_text", "text": "Before disconnect"}],
                        ),
                    )
                ],
            )
        if managed_recovery:
            async with asyncio.timeout(5):
                while sent[-1] != "After reconnect":
                    await inputs._recover_session(
                        here, session.id, SimpleNamespace(host_id=host_id)
                    )
                    await asyncio.sleep(0.01)
        else:
            await poll_until_async(lambda: sent[-1] == "After reconnect", timeout_s=5)
        await poll_until_async(lambda: not inputs._deliveries, timeout_s=5)
        await _settled(inputs)
    finally:
        await inputs.shutdown()
    assert sent == [
        "One",
        "Two",
        "After Stop",
        "Submitted",
        "After receipt",
        "Before disconnect",
        "After reconnect",
    ]
    pending = conversations.list_pending_inputs(session.id)
    assert [(item.id, item.status) for item in pending] == (
        [("3" * 32, "failed")] if recovery == "restart-no-receipt" else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [None, "ticket_update"])
@pytest.mark.parametrize("host_id", [None, "e" * 32], ids=["no-host", "reconnecting-host"])
async def test_an_undeliverable_automatic_turn_is_dropped_quietly(
    db_uri: str,
    automatic: str | None,
    host_id: str | None,
    client_for: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client = client_for("factory")
    conversations = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client)
    session = conversations.create_conversation(
        agent_id=agent["id"],
        runner_id=RUNNER,
        host_id=host_id,
        workspace="/workspace" if host_id else None,
    )
    # The fork also queues startup inputs on SQL stores; this turn takes the session queue.
    inputs = app.state.session_inputs
    assert inputs is not None
    monkeypatch.setattr(app.state, "tunnel_registry", {RUNNER: object()})

    async def refuse(*_args: Any) -> dict[str, bool | str]:
        raise RuntimeError("the runner went away")

    inputs.dispatch = refuse
    runner = _stub_runner(monkeypatch)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock())
    try:
        assert await deliver_turn(
            app, inputs, session, "Update", user_id=None, stable_id="c" * 32, automatic=automatic
        )
        await _settled(inputs)
        left = conversations.list_pending_inputs(session.id)
        errors = [
            item for item in conversations.list_items(session.id).data if item.type == "error"
        ]
        assert [item.status for item in left] == ([] if automatic else ["failed"])
        assert len(errors) == (0 if automatic else 1)
        if automatic is None:
            snapshot = await client.get(f"/v1/sessions/{session.id}")
            assert snapshot.status_code == 200, snapshot.text
            assert len(snapshot.json()["failed_inputs"]) == 1
            sent: list[str] = []

            async def dispatch(
                context: StartupInputContext, session_id: str, event: SessionEventInput
            ):
                assert await context.claim(conversations, session_id)
                sent.append(event.data["content"][0]["text"])
                return {"queued": True}

            inputs.dispatch = dispatch
            retried = await client.post(
                f"/v1/sessions/{session.id}/events", json={"type": "retry_session"}
            )
            assert retried.status_code == 202, retried.text
            await _settled(inputs)
            assert sent == ["Update"]
            assert conversations.list_pending_inputs(session.id) == []
            inputs.dispatch = refuse
            assert await deliver_turn(
                app, inputs, session, "Cancel this", user_id=None, stable_id="d" * 32
            )
            await _settled(inputs)
            stopped = await client.post(
                f"/v1/sessions/{session.id}/events", json={"type": "interrupt"}
            )
            assert stopped.status_code == 202, stopped.text
            assert conversations.list_pending_inputs(session.id) == []
    finally:
        await inputs.shutdown()
        await runner.aclose()


class _Projects:
    """Project session access that gives *member* Editor access to every session."""

    def __init__(self, member: str) -> None:
        self.member = member

    def session_levels(self, user_id: str | None, sessions: Any) -> dict[str, int]:
        return {session.id: LEVEL_EDIT for session in sessions} if user_id == self.member else {}

    def shares_input(self, user_id: str, session: Any) -> bool:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("projects", [False, True])
async def test_saved_inputs_are_delivered_with_the_access_projects_confer(
    db_uri: str, projects: bool
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    if projects:
        inputs.session_access = _Projects("editor@example.com")
    seen: list[tuple[str | None, dict[str, int]]] = []

    async def dispatch(
        context: StartupInputContext, session_id: str, event: SessionEventInput
    ) -> dict[str, bool | str]:
        assert await context.claim(conversations, session_id)
        seen.append((context.user_id, project_session_levels(context.user_id, [session])))
        return {"queued": True}

    inputs.dispatch = dispatch
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    try:
        assert await deliver_turn(
            app, inputs, session, "Hi", user_id="editor@example.com", stable_id="d" * 32
        )
        await _settled(inputs)
    finally:
        await inputs.shutdown()
    # The turn is the member's own, with the session access their project gives them.
    levels = {session.id: LEVEL_EDIT} if projects else {}
    assert seen == [("editor@example.com", levels)]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["shutdown", "enqueue", "receipt_wake"])
async def test_a_drain_keeps_ownership_and_wakes_during_its_final_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Guard shutdown and late saves/receipts while a final queue read is waiting to resume."""
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    loop = asyncio.get_running_loop()
    read_ready, release_read = asyncio.Event(), threading.Event()
    list_pending = conversations.list_pending_inputs
    reads = 0
    sent: list[str] = []

    def pause_final_read(session_id: str):
        nonlocal reads
        items = list_pending(session_id)
        reads += 1
        if reads == 2:
            loop.call_soon_threadsafe(read_ready.set)
            release_read.wait()
        return items

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(conversations, session_id)
        sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    monkeypatch.setattr(conversations, "list_pending_inputs", pause_final_read)
    inputs.dispatch = dispatch
    assert await inputs.deliver_pending(app, session.id)
    drain = next(iter(inputs._drains.values()))[0]
    drains = {drain}
    try:
        await read_ready.wait()
        if action == "shutdown":
            await inputs.shutdown()
            assert drain.done()
        elif action == "enqueue":
            assert await deliver_turn(
                app, inputs, session, "Two", user_id=None, stable_id="b" * 32
            )
            drains.update(task for task, _wake in inputs._drains.values())
            release_read.set()
            await asyncio.gather(*drains)
            assert sent == ["Two"]
            assert conversations.list_pending_inputs(session.id) == []
        else:
            await inputs.enqueue(
                session.id,
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "stable_id": "c" * 32,
                        "content": [{"type": "input_text", "text": "Late receipt"}],
                    },
                ),
                user_id=None,
                headers=Headers(),
                first=False,
            )
            assert wake_session_drain(session.id) is True
            release_read.set()
            await asyncio.gather(*drains)
            assert sent == ["Late receipt"]
            assert conversations.list_pending_inputs(session.id) == []
    finally:
        release_read.set()
        await inputs.shutdown()
        await asyncio.gather(*drains, return_exceptions=True)


@pytest.mark.asyncio
async def test_reconnect_receipt_wakes_new_drain_with_session_access(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After disconnect and reconnect, a receipt wakes the new drain and keeps access checks."""
    from omnigent.server import startup_inputs

    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        agent_id=uuid.uuid4().hex,
        runner_id=RUNNER,
        labels={"omnigent.wrapper": CLAUDE_NATIVE_CODING_AGENT.wrapper_label},
    )
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    inputs.session_access = _Projects("editor@example.com")
    seen: list[tuple[str | None, dict[str, int], str]] = []
    sent_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    async def dispatch(
        context: StartupInputContext, session_id: str, event: SessionEventInput
    ) -> dict[str, bool | str]:
        assert await context.claim(conversations, session_id, wait_for_receipt=True)
        stable_id = event.data["stable_id"]
        text = event.data["content"][0]["text"]
        seen.append(
            (context.user_id, project_session_levels(context.user_id, [session]), stable_id)
        )
        pending_id = pending_inputs.record(session_id, event.data["content"], stable_id=stable_id)
        sent_queue.put_nowait((stable_id, text))
        return {"queued": True, "pending_id": pending_id}

    inputs.dispatch = dispatch
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    m1, m2 = "1" * 32, "2" * 32
    orig_wait_for = asyncio.wait_for
    backoff_reached = asyncio.Event()
    measuring = False
    drain_timeouts = 0
    drain_events = 0

    async def tracked_wait_for(coro: Any, timeout: float | None, *args: Any, **kwargs: Any) -> Any:
        nonlocal drain_timeouts, drain_events
        task = asyncio.current_task()
        if (
            task is None
            or task.get_name() != f"session-inputs-{session.id}"
            or getattr(coro, "cr_code", None) is not asyncio.Event.wait.__code__
        ):
            return await orig_wait_for(coro, timeout, *args, **kwargs)
        if timeout is not None and timeout >= 2.0:
            backoff_reached.set()
        timed_out = False
        try:
            return await orig_wait_for(coro, timeout, *args, **kwargs)
        except TimeoutError:
            timed_out = True
            raise
        finally:
            if measuring:
                if timed_out:
                    drain_timeouts += 1
                else:
                    drain_events += 1

    monkeypatch.setattr(
        startup_inputs,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "wait_for": tracked_wait_for}),
    )
    try:
        # Save two turns, disconnect so the first drain exits, then reconnect.
        assert await deliver_turn(
            app, inputs, session, "First", user_id="editor@example.com", stable_id=m1
        )
        got1, txt1 = await orig_wait_for(sent_queue.get(), timeout=5)
        assert got1 == m1
        assert await deliver_turn(
            app, inputs, session, "Second", user_id="editor@example.com", stable_id=m2
        )
        app.state.tunnel_registry.pop(RUNNER)
        await _settled(inputs)
        app.state.tunnel_registry[RUNNER] = object()
        inputs.runner_changed(app, RUNNER)
        await poll_until_async(lambda: bool(inputs._drains), timeout_s=5)
        await orig_wait_for(backoff_reached.wait(), timeout=10)

        measuring = True
        live_conv = conversations.get_conversation(session.id)
        assert live_conv is not None
        await orchestration._persist_external_conversation_item(
            session.id,
            live_conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": txt1}],
                    },
                    "response_id": "resp_reconnect_echo",
                },
            ),
            conversations,
        )
        got2, txt2 = await orig_wait_for(sent_queue.get(), timeout=5)
        measuring = False
        assert got2 == m2
        assert drain_timeouts == 0
        assert drain_events >= 1
        await orchestration._persist_external_conversation_item(
            session.id,
            live_conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": txt2}],
                    },
                    "response_id": "resp_reconnect_echo_2",
                },
            ),
            conversations,
        )
        await _settled(inputs)
    finally:
        await inputs.shutdown()
        pending_inputs.reset_for_tests()
    assert seen == [
        ("editor@example.com", {session.id: LEVEL_EDIT}, m1),
        ("editor@example.com", {session.id: LEVEL_EDIT}, m2),
    ]
    assert conversations.list_pending_inputs(session.id) == []
