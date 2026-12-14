"""Validation, AGY tiering, dispatch, and server integration for sys_task / sys_attention."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.inner._acp_omnigent_mcp import (
    _AGY_TOOL_PRIORITY_TIERS,
    _DEFAULT_AGY_TIER_INDEX,
    _classify_agy_tool,
)
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.tool_dispatch import (
    build_native_relay_tool_schemas,
    execute_tool,
    should_dispatch_locally,
)
from omnigent.server.app import create_app
from omnigent.server.routes.runner_tunnel import token_bound_runner_id
from omnigent.server.task_board.models import parse_report
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_snapshots import digest
from omnigent.tools.exposure import CORE_TOOLS

_TOKEN = "runner-secret-token"
_STAMP = "2026-11-06T06:30:00Z"
_NOW = datetime(2026, 11, 6, 6, 30, tzinfo=UTC)


def test_task_board_tools_in_agy_default_non_core_tier_and_not_core() -> None:
    for name in ("sys_task", "sys_attention"):
        assert name not in CORE_TOOLS
        tier_index, _ = _classify_agy_tool(name)
        assert tier_index == _DEFAULT_AGY_TIER_INDEX
        assert _AGY_TOOL_PRIORITY_TIERS[tier_index].core is False


@pytest.mark.parametrize("enabled", [True, False])
def test_task_board_tool_group_controls_relay_and_dispatch(enabled: bool) -> None:
    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(task_board=enabled))
    names = {schema["name"] for schema in build_native_relay_tool_schemas(spec)}
    assert ("sys_task" in names) is enabled
    assert ("sys_attention" in names) is enabled
    assert should_dispatch_locally("sys_task")
    assert should_dispatch_locally("sys_attention")


async def test_disabled_task_board_group_refuses_dispatch() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        pytest.fail("disabled tool reached server")

    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(task_board=False))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        for tool_name, payload in (
            ("sys_task", {"action": "list"}),
            ("sys_attention", {"action": "list"}),
        ):
            result = json.loads(
                await execute_tool(
                    tool_name=tool_name,
                    arguments=json.dumps(payload),
                    server_client=client,
                    conversation_id="caller",
                    agent_spec=spec,
                )
            )
            assert "not enabled for this agent" in result["error"]


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("sys_task", {}),
        ("sys_task", {"action": "bad"}),
        ("sys_task", {"action": "create"}),
        ("sys_task", {"action": "create", "title": "  "}),
        ("sys_task", {"action": "create", "title": "x", "project": "p1", "group": {"id": "p1"}}),
        ("sys_task", {"action": "create", "title": "x", "keywords": {"bug": False}}),
        ("sys_task", {"action": "create", "title": "x", "owner": "someone"}),
        ("sys_task", {"action": "get"}),
        ("sys_task", {"action": "get", "ref": "session:11111111-1111-1111-1111-111111111111"}),
        ("sys_task", {"action": "list", "limit": True}),
        ("sys_task", {"action": "list", "limit": 0}),
        ("sys_task", {"action": "update", "ref": "ext/1", "title": "Cannot edit external"}),
        (
            "sys_task",
            {
                "action": "update",
                "ref": "session:11111111-1111-1111-1111-111111111111",
                "title": "Cannot edit session",
            },
        ),
        ("sys_task", {"action": "update", "ref": "native/n-1"}),
        ("sys_task", {"action": "update", "ref": "native/n-1", "title": None}),
        ("sys_task", {"action": "comment", "ref": "ext/1", "text": "Nope"}),
        (
            "sys_task",
            {
                "action": "comment",
                "ref": "session:11111111-1111-1111-1111-111111111111",
                "text": "Nope",
            },
        ),
        ("sys_task", {"action": "comment", "ref": "native/n-1", "text": "   "}),
        ("sys_task", {"action": "close", "ref": "native/n-1"}),
        (
            "sys_task",
            {
                "action": "close",
                "ref": "session:11111111-1111-1111-1111-111111111111",
                "disposition": "done",
            },
        ),
        ("sys_task", {"action": "close", "ref": "native/n-1", "disposition": "invalid"}),
        ("sys_task", {"action": "reopen", "ref": "ext/1"}),
        (
            "sys_task",
            {"action": "reopen", "ref": "session:11111111-1111-1111-1111-111111111111"},
        ),
        ("sys_attention", {}),
        ("sys_attention", {"action": "bad"}),
        ("sys_attention", {"action": "star", "ref": "native/n-1", "star": 1}),
        ("sys_attention", {"action": "star", "ref": "native/n-1", "star": True, "reason": "ok"}),
        ("sys_attention", {"action": "star", "ref": "native/n-1", "star": 2, "reason": "ok"}),
        ("sys_attention", {"action": "star", "ref": "native/n-1", "star": 1, "reason": "  "}),
        ("sys_attention", {"action": "watch", "ref": "native/n-1", "watch": "yes"}),
        ("sys_attention", {"action": "expect", "ref": "native/n-1", "expected_by": True}),
        ("sys_attention", {"action": "expect", "ref": "native/n-1", "expected_by": -1}),
        ("sys_attention", {"action": "snooze", "ref": "native/n-1"}),
        ("sys_attention", {"action": "pin", "ref": "native/n-1"}),
        ("sys_attention", {"action": "check", "ref": "native/n-1", "op": "add"}),
        (
            "sys_attention",
            {"action": "check", "ref": "native/n-1", "op": "add", "text": "x", "line": "l1"},
        ),
        ("sys_attention", {"action": "check", "ref": "native/n-1", "op": "tick"}),
        (
            "sys_attention",
            {
                "action": "check",
                "ref": "native/n-1",
                "op": "remove",
                "line": "l1",
                "evidence": "x",
            },
        ),
        ("sys_attention", {"action": "list", "ref": "native/n-1", "filter": "starred"}),
        (
            "sys_attention",
            {"action": "settings_update", "scope": "personal", "settings": {"window_minutes": 15}},
        ),
        (
            "sys_attention",
            {
                "action": "settings_update",
                "scope": "personal",
                "project": "p1",
                "settings": {"window_minutes": 15},
                "reason": "why",
            },
        ),
        (
            "sys_attention",
            {
                "action": "settings_update",
                "scope": "project",
                "settings": {"close_gate": "block"},
                "reason": "why",
            },
        ),
        (
            "sys_attention",
            {
                "action": "settings_update",
                "scope": "project",
                "project": "p1",
                "settings": {"coordinator_session_id": "s1"},
                "reason": "why",
            },
        ),
        ("sys_attention", {"action": "coordinator_claim"}),
        ("sys_attention", {"action": "coordinator_release", "project": "p1", "ref": "native/n-1"}),
    ],
)
async def test_invalid_arguments_never_reach_server(
    tool_name: str, arguments: dict[str, Any]
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"invalid {tool_name} arguments reached server: {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name=tool_name,
                arguments=json.dumps(arguments),
                server_client=client,
                conversation_id="caller",
                agent_spec=AgentSpec(spec_version=1),
            )
        )
    assert "error" in result


async def test_task_list_filters_and_staging_partial_fallback() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/me/tasks/sources":
            return httpx.Response(
                200,
                json={
                    "sources": [
                        {"id": "native", "snapshot": {"phase": "legacy"}},
                        {"id": "feed-a", "snapshot": {"phase": "published"}},
                        {"id": "feed-staging", "snapshot": {"phase": "staging"}},
                    ]
                },
            )
        if request.url.path == "/v1/me/tasks":
            return httpx.Response(
                200,
                json={
                    "entries": [
                        {
                            "uid": "n-1",
                            "title": "Build agent tools",
                            "description": "Wire runner dispatch",
                            "keywords": {"backend": True},
                            "omnigent.ai:source": "native",
                            "omnigent.ai:owner": "session:root-1",
                        },
                        {
                            "uid": "ext-2",
                            "title": "Other task",
                            "keywords": {"ui": True},
                            "omnigent.ai:source": "feed-a",
                            "omnigent.ai:owner": "user",
                        },
                    ]
                },
            )
        raise AssertionError(f"unexpected path: {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        filtered = json.loads(
            await execute_tool(
                tool_name="sys_task",
                arguments=json.dumps(
                    {
                        "action": "list",
                        "project": "proj-1",
                        "state": "open",
                        "label": "backend",
                        "owner": "session:root-1",
                        "text": "runner",
                    }
                ),
                server_client=client,
                conversation_id="root-1",
                agent_spec=AgentSpec(spec_version=1),
            )
        )
        assert [item["uid"] for item in filtered["items"]] == ["n-1"]
        assert filtered["partial"] == ["feed-staging"]
        assert filtered["truncated"] is False
        assert requests[-1].url.params["group"] == "proj-1"
        assert requests[-1].url.params["state"] == "open"

        # Explicitly querying a staging source returns partial without failing.
        staging_only = json.loads(
            await execute_tool(
                tool_name="sys_task",
                arguments=json.dumps({"action": "list", "source": "feed-staging"}),
                server_client=client,
                conversation_id="root-1",
                agent_spec=AgentSpec(spec_version=1),
            )
        )
        assert staging_only == {"items": [], "partial": ["feed-staging"], "truncated": False}


async def test_task_get_slash_uid_propagates_ambiguous_ref_conflict() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/me/tasks/item":
            return httpx.Response(404, json={"code": "not_found", "message": "Item not found"})
        if request.url.path == "/v1/me/tasks/attention/item":
            assert request.url.params["ref"] == "team/item-1"
            return httpx.Response(
                409,
                json={
                    "code": "ambiguous_ref",
                    "field": "ref",
                    "message": "Reference matches multiple sources; qualify as <source>/<uid>",
                },
            )
        raise AssertionError(f"unexpected path: {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_task",
                arguments=json.dumps({"action": "get", "ref": "team/item-1"}),
                server_client=client,
                conversation_id="root-1",
                agent_spec=AgentSpec(spec_version=1),
            )
        )
    assert result["status_code"] == 409
    assert result["error"]["code"] == "ambiguous_ref"


async def test_task_and_attention_end_to_end_with_root_and_child_sessions(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'board.db'}"
    agents = SqlAlchemyAgentStore(uri)
    agent_id = "e" * 32
    agents.create(agent_id, "example-agent", f"{agent_id}/{'0' * 64}")
    conversations = SqlAlchemyConversationStore(uri)
    inbox = SqlAlchemyInboxItemStore(uri)
    projects = SqlAlchemyProjectStore(uri)
    prefs = SqlAlchemyUserPreferencesStore(uri)
    project_id = "a" * 32
    projects.create(project_id, "Alpha", None, {"orchestration": {"child_cap": 3}})

    app = create_app(
        agent_store=agents,
        file_store=SqlAlchemyFileStore(uri),
        conversation_store=conversations,
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        agent_cache=SimpleNamespace(  # type: ignore[arg-type]
            get_or_extract=lambda *_args, **_kwargs: SimpleNamespace(
                spec=AgentSpec(spec_version=1)
            )
        ),
        inbox_item_store=inbox,
        project_store=projects,
        user_preferences_store=prefs,
        runner_tunnel_tokens={_TOKEN},
    )
    runner_id = token_bound_runner_id(_TOKEN)
    root = conversations.create_conversation(
        agent_id=agent_id, runner_id=runner_id, project_id=project_id
    )
    other_root = conversations.create_conversation(
        agent_id=agent_id, runner_id=runner_id, project_id=project_id
    )
    child = conversations.create_conversation(
        parent_conversation_id=root.id,
        agent_id=agent_id,
        runner_id=runner_id,
        project_id=project_id,
    )

    # Seed one committed external source (with a slash UID) and one staging snapshot source.
    board = app.state.task_board_store
    board.write(
        "local",
        "ext",
        parse_report(
            json.dumps(
                {
                    "@type": "Group",
                    "uid": "ext-group",
                    "updated": _STAMP,
                    "entries": [
                        {
                            "@type": "Task",
                            "uid": "repo/item-7",
                            "title": "External mirrored ticket",
                            "updated": _STAMP,
                            "keywords": {"mirror": True},
                            "omnigent.ai:group": {"id": project_id, "name": "Alpha"},
                        }
                    ],
                }
            ).encode(),
            "application/jscalendar+json",
            board.limits,
        ),
        _NOW,
    )
    stg_task = {"@type": "Task", "uid": "stg-1", "title": "Staging", "updated": _STAMP}
    stg_meta = {
        "@type": "Group",
        "uid": "stg-group",
        "updated": _STAMP,
        "sequence": 1,
        "omnigent.ai:sourceDisplay": {"version": 1, "asOf": _STAMP, "timeZone": "UTC"},
    }
    stg_header = {
        "id": "snap-1",
        "baseId": None,
        "chunkCount": 1,
        "expectedTaskCount": 1,
        "contentHash": digest({"group": stg_meta, "tasks": [stg_task], "removedUids": []}),
        "coverageFrom": "2025-11-12",
        "coverageTo": "2026-11-13",
    }
    board.write(
        "local",
        "staging-src",
        parse_report(
            json.dumps(
                {
                    **stg_meta,
                    "entries": [],
                    "omnigent.ai:sourceDisplay": {
                        **stg_meta["omnigent.ai:sourceDisplay"],
                        "snapshot": {**stg_header, "operation": "begin"},
                    },
                }
            ).encode(),
            "application/jscalendar+json",
            board.limits,
        ),
        _NOW,
    )

    spec = AgentSpec(spec_version=1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN},
    ) as client:

        async def call(tool: str, payload: dict[str, Any], session_id: str) -> dict[str, Any]:
            return json.loads(
                await execute_tool(
                    tool_name=tool,
                    arguments=json.dumps(payload),
                    server_client=client,
                    conversation_id=session_id,
                    agent_spec=spec,
                )
            )

        # Root creates a native task, updates it, comments, and adds a checklist line.
        created = await call(
            "sys_task",
            {
                "action": "create",
                "title": "Implement tools",
                "project": project_id,
                "keywords": {"slice-b": True},
                "owner": f"session:{child.id}",
            },
            root.id,
        )
        uid = created["uid"]
        ref = f"native/{uid}"
        assert created["omnigent.ai:group"] == {"id": project_id, "name": "Alpha"}
        assert created["omnigent.ai:owner"] == f"session:{child.id}"

        # Child reads native and external tasks (slash UID fallback) and lists with partial.
        fetched = await call("sys_task", {"action": "get", "ref": ref}, child.id)
        assert fetched["title"] == "Implement tools"
        fetched_ext = await call("sys_task", {"action": "get", "ref": "repo/item-7"}, child.id)
        assert fetched_ext["omnigent.ai:source"] == "ext"
        assert fetched_ext["uid"] == "repo/item-7"

        listed = await call(
            "sys_task",
            {"action": "list", "project": project_id, "state": "open"},
            child.id,
        )
        assert {item["uid"] for item in listed["items"]} == {uid, "repo/item-7"}
        assert listed["partial"] == ["staging-src"]

        # Child can update, comment, manage attention & checklists on tasks.
        updated = await call(
            "sys_task",
            {
                "action": "update",
                "ref": ref,
                "progress": "in-process",
                "expected_sequence": 0,
            },
            child.id,
        )
        assert updated["progress"] == "in-process"
        assert updated["sequence"] == 1
        commented = await call(
            "sys_task", {"action": "comment", "ref": ref, "text": "Implemented"}, child.id
        )
        assert commented["omnigent.ai:history"][-1]["actor"] == f"session:{child.id}"

        added = await call(
            "sys_attention",
            {"action": "check", "ref": ref, "op": "add", "text": "Verify gates"},
            child.id,
        )
        line_id = added["checklist"][0]["id"]

        # Close gate (remind): refused without reason, succeeds with reason, reopen works.
        refused_close = await call(
            "sys_task", {"action": "close", "ref": ref, "disposition": "done"}, child.id
        )
        assert refused_close["status_code"] == 409
        assert refused_close["error"]["code"] == "checklist_incomplete"

        ticked = await call(
            "sys_attention",
            {
                "action": "check",
                "ref": ref,
                "op": "tick",
                "line": line_id,
                "evidence": "pytest green",
            },
            child.id,
        )
        assert ticked["checklist"][0]["done"] is True
        assert ticked["checklist"][0]["evidence"] == "pytest green"

        closed = await call(
            "sys_task", {"action": "close", "ref": ref, "disposition": "done"}, child.id
        )
        assert closed["progress"] == "completed"
        reopened = await call("sys_task", {"action": "reopen", "ref": ref}, child.id)
        assert reopened["progress"] == "in-process"

        # Attention annotations (star, watch, expect, snooze, pin, list).
        starred = await call(
            "sys_attention",
            {"action": "star", "ref": ref, "star": 1, "reason": "Priority slice"},
            child.id,
        )
        assert starred["star"] == 1
        watched = await call(
            "sys_attention", {"action": "watch", "ref": ref, "watch": True}, child.id
        )
        assert watched["watch"] is True
        expected = await call(
            "sys_attention",
            {"action": "expect", "ref": ref, "expected_by": 1800000000},
            child.id,
        )
        assert expected["expected_by"] == 1800000000
        snoozed = await call(
            "sys_attention",
            {
                "action": "snooze",
                "ref": ref,
                "snooze_until": 1800003600,
                "snooze_on_activity": True,
            },
            child.id,
        )
        assert snoozed["snooze_on_activity"] is True
        pinned = await call(
            "sys_attention",
            {"action": "pin", "ref": ref, "pinned_note": "Merge A head first"},
            child.id,
        )
        assert pinned["pinned_note"] == "Merge A head first"

        att_item = await call("sys_attention", {"action": "list", "ref": ref}, child.id)
        assert att_item["pinned_note"] == "Merge A head first"
        assert any(ev["kind"] == "star" for ev in att_item["events"])
        att_starred = await call(
            "sys_attention",
            {"action": "list", "filter": "starred", "project": project_id},
            child.id,
        )
        assert [row["ref"] for row in att_starred["items"]] == [ref]
        assert att_starred["partial"] == ["staging-src"]

        # Child can READ settings & coordinator, but is REFUSED (403) on root-only writes!
        child_settings = await call(
            "sys_attention",
            {"action": "settings_get", "project": project_id, "ref": ref},
            child.id,
        )
        assert child_settings["personal"]["window_minutes"] == 30
        assert child_settings["project"]["close_gate"] == "remind"
        assert child_settings["item"]["star"] == 1
        child_coord = await call(
            "sys_attention", {"action": "coordinator_get", "project": project_id}, child.id
        )
        assert child_coord == {"project": project_id, "coordinator_session_id": None}

        for root_only_payload in (
            {
                "action": "settings_update",
                "scope": "personal",
                "settings": {"window_minutes": 15},
                "reason": "Child attempt",
            },
            {
                "action": "settings_update",
                "scope": "project",
                "project": project_id,
                "settings": {"close_gate": "block"},
                "reason": "Child attempt",
            },
            {"action": "coordinator_claim", "project": project_id},
            {"action": "coordinator_release", "project": project_id},
        ):
            refused = await call("sys_attention", root_only_payload, child.id)
            assert refused["status_code"] == 403, (root_only_payload, refused)

        # Root succeeds on personal & project settings_update, coordinator claim & release.
        pers_updated = await call(
            "sys_attention",
            {
                "action": "settings_update",
                "scope": "personal",
                "settings": {"window_minutes": 20},
                "reason": "Faster batching",
            },
            root.id,
        )
        assert pers_updated["scope"] == "personal"
        assert pers_updated["attention"]["window_minutes"] == 20

        proj_updated = await call(
            "sys_attention",
            {
                "action": "settings_update",
                "scope": "project",
                "project": project_id,
                "settings": {"close_gate": "block"},
                "reason": "Enforce checklists",
            },
            root.id,
        )
        assert proj_updated["scope"] == "project"
        assert proj_updated["attention"]["close_gate"] == "block"

        claimed = await call(
            "sys_attention", {"action": "coordinator_claim", "project": project_id}, root.id
        )
        assert claimed["coordinator_session_id"] == root.id
        got_coord = await call(
            "sys_attention", {"action": "coordinator_get", "project": project_id}, child.id
        )
        assert got_coord == {"project": project_id, "coordinator_session_id": root.id}

        # Another root cannot release someone else's coordinator claim.
        other_release = await call(
            "sys_attention",
            {"action": "coordinator_release", "project": project_id},
            other_root.id,
        )
        assert other_release["status_code"] == 403

        released = await call(
            "sys_attention", {"action": "coordinator_release", "project": project_id}, root.id
        )
        assert released["coordinator_session_id"] is None

        # Verify server wrote system Inbox notices for root settings & coordinator updates.
        notices = (await client.get("/v1/inbox/items")).json()["data"]
        assert len(notices) == 4
        assert all(notice["origin"] == "system" for notice in notices)


def test_sys_task_schema_documents_key_and_series_20_column_limit() -> None:
    from omnigent.tools.builtins.task_board import SysTaskTool

    props = SysTaskTool().get_schema()["function"]["parameters"]["properties"]
    assert "native/<uid>" in props["ref"]["description"]
    assert "key" in props
    assert "series" in props
    assert "20" in props["key"]["description"]
    assert "20" in props["series"]["description"]


async def test_sys_task_key_series_and_too_wide_422(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'board-width.db'}"
    agents = SqlAlchemyAgentStore(uri)
    agent_id = "f" * 32
    agents.create(agent_id, "example-agent", f"{agent_id}/{'0' * 64}")
    conversations = SqlAlchemyConversationStore(uri)
    projects = SqlAlchemyProjectStore(uri)
    prefs = SqlAlchemyUserPreferencesStore(uri)
    project_id = "b" * 32
    projects.create(project_id, "Beta", None)

    app = create_app(
        agent_store=agents,
        file_store=SqlAlchemyFileStore(uri),
        conversation_store=conversations,
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        agent_cache=SimpleNamespace(  # type: ignore[arg-type]
            get_or_extract=lambda *_args, **_kwargs: SimpleNamespace(
                spec=AgentSpec(spec_version=1)
            )
        ),
        inbox_item_store=SqlAlchemyInboxItemStore(uri),
        project_store=projects,
        user_preferences_store=prefs,
        runner_tunnel_tokens={_TOKEN},
    )
    runner_id = token_bound_runner_id(_TOKEN)
    root = conversations.create_conversation(
        agent_id=agent_id, runner_id=runner_id, project_id=project_id
    )
    spec = AgentSpec(spec_version=1)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN},
    ) as client:

        async def call(payload: dict[str, Any]) -> dict[str, Any]:
            return json.loads(
                await execute_tool(
                    tool_name="sys_task",
                    arguments=json.dumps(payload),
                    server_client=client,
                    conversation_id=root.id,
                    agent_spec=spec,
                )
            )

        # Valid create with key + series + project succeeds.
        created = await call(
            {
                "action": "create",
                "title": "Build width checks",
                "project": project_id,
                "key": "WEB-12",
                "series": "网站改版",
            }
        )
        assert created["omnigent.ai:key"] == "WEB-12"
        assert created["omnigent.ai:project"] == project_id
        assert created["omnigent.ai:group"]["name"] == "网站改版"
        ref = f"native/{created['uid']}"

        # 21-column ASCII key returns 422 too_wide naming the field.
        wide_ascii = await call(
            {
                "action": "create",
                "title": "Overwide ASCII key",
                "project": project_id,
                "key": "a" * 21,
            }
        )
        assert wide_ascii["status_code"] == 422
        assert wide_ascii["error"]["code"] == "too_wide"
        assert wide_ascii["error"]["path"] == "omnigent.ai:key"
        assert "21 display columns" in wide_ascii["error"]["reason"]

        # 22-column CJK series returns 422 too_wide naming the field.
        wide_series = await call(
            {
                "action": "create",
                "title": "Overwide CJK series",
                "project": project_id,
                "series": "任务看板重设计第四步骤",
            }
        )
        assert wide_series["status_code"] == 422
        assert wide_series["error"]["code"] == "too_wide"
        assert wide_series["error"]["path"] == "omnigent.ai:group.name"

        # Update key + series, and clear key with null.
        updated = await call(
            {"action": "update", "ref": ref, "key": "发布-3", "series": "首页改版"}
        )
        assert updated["omnigent.ai:key"] == "发布-3"
        assert updated["omnigent.ai:group"]["name"] == "首页改版"
        cleared = await call({"action": "update", "ref": ref, "key": None})
        assert "omnigent.ai:key" not in cleared

        # Update with overwide key returns 422 too_wide.
        wide_update = await call({"action": "update", "ref": ref, "key": "🚀" * 11})
        assert wide_update["status_code"] == 422
        assert wide_update["error"]["code"] == "too_wide"
        assert wide_update["error"]["path"] == "omnigent.ai:key"
