"""Owner keep-warm sys tools: routes, validation, isolation, dispatch, and approval."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from jsonschema import ValidationError as JsonSchemaValidationError
from jsonschema import validate

from omnigent.harnesses.cursor_native.bridge import build_mcp_config
from omnigent.permission_tiers import _OPERATIONAL_TOOLS, _READ_NO_PATH
from omnigent.policies.types import EvaluationContext
from omnigent.runner.tool_dispatch import (
    _ALL_LOCAL_TOOLS,
    _NATIVE_RELAY_BUILTIN_TOOLS,
    execute_tool,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.policies.builder import (
    any_policies_apply,
    build_policy_engine,
    invalidate_default_policy_specs_cache,
)
from omnigent.server.app import create_app
from omnigent.server.auth import AuthProvider
from omnigent.server.routes.keep_warm import keep_warm_bounds, keep_warm_update_error
from omnigent.server.user_preferences_store import (
    KEEP_WARM_ANTIGRAVITY_DEFAULT_INTERVAL_S,
    KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S,
    KEEP_WARM_CLAUDE_DEFAULT_INTERVAL_S,
    KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S,
    KEEP_WARM_CODEX_DEFAULT_INTERVAL_S,
    KEEP_WARM_CODEX_INTERVAL_BOUNDS_S,
    KEEP_WARM_COLD_AFTER_BOUNDS_S,
    KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S,
    KEEP_WARM_DEFAULT_MAX_S,
    KEEP_WARM_MAX_BOUNDS_S,
    SqlAlchemyUserPreferencesStore,
    keep_warm_row,
    read_keep_warm_settings,
)
from omnigent.spec import AgentSpec
from omnigent.spec.types import Phase, PolicyAction
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from omnigent.tools.manager import ToolManager

OWNER = "owner@example.test"
OTHER = "other@example.test"
_APPROVAL_HANDLER = "omnigent.policies.builtins.safety.ask_on_keep_warm_update"


class _HeaderAuth(AuthProvider):
    def get_user_id(self, request):
        return request.headers.get("x-test-user")


def _app(db_uri: str, tmp_path: Path):
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        conversation_store=SqlAlchemyConversationStore(db_uri),
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        user_preferences_store=SqlAlchemyUserPreferencesStore(db_uri),
        auth_provider=_HeaderAuth(),
    )


@pytest.fixture(autouse=True)
def _clear_default_policy_cache():
    invalidate_default_policy_specs_cache()
    yield
    invalidate_default_policy_specs_cache()


@pytest.mark.asyncio
async def test_keep_warm_read_and_partial_update_roundtrip_and_undo(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """Read returns doc and bounds; partial updates preserve untouched layers and return undo."""
    app = _app(db_uri, tmp_path)
    headers = {"x-test-user": OWNER}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        initial_resp = await client.get("/v1/me/keep-warm", headers=headers)
        assert initial_resp.status_code == 200, initial_resp.text
        initial = initial_resp.json()
        assert initial["present"] is False
        assert initial["shape"] == "default"
        assert initial["document"] is None
        assert initial["layers"] is None
        assert initial["hostOfflineArchiveSeconds"] == KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S
        assert initial["bounds"] == {
            "intervalSeconds": {
                "claude": {
                    "min": KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S[0],
                    "max": KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S[1],
                    "default": KEEP_WARM_CLAUDE_DEFAULT_INTERVAL_S,
                },
                "codex": {
                    "min": KEEP_WARM_CODEX_INTERVAL_BOUNDS_S[0],
                    "max": KEEP_WARM_CODEX_INTERVAL_BOUNDS_S[1],
                    "default": KEEP_WARM_CODEX_DEFAULT_INTERVAL_S,
                },
                "antigravity": {
                    "min": KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S[0],
                    "max": KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S[1],
                    "default": KEEP_WARM_ANTIGRAVITY_DEFAULT_INTERVAL_S,
                },
            },
            "maxSeconds": {
                "min": KEEP_WARM_MAX_BOUNDS_S[0],
                "max": KEEP_WARM_MAX_BOUNDS_S[1],
                "default": KEEP_WARM_DEFAULT_MAX_S,
            },
            "coldAfterSeconds": {
                "min": KEEP_WARM_COLD_AFTER_BOUNDS_S[0],
                "max": KEEP_WARM_COLD_AFTER_BOUNDS_S[1],
                "never": 0,
                "platformRule": None,
            },
            "hostOfflineArchiveSeconds": {
                "min": KEEP_WARM_MAX_BOUNDS_S[0],
                "max": KEEP_WARM_MAX_BOUNDS_S[1],
                "disabled": 0,
                "default": KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S,
            },
        }

        # Seed layered preferences via the existing preferences route.
        seeded_layers = {
            "corner": {"main": False, "child": False, "maxSeconds": 14400},
            "hosts": {"host-a": {"child": True}},
            "agents": {
                "harness:claude-native": {"main": True, "child": True, "intervalSeconds": 3300},
                "harness:codex-native": {"main": True, "child": False, "intervalSeconds": 1500},
            },
            "cells": {
                "host-a": {"harness:claude-native": {"maxSeconds": 28800}},
            },
            "hostWins": {"host-a": True},
        }
        seed_resp = await client.patch(
            "/v1/me/preferences/keep_warm",
            headers=headers,
            json={"value": {"layers": seeded_layers, "hostOfflineArchiveSeconds": 7200}},
        )
        assert seed_resp.status_code == 200, seed_resp.text

        read_seeded = (await client.get("/v1/me/keep-warm", headers=headers)).json()
        assert read_seeded["present"] is True
        assert read_seeded["shape"] == "layers"
        assert read_seeded["layers"] == seeded_layers
        assert read_seeded["hostOfflineArchiveSeconds"] == 7200

        # Apply a partial update for ag-acp across hosts; untouched entries survive.
        patch_resp = await client.patch(
            "/v1/me/keep-warm",
            headers=headers,
            json={
                "expected_revision": read_seeded["revision"],
                "layers": {
                    "agents": {
                        "harness:ag-acp": {
                            "main": False,
                            "child": False,
                            "coldAfterSeconds": 0,
                        }
                    },
                    "cells": {
                        "host-a": {
                            "harness:ag-acp": {
                                "main": False,
                                "child": False,
                                "coldAfterSeconds": 0,
                            }
                        },
                        "host-b": {
                            "harness:ag-acp": {
                                "main": False,
                                "child": False,
                                "coldAfterSeconds": 0,
                            }
                        },
                    },
                },
            },
        )
        assert patch_resp.status_code == 200, patch_resp.text
        saved = patch_resp.json()
        assert saved["previous"]["layers"] == seeded_layers
        assert saved["previous"]["revision"] == read_seeded["revision"]
        assert saved["revision"] != read_seeded["revision"]
        assert saved["layers"]["corner"] == seeded_layers["corner"]
        assert saved["layers"]["hosts"] == seeded_layers["hosts"]
        assert (
            saved["layers"]["agents"]["harness:claude-native"]
            == (seeded_layers["agents"]["harness:claude-native"])
        )
        assert (
            saved["layers"]["agents"]["harness:codex-native"]
            == (seeded_layers["agents"]["harness:codex-native"])
        )
        assert saved["layers"]["agents"]["harness:ag-acp"] == {
            "main": False,
            "child": False,
            "coldAfterSeconds": 0,
        }
        assert saved["layers"]["cells"]["host-a"]["harness:claude-native"] == {"maxSeconds": 28800}
        assert saved["layers"]["cells"]["host-a"]["harness:ag-acp"] == {
            "main": False,
            "child": False,
            "coldAfterSeconds": 0,
        }
        assert saved["layers"]["cells"]["host-b"]["harness:ag-acp"] == {
            "main": False,
            "child": False,
            "coldAfterSeconds": 0,
        }
        assert saved["layers"]["hostWins"] == {"host-a": True}
        assert saved["hostOfflineArchiveSeconds"] == 7200

        # Stale expected_revision returns 409 without mutating storage.
        stale_resp = await client.patch(
            "/v1/me/keep-warm",
            headers=headers,
            json={
                "expected_revision": read_seeded["revision"],
                "hostOfflineArchiveSeconds": 0,
            },
        )
        assert stale_resp.status_code == 409

        # Read back matches saved document and runtime resolver reads cold_after_s=0.
        reread = (await client.get("/v1/me/keep-warm", headers=headers)).json()
        assert reread["document"] == saved["document"]
        assert reread["revision"] == saved["revision"]

        store = SqlAlchemyUserPreferencesStore(db_uri)
        resolved_settings = read_keep_warm_settings(store, OWNER)
        for host_id in ("host-a", "host-b"):
            row = keep_warm_row(resolved_settings, host_id=host_id, harness="ag-acp")
            assert row.main is False
            assert row.child is False
            assert row.cold_after_s == 0

        # Clear overrides and flip hostWins / coldAfterSeconds=null (platform rule).
        clear_resp = await client.patch(
            "/v1/me/keep-warm",
            headers=headers,
            json={
                "layers": {
                    "agents": {"harness:ag-acp": {"coldAfterSeconds": None}},
                    "cells": {"host-b": None},
                    "hostWins": {"host-a": False},
                },
                "hostOfflineArchiveSeconds": 0,
            },
        )
        assert clear_resp.status_code == 200, clear_resp.text
        cleared = clear_resp.json()
        assert cleared["layers"]["agents"]["harness:ag-acp"]["coldAfterSeconds"] is None
        assert "host-b" not in cleared["layers"]["cells"]
        assert cleared["layers"]["hostWins"] == {}
        assert cleared["hostOfflineArchiveSeconds"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,expected_fragment",
    [
        ({}, "at least one"),
        ({"user_id": OTHER, "hostOfflineArchiveSeconds": 0}, "user_id"),
        ({"hostOfflineArchiveSeconds": -1}, "hostOfflineArchiveSeconds"),
        ({"hostOfflineArchiveSeconds": 100}, "3600"),
        ({"hostOfflineArchiveSeconds": True}, "integer"),
        ({"layers": {}}, "non-empty"),
        ({"layers": {"unknown": {}}}, "unsupported keys"),
        ({"layers": {"corner": {"intervalSeconds": 600}}}, "intervalSeconds"),
        ({"layers": {"hosts": {"host-a": {"intervalSeconds": 600}}}}, "intervalSeconds"),
        ({"layers": {"agents": {"harness:ag-acp": {"intervalSeconds": 299}}}}, "300"),
        ({"layers": {"agents": {"harness:codex-native": {"intervalSeconds": 1741}}}}, "1740"),
        ({"layers": {"agents": {"harness:pi": {"intervalSeconds": 600}}}}, "pi"),
        ({"layers": {"agents": {"harness:pi": {"coldAfterSeconds": 0}}}}, "pi"),
        ({"layers": {"agents": {"agent-a": {"maxSeconds": 3599}}}}, "3600"),
        ({"layers": {"agents": {"agent-a": {"coldAfterSeconds": -1}}}}, "coldAfterSeconds"),
        ({"layers": {"agents": {"agent-a": {"coldAfterSeconds": 30}}}}, "60"),
        ({"layers": {"agents": {"agent-a": {"main": "yes"}}}}, "boolean"),
        ({"layers": {"hostWins": {"host-a": "yes"}}}, "boolean"),
        ({"expected_revision": 123, "hostOfflineArchiveSeconds": 0}, "expected_revision"),
    ],
)
async def test_keep_warm_update_refuses_invalid_values_with_route_error(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    payload: dict[str, object],
    expected_fragment: str,
) -> None:
    """Invalid values fail with 422 and the exact shared validator error."""
    app = _app(db_uri, tmp_path)
    headers = {"x-test-user": OWNER}
    expected_error = keep_warm_update_error(payload)
    assert expected_error is not None
    assert expected_fragment in expected_error
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.patch("/v1/me/keep-warm", headers=headers, json=payload)
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == expected_error
        assert (await client.get("/v1/me/keep-warm", headers=headers)).json()["present"] is False


@pytest.mark.asyncio
async def test_keep_warm_routes_are_owner_only(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """Unauthenticated callers get 401; another user cannot read or alter owner settings."""
    app = _app(db_uri, tmp_path)
    owner_headers = {"x-test-user": OWNER}
    other_headers = {"x-test-user": OTHER}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/v1/me/keep-warm")).status_code == 401
        assert (
            await client.patch("/v1/me/keep-warm", json={"hostOfflineArchiveSeconds": 0})
        ).status_code == 401

        saved = await client.patch(
            "/v1/me/keep-warm",
            headers=owner_headers,
            json={"layers": {"agents": {"harness:ag-acp": {"coldAfterSeconds": 0}}}},
        )
        assert saved.status_code == 200

        other_read = await client.get("/v1/me/keep-warm", headers=other_headers)
        assert other_read.status_code == 200
        assert other_read.json()["present"] is False
        assert other_read.json()["document"] is None

        other_write = await client.patch(
            "/v1/me/keep-warm",
            headers=other_headers,
            json={"layers": {"agents": {"harness:ag-acp": {"coldAfterSeconds": 600}}}},
        )
        assert other_write.status_code == 200

        # Owner's stored document is untouched by other user's write.
        owner_read = (await client.get("/v1/me/keep-warm", headers=owner_headers)).json()
        assert owner_read["layers"]["agents"]["harness:ag-acp"] == {"coldAfterSeconds": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,enabled", [(False, False), (True, True), (True, False)])
async def test_keep_warm_update_approval_mirrors_session_choice(
    db_uri: str, configured: bool, enabled: bool
) -> None:
    """sys_keep_warm_update asks by default; only an admin default policy can turn it off."""
    conversation_store = SqlAlchemyConversationStore(db_uri)
    conversation = conversation_store.create_conversation()
    policies = SqlAlchemyPolicyStore(db_uri)
    if configured:
        policies.create_default(
            "e" * 32, "keep-warm approval", "python", _APPROVAL_HANDLER, enabled=enabled
        )
    spec = AgentSpec(spec_version=1)
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conversation.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )
    valid_args = {"layers": {"agents": {"harness:ag-acp": {"coldAfterSeconds": 0}}}}
    for name, args in (("sys_keep_warm_read", {}), ("sys_keep_warm_update", valid_args)):
        result = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name=name,
                content={"name": name, "arguments": args},
            )
        )
        assert result.action == (
            PolicyAction.ASK
            if name == "sys_keep_warm_update" and (not configured or enabled)
            else PolicyAction.ALLOW
        )
    assert any_policies_apply(
        spec=spec,
        conversation_id=conversation.id,
        default_policies=None,
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name="sys_keep_warm_update",
    )


@pytest.mark.asyncio
async def test_keep_warm_approval_denies_invalid_before_asking_and_blocks_session_override(
    db_uri: str,
) -> None:
    """Session overrides cannot bypass ASK; invalid payloads DENY even when disabled."""
    conversation_store = SqlAlchemyConversationStore(db_uri)
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        parent_conversation_id=root.id, kind="sub_agent"
    )
    policies = SqlAlchemyPolicyStore(db_uri)
    policies.create(
        "f" * 32, root.id, "session disable attempt", "python", _APPROVAL_HANDLER, enabled=False
    )
    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1),
        conversation_id=child.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )
    asked = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_keep_warm_update",
            content={
                "name": "sys_keep_warm_update",
                "arguments": {"hostOfflineArchiveSeconds": 0},
            },
        )
    )
    assert asked.action == PolicyAction.ASK

    bad_args = {"layers": {"agents": {"harness:ag-acp": {"intervalSeconds": 10}}}}
    denied = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_keep_warm_update",
            content={"name": "sys_keep_warm_update", "arguments": bad_args},
        )
    )
    assert denied.action == PolicyAction.DENY
    assert denied.reason is not None and "300" in denied.reason

    # Even if an admin disables the default ASK policy, invalid payloads are still denied.
    invalidate_default_policy_specs_cache()
    policies.create_default(
        "9" * 32, "disable keep-warm approval", "python", _APPROVAL_HANDLER, enabled=False
    )
    engine_disabled = build_policy_engine(
        spec=AgentSpec(spec_version=1),
        conversation_id=root.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )
    denied_disabled = await engine_disabled.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_keep_warm_update",
            content={"name": "sys_keep_warm_update", "arguments": bad_args},
        )
    )
    assert denied_disabled.action == PolicyAction.DENY
    assert denied_disabled.reason is not None and "300" in denied_disabled.reason


@pytest.mark.asyncio
async def test_keep_warm_tools_registered_dispatched_and_timeout_reread(tmp_path: Path) -> None:
    """Registration, permission tiers, Cursor bridge, dispatch, validation, and timeout reread."""
    names = {"sys_keep_warm_read", "sys_keep_warm_update"}
    assert "sys_keep_warm_read" in _READ_NO_PATH
    assert "sys_keep_warm_update" in _OPERATIONAL_TOOLS
    assert names <= _ALL_LOCAL_TOOLS & _NATIVE_RELAY_BUILTIN_TOOLS
    assert names <= set(build_mcp_config(tmp_path)["mcpServers"]["omnigent"]["autoApprove"])

    manager = ToolManager(AgentSpec(spec_version=1))
    try:
        schemas = {
            schema["function"]["name"]: schema["function"] for schema in manager.get_tool_schemas()
        }
    finally:
        manager.shutdown()

    update_args = {
        "layers": {
            "agents": {
                "harness:ag-acp": {
                    "main": False,
                    "child": False,
                    "coldAfterSeconds": 0,
                }
            }
        },
        "expected_revision": "rev-0",
    }
    validate({}, schemas["sys_keep_warm_read"]["parameters"])
    validate(update_args, schemas["sys_keep_warm_update"]["parameters"])
    with pytest.raises(JsonSchemaValidationError):
        validate({"user_id": OTHER}, schemas["sys_keep_warm_update"]["parameters"])

    seen: list[tuple[str, str, object]] = []

    def receive(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                json.loads(request.content) if request.content else None,
            )
        )
        assert request.extensions["timeout"]["read"] == 60
        return httpx.Response(200, json={"revision": "rev-1", "bounds": keep_warm_bounds()})

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(receive)
    ) as client:
        # Invalid update fails locally before contacting server.
        bad = await execute_tool(
            tool_name="sys_keep_warm_update",
            arguments=json.dumps({"layers": {"corner": {"intervalSeconds": 600}}}),
            server_client=client,
        )
        assert "error" in json.loads(bad)
        assert seen == []

        read_out = await execute_tool(
            tool_name="sys_keep_warm_read",
            arguments="{}",
            server_client=client,
        )
        assert json.loads(read_out)["revision"] == "rev-1"

        update_out = await execute_tool(
            tool_name="sys_keep_warm_update",
            arguments=json.dumps(update_args),
            server_client=client,
        )
        assert json.loads(update_out)["revision"] == "rev-1"

    assert seen == [
        ("GET", "/v1/me/keep-warm", None),
        ("PATCH", "/v1/me/keep-warm", update_args),
    ]

    # Timeout on PATCH re-reads GET /v1/me/keep-warm without replaying PATCH.
    timeout_reqs: list[tuple[str, str]] = []

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        timeout_reqs.append((request.method, request.url.path))
        if request.method == "PATCH":
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(200, json={"revision": "rev-2"})

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(timeout_handler)
    ) as client:
        timed_out = json.loads(
            await execute_tool(
                tool_name="sys_keep_warm_update",
                arguments=json.dumps(update_args),
                server_client=client,
            )
        )
    assert timeout_reqs == [("PATCH", "/v1/me/keep-warm"), ("GET", "/v1/me/keep-warm")]
    assert timed_out["error"] == "write_outcome_unknown"
    assert timed_out["observed"]["revision"] == "rev-2"
    assert timed_out["expected_revision"] == "rev-0"
