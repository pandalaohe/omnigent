"""Application round trip with an in-process protocol peer instead of a native CLI."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.harnesses.codex_native import app_server, bridge, forwarder
from omnigent.inner.codex_native_executor import CodexNativeExecutor
from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.resource_registry import CODEX_NATIVE_TERMINAL_ROLE
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runner.transports.ws_tunnel.frames import (
    RequestFrame,
    ResponseHeadFrame,
    decode_body,
    decode_frame,
)
from omnigent.runner.transports.ws_tunnel.serve import _cancel_dispatch_tasks, _handle_tunnel_frame
from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport
from omnigent.runtime import pending_inputs
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.server.approval_card_policy import APPROVAL_CARD_MODE_LABEL_KEY
from omnigent.server.child_approvals import APPROVAL_KIND
from omnigent.server.decline_guidance import (
    CAP_DECLINE_GUIDANCE,
    CAP_DECLINE_GUIDANCE_STRUCTURED,
    CAP_DECLINE_NOTICE_WAIT,
)
from omnigent.server.standing_approval import StandingApprovalService
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.terminals import TerminalRegistry
from tests.harnesses.codex_native.session._support import (
    _elicitation_tracker,
    _FakeCodexAppServerClient,
    _usage_coalescer,
    _write_forwarder_bridge,
)
from tests.runner.conftest import _FakeProcessManager, _spec_resolver_returning
from tests.runner.helpers import make_test_terminal_instance
from tests.runner.native_helpers import _harness_spec
from tests.server.helpers import (
    create_test_agent,
    register_test_runner,
    start_session_stream_collector,
)


def _steer_contains_guidance(parts: list[dict[str, Any]], expected_feedback: str) -> bool:
    for part in parts:
        text = part.get("text", "")
        if expected_feedback in text:
            return True
        if "\n" in text:
            try:
                payload = json.loads(text.split("\n", 1)[1])
            except ValueError:
                continue
            if isinstance(payload, dict) and payload.get("guidance") == expected_feedback:
                return True
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timing", "lose_reply"),
    [
        pytest.param("before_notice", False, id="answer-before-notice"),
        pytest.param("late", False, id="answer-after-ingest-before-notice-slot"),
        pytest.param("mirror", False, id="answer-from-mirror-during-notice"),
        pytest.param("during_notice", False, id="answer-during-notice"),
        pytest.param("account_preference", False, id="delegated-decline-with-guidance"),
        pytest.param("legacy", False, id="legacy-runner-during-notice"),
        pytest.param("coalesced", False, id="answer-during-coalesced-notice"),
        pytest.param("after_notice", False, id="answer-after-notice"),
        pytest.param("after_notice", True, id="synchronized-lost-reply"),
        pytest.param("revoked", False, id="parent-revoked-during-notice"),
        pytest.param("expired", False, id="deadline-during-notice"),
        pytest.param("cancelled", False, id="subtree-cancel-during-notice"),
        pytest.param("hidden", False, id="visibility-withdrawn-during-notice"),
        pytest.param("rebound", False, id="turn-changed-during-notice"),
    ],
)
async def test_parent_decline_delivery_by_notice_order(
    timing: str,
    lose_reply: bool,
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(
        app.state, "user_preferences_store", SqlAlchemyUserPreferencesStore(db_uri)
    )
    agent = await create_test_agent(
        client,
        "approval-bridge",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    parent = agent["_session_id"]
    runner_id = token_bound_runner_id("fixture-binding")
    assert store.set_runner_id(parent, runner_id)
    StandingApprovalService(store).change(
        store.get_conversation(parent), "grant", [APPROVAL_KIND], "approval:fixture"
    )
    response = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "parent_session_id": parent}
    )
    assert response.status_code == 201
    child = response.json()["id"]
    assert store.get_conversation(child).runner_id == runner_id
    thread, turn = "thread_child", "turn_child"
    decline_reason = "The requested inspection is broader than needed."
    next_step = "Use the existing report instead."
    feedback = f"Reason: {decline_reason}\nNext step: {next_step}"
    reason = "Private review note."
    command = "inspect-example --summary"
    if timing == "account_preference":
        from omnigent.server.auth import RESERVED_USER_LOCAL

        prefs = app.state.user_preferences_store
        initial = prefs.get_parent_approval_preference(RESERVED_USER_LOCAL)
        prefs.update_parent_approval_preference(
            RESERVED_USER_LOCAL, enabled=True, expected_revision=initial["revision"]
        )
        store.set_host_id(child, "1" * 32, workspace="/repo/app")
        command = "curl https://example.com/report"
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    child_dir = bridge.bridge_dir_for_bridge_id(child)
    steers: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    current_turn: dict[str, Any] = {
        "id": turn,
        "status": "inProgress",
        "items": [],
        "itemsView": "notLoaded",
        "clientTurnId": None,
        "rootTurnId": None,
        "error": None,
        "startedAt": 0,
        "completedAt": None,
        "durationMs": None,
    }
    probes: list[str] = []
    offers: list[dict[str, Any]] = []
    pending: list[str] = []
    offer_seen = asyncio.Event()
    release_offer = asyncio.Event()
    notice_sending = asyncio.Event()
    notice_started = asyncio.Event()
    notice_accepted = asyncio.Event()
    notice_waiting = asyncio.Event()
    wait_entered = asyncio.Event()
    original_wait = runner_app._wait_for_admitted_notice

    async def observe_wait(task, pending_ids, notice_id, remaining_ms, current):
        if timing == "coalesced":
            assert task is not None and notice_id in pending_ids
            pending_ids = {*pending_ids, "pending_" + "1" * 32}

        async def observe_current():
            valid = await current()
            if valid:
                wait_entered.set()
            return valid

        return await original_wait(task, pending_ids, notice_id, remaining_ms, observe_current)

    monkeypatch.setattr(runner_app, "_wait_for_admitted_notice", observe_wait)
    checks: list[dict[str, Any]] = []
    checked: list[int] = []
    dispatch_finished = asyncio.Event()
    sending: set[asyncio.Task[Any]] = set()
    release_notice = asyncio.Event()
    notice_cancelled = asyncio.Event()
    ordered = asyncio.Event()
    steer_sent = asyncio.Event()
    admit = asyncio.Event()
    notice_input: dict[str, Any] = {}
    notice_requests: list[str] = []
    orphan_heads: list[tuple[str, int]] = []
    offer_tasks: list[asyncio.Task[Any]] = []
    notice_tasks: list[asyncio.Task[Any]] = []
    attempts: list[tuple[str, bool]] = []
    replies: list[httpx.Response] = []
    if timing == "after_notice":
        release_notice.set()

    class Peer(_FakeCodexAppServerClient):
        def __init__(self, socket_path: Path, **_kwargs: Any) -> None:
            super().__init__()
            self.child_endpoint = socket_path == child_dir / "app-server.sock"

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "turn/steer":
                steers.append(params)
                for part in params["input"]:
                    text = part.get("text", "")
                    if text.startswith("[System: approval offered. "):
                        assert not self.child_endpoint and params["threadId"] == "thread_parent"
                        assert params["expectedTurnId"] == "turn_parent" and text.endswith("]")
                        offers.append(json.loads(text.split("\n", 1)[1][:-1]))
                        offer_tasks.append(runner.state.active_turns[parent])
                        offer_seen.set()
                    if text.startswith("Approval pending ("):
                        assert self.child_endpoint and params["threadId"] == thread
                        assert params["expectedTurnId"] == turn
                        pending.append(text)
                        notice_tasks.append(runner.state.active_turns[child])
                        notice_started.set()
                        await release_notice.wait()
                if _steer_contains_guidance(params["input"], feedback):
                    assert self.child_endpoint
                    if lose_reply:
                        # Only independently observed history can confirm a lost reply.
                        raise TimeoutError
                return {"result": {"turnId": params["expectedTurnId"]}}
            assert self.child_endpoint and params["threadId"] == thread
            probes.append(method)
            if method == "thread/read":
                return {
                    "result": {
                        "thread": {"id": thread, "turns": [{**current_turn, "itemsView": "full"}]}
                    }
                }
            if method == "thread/turns/list":
                assert params["threadId"] == thread
                return {"result": {"data": [current_turn]}}
            if method == "thread/items/list":
                assert (params["threadId"], params["turnId"]) == (thread, turn)
                return {"result": {"data": history}}
            raise AssertionError("unexpected native RPC")

    monkeypatch.setattr(app_server, "CodexAppServerClient", Peer)
    monkeypatch.setattr(
        app_server,
        "build_codex_native_server",
        lambda *a, **kw: pytest.fail("unexpected CLI launch"),
    )
    terminals = TerminalRegistry()
    clients = {}

    class InProcessHarness(_FakeProcessManager):
        async def get_client(self, conversation_id: str, harness: str, env: Any = None) -> Any:
            assert harness == "codex-native"
            return clients[conversation_id]

    async with AsyncExitStack() as stack:
        actor = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=client.base_url,
                headers={RUNNER_TUNNEL_TOKEN_HEADER: "fixture-binding"},
            )
        )
        runner = create_runner_app(
            process_manager=InProcessHarness(None),
            server_client=actor,
            terminal_registry=terminals,
            spec_resolver=await _spec_resolver_returning(_harness_spec("codex-native")),
        )
        for sid in (parent, child):
            directory = bridge.bridge_dir_for_bridge_id(sid)
            _write_forwarder_bridge(
                directory,
                session_id=sid,
                thread_id=thread if sid == child else "thread_parent",
                active_turn_id=turn if sid == child else "turn_parent",
            )
            pane = make_test_terminal_instance("codex", "main", directory)
            # This CLI peer has no tmux process to probe.
            monkeypatch.setattr(pane, "start_idle_watcher_thread", lambda **_kwargs: None)
            terminals._by_conversation[sid] = {("codex", "main"): pane}
            await runner.state.session_resource_registry.observe_auxiliary_terminal(
                sid, "codex", "main", pane, resource_role=CODEX_NATIVE_TERMINAL_ROLE
            )
            runner.state.session_harness_names[sid] = "codex-native"
            runner.state.native_pane_status[sid] = "running"
            adapter = ExecutorAdapter(
                executor_factory=lambda path=directory: CodexNativeExecutor(bridge_dir=path)
            )
            harness_app = adapter.build()
            harness_app.state.conversation_id = sid
            clients[sid] = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=harness_app), base_url="http://harness.test"
                )
            )
        register_test_runner(
            app,
            runner_id,
            harnesses=["codex-native"],
            capabilities=[CAP_DECLINE_GUIDANCE]
            if timing == "legacy"
            else [CAP_DECLINE_GUIDANCE, CAP_DECLINE_NOTICE_WAIT],
        )
        stack.callback(app.state.tunnel_registry.deregister, runner_id)

        async def before_request(request: httpx.Request) -> None:
            if request.url.path == f"/v1/sessions/{child}/decline-guidance-notice":
                task = asyncio.current_task()
                assert task is not None
                task.add_done_callback(lambda _: dispatch_finished.set())
                checks.append(json.loads(request.content))
                notice_waiting.set()
                return
            if request.method != "POST" or request.url.path not in {
                f"/v1/sessions/{child}/events",
                f"/v1/sessions/{parent}/events",
            }:
                return
            task = asyncio.current_task()
            assert task is not None
            sending.add(task)
            task.add_done_callback(sending.discard)
            # Reproduce the original mirror-only timing without racing the parent peer.
            if request.url.path == f"/v1/sessions/{parent}/events":
                if timing == "mirror":
                    await release_offer.wait()
                return
            body = json.loads(request.content)
            if "_decline_guidance_target" in body:
                task.add_done_callback(lambda _: dispatch_finished.set())
                card = store.get_detached_card(eid)
                intent = card.verdict["decline_guidance"]
                assert card.verdict["action"] == "decline"
                assert intent["parent_session_id"] == parent and card.expires_at > time.time()
                assert reason not in json.dumps(body) and command not in json.dumps(body)
                assert body["stable_id"] == intent["message_id"]
                assert body["_decline_guidance_target"] == {"thread_id": thread, "turn_id": turn}
                assert body["delivery_mode"] == "steer"
                (part,) = body["content"]
                assert part["type"] == "input_text"
                assert json.loads(part["text"].split("\n", 1)[1]) == expected_guidance
                active = runner.state.active_turns.get(child)
                assert active is None or notice_tasks == [active]
                attempts.append((intent["state"], active is not None))
                steer_sent.set()
            elif any(
                part.get("text", "").startswith("Approval pending (")
                for part in body.get("content", [])
            ):
                assert body.get("confirm_delivery") is not True
                assert body.get("pending_approval_notice") is True
                assert request.url.params.get("stream") != "true"
                notice_sending.set()
                if timing == "late":
                    notice_input.update(body)
                    task.add_done_callback(
                        lambda done: notice_cancelled.set() if done.cancelled() else None
                    )
                if timing == "before_notice":
                    try:
                        await release_notice.wait()
                    except asyncio.CancelledError:
                        notice_cancelled.set()
                        raise

        async def after_response(response: httpx.Response) -> None:
            request = response.request
            if request.url.path == f"/v1/sessions/{child}/decline-guidance-notice":
                checked.append(response.status_code)
                return
            if request.method != "POST" or request.url.path != f"/v1/sessions/{child}/events":
                return
            body = json.loads(request.content)
            if "_decline_guidance_target" in body:
                replies.append(response)
                notice_waiting.set()
            elif response.status_code == 202 and any(
                part.get("text", "").startswith("Approval pending (")
                for part in body.get("content", [])
            ):
                notice_accepted.set()

        transport: httpx.AsyncBaseTransport = httpx.ASGITransport(app=runner, client=("tunnel", 0))
        if timing == "late":
            # The sender can be cancelled before the response head, while the
            # independently dispatched runner request still owns its ingest ticket.
            registry = app.state.tunnel_registry
            session = registry.get(runner_id)
            dispatches: dict[str, asyncio.Task[None]] = {}
            resolve = runner_app._resolve_forwarded_message_content

            async def hold_ordered_notice(content, **kwargs):
                if kwargs["session_id"] == child and content == notice_input["content"]:
                    ordered.set()
                    await admit.wait()
                return await resolve(content, **kwargs)

            monkeypatch.setattr(
                runner_app, "_resolve_forwarded_message_content", hold_ordered_notice
            )

            async def receive(raw: str) -> None:
                frame = decode_frame(raw)
                routed = registry.route_response_frame(runner_id, frame, session=session)
                if not routed and isinstance(frame, ResponseHeadFrame):
                    orphan_heads.append((frame.id, frame.status))

            async def pump() -> None:
                while (outbound := await session.outbound_queue.get()) is not None:
                    frame = decode_frame(outbound.data)
                    if (
                        isinstance(frame, RequestFrame)
                        and frame.path == f"/v1/sessions/{child}/events"
                        and frame.body
                        and json.loads(decode_body(frame.body, frame.encoding)) == notice_input
                    ):
                        notice_requests.append(frame.id)
                    await _handle_tunnel_frame(runner, outbound.data, receive, dispatches, {})

            sender = asyncio.create_task(pump())

            async def close_tunnel() -> None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                await _cancel_dispatch_tasks(dispatches)

            stack.push_async_callback(close_tunnel)
            transport = WSTunnelTransport(registry, runner_id)

        tunnel = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=transport,
                base_url="http://runner.test",
                event_hooks={"request": [before_request], "response": [after_response]},
            )
        )
        monkeypatch.setitem(app.state.runner_router._clients, runner_id, tunnel)
        inbox = await start_session_stream_collector(parent)
        stack.push_async_callback(inbox.stop)
        peer = Peer(child_dir / "app-server.sock")
        tracker = _elicitation_tracker()
        stack.push_async_callback(tracker.close)

        async def finish_notice() -> None:
            release_notice.set()
            if notice_tasks:
                await asyncio.wait_for(asyncio.gather(*notice_tasks), 10)

        async def finish_background_work() -> None:
            admit.set()
            release_offer.set()
            release_notice.set()
            async with asyncio.timeout(10):
                await asyncio.gather(*sending, return_exceptions=True)
                tasks = {*notice_tasks, *offer_tasks, *runner.state.active_turns.values()}
                # A foreground stream reserves its slot with None, not a task.
                await asyncio.gather(
                    *(task for task in tasks if task is not None), return_exceptions=True
                )

        stack.push_async_callback(finish_background_work)
        await forwarder._handle_event(
            client,
            session_id=child,
            bridge_dir=bridge.bridge_dir_for_bridge_id(child),
            expected_thread_id=thread,
            usage_coalescer=_usage_coalescer(client, child),
            elicitation_tracker=tracker,
            codex_client=peer,
            event={
                "id": 71,
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "kind": "command",
                    "threadId": thread,
                    "turnId": turn,
                    "itemId": "item_original",
                    "startedAtMs": 100,
                    "environmentId": None,
                    "command": command,
                    "cwd": "/repo/app",
                    "reason": "Review this operation.",
                    "availableDecisions": ["accept", "decline", "cancel"],
                },
            },
        )
        await asyncio.wait_for(tracker.drain(), 10)
        assert peer.responses == [(71, {"decision": "decline"})]
        async with asyncio.timeout(5):
            while (event := await inbox.next_event(5))["type"] != "response.elicitation_request":
                continue
        params = event["params"]
        assert params["target_session_id"] == child
        assert params["triage"]["root_session_id"] == parent
        assert params["triage"]["state"] == "offered" and params["triage"]["mode"] == "answer"
        assert params[CAP_DECLINE_GUIDANCE] is True and params["command"] == command
        assert params[CAP_DECLINE_GUIDANCE_STRUCTURED] is True
        if timing == "account_preference":
            assert params["approval_class"]["code"] == "C3"
            assert params["approval_policy_degree"] == "advise"
        eid = event["elicitation_id"]
        # In the mirror case the app already exposes the offer, but the parent
        # CLI peer has not received its separate background copy.
        async with asyncio.timeout(10):
            if timing != "mirror":
                await offer_seen.wait()
            await notice_sending.wait()
            if timing == "late":
                await ordered.wait()
                assert child not in runner.state.active_turns
            elif timing != "before_notice":
                await notice_accepted.wait()
                await notice_started.wait()
            if timing == "after_notice":
                await finish_notice()
                await asyncio.gather(*offer_tasks)
        if timing == "mirror":
            assert not offers
        else:
            (offer,) = offers
            assert (offer["session_id"], offer["elicitation_id"]) == (child, eid)
            assert offer["mode"] == "answer" and offer[CAP_DECLINE_GUIDANCE] is True
            assert offer[CAP_DECLINE_GUIDANCE_STRUCTURED] is True
            assert offer["action"] == command and not offer["truncated"]
        if timing in {"before_notice", "late"}:
            assert not pending
        else:
            (notice_text,) = pending
            assert notice_text.startswith(f"Approval pending (#{params['approval_ref']}):")

        async def tool(name: str, **extra: Any) -> dict[str, Any]:
            return json.loads(
                await execute_tool(
                    tool_name=name,
                    conversation_id=parent,
                    server_client=actor,
                    arguments=json.dumps({"session_id": child, "elicitation_id": eid, **extra}),
                )
            )

        expected_guidance = {
            "child_session_id": child,
            "turn_id": turn,
            "elicitation_id": eid,
            "decline_reason": decline_reason,
            "next_step": next_step,
            "guidance": feedback,
        }
        answer = {
            "decision": "decline",
            "reason": reason,
            "decline_reason": decline_reason,
            "next_step": next_step,
        }
        verdict = await tool("sys_approval_answer", **answer)
        assert verdict["status"] == "answered" and verdict["guidance"] == "pending"
        assert await tool("sys_approval_answer", **answer) == {"status": "already_resolved"}
        if timing == "late":
            async with asyncio.timeout(10):
                await notice_cancelled.wait()
                await steer_sent.wait()
                assert checked == [204]
                (check,) = checks
                binding = store.get_detached_card(eid).payload["decline_guidance_binding"]
                assert notice_input["runtime_notice"] is True
                assert notice_input["stable_id"] == binding["notice_id"]
                assert (
                    check["pending_id"]
                    == notice_input["pending_id"]
                    == pending_inputs.make_pending_id(child, binding["notice_id"])
                )
                assert (check["thread_id"], check["turn_id"]) == (thread, turn)
                assert not pending_inputs.delivery_attributes_for(child, check["pending_id"])
                assert child not in runner.state.active_turns and not pending
                admit.set()
        elif timing not in {"before_notice", "after_notice", "legacy"}:
            await asyncio.wait_for(notice_waiting.wait(), 10)
            await asyncio.wait_for(wait_entered.wait(), 10)
            assert not attempts, "guidance dispatched while the same notice was still active"
            (check,) = checks
            assert not checked and not notice_tasks[0].done()
            assert check["thread_id"] == thread and check["turn_id"] == turn
            assert set(check) == {
                "pending_id",
                "thread_id",
                "turn_id",
                "cancel_generation",
                "remaining_ms",
            }
            assert check["remaining_ms"] > 5000
            if timing == "during_notice":
                # A different input on this same session must not join the held task.
                async with (
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=runner, client=("tunnel", 0)),
                        base_url=tunnel.base_url,
                    ) as other,
                    asyncio.timeout(2),
                ):
                    path = f"/v1/sessions/{child}/decline-guidance-notice"
                    unrelated = await other.post(
                        path, json={**check, "pending_id": "pending_" + "0" * 32}
                    )
                    assert unrelated.status_code == 204
                    wrong = await other.post(path, json={**check, "turn_id": "other"})
                    assert wrong.status_code == 409
                    # The peer remains gated, so expiry cannot race its completion.
                    expired_wait = await other.post(path, json={**check, "remaining_ms": 1})
                    assert expired_wait.status_code == 409
                    # Retire a different notice queued behind the held peer.
                    # It must neither join that task nor start when it drains.
                    stable_id = "2" * 32
                    buffered_id = pending_inputs.make_pending_id(child, stable_id)
                    # A busy runner must leave pending approval retries to the
                    # cancellable sender, without queuing a stale prompt.
                    refused = await other.post(
                        f"/v1/sessions/{child}/events",
                        json={
                            "type": "message",
                            "role": "user",
                            "harness": "codex-native",
                            "runtime_notice": True,
                            "pending_approval_notice": True,
                            "content": [{"type": "input_text", "text": "Pending approval"}],
                            "stable_id": stable_id,
                            "pending_id": buffered_id,
                        },
                    )
                    assert refused.status_code == 409
                    assert not runner.state.session_message_buffers.get(child)
                    # An expiry can also reach the runner before the original POST.
                    late_id = "3" * 32
                    late_pending = pending_inputs.make_pending_id(child, late_id)
                    retired_first = await other.post(
                        path, json={**check, "pending_id": late_pending, "retire_only": True}
                    )
                    assert retired_first.status_code == 204
                    late = await other.post(
                        f"/v1/sessions/{child}/events",
                        json={
                            **json.loads(refused.request.content),
                            "stable_id": late_id,
                            "pending_id": late_pending,
                        },
                    )
                    assert late.status_code == 204
                    assert not runner.state.session_message_buffers.get(child)
                    buffered = await other.post(
                        f"/v1/sessions/{child}/events",
                        json={
                            "type": "message",
                            "role": "user",
                            "harness": "codex-native",
                            "runtime_notice": True,
                            "content": [{"type": "input_text", "text": "Queued notice"}],
                            "stable_id": stable_id,
                            "pending_id": buffered_id,
                        },
                    )
                    assert buffered.json()["status"] == "buffered"
                    assert (
                        runner.state.session_message_buffers[child][0]["pending_id"] == buffered_id
                    )
                    retired = await other.post(path, json={**check, "pending_id": buffered_id})
                    assert retired.status_code == 204
                assert not notice_tasks[0].done() and not checked
            elif timing == "revoked":
                StandingApprovalService(store).change(
                    store.get_conversation(parent), "revoke", [APPROVAL_KIND], "fixture"
                )
            elif timing == "hidden":
                store.set_labels(child, {APPROVAL_CARD_MODE_LABEL_KEY: "blind_all"})
            elif timing == "expired":
                assert store.update_detached_card(eid, expires_at=int(time.time()) - 1)
            elif timing == "cancelled":
                store.install_subtree_cancel(child)
            elif timing == "rebound":
                bridge.update_active_turn_id(child_dir, "replacement")
            await finish_notice()
            if timing == "during_notice":
                await runner.state.check_and_start_next_turn(child)
                assert child not in runner.state.session_message_buffers
                assert child not in runner.state.active_turns
                assert "Queued notice" not in json.dumps(steers)
        await asyncio.wait_for(dispatch_finished.wait(), 10)
        intent = store.get_detached_card(eid).verdict["decline_guidance"]
        assert intent["parent_session_id"] == parent
        assert intent["decision_ref"] == verdict["decision_ref"]
        if timing in {"revoked", "hidden", "expired", "cancelled", "rebound"}:
            assert not attempts and not replies and not probes
            assert not any(
                _steer_contains_guidance(p["input"], feedback)
                or any(
                    token in part.get("text", "")
                    for token in (decline_reason, next_step)
                    for part in p["input"]
                )
                or reason in json.dumps(p)
                for p in steers
            )
            assert intent["state"] in {"undelivered", "withheld"}
            assert "feedback" not in intent
            assert "decline_reason" not in intent and "next_step" not in intent
            return
        (reply,) = replies
        assert reason not in json.dumps(steers)

        async def status() -> dict[str, Any]:
            return await tool("sys_session_get_info", decision_ref=verdict["decision_ref"])

        assert await tool("sys_session_get_info", decision_ref="wrong-reference") == {
            "status": "unavailable"
        }
        if timing == "legacy":
            # A runner without notice coordination still refuses a busy slot.
            assert not checks and not checked
            assert attempts == [("dispatch_started", True)]
            assert reply.status_code == 409 and reply.json()["reason"] == "turn_starting"
            assert "decline_guidance_ack" not in reply.json()
            assert intent["state"] == "undelivered" and "feedback" not in intent
            assert "decline_reason" not in intent and "next_step" not in intent
            assert await status() == {"status": "undelivered"}
            assert not notice_tasks[0].done()
            await finish_notice()
            assert await status() == {"status": "undelivered"}
            assert all(p.get("clientUserMessageId") != intent["message_id"] for p in steers)
            assert (
                not any(
                    _steer_contains_guidance(p["input"], feedback)
                    or any(
                        token in part.get("text", "")
                        for token in (decline_reason, next_step)
                        for part in p["input"]
                    )
                    for p in steers
                )
                and not probes
            )
            assert len(attempts) == 1 and len(replies) == 1
            return
        assert checked == [204]
        assert attempts == [("dispatch_started", False)]
        if timing == "late":
            (notice_request,) = notice_requests
            assert orphan_heads == [(notice_request, 204)] and not notice_accepted.is_set()
            assert not pending and not notice_started.is_set() and not notice_tasks
            assert child not in runner.state.active_turns
            assert [p["clientUserMessageId"] for p in steers if p["threadId"] == thread] == [
                intent["message_id"]
            ]
        (steer,) = [p for p in steers if p.get("clientUserMessageId") == intent["message_id"]]
        assert (steer["threadId"], steer["expectedTurnId"]) == (thread, turn)
        assert reason not in json.dumps(steers) and command not in json.dumps(steer)
        assert len(steer["input"]) == 1
        notice = json.loads(steer["input"][0]["text"].split("\n", 1)[1])
        assert notice == expected_guidance
        receipt = {
            "turnId": turn,
            "startedAtMs": 1001,
            "completedAtMs": 1002,
            "item": {
                "type": "userMessage",
                "id": "receipt",
                "clientId": steer["clientUserMessageId"],
                "content": steer["input"],
            },
        }

        if not lose_reply:
            assert reply.status_code == 202
            assert reply.json()["decline_guidance_ack"] == intent["message_id"]
            assert intent["state"] == "acknowledged"
            assert "feedback" not in intent
            assert "decline_reason" not in intent and "next_step" not in intent
            assert await status() == {"status": "acknowledged"}
            if timing == "before_notice":
                assert notice_cancelled.is_set() and not pending
            if timing == "after_notice":
                # Vary only the peer's newest-first item page. Every observation
                # goes through the parent's original decision reference.
                async def read_page(*items: dict[str, Any]) -> dict[str, Any]:
                    history[:] = items
                    start = len(probes)
                    result = await status()
                    assert probes[start:] == ["thread/turns/list", "thread/items/list"]
                    return result

                work = {
                    "turnId": turn,
                    "startedAtMs": 1200,
                    "completedAtMs": 1300,
                    "item": {
                        "id": "report_update",
                        "type": "fileChange",
                        "status": "completed",
                        "changes": [{"path": "report.md"}],
                    },
                }
                other = {
                    **receipt,
                    "startedAtMs": 1100,
                    "completedAtMs": 1101,
                    "item": {"type": "userMessage", "id": "followup", "clientId": "other"},
                }
                ack = {"status": "acknowledged"}
                assert await read_page(receipt) == ack
                assert await read_page(work, other) == ack
                earlier = {**work, "startedAtMs": 900, "completedAtMs": 1000}
                assert await read_page(receipt, earlier) == ack
                assert await read_page({**work, "startedAtMs": 1001}, receipt) == ack
                assert await read_page({**work, "turnId": "other-turn"}, receipt) == ack
                assert await read_page(work, other, receipt) == ack
                failed = {**work, "item": {**work["item"], "status": "failed"}}
                assert await read_page(failed, receipt) == ack
                assert await read_page(work, receipt) == {"status": "continued"}
                assert await tool("sys_session_get_info", decision_ref="wrong-reference") == {
                    "status": "unavailable"
                }
                assert len(replies) == 1
                assert (
                    sum(p.get("clientUserMessageId") == intent["message_id"] for p in steers) == 1
                )
            assert len(attempts) == 1
            assert sum(_steer_contains_guidance(p["input"], feedback) for p in steers) == 1
            return

        assert reply.status_code == 502 and intent["state"] == "uncertain"
        assert probes == ["thread/read"]
        assert await status() == {"status": "uncertain"}
        # Expose a different input first, then the exact input received by the peer.
        history.append(
            {
                "turnId": turn,
                "startedAtMs": 900,
                "completedAtMs": 1000,
                "item": {
                    "type": "userMessage",
                    "id": "unrelated",
                    "clientId": "another-input",
                    "content": [],
                },
            }
        )
        assert await status() == {"status": "uncertain"}
        history.insert(0, receipt)
        assert await status() == {"status": "acknowledged"}
        current_turn.update(
            status="failed",
            completedAt=2,
            error={
                "codexErrorInfo": "serverOverloaded",
                "message": "private failure",
                "additionalDetails": None,
                "misalignment": None,
            },
        )
        assert await status() == {"status": "blocked", "reason": "turn_failed"}
        assert probes == ["thread/read"] + ["thread/turns/list", "thread/items/list"] * 4
        assert len(attempts) == 1
        assert sum(p.get("clientUserMessageId") == intent["message_id"] for p in steers) == 1
        assert sum(_steer_contains_guidance(p["input"], feedback) for p in steers) == 1


@pytest.mark.asyncio
async def test_parent_decline_requires_structured_fields_and_keeps_legacy_fallback(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.runner.routing import RunnerRouter
    from omnigent.runtime import pending_elicitations
    from omnigent.server.routes import sessions as sessions_route
    from omnigent.server.routes._sessions import helpers as session_helpers
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import routes_hooks as hooks_routes
    from omnigent.server.user_preferences_store import ApprovalTimeout

    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(
        app.state, "user_preferences_store", SqlAlchemyUserPreferencesStore(db_uri)
    )
    monkeypatch.setattr(
        sessions_route,
        "read_approval_timeout",
        lambda _store, _owner: ApprovalTimeout(
            timeout_s=3000.0,
            stop_turn=True,
            async_approvals=True,
        ),
    )
    agent = await create_test_agent(
        client,
        "approval-bridge-validation",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    parent = agent["_session_id"]
    runner_id = token_bound_runner_id("fixture-validation-binding")
    assert store.set_runner_id(parent, runner_id)
    StandingApprovalService(store).change(
        store.get_conversation(parent), "grant", [APPROVAL_KIND], "approval:fixture"
    )
    created = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "parent_session_id": parent}
    )
    assert created.status_code == 201
    child = created.json()["id"]
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    steers: list[dict[str, Any]] = []
    delivered: list[tuple[str, str]] = []
    capability_enabled = True

    async def record_delivery(
        session_id: str,
        text: str,
        *,
        conversation_store: Any,
        runner_router: Any,
        card_answer_wake: Any = None,
        pending_notice_id: str | None = None,
        persist_failure: bool = True,
        refresh_text: Callable[[], Awaitable[tuple[str | None, bool]]] | None = None,
    ) -> bool:
        if card_answer_wake is not None:
            assert card_answer_wake.approval and card_answer_wake.elicitation_id
            assert pending_notice_id is None
        del conversation_store, runner_router, persist_failure
        if refresh_text is not None:
            refreshed, _visible = await refresh_text()
            if refreshed is None:
                return False
            text = refreshed
        delivered.append((session_id, text))
        return True

    async def capture_forward(conv: Any, text: str, **_kwargs: Any) -> str:
        steers.append({"session_id": conv.id, "text": text})
        return "acknowledged"

    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", record_delivery)
    monkeypatch.setattr(orchestration, "_post_system_message", AsyncMock(return_value=True))
    monkeypatch.setattr(orchestration, "_ensure_runner_relay", lambda *_a, **_kw: None)
    monkeypatch.setattr(orchestration, "_forward_decline_guidance", capture_forward)
    monkeypatch.setattr(RunnerRouter, "runner_is_online", lambda _router, _rid: True)
    monkeypatch.setattr(
        RunnerRouter,
        "runner_has_capability",
        lambda _router, _rid, cap: capability_enabled and cap == CAP_DECLINE_GUIDANCE,
    )
    collector = await start_session_stream_collector(child)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
                base_url="http://runner.test",
            ) as mock_runner,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=client.base_url,
                headers={RUNNER_TUNNEL_TOKEN_HEADER: "fixture-validation-binding"},
            ) as actor,
        ):
            monkeypatch.setattr(
                session_helpers, "_get_runner_client", AsyncMock(return_value=mock_runner)
            )
            monkeypatch.setattr(
                orchestration, "_get_runner_client", AsyncMock(return_value=mock_runner)
            )

            async def post_parent(eid: str, **payload: Any) -> httpx.Response:
                return await actor.post(
                    f"/v1/sessions/{parent}/child-approvals/{child}/{eid}",
                    json=payload,
                )

            async def publish_request(
                request_id: int, *, supported: bool, cmd: str
            ) -> tuple[str, dict[str, Any]]:
                nonlocal capability_enabled
                capability_enabled = supported
                hook = await client.post(
                    f"/v1/sessions/{child}/hooks/codex-elicitation-request",
                    json={
                        "id": request_id,
                        "method": "item/commandExecution/requestApproval",
                        "params": {
                            "threadId": "thread_val",
                            "turnId": "turn_val",
                            "itemId": f"item_{request_id}",
                            "command": cmd,
                            "cwd": "/opt/work/project",
                            "reason": "run the suite",
                        },
                    },
                )
                assert hook.json() == {"decision": "decline"}
                async with asyncio.timeout(3.0):
                    while True:
                        event = await collector.next_event(3.0)
                        if (
                            event.get("type") == "response.elicitation_request"
                            and event.get("params", {}).get("command") == cmd
                            and "triage" in event.get("params", {})
                        ):
                            return event["elicitation_id"], event["params"]

            supported_eid, supported_params = await publish_request(
                91, supported=True, cmd="inspect-example --full"
            )
            assert supported_params[CAP_DECLINE_GUIDANCE] is True
            assert supported_params[CAP_DECLINE_GUIDANCE_STRUCTURED] is True

            silent = await post_parent(supported_eid, decision="decline", reason="Audit note")
            assert silent.status_code == 200
            assert silent.json() == {"status": "refused", "code": "decline_guidance_required"}

            synthetic_token = "-".join(("sk", "neutral", "fixture", "0001"))
            dummy_markers = (
                "dummy-secret-marker",
                synthetic_token,
                "dummy-bidi-",
                "dummy-overlong-",
                "dummy-legacy-marker",
            )
            for bad_payload in (
                {"decision": "decline", "reason": "Audit note", "decline_reason": "Only reason"},
                {"decision": "decline", "reason": "Audit note", "next_step": "Only step"},
                {
                    "decision": "decline",
                    "reason": "Audit note",
                    "decline_reason": "   ",
                    "next_step": "Use summary",
                },
                {
                    "decision": "decline",
                    "reason": "Audit note",
                    "child_feedback": "dummy-legacy-marker",
                },
                {
                    "decision": "decline",
                    "reason": "Audit note",
                    "decline_reason": "dummy-overlong-" + "a" * 470,
                    "next_step": "b" * 10,
                },
                {
                    "decision": "decline",
                    "reason": "Audit note",
                    "decline_reason": "dummy-bidi-\u202e-marker",
                    "next_step": "Use summary",
                },
                {
                    "decision": "decline",
                    "reason": "Audit note",
                    "decline_reason": f"dummy-secret-marker {synthetic_token}",
                    "next_step": "Use summary",
                },
                {
                    "decision": "approve",
                    "reason": "Audit note",
                    "decline_reason": "Nope",
                    "next_step": "Nope",
                },
                {
                    "decision": "pass_to_user",
                    "reason": "Audit note",
                    "note": "Please review",
                    "recommend": "decline",
                    "decline_reason": "Nope",
                    "next_step": "Nope",
                },
            ):
                resp = await post_parent(supported_eid, **bad_payload)
                assert resp.status_code == 422, (bad_payload, resp.text)
                assert resp.headers.get("cache-control") == "no-store"
                body = resp.json()
                assert isinstance(body.get("detail"), list)
                assert all(
                    isinstance(item, dict) and set(item) <= {"loc", "msg", "type"}
                    for item in body["detail"]
                )
                assert not any(marker in resp.text for marker in dummy_markers)

            tool_422 = await execute_tool(
                tool_name="sys_approval_answer",
                conversation_id=parent,
                server_client=actor,
                arguments=json.dumps(
                    {
                        "session_id": child,
                        "elicitation_id": supported_eid,
                        "decision": "decline",
                        "reason": "Audit note",
                        "decline_reason": f"dummy-tool-marker {synthetic_token}",
                        "next_step": "Use summary",
                    }
                ),
            )
            assert "422" in tool_422
            for forbidden in ("dummy-tool-marker", synthetic_token, '"input"', '"ctx"'):
                assert forbidden not in tool_422

            short_copy = await post_parent(
                supported_eid,
                decision="decline",
                reason="nope",
                decline_reason="nope",
                next_step="Use summary instead.",
            )
            assert short_copy.status_code == 400
            command_copy = await post_parent(
                supported_eid,
                decision="decline",
                reason="Audit note",
                decline_reason="Too broad",
                next_step="Avoid inspect-example --full and read summary.",
            )
            assert command_copy.status_code == 400
            assert store.get_detached_card(supported_eid).state == "pending"
            assert steers == []

            legacy_eid, legacy_params = await publish_request(
                92, supported=False, cmd="inspect-legacy"
            )
            assert not legacy_params.get(CAP_DECLINE_GUIDANCE)
            assert legacy_params["triage"]["mode"] == "note_only"
            assert legacy_params["triage"]["state"] == "unanswered"
            # supported_eid stays hidden with parent (1 quiet); legacy_eid is visible.
            assert pending_elicitations.display_count(child, 2) == 1
            refused_structured = await post_parent(
                legacy_eid,
                decision="decline",
                reason="Audit note",
                decline_reason="Unsupported card",
                next_step="Use summary instead.",
            )
            assert refused_structured.status_code == 200
            assert refused_structured.json() == {"status": "refused", "code": "user_only"}
            plain_parent = await post_parent(
                legacy_eid, decision="decline", reason="Legacy plain decline"
            )
            assert plain_parent.status_code == 200
            assert plain_parent.json() == {"status": "refused", "code": "user_only"}
            approve_parent = await post_parent(
                legacy_eid, decision="approve", reason="Try approve"
            )
            assert approve_parent.status_code == 200
            assert approve_parent.json() == {"status": "refused", "code": "user_only"}
            advisory = await post_parent(
                legacy_eid,
                decision="pass_to_user",
                reason="Advisory",
                note="Owner should decide",
                recommend="decline",
            )
            assert advisory.status_code == 200
            assert advisory.json() == {"status": "passed"}
            owner_decline = await client.post(
                f"/v1/sessions/{child}/events",
                json={
                    "type": "approval",
                    "data": {
                        "elicitation_id": legacy_eid,
                        "action": "decline",
                        "content": {
                            "request_fingerprint": legacy_params["approval_request_fingerprint"]
                        },
                    },
                },
            )
            assert owner_decline.status_code == 202, owner_decline.text
            assert steers == []
            deadline = asyncio.get_running_loop().time() + 3.0
            while not any("denied by the user" in text for _, text in delivered):
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError(f"owner decline notice not delivered: {delivered!r}")
                await asyncio.sleep(0.01)

            lost_eid, lost_params = await publish_request(93, supported=False, cmd="inspect-lost")
            assert lost_params["triage"]["mode"] == "note_only"
            assert lost_params["triage"]["state"] == "unanswered"
            with pending_elicitations._lock:
                live_lost = pending_elicitations._pending.get(child, {}).get(lost_eid)
                assert live_lost is not None
                live_lost["params"]["triage"]["mode"] = "answer"
                live_lost["params"]["triage"]["state"] = "offered"
            lost_parent = await post_parent(lost_eid, decision="decline", reason="Silent")
            assert lost_parent.status_code == 200
            assert lost_parent.json() == {
                "status": "refused",
                "code": "decline_guidance_unavailable",
            }
            deadline = asyncio.get_running_loop().time() + 3.0
            while True:
                refreshed = pending_elicitations.lookup(lost_eid, conversation_id=child)
                if refreshed and refreshed[1]["params"]["triage"]["state"] == "unanswered":
                    break
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError("lost-capability card was not returned to owner")
                await asyncio.sleep(0.01)
            lost_owner_decline = await client.post(
                f"/v1/sessions/{child}/events",
                json={
                    "type": "approval",
                    "data": {
                        "elicitation_id": lost_eid,
                        "action": "decline",
                        "content": {
                            "request_fingerprint": lost_params["approval_request_fingerprint"]
                        },
                    },
                },
            )
            assert lost_owner_decline.status_code == 202, lost_owner_decline.text
    finally:
        await collector.stop()
