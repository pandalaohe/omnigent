"""Owner keep-warm sys tools: routes, lossless merge, parity validation, dispatch, and approval."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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
    ResolvedAgentKeepWarm,
    SqlAlchemyUserPreferencesStore,
    keep_warm_for_agent,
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


def _deep_nested(depth: int) -> dict[str, Any]:
    node: dict[str, Any] = {"leaf": True}
    for _ in range(depth):
        node = {"nested": node}
    return node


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
            == seeded_layers["agents"]["harness:claude-native"]
        )
        assert (
            saved["layers"]["agents"]["harness:codex-native"]
            == seeded_layers["agents"]["harness:codex-native"]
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

        stale_resp = await client.patch(
            "/v1/me/keep-warm",
            headers=headers,
            json={
                "expected_revision": read_seeded["revision"],
                "hostOfflineArchiveSeconds": 0,
            },
        )
        assert stale_resp.status_code == 409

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
async def test_partial_update_preserves_legacy_cells_and_unknown_layered_fields(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """Patching one AG cell preserves unrelated routes on legacy, cells, and unknown-field docs."""
    app = _app(db_uri, tmp_path)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    ag_cell_patch = {
        "layers": {
            "cells": {
                "host-a": {
                    "harness:ag-acp": {
                        "main": False,
                        "child": False,
                        "coldAfterSeconds": 0,
                    }
                }
            }
        }
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Legacy doc: untouched Claude row and default survive lossless conversion.
        legacy_user = "legacy@example.test"
        legacy_headers = {"x-test-user": legacy_user}
        legacy_doc = {
            "default": {"main": False, "child": True, "maxSeconds": 7200},
            "agents": {
                "harness:claude-native": {
                    "main": True,
                    "child": True,
                    "intervalSeconds": 3000,
                    "maxSeconds": 28800,
                }
            },
            "hostOfflineArchiveSeconds": 7200,
        }
        assert (
            await client.patch(
                "/v1/me/preferences/keep_warm", headers=legacy_headers, json={"value": legacy_doc}
            )
        ).status_code == 200
        before_legacy = read_keep_warm_settings(store, legacy_user)
        before_claude = keep_warm_row(before_legacy, host_id="host-a", harness="claude-native")
        before_codex = keep_warm_row(before_legacy, host_id="host-a", harness="codex-native")

        patched_legacy = await client.patch(
            "/v1/me/keep-warm", headers=legacy_headers, json=ag_cell_patch
        )
        assert patched_legacy.status_code == 200, patched_legacy.text
        after_legacy = read_keep_warm_settings(store, legacy_user)
        assert after_legacy.layers is not None
        assert keep_warm_row(after_legacy, host_id="host-a", harness="claude-native") == (
            before_claude
        )
        assert keep_warm_row(after_legacy, host_id="host-a", harness="codex-native") == (
            before_codex
        )
        ag_after = keep_warm_row(after_legacy, host_id="host-a", harness="ag-acp")
        assert ag_after.main is False
        assert ag_after.child is False
        assert ag_after.cold_after_s == 0
        assert after_legacy.host_offline_archive_s == 7200

        # 2. Cells-only doc: untouched Claude cell on host-a survives lossless conversion.
        cells_user = "cells@example.test"
        cells_headers = {"x-test-user": cells_user}
        cells_doc = {
            "cells": {
                "host-a": {
                    "harness:claude-native": {
                        "main": True,
                        "child": True,
                        "intervalSeconds": 3100,
                        "maxSeconds": 21600,
                    }
                },
                "host-b": {
                    "harness:codex-native": {
                        "main": True,
                        "child": False,
                        "intervalSeconds": 1200,
                    }
                },
            },
            "migratedToCellsAt": 1700000000,
        }
        assert (
            await client.patch(
                "/v1/me/preferences/keep_warm", headers=cells_headers, json={"value": cells_doc}
            )
        ).status_code == 200
        before_cells = read_keep_warm_settings(store, cells_user)
        before_cells_claude = keep_warm_row(
            before_cells, host_id="host-a", harness="claude-native"
        )
        before_cells_codex = keep_warm_row(before_cells, host_id="host-b", harness="codex-native")

        patched_cells = await client.patch(
            "/v1/me/keep-warm", headers=cells_headers, json=ag_cell_patch
        )
        assert patched_cells.status_code == 200, patched_cells.text
        after_cells = read_keep_warm_settings(store, cells_user)
        assert after_cells.layers is not None
        assert keep_warm_row(after_cells, host_id="host-a", harness="claude-native") == (
            before_cells_claude
        )
        assert keep_warm_row(after_cells, host_id="host-b", harness="codex-native") == (
            before_cells_codex
        )
        ag_cells = keep_warm_row(after_cells, host_id="host-a", harness="ag-acp")
        assert ag_cells.main is False
        assert ag_cells.child is False
        assert ag_cells.cold_after_s == 0

        # 3. Layered doc with unknown fields: every unknown field and other row survive verbatim.
        layered_user = "layered@example.test"
        layered_headers = {"x-test-user": layered_user}
        layered_doc = {
            "topUnknown": "keep-top",
            "layers": {
                "layersUnknown": ["keep-layers"],
                "corner": {"main": False, "cornerUnknown": 42},
                "hosts": {"host-a": {"child": True, "hostUnknown": "h-meta"}},
                "agents": {
                    "harness:claude-native": {
                        "main": True,
                        "child": True,
                        "agentUnknown": {"nested": True},
                    }
                },
                "cells": {
                    "host-a": {
                        "harness:ag-acp": {"main": True, "cellUnknown": "keep-cell"},
                        "harness:codex-native": {"main": True, "codexUnknown": 9},
                    }
                },
                "hostWins": {"host-a": True},
            },
        }
        assert (
            await client.patch(
                "/v1/me/preferences/keep_warm",
                headers=layered_headers,
                json={"value": layered_doc},
            )
        ).status_code == 200
        before_layered = read_keep_warm_settings(store, layered_user)
        before_l_claude = keep_warm_row(before_layered, host_id="host-a", harness="claude-native")
        before_l_codex = keep_warm_row(before_layered, host_id="host-a", harness="codex-native")

        patched_layered = await client.patch(
            "/v1/me/keep-warm", headers=layered_headers, json=ag_cell_patch
        )
        assert patched_layered.status_code == 200, patched_layered.text
        doc = patched_layered.json()["document"]
        assert doc["topUnknown"] == "keep-top"
        assert doc["layers"]["layersUnknown"] == ["keep-layers"]
        assert doc["layers"]["corner"]["cornerUnknown"] == 42
        assert doc["layers"]["hosts"]["host-a"]["hostUnknown"] == "h-meta"
        assert doc["layers"]["agents"]["harness:claude-native"]["agentUnknown"] == {"nested": True}
        assert doc["layers"]["cells"]["host-a"]["harness:codex-native"]["codexUnknown"] == 9
        assert doc["layers"]["cells"]["host-a"]["harness:ag-acp"] == {
            "main": False,
            "child": False,
            "coldAfterSeconds": 0,
            "cellUnknown": "keep-cell",
        }
        after_layered = read_keep_warm_settings(store, layered_user)
        assert keep_warm_row(after_layered, host_id="host-a", harness="claude-native") == (
            before_l_claude
        )
        assert keep_warm_row(after_layered, host_id="host-a", harness="codex-native") == (
            before_l_codex
        )


@pytest.mark.asyncio
async def test_keep_warm_route_and_preferences_route_share_identical_validation(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """Both routes accept and refuse the exact same keep-warm bodies with no stricter rules."""
    app = _app(db_uri, tmp_path)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    prefs_user = "prefs-parity@example.test"
    tool_user = "tool-parity@example.test"
    prefs_headers = {"x-test-user": prefs_user}
    tool_headers = {"x-test-user": tool_user}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Accepted identically: AG intervalSeconds=299 (clamped to 300 on resolve).
        clamped_body = {
            "layers": {
                "agents": {
                    "harness:ag-acp": {
                        "main": True,
                        "child": False,
                        "intervalSeconds": 299,
                        "maxSeconds": 100,
                        "coldAfterSeconds": 30,
                    }
                }
            }
        }
        r_prefs = await client.patch(
            "/v1/me/preferences/keep_warm", headers=prefs_headers, json={"value": clamped_body}
        )
        r_tool = await client.patch("/v1/me/keep-warm", headers=tool_headers, json=clamped_body)
        assert r_prefs.status_code == 200, r_prefs.text
        assert r_tool.status_code == 200, r_tool.text
        assert keep_warm_for_agent(
            read_keep_warm_settings(store, prefs_user), None, "antigravity", harness="ag-acp"
        ) == ResolvedAgentKeepWarm(main=True, child=False, interval_s=300, max_s=3600)
        assert keep_warm_for_agent(
            read_keep_warm_settings(store, tool_user), None, "antigravity", harness="ag-acp"
        ) == ResolvedAgentKeepWarm(main=True, child=False, interval_s=300, max_s=3600)

        # 2. Refused identically: stale shape against a layered doc, deep nesting, oversized body.
        oversized_in_http_cap = {"layers": {"agents": {"a": {"blob": "x" * (257 * 1024)}}}}
        for bad_body in (
            {"default": {"main": False}},
            {"agents": {"harness:ag-acp": {"main": False}}},
            {"cells": {"host-a": {"harness:ag-acp": {"main": False}}}},
            {"layers": {"agents": {"deep": _deep_nested(35)}}},
            oversized_in_http_cap,
        ):
            r_prefs = await client.patch(
                "/v1/me/preferences/keep_warm", headers=prefs_headers, json={"value": bad_body}
            )
            r_tool = await client.patch("/v1/me/keep-warm", headers=tool_headers, json=bad_body)
            assert r_prefs.status_code == 422, r_prefs.text
            assert r_tool.status_code == 422, r_tool.text
            assert r_tool.json()["detail"] == r_prefs.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_body",
    [
        '"hello"',
        r'"{\"hostOfflineArchiveSeconds\": 0}"',
        "[]",
        "42",
        "true",
        "null",
        "{not-json",
    ],
)
async def test_keep_warm_patch_non_object_or_malformed_body_returns_422(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    raw_body: str,
) -> None:
    """Non-object JSON bodies (including JSON strings) and malformed JSON return 422, never 500."""
    app = _app(db_uri, tmp_path)
    headers = {"x-test-user": OWNER, "content-type": "application/json"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.patch("/v1/me/keep-warm", headers=headers, content=raw_body)
        assert resp.status_code == 422, resp.text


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
        assert (
            await client.patch(
                "/v1/me/keep-warm",
                headers=owner_headers,
                json={"user_id": OTHER, "hostOfflineArchiveSeconds": 0},
            )
        ).status_code == 422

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
    # Clamped interval values are accepted (ASK, not DENY), matching preferences route parity.
    asked = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_keep_warm_update",
            content={
                "name": "sys_keep_warm_update",
                "arguments": {"layers": {"agents": {"harness:ag-acp": {"intervalSeconds": 299}}}},
            },
        )
    )
    assert asked.action == PolicyAction.ASK

    bad_args = {"layers": {"agents": {"deep": _deep_nested(35)}}}
    assert keep_warm_update_error(bad_args) == "preferences nesting exceeds 32 levels"
    denied = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_keep_warm_update",
            content={"name": "sys_keep_warm_update", "arguments": bad_args},
        )
    )
    assert denied.action == PolicyAction.DENY
    assert denied.reason is not None and "32 levels" in denied.reason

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
    assert denied_disabled.reason is not None and "32 levels" in denied_disabled.reason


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
        bad = await execute_tool(
            tool_name="sys_keep_warm_update",
            arguments=json.dumps({"user_id": OTHER, "hostOfflineArchiveSeconds": 0}),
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
