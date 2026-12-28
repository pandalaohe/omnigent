"""The journal relay sends only block changes and never falls back to whole-plan writes."""

import json

import httpx
import jsonschema

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.journal_tools import execute_journal_tool
from omnigent.tools.builtins.journal import SysJournalReadTool, SysJournalWritePlanTool


async def test_work_block_relay_preserves_identity_across_retries() -> None:
    sid = "a" * 32
    block = "b" * 32
    revision = "c" * 32
    op = {"op": "edit", "block_id": block, "steps": ["b", "a"]}
    write = {"work_ops": [op], "require_plan_id": revision, "request_id": "sort"}
    read = {"kind": "work_blocks", "block_id": block, "cursor": "snapshot.1"}
    for tool, args in [(SysJournalReadTool(), read), (SysJournalWritePlanTool(), write)]:
        jsonschema.validate(args, tool.get_schema()["function"]["parameters"])
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers[ORCHESTRATION_SOURCE_HEADER] == sid
        if request.method == "GET":
            assert request.url.path == f"/v1/sessions/{sid}/journal/work-blocks"
            assert dict(request.url.params) == {"block_id": block, "after": "snapshot.1"}
            return httpx.Response(200, json={"items": [], "cursor": "snapshot.1"})
        body = json.loads(request.content)
        requests.append(body)
        assert body["content"] == {"work_ops": [op], "require_plan_id": revision}
        if len(requests) > 2:
            return httpx.Response(
                200,
                json={
                    "kind": "plan",
                    "id": "d" * 32,
                    "position": 4,
                    "content": {"version": 2, "work_blocks_v1": [{"block_id": block}]},
                },
            )
        return httpx.Response(409, json={"error": {"message": "work_conflict: steps"}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://localhost"
    ) as client:
        result = await execute_journal_tool(
            "sys_journal_read", json.dumps(read), server_client=client, conversation_id=sid
        )
        assert json.loads(result) == {"items": [], "cursor": "snapshot.1"}
        for call in ("first", "retry"):
            result = await execute_journal_tool(
                "sys_journal_write_plan",
                json.dumps(write),
                server_client=client,
                conversation_id=sid,
                call_id=call,
            )
            assert json.loads(result) == {"error": "work_conflict: steps"}
        for call in ("apply", "replay"):
            result = await execute_journal_tool(
                "sys_journal_write_plan",
                json.dumps({**write, "request_id": "confirmed"}),
                server_client=client,
                conversation_id=sid,
                call_id=call,
            )
            assert json.loads(result) == {
                "id": "d" * 32,
                "revision": "d" * 32,
                "version": 2,
                "position": 4,
                "blocks": [block],
            }
    keys = [body["idempotency_key"] for body in requests]
    assert keys[0] == keys[1] != keys[2] == keys[3]
