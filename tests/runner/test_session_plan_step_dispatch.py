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
    assert "invalid dispatch response" in bad_json["plan_step_link_warning"]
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
