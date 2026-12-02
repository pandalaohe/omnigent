"""Standing approvals at persistence, init, tool and authenticated HTTP boundaries."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async
from tests.server.helpers import create_test_agent


@pytest.fixture
def passes(db_uri):
    from omnigent.server.standing_approval import StandingApprovalService

    store = SqlAlchemyConversationStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    return StandingApprovalService(store, prefs_store=prefs)


def test_defaults_empty_snapshot_malformed_and_fork(passes, caplog):
    from omnigent.server.standing_approval import STANDING_APPROVAL_LABEL_KEY

    root = passes.store.create_conversation()
    assert passes.line(root) == ""
    empty = passes.store.get_conversation(root.id).labels[STANDING_APPROVAL_LABEL_KEY]
    passes.prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "session_collab",
        {"standingApprovalDefault": ["install", "merge", "release"]},
    )
    assert passes.line(root) == ""
    assert passes.store.get_conversation(root.id).labels[STANDING_APPROVAL_LABEL_KEY] == empty
    fresh = passes.store.create_conversation()
    assert passes.resolve(fresh)["kinds"] == ["install", "merge", "release"]
    passes.change(fresh, "revoke", ["install"], "user-item")
    assert "install" not in passes.resolve(fresh)["kinds"]
    assert f"{STANDING_APPROVAL_LABEL_KEY}.0" in passes.store.get_conversation(fresh.id).labels
    fork = passes.store.fork_conversation(fresh.id)
    assert not any(key.startswith(STANDING_APPROVAL_LABEL_KEY) for key in fork.labels)
    assert passes.resolve(fork)["kinds"] == ["install", "merge", "release"]
    passes.store.set_labels(root.id, {STANDING_APPROVAL_LABEL_KEY: "not json"})
    assert passes.line(root) == ""
    assert "Invalid standing approval" in caplog.text


@pytest.mark.parametrize("config_key", ["standing_pass", "standing_approval"])
def test_project_removal_exceptions_and_no_later_default_changes(passes, db_uri, config_key):
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    passes.prefs_store.patch_namespace(
        RESERVED_USER_LOCAL, "session_collab", {"standingApprovalDefault": ["install", "merge"]}
    )
    passes.project_store = SqlAlchemyProjectStore(db_uri)
    project = passes.project_store.create(
        "a" * 32,
        "project",
        None,
        {
            "orchestration": {
                config_key: {
                    "remove": ["install"],
                    "exceptions": ["production release", 'custom\nline "push"'],
                }
            }
        },
    )
    root = passes.store.create_conversation(project_id=project.id)
    assert passes.resolve(root)["kinds"] == ["merge"]
    line = passes.line(root)
    assert '"production release"' in line
    assert '"custom line \\"push\\""' in line
    assert "\n" not in line
    passes.prefs_store.patch_namespace(
        RESERVED_USER_LOCAL, "session_collab", {"standingApprovalDefault": ["release"]}
    )
    assert passes.resolve(root)["kinds"] == ["merge"]


@pytest.mark.parametrize("config_key", ["standing_pass", "standing_approval"])
@pytest.mark.parametrize("invalid", [None, False, [], "invalid"])
def test_malformed_project_approval_disables_defaults(passes, db_uri, config_key, invalid):
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    passes.prefs_store.patch_namespace(
        RESERVED_USER_LOCAL, "session_collab", {"standingApprovalDefault": ["install"]}
    )
    passes.project_store = SqlAlchemyProjectStore(db_uri)
    project = passes.project_store.create(
        "b" * 32, "Project", None, {"orchestration": {config_key: invalid}}
    )
    root = passes.store.create_conversation(project_id=project.id)
    assert passes.resolve(root)["kinds"] == []
    assert passes.resolve(root)["exceptions"] == []


def test_cas_retries_preserve_concurrent_revokes(passes, monkeypatch):
    from omnigent.server.standing_approval import StandingApprovalConflict

    root = passes.store.create_conversation()
    passes.resolve(root)
    passes.change(root, "grant", ["install", "merge"], "approval:test")
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda kind: passes.change(root, "revoke", [kind], kind), ["install", "merge"]
            )
        )
    assert len(outcomes) == 2
    record = passes.resolve(root)
    assert record["kinds"] == []
    assert [event["op"] for event in record["events"]].count("revoke") == 2
    assert "Revoked: install, merge" in passes.line(root)
    attempts = []

    def conflict(*args):
        attempts.append(args)
        return {}

    monkeypatch.setattr(passes.store, "mutate_label_group", conflict)
    with pytest.raises(StandingApprovalConflict, match="all 5"):
        passes.change(root, "revoke", ["release"], "retry")
    assert len(attempts) == 5


@pytest.mark.parametrize("prefix", ["omnigent.standing_pass", "omnigent.standing_approval"])
@pytest.mark.parametrize("chunked", [False, True])
def test_saved_labels_read_both_names_and_mutate_in_rollback_format(passes, prefix, chunked):
    root = passes.store.create_conversation()
    record = {"kinds": ["install"], "exceptions": [], "since": 1, "events": []}
    encoded = json.dumps(record)
    labels = (
        {prefix: '{"chunks":2}', f"{prefix}.0": encoded[:40], f"{prefix}.1": encoded[40:]}
        if chunked
        else {prefix: encoded}
    )
    passes.store.set_labels(root.id, {**labels, "omnigent.standing_note": "keep"})
    assert passes.resolve(root) == record
    fork = passes.store.fork_conversation(root.id)
    assert not any(key.startswith(prefix) for key in fork.labels)
    assert fork.labels["omnigent.standing_note"] == "keep"
    passes.change(root, "revoke", ["install"], "user-revoke")
    stored = passes.store.get_conversation(root.id).labels
    assert stored["omnigent.standing_note"] == "keep"
    assert not any(key.startswith("omnigent.standing_approval") for key in stored)
    head = json.loads(stored["omnigent.standing_pass"])
    old_image_record = json.loads(
        "".join(stored[f"omnigent.standing_pass.{i}"] for i in range(head["chunks"]))
    )
    assert old_image_record["kinds"] == []
    assert old_image_record["events"][-1]["op"] == "revoke"


async def test_legacy_http_route_logs_each_use_and_returns_new_text(client, caplog):
    agent = await create_test_agent(client)
    url = f"/v1/sessions/{agent['_session_id']}"
    with caplog.at_level("INFO"):
        read = await client.get(url + "/standing-pass")
        assert read.status_code == 200, read.text
        assert caplog.messages.count("legacy name used: /standing-pass") == 1
        changed = await client.post(
            url + "/standing-pass", json={"op": "revoke", "kinds": ["install"]}
        )
        assert changed.status_code == 200, changed.text
        assert caplog.messages.count("legacy name used: /standing-pass") == 2
        current = await client.get(url + "/standing-approval")
        assert current.status_code == 200, current.text
        assert "Standing approval (this parent session" in current.json()["line"]
        assert caplog.messages.count("legacy name used: /standing-pass") == 2


def test_saved_legacy_policy_handler_import_remains_guarded(caplog):
    from importlib import import_module

    handler = import_module("omnigent.policies.builtins.safety").ask_on_standing_pass_grant
    with caplog.at_level("INFO"):
        result = handler(
            {
                "type": "tool_call",
                "target": "sys_standing_approval",
                "data": {"arguments": {"op": "grant", "kinds": ["custom-kind"]}},
            }
        )
    assert result["result"] == "ASK"
    assert "custom-kind" in result["reason"]
    assert caplog.messages.count("legacy name used: ask_on_standing_pass_grant") == 1


async def test_empty_instructions_still_inject_parent_and_child(passes, monkeypatch):
    from omnigent.server.instruction_layers import session_instructions_text
    from omnigent.server.standing_approval import STANDING_APPROVAL_LABEL_KEY

    passes.prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "session_collab",
        {"standingApprovalDefault": ["install", "merge", "release"]},
    )
    root = passes.store.create_conversation()
    child = passes.store.create_conversation(parent_conversation_id=root.id, kind="sub_agent")
    monkeypatch.setattr(
        "omnigent.server.instruction_layers.get_global_instructions_store", lambda: None
    )
    parent_text = await session_instructions_text(root, standing_approval_resolver=passes.line)
    child_text = await session_instructions_text(child, standing_approval_resolver=passes.line)
    assert parent_text == child_text
    assert parent_text.startswith("Standing approval (this parent session, since ")
    assert '"install", "merge", "release"' in parent_text
    assert STANDING_APPROVAL_LABEL_KEY not in passes.store.get_conversation(child.id).labels


async def test_change_notice_only_running_descendants(passes):
    root = passes.store.create_conversation()
    children = [passes.store.create_conversation(parent_conversation_id=root.id) for _ in range(3)]
    for child, state in zip(children, ["running", "idle", "running"], strict=True):
        passes.store.set_session_live_status(child.id, state)
    passes.store.update_conversation(children[2].id, archived=True)
    record = passes.change(root, "revoke", ["install"], "user-message")
    post = AsyncMock()
    outcomes = await passes.steer(root.id, record, post)
    assert outcomes == {
        children[0].id: "steered",
        children[1].id: "skipped_not_running",
        children[2].id: "skipped_not_running",
    }
    post.assert_awaited_once()
    assert "[System: standing approval changed: revoke" in post.await_args.args[1]


@pytest.mark.parametrize("tool_name", ["sys_standing_approval", "sys_standing_pass"])
async def test_http_child_guard_reserved_labels_and_tool_transport(
    app, client, db_uri, caplog, tool_name
):
    from omnigent.runner.tool_dispatch import _NATIVE_RELAY_BUILTIN_TOOLS, execute_tool
    from omnigent.spec import AgentSpec
    from omnigent.tools.manager import ToolManager

    agent = await create_test_agent(client)
    root_id = agent["_session_id"]
    created = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "parent_session_id": root_id}
    )
    assert created.status_code == 201, created.text
    child_id = created.json()["id"]
    for op in ["revoke", "grant"]:
        response = await client.post(
            f"/v1/sessions/{child_id}/standing-approval", json={"op": op, "kinds": ["install"]}
        )
        assert response.status_code == 403
    for method, path, payload in [
        ("patch", f"/v1/sessions/{root_id}", {"labels": {"omnigent.standing_approval": "{}"}}),
        (
            "post",
            "/v1/sessions",
            {"agent_id": agent["id"], "labels": {"omnigent.standing_approval": "{}"}},
        ),
    ]:
        response = await getattr(client, method)(path, json=payload)
        assert response.status_code == 400, response.text
    manager = ToolManager(AgentSpec(spec_version=1, spawn=False))
    try:
        advertised = {schema["function"]["name"] for schema in manager.get_tool_schemas()}
        assert "sys_standing_approval" in advertised & _NATIVE_RELAY_BUILTIN_TOOLS
        assert "sys_standing_pass" not in advertised
    finally:
        manager.shutdown()
    with caplog.at_level("INFO"):
        result = json.loads(
            await execute_tool(
                tool_name=tool_name,
                arguments='{"op":"read"}',
                conversation_id=child_id,
                server_client=client,
                agent_spec=AgentSpec(spec_version=1),
            )
        )
    assert result["root_id"] == root_id
    assert result["record"]["kinds"] == []
    assert caplog.messages.count("legacy name used: sys_standing_pass") == (
        tool_name == "sys_standing_pass"
    )


@pytest.mark.parametrize("action,expected", [("accept", ["install"]), ("decline", [])])
async def test_grant_accept_deny_binds_source_to_real_card(client, action, expected):
    from omnigent.server._elicitation_registry import _harness_elicitation_registry

    agent = await create_test_agent(client)
    root_id = agent["_session_id"]
    task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{root_id}/standing-approval",
            json={"op": "grant", "kinds": ["install"], "source": "forged-user-source"},
        )
    )
    await poll_until_async(lambda: bool(_harness_elicitation_registry), timeout_s=5)
    card_id = next(iter(_harness_elicitation_registry))
    response = await client.post(
        f"/v1/sessions/{root_id}/events",
        json={"type": "approval", "data": {"elicitation_id": card_id, "action": action}},
    )
    assert response.status_code == 202, response.text
    result = await asyncio.wait_for(task, 5)
    assert result.status_code == (200 if action == "accept" else 403), result.text
    record = (await client.get(f"/v1/sessions/{root_id}/standing-approval")).json()["record"]
    assert record["kinds"] == expected
    if action == "accept":
        assert record["events"][-1]["source"] == f"approval:{card_id}"


async def test_first_child_message_gets_live_pass(app, client, db_uri, monkeypatch):
    from omnigent.server.routes.sessions import routes_events

    received = []

    def receive(request):
        received.append(json.loads(request.content))
        return httpx.Response(200, json={"queued": True})

    runner = httpx.AsyncClient(base_url="http://runner", transport=httpx.MockTransport(receive))
    monkeypatch.setattr(routes_events, "_get_runner_client", AsyncMock(return_value=runner))
    monkeypatch.setattr(routes_events, "_ensure_runner_relay_ready", AsyncMock())
    agent = await create_test_agent(client)
    root_id = agent["_session_id"]
    service = app.state.standing_approval_service
    root = service.store.get_conversation(root_id)
    service.change(root, "grant", ["install"], "approval:fixture")
    created = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "parent_session_id": root_id}
    )
    child_id = created.json()["id"]
    response = await client.post(
        f"/v1/sessions/{child_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "Do the task"}]},
        },
    )
    await runner.aclose()
    assert response.status_code == 202, response.text
    page = service.store.list_items(child_id, type="message")
    assert page.data
    content = page.data[0].data.content
    assert content[0]["text"].startswith("Standing approval (this parent session")
    assert content[1]["text"] == "Do the task"
    assert received


def test_successor_carries_predecessor_after_child_move(passes, monkeypatch):
    from omnigent.errors import OmnigentError
    from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY, SUCCEEDS_LABEL_KEY

    old = passes.store.create_conversation()
    passes.change(old, "grant", ["install", "merge"], "approval:test")
    passes.change(old, "revoke", ["install"], "user-item")
    successor = passes.store.create_conversation()
    passes.store.set_labels(successor.id, {SUCCEEDS_LABEL_KEY: old.id})
    passes.store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: successor.id})
    monkeypatch.setattr(
        passes.store,
        "get_succession",
        lambda old_id, new_id: SimpleNamespace(old_id=old_id, new_id=new_id),
    )
    moved_child = passes.store.create_conversation(parent_conversation_id=successor.id)
    assert passes.resolve(moved_child)["kinds"] == ["merge"]
    events = passes.resolve(successor)["events"]
    assert events[-1]["op"] == "carry"
    assert events[-1]["source"] == old.id
    assert events[-2]["op"] == "revoke"
    with pytest.raises(OmnigentError, match="read-only"):
        passes.change(old, "grant", ["install"], "approval:late")


@pytest.mark.parametrize("tool_name", ["sys_standing_approval", "sys_standing_pass"])
async def test_policy_requires_exact_grant_and_skips_reads_and_revokes(passes, tool_name):
    from omnigent.policies.types import EvaluationContext
    from omnigent.runtime.policies.builder import any_policies_apply, build_policy_engine
    from omnigent.spec import AgentSpec
    from omnigent.spec.types import Phase, PolicyAction

    root = passes.store.create_conversation()
    spec = AgentSpec(spec_version=1)
    assert any_policies_apply(
        spec=spec,
        conversation_id=root.id,
        default_policies=None,
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name=tool_name,
    )
    engine = build_policy_engine(
        spec=spec, conversation_id=root.id, conversation_store=passes.store
    )
    for op in ["read", "revoke", "grant"]:
        result = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name=tool_name,
                content={
                    "name": tool_name,
                    "arguments": {"op": op, "kinds": ["custom-kind"]},
                },
            )
        )
        assert result.action == (PolicyAction.ASK if op == "grant" else PolicyAction.ALLOW)
        if op == "grant":
            assert "custom-kind" in result.reason


@pytest.mark.parametrize("tool_name", ["sys_standing_approval", "sys_standing_pass"])
async def test_policy_approval_crosses_runner_hop_without_second_card(
    app, client, db_uri, tool_name
):
    from omnigent.runner.tool_dispatch import execute_tool
    from omnigent.server._elicitation_registry import _harness_elicitation_registry
    from omnigent.server.routes._sessions.orchestration import (
        _evaluate_independent_tool_call_policy,
    )
    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore

    agent = await create_test_agent(client)
    service = app.state.standing_approval_service
    conv = service.store.get_conversation(agent["_session_id"])
    args = {"op": "grant", "kinds": ["install"]}
    task = asyncio.create_task(
        _evaluate_independent_tool_call_policy(
            conv.id,
            conv,
            SessionEventInput(
                type="function_call",
                data={"name": tool_name, "arguments": json.dumps(args)},
            ),
            service.store,
            SqlAlchemyAgentStore(db_uri),
            None,
            blocking=True,
        )
    )
    await poll_until_async(lambda: bool(_harness_elicitation_registry), timeout_s=5)
    card_id = next(iter(_harness_elicitation_registry))
    response = await client.post(
        f"/v1/sessions/{conv.id}/events",
        json={"type": "approval", "data": {"elicitation_id": card_id, "action": "accept"}},
    )
    assert response.status_code == 202
    assert await asyncio.wait_for(task, 5) is None
    result = await asyncio.wait_for(
        execute_tool(
            tool_name=tool_name,
            arguments=json.dumps(args),
            conversation_id=conv.id,
            server_client=client,
        ),
        2,
    )
    record = json.loads(result)["record"]
    assert record["kinds"] == ["install"]
    assert record["events"][-1]["source"] == f"approval:{card_id}"
    assert not _harness_elicitation_registry


async def test_standing_approval_http_route_accepts_240_chars_and_rejects_241(app, client):
    agent = await create_test_agent(client)
    conv_id = agent["_session_id"]
    kind_240 = "k" * 240
    accepted = await client.post(
        f"/v1/sessions/{conv_id}/standing-approval",
        json={"op": "revoke", "kinds": [kind_240], "source": "user-test"},
    )
    assert accepted.status_code == 200, accepted.text
    assert kind_240 in accepted.json()["record"]["events"][-1]["kinds"]
    rejected = await client.post(
        f"/v1/sessions/{conv_id}/standing-approval",
        json={"op": "revoke", "kinds": ["k" * 241], "source": "user-test"},
    )
    assert rejected.status_code == 422


async def test_initial_items_seed_gets_pass_and_later_messages_do_not(app, client):
    agent = await create_test_agent(client)
    service = app.state.standing_approval_service
    root = service.store.get_conversation(agent["_session_id"])
    service.change(root, "grant", ["install"], "approval:fixture")
    response = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "parent_session_id": root.id,
            "initial_items": [
                {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Initial task"}],
                    },
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    child = service.store.get_conversation(response.json()["id"])
    content = service.store.list_items(child.id, type="message").data[0].data.content
    assert content[0]["text"].startswith("Standing approval (this parent session")
    assert content[1]["text"] == "Initial task"
    from omnigent.server.schemas import SessionEventInput

    later = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Next task"}]},
    )
    assert service.first_message(child, later) == later


@pytest.mark.parametrize(
    ("delivered_flag", "expect_suppressed"),
    [
        (True, True),
        (False, False),
        (None, False),
    ],
)
async def test_first_input_suppressed_only_when_session_startup_confirms_delivery(
    app, client, monkeypatch, delivered_flag, expect_suppressed
):
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import routes_events

    agent = await create_test_agent(client)
    service = app.state.standing_approval_service
    root = service.store.get_conversation(agent["_session_id"])
    service.store.set_runner_id(root.id, "runner-confirmed-test")
    root = service.store.get_conversation(root.id)
    service.change(root, "grant", ["install"], "approval:fixture")

    init_payloads: list[dict] = []
    event_payloads: list[dict] = []

    def handle_runner(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        if request.url.path == "/v1/sessions":
            init_payloads.append(body)
            resp: dict = {
                "id": body.get("session_id"),
                "agent_id": body.get("agent_id"),
                "status": "idle",
            }
            if delivered_flag is not None:
                resp["global_instructions_delivered"] = delivered_flag
            return httpx.Response(201, json=resp)
        if request.url.path.endswith("/events"):
            event_payloads.append(body)
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(200, json={})

    runner = httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(handle_runner)
    )
    monkeypatch.setattr(orchestration, "_get_runner_client", AsyncMock(return_value=runner))
    monkeypatch.setattr(orchestration, "_ensure_runner_relay_ready", AsyncMock())
    monkeypatch.setattr(routes_events, "_get_runner_client", AsyncMock(return_value=runner))
    monkeypatch.setattr(routes_events, "_ensure_runner_relay_ready", AsyncMock())

    try:
        # Path 1: POST /v1/sessions with initial_items
        created_with_init = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "parent_session_id": root.id,
                "runner_id": "runner-confirmed-test",
                "initial_items": [
                    {
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Kickoff task"}],
                        },
                    }
                ],
            },
        )
        assert created_with_init.status_code == 201, created_with_init.text
        from omnigent.runner.session_init_protocol import parse_runner_session_init_envelope

        assert init_payloads
        envelope = parse_runner_session_init_envelope(init_payloads[-1])
        assert envelope is not None
        assert "Standing approval (this parent session" in (
            envelope.snapshot.global_instructions or ""
        )
        child_id_1 = created_with_init.json()["id"]
        content_1 = service.store.list_items(child_id_1, type="message").data[0].data.content
        if expect_suppressed:
            assert content_1 == [{"type": "input_text", "text": "Kickoff task"}]
        else:
            assert content_1[0]["text"].startswith("Standing approval (this parent session")
            assert content_1[1]["text"] == "Kickoff task"

        # Path 2: POST /v1/sessions/{id}/events after session init
        created_empty = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "parent_session_id": root.id,
                "runner_id": "runner-confirmed-test",
            },
        )
        assert created_empty.status_code == 201, created_empty.text
        child_id_2 = created_empty.json()["id"]
        child_conv_2 = service.store.get_conversation(child_id_2)
        await app.state.runner_session_initializer.initialize(
            child_conv_2, runner, timeout=5.0, suppress_recovery_turn=True
        )
        sent = await client.post(
            f"/v1/sessions/{child_id_2}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Second-path task"}],
                },
            },
        )
        assert sent.status_code == 202, sent.text
        content_2 = service.store.list_items(child_id_2, type="message").data[0].data.content
        if expect_suppressed:
            assert content_2 == [{"type": "input_text", "text": "Second-path task"}]
        else:
            assert content_2[0]["text"].startswith("Standing approval (this parent session")
            assert content_2[1]["text"] == "Second-path task"
    finally:
        await runner.aclose()


@pytest.mark.parametrize(
    ("harness", "config_extra", "env_inject", "native_ok", "expected_delivered"),
    [
        ("ag-acp", {}, None, False, True),
        ("ag-acp", {"inject_system_prompt": False}, None, False, False),
        ("ag-acp", {}, "0", False, False),
        ("opencode-native", {}, None, True, True),
        ("opencode-native", {}, None, False, False),
        ("claude-native", {}, None, True, True),
    ],
)
async def test_runner_init_confirms_startup_delivery_per_session_path(
    monkeypatch, harness, config_extra, env_inject, native_ok, expected_delivered
):
    from omnigent.entities import Conversation
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.native.orchestration import _opencode_session_instructions
    from omnigent.runner.session_init_protocol import build_runner_session_init_payload
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    if env_inject is not None:
        monkeypatch.setenv("HARNESS_ACP_INJECT_SYSTEM_PROMPT", env_inject)
    else:
        monkeypatch.delenv("HARNESS_ACP_INJECT_SYSTEM_PROMPT", raising=False)

    class _FakeProcessManager:
        async def get_client(self, *_args, **_kwargs):
            return object()

        async def release(self, *_args, **_kwargs):
            return None

    spec = AgentSpec(
        spec_version=1,
        name="path-check-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": harness, **config_extra}),
    )

    async def resolve_spec(_agent_id: str, _session_id: str | None = None) -> AgentSpec:
        return spec

    monkeypatch.setattr(
        runner_app_mod,
        "_launch_native_terminal",
        AsyncMock(return_value=native_ok),
    )
    server_stub = httpx.AsyncClient(
        base_url="http://server",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"data": []})),
    )
    runner_app = runner_app_mod.create_runner_app(
        process_manager=_FakeProcessManager(),
        spec_resolver=resolve_spec,
        server_client=server_stub,
    )
    conv = Conversation(
        id=f"conv-{harness}-{expected_delivered}",
        created_at=1,
        updated_at=1,
        root_conversation_id="root-1",
        parent_conversation_id="root-1",
        agent_id="agent-1",
        harness_override=harness,
        workspace="/opt/work/project",
    )
    standing_line = 'Standing approval (this parent session, since 2026-12-02): "install".'
    payload = build_runner_session_init_payload(
        conv,
        server_version="0.24.0",
        global_instructions=standing_line,
        suppress_recovery_turn=True,
    )
    if harness == "opencode-native":
        opencode_text = _opencode_session_instructions(spec, global_instructions=standing_line)
        assert opencode_text is not None and standing_line in opencode_text
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
        ) as runner_client:
            resp = await runner_client.post("/v1/sessions", json=payload)
        assert resp.status_code == 201, resp.text
        assert resp.json()["global_instructions_delivered"] is expected_delivered
    finally:
        await server_stub.aclose()


def test_succession_started_before_cas_blocks_late_mutation(passes, monkeypatch):
    from omnigent.errors import OmnigentError
    from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY

    root = passes.store.create_conversation()
    passes.resolve(root)
    original = passes.store.mutate_label_group

    def after_succession(*args):
        passes.store.set_labels(root.id, {SUCCEEDED_BY_LABEL_KEY: "a" * 32})
        return original(*args)

    monkeypatch.setattr(passes.store, "mutate_label_group", after_succession)
    with pytest.raises(OmnigentError, match="read-only"):
        passes.change(root, "grant", ["install"], "approval:late")
    assert passes.resolve(root)["kinds"] == []


@pytest.mark.parametrize("harness", ["pi", "pi-native", "codex-native", "claude-native"])
async def test_prepared_successor_never_resolves_defaults_before_receipt(
    app, client, db_uri, harness, monkeypatch
):
    from omnigent.server.routes.sessions import routes_succession
    from omnigent.stores.conversation_store import ROTATE_REQUESTED_LABEL_KEY
    from tests.server.test_pi_successor import _source

    service = app.state.standing_approval_service
    service.prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    service.prefs_store.patch_namespace(
        RESERVED_USER_LOCAL, "session_collab", {"standingApprovalDefault": ["install"]}
    )
    source_id = (
        _source(service.store, harness=harness)
        if harness in {"pi", "pi-native"}
        else service.store.create_conversation(
            agent_id="a" * 32, runner_id="runner-test", harness_override=harness
        ).id
    )
    source = service.store.get_conversation(source_id)
    service.store.set_labels(source.id, {ROTATE_REQUESTED_LABEL_KEY: "0"})
    service.resolve(source)
    service.change(source, "revoke", ["install"], "user-item")
    created = await client.post(f"/v1/sessions/{source.id}/successor")
    assert created.status_code == 200, created.text
    successor = service.store.get_conversation(created.json()["id"])
    assert service.store.get_succession(source.id, successor.id) is None
    record = service.resolve(successor)
    assert record["kinds"] == []
    assert record["events"][-1]["op"] == "revoke"
    assert "omnigent.standing_approval" not in successor.labels
    # The source can still revoke or grant while terminal transfer is pending.
    service.change(source, "grant", ["merge"], "approval:during-transfer")

    async def park(receipt_id, **_kwargs):
        return service.store.get_succession_by_id(receipt_id)

    monkeypatch.setattr(routes_succession, "advance_succession", park)
    # Requested handover defaults allow_empty to False. Prepared successors
    # must nevertheless get their receipt even without any live children.
    finalised = await client.post(
        f"/v1/sessions/{source.id}/succession", json={"target_session_id": successor.id}
    )
    assert finalised.status_code == 200, finalised.text
    assert finalised.json()["status"] != "noop"
    final = service.resolve(successor)
    assert final["kinds"] == ["merge"]
    assert final["events"][-1]["op"] == "carry"
    assert final["events"][-1]["source"] == source.id


async def test_failed_clear_candidate_stays_archived_and_new_attempt_is_stable(app, client):
    service = app.state.standing_approval_service
    source = service.store.create_conversation(
        agent_id="a" * 32, runner_id="runner-test", harness_override="claude-native"
    )
    first = await client.post(f"/v1/sessions/{source.id}/successor")
    assert first.status_code == 200, first.text
    failed_id = first.json()["id"]
    service.store.update_conversation(failed_id, archived=True)
    service.store.set_runner_id(failed_id, None)
    second = await client.post(f"/v1/sessions/{source.id}/successor")
    assert second.status_code == 200, second.text
    new_id = second.json()["id"]
    assert new_id != failed_id
    assert service.store.get_conversation(failed_id).archived is True
    assert service.store.get_conversation(new_id).archived is False
    retry = await client.post(f"/v1/sessions/{source.id}/successor")
    assert retry.json()["id"] == new_id


async def test_mcp_accept_replay_cannot_restore_revoked_grant(app, client, db_uri):
    from omnigent.errors import OmnigentError
    from omnigent.server.routes._sessions.common import (
        _pending_policy_ask_writes,
        _PendingPolicyAskWrites,
    )
    from omnigent.server.routes._sessions.helpers import _apply_pending_policy_ask_writes
    from omnigent.server.standing_approval import consume_grant_approval
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore

    agent = await create_test_agent(client)
    service = app.state.standing_approval_service
    root = service.store.get_conversation(agent["_session_id"])
    eid = "elicit_standing_approval_replay"
    args = {"op": "grant", "kinds": ["install"]}
    _pending_policy_ask_writes[eid] = _PendingPolicyAskWrites(
        state_updates=None,
        set_labels=None,
        from_mcp=True,
        reviewed_arguments=args,
        mcp_call_identity=(root.id, "sys_standing_approval", None, None),
    )

    async def accept():
        await _apply_pending_policy_ask_writes(
            root.id,
            root,
            service.store,
            SqlAlchemyAgentStore(db_uri),
            {"elicitation_id": eid, "action": "accept"},
        )

    try:
        await accept()
        granted = await asyncio.wait_for(
            client.post(f"/v1/sessions/{root.id}/standing-approval", json=args), 2
        )
        assert granted.status_code == 200, granted.text
        service.change(root, "revoke", ["install"], "user-revoke")
        await accept()
        assert consume_grant_approval(root.id, ["install"]) is None
        with pytest.raises(OmnigentError, match="already been used"):
            service.change(root, "grant", ["install"], f"approval:{eid}")
        assert service.resolve(root)["kinds"] == []
    finally:
        _pending_policy_ask_writes.pop(eid, None)
