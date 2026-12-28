"""Tests for ``plan_step`` automatic dispatch links on session create/send tools."""

from __future__ import annotations

import asyncio
import json

import httpx
import jsonschema
import pytest

from omnigent.runner.tool_dispatch import _extract_dispatched_session_id, execute_tool
from omnigent.spec.types import AgentSpec
from omnigent.tools.builtins.spawn import SysSessionCreateTool, SysSessionSendTool

_CALLER = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
_TARGET = "5d29bee4350489d66feafecfebd94a97"


def test_spawn_and_send_schemas_advertise_optional_plan_step() -> None:
    sub = AgentSpec(spec_version=1)
    for schema in (
        SysSessionCreateTool().get_schema(),
        SysSessionSendTool({"researcher": sub}).get_schema(),
        SysSessionSendTool({}, peer_enabled=True).get_schema(),
    ):
        jsonschema.Draft202012Validator.check_schema(schema["function"]["parameters"])
        props = schema["function"]["parameters"]["properties"]
        assert props["plan_step"]["type"] == "string"
        assert "plan_step" not in schema["function"]["parameters"]["required"]


def test_extract_dispatched_session_id_ignores_errors_and_refusals() -> None:
    assert _extract_dispatched_session_id("Error: denied", _CALLER) is None
    assert (
        _extract_dispatched_session_id(
            json.dumps({"error": "steer_refused", "conversation_id": _TARGET}), _CALLER
        )
        is None
    )
    assert (
        _extract_dispatched_session_id(
            json.dumps({"peer": True, "disposition": "refused", "conversation_id": _TARGET}),
            _CALLER,
        )
        is None
    )
    assert (
        _extract_dispatched_session_id(
            json.dumps({"conversation_id": _CALLER, "status": "created"}), _CALLER
        )
        is None
    )
    assert (
        _extract_dispatched_session_id(
            json.dumps({"conversation_id": _TARGET, "status": "created"}), _CALLER
        )
        == _TARGET
    )
    assert (
        _extract_dispatched_session_id(
            json.dumps({"conversation_id": _TARGET, "status": "unknown", "error": "delivery"}),
            _CALLER,
        )
        == _TARGET
    )


async def test_execute_tool_records_dispatch_for_session_create_and_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.runner.journal_tools._sleep", lambda _s: asyncio.sleep(0))
    dispatch_requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/sessions/{_CALLER}/journal/dispatches":
            body = json.loads(request.content)
            dispatch_requests.append(body)
            return httpx.Response(
                200,
                json={
                    "id": "d" * 32,
                    "position": len(dispatch_requests),
                    "created_at": 1_762_534_900,
                    "scheduled_task_run_id": None,
                    "step": body["step"],
                    "author": {"type": "omnigent"},
                    "kind": "dispatch",
                    "content": {"session_id": body["session_id"]},
                },
            )
        return httpx.Response(200, json={})

    async def fake_create_impl(args, **_kwargs):
        return json.dumps(
            {"conversation_id": _TARGET, "status": "created", "title": args.get("title")}
        )

    async def fake_send_impl(args, **_kwargs):
        if args.get("args") == "refuse":
            return json.dumps({"peer": True, "disposition": "refused", "conversation_id": _TARGET})
        return json.dumps(
            {
                "task_id": _TARGET,
                "handle_id": _TARGET,
                "conversation_id": _TARGET,
                "kind": "sub_agent",
                "status": "running",
            }
        )

    monkeypatch.setattr(
        "omnigent.runner.tool_dispatch._execute_session_create_impl", fake_create_impl
    )
    monkeypatch.setattr(
        "omnigent.runner.tool_dispatch._execute_subagent_tool_impl", fake_send_impl
    )

    spec = AgentSpec(
        spec_version=1,
        spawn=True,
        sub_agents=[AgentSpec(spec_version=1, name="worker")],
    )
    published: list[dict[str, object]] = []
    inbox: asyncio.Queue[dict[str, object]] = asyncio.Queue()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        # Invalid plan_step fails before invoking create or send.
        bad_create = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"plan_step": "Invalid Step"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                call_id="c_bad",
            )
        )
        assert "invalid plan_step" in bad_create["error"]
        bad_send = await execute_tool(
            tool_name="sys_session_send",
            arguments=json.dumps({"agent": "worker", "args": "go", "plan_step": "Invalid Step"}),
            server_client=client,
            conversation_id=_CALLER,
            agent_spec=spec,
            session_inbox=inbox,
            call_id="s_bad",
        )
        assert bad_send.startswith("Error: sys_session_send invalid 'plan_step':")
        assert dispatch_requests == []

        created = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"title": "Worker", "plan_step": "step-a"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="c_ok",
            )
        )
        assert created["conversation_id"] == _TARGET
        assert created["plan_step"] == "step-a"

        sent = json.loads(
            await execute_tool(
                tool_name="sys_session_send",
                arguments=json.dumps({"agent": "worker", "args": "run", "plan_step": "step-b"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="s_ok",
            )
        )
        assert sent["conversation_id"] == _TARGET
        assert sent["plan_step"] == "step-b"

        # Refused peer send does not append a dispatch link.
        refused = json.loads(
            await execute_tool(
                tool_name="sys_session_send",
                arguments=json.dumps(
                    {"session_id": _TARGET, "args": "refuse", "plan_step": "step-c"}
                ),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="s_refused",
            )
        )
        assert refused["disposition"] == "refused"
        assert "plan_step" not in refused

    assert dispatch_requests == [
        {"step": "step-a", "session_id": _TARGET, "idempotency_key": "dispatch:c_ok"},
        {"step": "step-b", "session_id": _TARGET, "idempotency_key": "dispatch:s_ok"},
    ]
    assert [evt["entry"]["kind"] for evt in published] == ["dispatch", "dispatch"]


async def test_dispatch_link_failure_preserves_session_handle_with_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("omnigent.runner.journal_tools._sleep", lambda _s: asyncio.sleep(0))

    async def fake_create_impl(_args, **_kwargs):
        return json.dumps({"conversation_id": _TARGET, "status": "created"})

    monkeypatch.setattr(
        "omnigent.runner.tool_dispatch._execute_session_create_impl", fake_create_impl
    )
    spec = AgentSpec(spec_version=1, spawn=True)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(503, json={"error": {"message": "journal busy"}})
        ),
        base_url="http://server.test",
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"plan_step": "step-a"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                call_id="c_warn",
            )
        )
    assert result["conversation_id"] == _TARGET
    assert result["plan_step_link_warning"] == "journal busy"
    assert "plan_step" not in result

    # Malformed HTTP 200 JSON or failing publish_event must keep the created session handle.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=b"<html>bad</html>")
        ),
        base_url="http://server.test",
    ) as bad_json_client:
        bad_json = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"plan_step": "step-a"}),
                server_client=bad_json_client,
                conversation_id=_CALLER,
                agent_spec=spec,
                call_id="c_bad_json",
            )
        )
    assert bad_json["conversation_id"] == _TARGET
    assert bad_json["plan_step_link_warning"].startswith("invalid dispatch response:")
    assert f"Invalid dispatch link step-a->{_TARGET} response for {_CALLER}:" in caplog.text
    assert "plan_step" not in bad_json

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={
                    "id": "e1",
                    "position": 0,
                    "created_at": 1_762_534_900,
                    "kind": "dispatch",
                    "step": "step-a",
                    "content": {"session_id": _TARGET},
                },
            )
        ),
        base_url="http://server.test",
    ) as ok_client:
        pub_fail = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"plan_step": "step-a"}),
                server_client=ok_client,
                conversation_id=_CALLER,
                agent_spec=spec,
                call_id="c_pub_fail",
                publish_event=lambda _sid, _evt: (_ for _ in ()).throw(RuntimeError("pub boom")),
            )
        )
    assert pub_fail["conversation_id"] == _TARGET
    assert pub_fail["plan_step"] == "step-a"
    assert "stream publish failed" in pub_fail["plan_step_link_warning"]


async def test_ask_user_async_timer_and_peer_wait_attachments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner import app as runner_app
    from omnigent.tools.builtins.ask_user import AskUserAsyncTool
    from omnigent.tools.builtins.timer import SysTimerSetTool

    monkeypatch.setattr("omnigent.runner.journal_tools._sleep", lambda _s: asyncio.sleep(0))
    for tool_schema in (
        AskUserAsyncTool().get_schema(),
        SysTimerSetTool().get_schema(),
    ):
        jsonschema.Draft202012Validator.check_schema(tool_schema["function"]["parameters"])
        assert tool_schema["function"]["parameters"]["properties"]["plan_step"]["type"] == "string"
        assert "plan_step" not in tool_schema["function"]["parameters"]["required"]
    send_schema = SysSessionSendTool({}, peer_enabled=True).get_schema()
    assert send_schema["function"]["parameters"]["properties"]["await_reply"]["type"] == "boolean"
    assert send_schema["function"]["parameters"]["properties"]["await_reply"]["default"] is True

    requests_seen: list[tuple[str, dict[str, object], dict[str, str]]] = []
    older_async_server = False
    peer_id = "c" * 32

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        requests_seen.append((request.url.path, body, dict(request.headers)))
        if request.url.path == f"/v1/sessions/{_CALLER}/async-questions":
            resp: dict[str, object] = {"elicitation_id": "elicit_1234", "qid": "q123456"}
            if not older_async_server:
                resp["plan_step_linked"] = True
            return httpx.Response(200, json=resp)
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"session_timers": True})
        if request.url.path == f"/v1/sessions/{_CALLER}/timers":
            return httpx.Response(
                200,
                json={
                    "durable": True,
                    "timer_id": "t" * 32,
                    "possible_duplicate_id": "prior-timer",
                    "status": "scheduled",
                    "fire_at": "2026-12-19T12:30:00+00:00",
                    "repeat": True,
                },
            )
        if request.url.path == f"/v1/sessions/{_CALLER}/journal/dispatches":
            return httpx.Response(
                200,
                json={
                    "id": "d" * 32,
                    "position": len(requests_seen),
                    "created_at": 1_762_534_900,
                    "step": body["step"],
                    "kind": "dispatch",
                    "content": {
                        k: v for k, v in body.items() if k not in ("step", "idempotency_key")
                    },
                },
            )
        if request.url.path == f"/v1/sessions/{_CALLER}/journal/dispatch-results":
            return httpx.Response(
                200,
                json={
                    "id": "r" * 32,
                    "position": len(requests_seen),
                    "created_at": 1_762_534_901,
                    "step": body["step"],
                    "kind": "dispatch_result",
                    "content": {
                        k: v for k, v in body.items() if k not in ("step", "idempotency_key")
                    },
                },
            )
        if request.url.path == f"/v1/sessions/{_CALLER}/events":
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"archived": False})

    async def fake_peer_send(args, **_kwargs):
        return json.dumps(
            {
                "peer": True,
                "peer_id": peer_id,
                "conversation_id": _TARGET,
                "disposition": "queued",
            }
        )

    monkeypatch.setattr(
        "omnigent.runner.tool_dispatch._execute_subagent_tool_impl", fake_peer_send
    )
    monkeypatch.setattr(
        "omnigent.runner.flows.session_lineage_archived",
        lambda *_a, **_kw: asyncio.sleep(0, result=False),
    )
    spec = AgentSpec(spec_version=1, spawn=True, timers=True)
    published: list[dict[str, object]] = []

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        # 1) ask_user_async sends plan_step + Idempotency-Key; older server triggers warning.
        ok_card = await execute_tool(
            tool_name="ask_user_async",
            arguments=json.dumps({"questions": [{"question": "Ship?"}], "plan_step": "confirm"}),
            server_client=client,
            conversation_id=_CALLER,
            agent_spec=spec,
            call_id="ask_call_1",
        )
        assert "Question card #q123456" in ok_card
        assert "plan_step_link_warning" not in ok_card
        ask_req = next(r for r in requests_seen if r[0].endswith("/async-questions"))
        assert ask_req[1]["plan_step"] == "confirm"
        assert ask_req[2].get("idempotency-key") == "ask_call_1"

        older_async_server = True
        warn_card = await execute_tool(
            tool_name="ask_user_async",
            arguments=json.dumps({"questions": [{"question": "Ship?"}], "plan_step": "confirm"}),
            server_client=client,
            conversation_id=_CALLER,
            agent_spec=spec,
            call_id="ask_call_2",
        )
        assert "Question card #q123456" in warn_card
        assert "plan_step_link_warning" in warn_card

        # 2) Durable timer parses ISO-8601 fire_at into epoch int.
        durable_out = json.loads(
            await execute_tool(
                tool_name="sys_timer_set",
                arguments=json.dumps({"seconds": 600, "repeat": True, "plan_step": "wait-ci"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="tmr_dur",
            )
        )
        assert durable_out["plan_step"] == "wait-ci"
        assert durable_out["possible_duplicate_id"] == "prior-timer"
        dur_dispatch = next(
            b
            for p, b, _h in requests_seen
            if p.endswith("/journal/dispatches") and b.get("durable") is True
        )
        assert dur_dispatch["wait_kind"] == "timer"
        assert dur_dispatch["fire_at"] == 1_797_683_400
        assert dur_dispatch["repeat"] is True

        # 3) Non-durable runner timer records dispatch and emits dispatch_result on cancel.
        short_out = json.loads(
            await execute_tool(
                tool_name="sys_timer_set",
                arguments=json.dumps({"seconds": 60, "plan_step": "wait-short"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="tmr_short",
            )
        )
        short_tid = short_out["timer_id"]
        assert short_out["plan_step"] == "wait-short"
        assert runner_app.timer_plan_step(short_tid) == "wait-short"
        cancel_out = json.loads(
            await execute_tool(
                tool_name="sys_timer_cancel",
                arguments=json.dumps({"timer_id": short_tid}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="tmr_cancel",
            )
        )
        assert cancel_out["status"] == "cancelled"
        await asyncio.sleep(0)
        assert any(
            p.endswith("/journal/dispatch-results")
            and b.get("timer_id") == short_tid
            and b.get("outcome") == "cancelled"
            for p, b, _h in requests_seen
        )

        # 4) Non-durable immediate timer emits dispatch_result fired.
        fire_out = json.loads(
            await execute_tool(
                tool_name="sys_timer_set",
                arguments=json.dumps({"seconds": 0, "plan_step": "wait-now"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="tmr_now",
            )
        )
        fire_tid = fire_out["timer_id"]
        deadline = asyncio.get_running_loop().time() + 2.0
        while asyncio.get_running_loop().time() < deadline:
            if any(
                p.endswith("/journal/dispatch-results")
                and b.get("timer_id") == fire_tid
                and b.get("outcome") == "fired"
                for p, b, _h in requests_seen
            ):
                break
            await asyncio.sleep(0.02)
        assert any(
            p.endswith("/journal/dispatch-results")
            and b.get("timer_id") == fire_tid
            and b.get("outcome") == "fired"
            for p, b, _h in requests_seen
        )

        # 4b) Moved non-durable timer cancels against its origin session journal.
        moved_out = json.loads(
            await execute_tool(
                tool_name="sys_timer_set",
                arguments=json.dumps({"seconds": 60, "plan_step": "wait-moved"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="tmr_moved",
            )
        )
        moved_tid = moved_out["timer_id"]
        runner_app.move_session_timers(_CALLER, _TARGET, keep=set())
        moved_cancel = json.loads(
            await execute_tool(
                tool_name="sys_timer_cancel",
                arguments=json.dumps({"timer_id": moved_tid}),
                server_client=client,
                conversation_id=_TARGET,
                agent_spec=spec,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="tmr_moved_cancel",
            )
        )
        assert moved_cancel["status"] == "cancelled"
        assert any(
            p == f"/v1/sessions/{_CALLER}/journal/dispatch-results"
            and b.get("timer_id") == moved_tid
            and b.get("step") == "wait-moved"
            and b.get("outcome") == "cancelled"
            for p, b, _h in requests_seen
        )

        # 4c) Sub-10s repeating timer throttles refresh dispatches instead of spamming every tick.
        from tests._helpers.polling import poll_until_async

        events_before = sum(1 for p, _b, _h in requests_seen if p.endswith("/events"))
        rep_out = json.loads(
            await execute_tool(
                tool_name="sys_timer_set",
                arguments=json.dumps({"seconds": 0.05, "repeat": True, "plan_step": "wait-rep"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                publish_event=lambda _sid, evt: published.append(evt),
                call_id="tmr_rep",
            )
        )
        rep_tid = rep_out["timer_id"]
        await poll_until_async(
            lambda: (
                sum(1 for p, _b, _h in requests_seen if p.endswith("/events")) >= events_before + 3
            ),
            timeout_s=5.0,
            interval_s=0.02,
        )
        rep_dispatches = [
            b
            for p, b, _h in requests_seen
            if p.endswith("/journal/dispatches") and b.get("timer_id") == rep_tid
        ]
        assert len(rep_dispatches) == 1
        runner_app.cancel_timer(_CALLER, rep_tid)
        await asyncio.sleep(0)

        # 5) Peer send attaches peer_message when await_reply=True, skips when False.
        peer_on = json.loads(
            await execute_tool(
                tool_name="sys_session_send",
                arguments=json.dumps(
                    {"session_id": _TARGET, "args": "hi", "plan_step": "ask-peer"}
                ),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                call_id="peer_1",
            )
        )
        assert peer_on["plan_step"] == "ask-peer"
        peer_req = next(
            b
            for p, b, _h in requests_seen
            if p.endswith("/journal/dispatches") and b.get("wait_kind") == "peer_message"
        )
        assert peer_req["peer_id"] == peer_id
        assert peer_req["receiver_session_id"] == _TARGET
        assert "session_id" not in peer_req

        before_dispatches = sum(
            1 for p, _b, _h in requests_seen if p.endswith("/journal/dispatches")
        )
        peer_off = json.loads(
            await execute_tool(
                tool_name="sys_session_send",
                arguments=json.dumps(
                    {
                        "session_id": _TARGET,
                        "args": "fyi",
                        "plan_step": "ask-peer",
                        "await_reply": False,
                    }
                ),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                call_id="peer_2",
            )
        )
        assert "plan_step" not in peer_off
        after_dispatches = sum(
            1 for p, _b, _h in requests_seen if p.endswith("/journal/dispatches")
        )
        assert after_dispatches == before_dispatches
