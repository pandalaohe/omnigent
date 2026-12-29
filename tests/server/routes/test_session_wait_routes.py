"""Durable wait declarations through the authenticated REST boundary."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import Conversation
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, WritePathSpec
from omnigent.runner import tool_dispatch
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes._sessions.orchestration import _labels_for_viewer
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.session_wait import (
    WAIT_LABEL_PREFIX,
    WAIT_META_KEY,
    WAIT_SPEC_KEY,
    decode_wait_meta,
    decode_wait_spec,
)
from omnigent.spec import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.tools.builtins.session_wait import validate_session_wait_arguments

_TOKEN = "wait-route-token"
_RUNNER_ID = token_bound_runner_id(_TOKEN)
_RUNNER_HEADERS = {RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
_OWNER = "owner@example.test"
_SUMMARY = "Wait for the deployment worker"
_HOST = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
_FOREIGN_HOST = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"

PROCESS_BODY = {
    "kind": "process",
    "pid": 111,
    "create_time": 1700000000.5,
    "exit_file": "/tmp/demo/build.exit",
    "summary": _SUMMARY,
}
FILE_BODY = {
    "kind": "file",
    "path": "/tmp/demo/report.md",
    "condition": "contains",
    "match": "status: done",
    "summary": _SUMMARY,
}
COMMAND_BODY = {
    "kind": "command",
    "argv": ["ps", "-p", "111"],
    "summary": _SUMMARY,
}
MANUAL_BODY = {"kind": "manual", "deadline_minutes": 15, "summary": _SUMMARY}


class _StubRegistry:
    """Minimal host registry answering one wait-probe capability."""

    def __init__(self, supported: bool) -> None:
        self.supported = supported

    def host_supports_wait_probe(self, host_id: str, workspace_id: int | None = None) -> bool:
        del host_id, workspace_id
        return self.supported


def _runner_session(db_uri: str) -> Conversation:
    return SqlAlchemyConversationStore(db_uri).create_conversation(runner_id=_RUNNER_ID)


def _bare_app(db_uri: str, **state: Any) -> FastAPI:
    """Mount only the sessions router, leaving lookups to ``app.state``."""
    app = FastAPI()
    app.include_router(
        create_sessions_router(
            conversation_store=SqlAlchemyConversationStore(db_uri),
            agent_store=SqlAlchemyAgentStore(db_uri),
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            permission_store=SqlAlchemyPermissionStore(db_uri),
        ),
        prefix="/v1",
    )
    for key, value in state.items():
        setattr(app.state, key, value)
    return app


def _client(app: FastAPI, headers: dict[str, str] | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    )


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        (PROCESS_BODY, "process"),
        (FILE_BODY, "file"),
        (COMMAND_BODY, "command"),
        (MANUAL_BODY, "manual"),
    ],
)
async def test_put_get_delete_round_trip(
    client: httpx.AsyncClient, db_uri: str, body: dict, kind: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = _runner_session(db_uri)
    path = f"/v1/sessions/{conv.id}/wait"
    assert (await client.get(path)).json() == {"wait": None, "state": None}

    response = await client.put(path, json=body, headers=_RUNNER_HEADERS)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["armed"] is True
    assert result["kind"] == kind
    assert result["wait"]["kind"] == kind
    assert result["wait"]["summary"] == _SUMMARY
    assert result["id"] == result["wait"]["id"]

    labels = store.get_conversation(conv.id).labels
    assert decode_wait_meta(labels).id == result["id"]
    assert decode_wait_spec(labels).kind == kind
    read = await client.get(path)
    assert read.status_code == 200
    assert set(read.json()) == {"wait", "state"}
    assert read.json()["wait"]["kind"] == kind
    assert read.json()["state"] is None
    # The executable spec never reaches the read surface.
    assert "argv" not in read.text and "create_time" not in read.text

    assert (await client.delete(path)).json() == {"cleared": True}
    assert not any(
        key.startswith(WAIT_LABEL_PREFIX) for key in store.get_conversation(conv.id).labels
    )
    assert (await client.get(path)).json() == {"wait": None, "state": None}


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "url", "summary": _SUMMARY},
        {"kind": "command", "argv": ["pytest", "-q"], "summary": _SUMMARY},
        {"kind": "command", "argv": ["cargo", "test"], "summary": _SUMMARY},
        {"kind": "command", "argv": ["find", ".", "-name", "x"], "summary": _SUMMARY},
        {"kind": "command", "argv": ["python3", "-m", "build"], "summary": _SUMMARY},
        {"kind": "command", "argv": ["docker", "run", "worker"], "summary": _SUMMARY},
        {"kind": "command", "argv": ["bash", "-c", "echo hi"], "summary": _SUMMARY},
        {"kind": "process", "pid": 111, "summary": _SUMMARY},
        {"kind": "process", "pid": 111, "create_time": 0, "summary": _SUMMARY},
        {"kind": "process", "pid": 111, "create_time": -1.5, "summary": _SUMMARY},
        {"kind": "manual", "summary": _SUMMARY},
    ],
)
async def test_put_rejects_invalid_specs(
    client: httpx.AsyncClient, db_uri: str, body: dict
) -> None:
    conv = _runner_session(db_uri)
    response = await client.put(f"/v1/sessions/{conv.id}/wait", json=body, headers=_RUNNER_HEADERS)
    assert response.status_code == 400, response.text


async def test_put_rejects_archived_and_closed_sessions(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    archived = store.create_conversation()
    store.update_conversation(archived.id, archived=True)
    assert (
        await client.put(f"/v1/sessions/{archived.id}/wait", json=MANUAL_BODY)
    ).status_code == 409
    closed = store.create_conversation()
    store.set_labels(closed.id, {"omnigent.closed": "true"})
    assert (
        await client.put(f"/v1/sessions/{closed.id}/wait", json=MANUAL_BODY)
    ).status_code == 409


async def test_human_owner_arms_only_manual_waits(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    permissions = SqlAlchemyPermissionStore(db_uri)
    conv = _runner_session(db_uri)
    permissions.grant(_OWNER, conv.id, LEVEL_OWNER)
    auth_client.headers["X-Forwarded-Email"] = _OWNER
    path = f"/v1/sessions/{conv.id}/wait"

    for body in (PROCESS_BODY, FILE_BODY, COMMAND_BODY):
        assert (await auth_client.put(path, json=body)).status_code == 403, body
    manual = await auth_client.put(path, json=MANUAL_BODY)
    assert manual.status_code == 200, manual.text
    assert (await auth_client.get(path)).status_code == 200
    assert (await auth_client.delete(path)).status_code == 200

    auth_client.headers.update(_RUNNER_HEADERS)
    assert (await auth_client.put(path, json=PROCESS_BODY)).status_code == 200


async def test_host_ownership_mismatch_is_refused(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    hosts = HostStore(db_uri)
    app = _bare_app(db_uri, host_store=hosts)
    foreign = store.create_conversation(host_id=_FOREIGN_HOST, workspace="/tmp/demo/foreign")
    permissions.grant(_OWNER, foreign.id, LEVEL_OWNER)
    hosts.upsert_on_connect(_FOREIGN_HOST, "foreign-host", "other@example.test")
    owned = store.create_conversation(host_id=_HOST, workspace="/tmp/demo/owned")
    permissions.grant(_OWNER, owned.id, LEVEL_OWNER)
    hosts.upsert_on_connect(_HOST, "owned-host", _OWNER)

    async with _client(app, {"X-Forwarded-Email": _OWNER}) as client:
        refused = await client.put(f"/v1/sessions/{foreign.id}/wait", json=MANUAL_BODY)
        assert refused.status_code == 403, refused.text
        allowed = await client.put(f"/v1/sessions/{owned.id}/wait", json=MANUAL_BODY)
        assert allowed.status_code == 200, allowed.text


async def test_viewer_labels_withhold_spec_chunks() -> None:
    labels = {
        WAIT_SPEC_KEY: '{"kind":"process","pid":1}',
        f"{WAIT_SPEC_KEY}.0": "first chunk",
        WAIT_META_KEY: '{"id":"w1"}',
        "kept": "yes",
    }
    viewer = _labels_for_viewer(labels, None)
    assert WAIT_SPEC_KEY not in viewer
    assert not any(key.startswith(f"{WAIT_SPEC_KEY}.") for key in viewer)
    assert viewer[WAIT_META_KEY] == '{"id":"w1"}'
    assert viewer["kept"] == "yes"


async def test_child_delivery_drives_quiet_recommendation(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    app = _bare_app(db_uri, user_preferences_store=prefs)
    parent = store.create_conversation()
    permissions.grant(_OWNER, parent.id, LEVEL_OWNER)
    child = store.create_conversation(parent_conversation_id=parent.id, runner_id=_RUNNER_ID)
    permissions.grant(_OWNER, child.id, LEVEL_OWNER)
    path = f"/v1/sessions/{child.id}/wait"
    headers = {"X-Forwarded-Email": _OWNER, **_RUNNER_HEADERS}

    async with _client(app, headers) as client:
        disabled = (await client.put(path, json=MANUAL_BODY)).json()
        assert disabled["checkin_delivery"] == "off"
        assert disabled["quiet_turn_recommended"] is False

        prefs.patch_namespace(_OWNER, "child_idle", {"enabled": True})
        manual = (await client.put(path, json=MANUAL_BODY)).json()
        assert manual["checkin_delivery"] == "on"
        assert manual["quiet_turn_recommended"] is True


@pytest.mark.parametrize(
    ("supported", "expected"),
    [(True, True), (False, False)],
)
async def test_probe_capability_drives_quiet_recommendation(
    db_uri: str,
    supported: bool,
    expected: bool,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    app = _bare_app(
        db_uri,
        user_preferences_store=prefs,
        host_registry=_StubRegistry(supported),
    )
    prefs.patch_namespace(_OWNER, "child_idle", {"enabled": True})
    parent = store.create_conversation()
    permissions.grant(_OWNER, parent.id, LEVEL_OWNER)
    child = store.create_conversation(
        parent_conversation_id=parent.id,
        runner_id=_RUNNER_ID,
        host_id=_HOST,
        workspace="/tmp/demo/project",
    )
    permissions.grant(_OWNER, child.id, LEVEL_OWNER)

    headers = {"X-Forwarded-Email": _OWNER, **_RUNNER_HEADERS}
    async with _client(app, headers) as client:
        response = await client.put(f"/v1/sessions/{child.id}/wait", json=PROCESS_BODY)
    result = response.json()
    assert result["probe_supported"] is expected
    assert result["checkin_delivery"] == "on"
    assert result["quiet_turn_recommended"] is expected


async def test_owner_resume_drives_quiet_recommendation_and_nudges_sweeper(db_uri: str) -> None:
    class _StubSweeper:
        def __init__(self) -> None:
            self.nudges = 0
            self._wake_wait_owner = object()

        def nudge(self) -> None:
            self.nudges += 1

    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    sweeper = _StubSweeper()
    app = _bare_app(
        db_uri,
        user_preferences_store=prefs,
        host_registry=_StubRegistry(True),
        child_idle=sweeper,
    )
    prefs.patch_namespace(_OWNER, "child_idle", {"enabled": False, "waitOwnerResumeEnabled": True})
    parent = store.create_conversation()
    permissions.grant(_OWNER, parent.id, LEVEL_OWNER)
    child = store.create_conversation(
        parent_conversation_id=parent.id,
        runner_id=_RUNNER_ID,
        host_id=_HOST,
        workspace="/tmp/demo/project",
    )
    permissions.grant(_OWNER, child.id, LEVEL_OWNER)
    top = store.create_conversation(
        runner_id=_RUNNER_ID, host_id=_HOST, workspace="/tmp/demo/project"
    )
    permissions.grant(_OWNER, top.id, LEVEL_OWNER)

    headers = {"X-Forwarded-Email": _OWNER, **_RUNNER_HEADERS}
    async with _client(app, headers) as client:
        child_res = (await client.put(f"/v1/sessions/{child.id}/wait", json=PROCESS_BODY)).json()
        assert child_res["checkin_delivery"] == "off"
        assert child_res["quiet_turn_recommended"] is True
        assert sweeper.nudges == 1

        top_res = (await client.put(f"/v1/sessions/{top.id}/wait", json=PROCESS_BODY)).json()
        assert top_res["checkin_delivery"] == "off"
        assert top_res["quiet_turn_recommended"] is True
        assert sweeper.nudges == 2

        prefs.patch_namespace(_OWNER, "child_idle", {"waitOwnerResumeEnabled": False})
        dis_res = (await client.put(f"/v1/sessions/{top.id}/wait", json=PROCESS_BODY)).json()
        assert dis_res["quiet_turn_recommended"] is False
        assert sweeper.nudges == 2

        prefs.patch_namespace(_OWNER, "child_idle", {"waitOwnerResumeEnabled": True})
        app.state.host_registry = _StubRegistry(False)
        unsup_res = (await client.put(f"/v1/sessions/{top.id}/wait", json=PROCESS_BODY)).json()
        assert unsup_res["probe_supported"] is False
        assert unsup_res["quiet_turn_recommended"] is False
        assert sweeper.nudges == 2


async def test_wait_tool_reaches_real_rest(client: httpx.AsyncClient, db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = _runner_session(db_uri)
    client.headers.update(_RUNNER_HEADERS)
    spec = AgentSpec(spec_version=1, spawn=True)

    async def call(arguments: dict) -> dict:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_wait",
                arguments=json.dumps(arguments),
                server_client=client,
                conversation_id=conv.id,
                agent_spec=spec,
            )
        )
        assert "error" not in result, result
        return result

    armed = await call(
        {"action": "set", "kind": "command", "argv": ["ps", "-p", "111"], "summary": _SUMMARY}
    )
    assert armed["kind"] == "command"
    assert decode_wait_spec(store.get_conversation(conv.id).labels).kind == "command"
    assert (await call({"action": "read"}))["wait"]["id"] == armed["id"]
    assert (await call({"action": "clear"})) == {"cleared": True}
    assert not store.get_conversation(conv.id).labels.get(WAIT_META_KEY)


async def test_wait_tool_reports_a_missing_process(client: httpx.AsyncClient, db_uri: str) -> None:
    conv = _runner_session(db_uri)
    client.headers.update(_RUNNER_HEADERS)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_wait",
            arguments=json.dumps(
                {
                    "action": "set",
                    "kind": "process",
                    "pid": 2**31 - 1,
                    "summary": _SUMMARY,
                }
            ),
            server_client=client,
            conversation_id=conv.id,
            agent_spec=AgentSpec(spec_version=1, spawn=True),
        )
    )
    assert "does not exist" in result["error"] or "cannot be inspected" in result["error"]


async def test_wait_ids_are_server_minted(client: httpx.AsyncClient, db_uri: str) -> None:
    conv = _runner_session(db_uri)
    path = f"/v1/sessions/{conv.id}/wait"
    response = await client.put(
        path,
        json={**MANUAL_BODY, "id": "client-chosen-id"},
        headers=_RUNNER_HEADERS,
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["id"] != "client-chosen-id"
    assert len(result["id"]) == 12


async def test_wait_records_the_declared_fence(client: httpx.AsyncClient, db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = _runner_session(db_uri)
    response = await client.put(
        f"/v1/sessions/{conv.id}/wait", json=MANUAL_BODY, headers=_RUNNER_HEADERS
    )
    assert response.status_code == 200, response.text
    spec = decode_wait_spec(store.get_conversation(conv.id).labels)
    assert spec is not None
    assert spec.cancel_gen == conv.cancel_generation
    assert spec.archive_rev == conv.archive_revision
    assert spec.declared_pos == conv.next_position
    assert spec.declared_running_since is None


async def test_arm_wait_labels_fences_a_stale_revision(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()
    assert (
        store.arm_wait_labels(
            conv.id,
            {WAIT_META_KEY: "meta"},
            expected_cancel_gen=conv.cancel_generation,
            expected_archive_rev=conv.archive_revision + 1,
        )
        is False
    )
    assert (
        store.arm_wait_labels(
            conv.id,
            {WAIT_META_KEY: "meta"},
            expected_cancel_gen=conv.cancel_generation,
            expected_archive_rev=conv.archive_revision,
        )
        is True
    )
    assert store.get_conversation(conv.id).labels[WAIT_META_KEY] == "meta"


async def test_archive_race_while_arming_returns_409(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    conv = _runner_session(db_uri)

    def archive_wins(*args: Any, **kwargs: Any) -> bool:
        del args, kwargs
        return False

    monkeypatch.setattr(SqlAlchemyConversationStore, "arm_wait_labels", archive_wins)
    response = await client.put(
        f"/v1/sessions/{conv.id}/wait", json=MANUAL_BODY, headers=_RUNNER_HEADERS
    )
    assert response.status_code == 409, response.text


_COW_AGENT = AgentSpec(
    spec_version=1,
    spawn=True,
    os_env=OSEnvSpec(
        cwd="/tmp/demo",
        sandbox=OSEnvSandboxSpec(type="linux_bwrap", write_paths=[WritePathSpec(".", True)]),
    ),
)
_COW_WAIT_BODIES: dict[str, dict[str, Any]] = {
    "process": {
        "action": "set",
        "kind": "process",
        "pid": 111,
        "summary": _SUMMARY,
    },
    "file": {
        "action": "set",
        "kind": "file",
        "path": "/tmp/demo/report.md",
        "summary": _SUMMARY,
    },
    "command": {
        "action": "set",
        "kind": "command",
        "argv": ["ps", "-p", "111"],
        "summary": _SUMMARY,
    },
}


@pytest.mark.parametrize("kind", ["process", "file", "command"])
async def test_copy_on_write_refuses_host_probed_waits(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    async def fake_execute(*args: Any, **kwargs: Any) -> str:
        del args, kwargs
        calls.append(object())
        return "{}"

    monkeypatch.setattr(tool_dispatch, "_execute_session_wait", fake_execute)
    result = await execute_tool(
        tool_name="sys_session_wait",
        arguments=json.dumps(_COW_WAIT_BODIES[kind]),
        agent_spec=_COW_AGENT,
        conversation_id="session",
    )
    assert "copy_on_write" in result
    assert calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"action": "set", "kind": "manual", "deadline_minutes": 5, "summary": _SUMMARY},
        {"action": "read"},
        {"action": "clear"},
    ],
)
async def test_copy_on_write_still_allows_manual_read_and_clear(
    body: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    async def fake_execute(*args: Any, **kwargs: Any) -> str:
        del args, kwargs
        calls.append(object())
        return "{}"

    monkeypatch.setattr(tool_dispatch, "_execute_session_wait", fake_execute)
    result = await execute_tool(
        tool_name="sys_session_wait",
        arguments=json.dumps(body),
        agent_spec=_COW_AGENT,
        conversation_id="session",
    )
    assert "copy_on_write" not in result
    assert len(calls) == 1


_ISOLATED_AGENTS: dict[str, AgentSpec] = {
    "seatbelt": AgentSpec(
        spec_version=1,
        spawn=True,
        os_env=OSEnvSpec(cwd="/tmp/demo", sandbox=OSEnvSandboxSpec(type="darwin_seatbelt")),
    ),
    "default_sandbox": AgentSpec(
        spec_version=1,
        spawn=True,
        os_env=OSEnvSpec(cwd="/tmp/demo"),
    ),
    "forked": AgentSpec(
        spec_version=1,
        spawn=True,
        os_env=OSEnvSpec(cwd="/tmp/demo", fork=True, sandbox=OSEnvSandboxSpec(type="none")),
    ),
    "scratch": AgentSpec(
        spec_version=1,
        spawn=True,
        os_env=OSEnvSpec(cwd="/tmp/demo", start_in_scratch=True),
    ),
}


@pytest.mark.parametrize("profile", list(_ISOLATED_AGENTS))
@pytest.mark.parametrize("kind", ["process", "file", "command"])
async def test_isolated_os_env_refuses_host_probed_waits(
    profile: str, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    async def fake_execute(*args: Any, **kwargs: Any) -> str:
        del args, kwargs
        calls.append(object())
        return "{}"

    monkeypatch.setattr(tool_dispatch, "_execute_session_wait", fake_execute)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_wait",
            arguments=json.dumps(_COW_WAIT_BODIES[kind]),
            agent_spec=_ISOLATED_AGENTS[profile],
            conversation_id="session",
        )
    )
    assert "isolated or sandboxed" in result["error"]
    assert calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"action": "set", "kind": "manual", "deadline_minutes": 5, "summary": _SUMMARY},
        {"action": "read"},
        {"action": "clear"},
    ],
)
async def test_isolated_os_env_allows_manual_read_and_clear(
    body: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    async def fake_execute(*args: Any, **kwargs: Any) -> str:
        del args, kwargs
        calls.append(object())
        return "{}"

    monkeypatch.setattr(tool_dispatch, "_execute_session_wait", fake_execute)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_wait",
            arguments=json.dumps(body),
            agent_spec=_ISOLATED_AGENTS["seatbelt"],
            conversation_id="session",
        )
    )
    assert "error" not in result
    assert len(calls) == 1


async def test_unconfined_os_env_allows_command_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def fake_execute(*args: Any, **kwargs: Any) -> str:
        del args, kwargs
        calls.append(object())
        return "{}"

    monkeypatch.setattr(tool_dispatch, "_execute_session_wait", fake_execute)
    unconfined = AgentSpec(
        spec_version=1,
        spawn=True,
        os_env=OSEnvSpec(cwd="/tmp/demo", sandbox=OSEnvSandboxSpec(type="none")),
    )
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_wait",
            arguments=json.dumps(_COW_WAIT_BODIES["command"]),
            agent_spec=unconfined,
            conversation_id="session",
        )
    )
    assert "error" not in result
    assert len(calls) == 1


async def test_resource_registry_isolated_env_refuses_without_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeRegistry:
        def uses_copy_on_write(self, session_id: str) -> bool:
            del session_id
            return False

        def uses_isolated_environment(self, session_id: str) -> bool:
            return session_id == "session"

    async def fake_execute(*args: Any, **kwargs: Any) -> str:
        del args, kwargs
        raise AssertionError("must block")

    monkeypatch.setattr(tool_dispatch, "_execute_session_wait", fake_execute)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_wait",
            arguments=json.dumps(_COW_WAIT_BODIES["file"]),
            agent_spec=AgentSpec(spec_version=1, spawn=True),
            resource_registry=_FakeRegistry(),  # type: ignore[arg-type]
            conversation_id="session",
        )
    )
    assert "isolated or sandboxed" in result["error"]


def test_validate_wait_arguments_shapes() -> None:
    assert validate_session_wait_arguments({"action": "read"}) == "read"
    assert validate_session_wait_arguments({"action": "clear"}) == "clear"
    assert validate_session_wait_arguments(MANUAL_BODY | {"action": "set"}) == "set"
    for invalid in (
        {"action": "read", "kind": "file"},
        {"action": "set", "kind": "file"},
        {"action": "set", "kind": "manual", "summary": _SUMMARY},
        {"action": "set", "kind": "process", "pid": 0, "summary": _SUMMARY},
        {"action": "set", "kind": "command", "argv": [], "summary": _SUMMARY},
        {"action": "set", "kind": "command", "argv": ["a\0b"], "summary": _SUMMARY},
        {
            "action": "set",
            "kind": "file",
            "path": "/tmp/demo/a",
            "match": "x",
            "summary": _SUMMARY,
        },
        {
            "action": "set",
            "kind": "file",
            "path": "/tmp/demo/a",
            "condition": "contains",
            "summary": _SUMMARY,
        },
    ):
        with pytest.raises(ValueError):
            validate_session_wait_arguments(invalid)
