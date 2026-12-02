"""Owner keep-warm sys tools: routes, lossless merge, parity validation, dispatch, and approval."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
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
from omnigent.server.routes.keep_warm import (
    create_keep_warm_router,
    keep_warm_bounds,
    keep_warm_update_error,
)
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
    KeepWarmIdentity,
    ResolvedAgentKeepWarm,
    SqlAlchemyUserPreferencesStore,
    keep_warm_for_agent,
    keep_warm_row,
    migrate_legacy_keep_warm,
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
        '{"a":' * 1500 + "1" + "}" * 1500,
        "[" * 1500 + "]" * 1500,
    ],
)
async def test_keep_warm_patch_non_object_or_malformed_body_returns_422(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
    raw_body: str,
) -> None:
    """Non-object, malformed, and deeply nested JSON bodies return 422, never 500."""
    assert keep_warm_update_error(raw_body) is not None
    app = _app(db_uri, tmp_path)
    headers = {"x-test-user": OWNER, "content-type": "application/json"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.patch("/v1/me/keep-warm", headers=headers, content=raw_body)
        assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_keep_warm_malformed_partial_map_returns_422_and_null_clear_works(
    db_uri: str,
    runtime_init: None,
    tmp_path: Path,
) -> None:
    """Non-object map values return 422; explicit null clears keep their documented behaviour."""
    app = _app(db_uri, tmp_path)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    user = "malformed-map@example.test"
    headers = {"x-test-user": user}
    seeded = {
        "layers": {
            "corner": {"main": True},
            "hosts": {"host-a": {"maxSeconds": 7200}, "host-b": {"maxSeconds": 10800}},
            "agents": {
                "harness:claude-native": {"main": True, "child": True},
                "harness:codex-native": {"main": True},
            },
            "cells": {
                "host-a": {
                    "harness:ag-acp": {"main": False, "coldAfterSeconds": 0},
                    "harness:claude-native": {"maxSeconds": 28800},
                },
                "host-b": {"harness:ag-acp": {"coldAfterSeconds": 0}},
            },
            "hostWins": {"host-a": True},
        }
    }
    store.patch_namespace(user, "keep_warm", seeded)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for bad_patch in (
            {"layers": "compact"},
            {"layers": {"corner": "on"}},
            {"layers": {"hosts": ["host-a"]}},
            {"layers": {"hosts": {"host-a": "on"}}},
            {"layers": {"agents": "claude"}},
            {"layers": {"agents": {"harness:ag-acp": 123}}},
            {"layers": {"cells": "host-a"}},
            {"layers": {"cells": {"host-a": "ag-acp"}}},
            {"layers": {"cells": {"host-a": {"harness:ag-acp": "off"}}}},
            {"layers": {"hostWins": ["host-a"]}},
        ):
            assert keep_warm_update_error(bad_patch) is not None
            resp = await client.patch("/v1/me/keep-warm", headers=headers, json=bad_patch)
            assert resp.status_code == 422, (bad_patch, resp.status_code, resp.text)

        # Stored document is unchanged after every rejected patch.
        assert store.get(user)["settings"]["keep_warm"] == seeded

        # Explicit null clears target levels while preserving untouched entries.
        clear_resp = await client.patch(
            "/v1/me/keep-warm",
            headers=headers,
            json={
                "layers": {
                    "corner": None,
                    "hosts": {"host-a": None},
                    "agents": {"harness:codex-native": None},
                    "cells": {"host-a": {"harness:ag-acp": None}, "host-b": None},
                }
            },
        )
        assert clear_resp.status_code == 200, clear_resp.text
        layers = clear_resp.json()["layers"]
        assert layers["corner"] == {}
        assert layers["hosts"] == {"host-b": {"maxSeconds": 10800}}
        assert layers["agents"] == {"harness:claude-native": {"main": True, "child": True}}
        assert layers["cells"] == {"host-a": {"harness:claude-native": {"maxSeconds": 28800}}}
        assert layers["hostWins"] == {"host-a": True}


@pytest.mark.asyncio
async def test_keep_warm_empty_patch_writes_nothing_and_first_write_carries_legacy_collab(
    db_uri: str,
    runtime_init: None,
) -> None:
    """Empty patch writes no namespace; any first write carries legacy session_collab rows."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    snapshot_calls: list[str] = []

    def _snapshot(
        owner: str,
    ) -> tuple[set[KeepWarmIdentity], set[str], list[tuple[str, str]]]:
        snapshot_calls.append(owner)
        return (
            {KeepWarmIdentity("agent-claude", "claude-native")},
            {"host-a"},
            [("agent-claude", "claude")],
        )

    app = FastAPI()
    app.include_router(
        create_keep_warm_router(store, _HeaderAuth(), conversion_snapshot=_snapshot),
        prefix="/v1",
    )

    # 1. Empty patch creates no keep_warm namespace and does not suppress legacy migration.
    empty_user = "empty-patch@example.test"
    store.patch_namespace(
        empty_user,
        "session_collab",
        {
            "enabled": True,
            "childKeepWarmEnabled": True,
            "childKeepWarmClaudeIntervalSeconds": 2400,
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        empty_resp = await client.patch(
            "/v1/me/keep-warm", headers={"x-test-user": empty_user}, json={}
        )
        assert empty_resp.status_code == 200, empty_resp.text
        assert empty_resp.json()["present"] is False
        assert empty_resp.json()["document"] is None
        assert snapshot_calls == []
        assert "keep_warm" not in store.get(empty_user)["settings"]
        assert (
            migrate_legacy_keep_warm(store, empty_user, [("agent-claude", "claude")], 1700000000)
            is True
        )

        # 2. First write with only hostOfflineArchiveSeconds carries legacy session_collab rows.
        archive_user = "archive-only@example.test"
        store.patch_namespace(
            archive_user,
            "session_collab",
            {
                "enabled": True,
                "childKeepWarmEnabled": True,
                "childKeepWarmClaudeIntervalSeconds": 2400,
            },
        )
        archive_resp = await client.patch(
            "/v1/me/keep-warm",
            headers={"x-test-user": archive_user},
            json={"hostOfflineArchiveSeconds": 7200},
        )
        assert archive_resp.status_code == 200, archive_resp.text
        assert snapshot_calls == [archive_user]
        doc = store.get(archive_user)["settings"]["keep_warm"]
        assert doc["hostOfflineArchiveSeconds"] == 7200
        assert "migratedFromLegacyAt" in doc
        assert doc["agents"]["agent-claude"]["child"] is True
        assert doc["agents"]["agent-claude"]["intervalSeconds"] == 2400
        resolved = read_keep_warm_settings(store, archive_user)
        assert resolved.host_offline_archive_s == 7200
        claude_row = keep_warm_row(resolved, agent_id="agent-claude", harness="claude-native")
        assert claude_row.child is True
        assert claude_row.interval_s == 2400


@pytest.mark.asyncio
async def test_keep_warm_patch_conversion_decides_under_lock_across_concurrent_shape_change(
    db_uri: str,
    runtime_init: None,
) -> None:
    """Locked write converts with real inputs even if the doc changes shape after request start."""
    store = SqlAlchemyUserPreferencesStore(db_uri)
    identities = {
        KeepWarmIdentity("agent-claude", "claude-native"),
        KeepWarmIdentity("agent-ag", "ag-acp"),
    }
    hosts = {"host-a"}

    def _snapshot(
        _owner: str,
    ) -> tuple[set[KeepWarmIdentity], set[str], list[tuple[str, str]]]:
        return (identities, hosts, [("agent-claude", "claude")])

    original_update = store.update_keep_warm
    pre_lock_hook: list[Any] = []

    def _raced_update(*args: Any, **kwargs: Any) -> tuple[Any, Any]:
        if pre_lock_hook:
            hook = pre_lock_hook.pop(0)
            hook()
        return original_update(*args, **kwargs)

    store.update_keep_warm = _raced_update  # type: ignore[method-assign]
    app = FastAPI()
    app.include_router(
        create_keep_warm_router(store, _HeaderAuth(), conversion_snapshot=_snapshot),
        prefix="/v1",
    )

    ag_patch = {
        "layers": {
            "cells": {
                "host-a": {
                    "harness:ag-acp": {"main": False, "child": False, "coldAfterSeconds": 0}
                }
            }
        }
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Starts layered, flips to legacy before the locked write -> converts with real inputs.
        user_a = "race-to-legacy@example.test"
        store.patch_namespace(
            user_a,
            "keep_warm",
            {"layers": {"corner": {}, "hosts": {}, "agents": {}, "cells": {}, "hostWins": {}}},
        )

        def _flip_to_legacy() -> None:
            legacy_doc = {
                "agents": {
                    "agent-claude": {
                        "main": True,
                        "child": True,
                        "intervalSeconds": 3000,
                        "maxSeconds": 14400,
                    }
                }
            }
            with store._write_session("test_flip_to_legacy") as session:
                store._upsert_row(
                    session,
                    user_id=user_a,
                    key="settings.keep_warm",
                    value=json.dumps(legacy_doc),
                )
                session.commit()

        pre_lock_hook.append(_flip_to_legacy)
        resp_a = await client.patch(
            "/v1/me/keep-warm", headers={"x-test-user": user_a}, json=ag_patch
        )
        assert resp_a.status_code == 200, resp_a.text
        resolved_a = read_keep_warm_settings(store, user_a)
        assert resolved_a.layers is not None
        claude_a = keep_warm_row(
            resolved_a, host_id="host-a", agent_id="agent-claude", harness="claude-native"
        )
        assert claude_a.main is True
        assert claude_a.child is True
        assert claude_a.interval_s == 3000
        ag_a = keep_warm_row(resolved_a, host_id="host-a", agent_id="agent-ag", harness="ag-acp")
        assert ag_a.main is False
        assert ag_a.child is False
        assert ag_a.cold_after_s == 0

        # 2. Starts legacy, flips to layered before the locked write -> merges into layered doc.
        user_b = "race-to-layered@example.test"
        store.patch_namespace(
            user_b,
            "keep_warm",
            {"agents": {"agent-claude": {"main": False, "child": False}}},
        )

        def _flip_to_layered() -> None:
            store.patch_namespace(
                user_b,
                "keep_warm",
                {
                    "layers": {
                        "corner": {"keepMeta": "layered"},
                        "hosts": {},
                        "agents": {"agent-claude": {"main": True, "child": True}},
                        "cells": {},
                        "hostWins": {},
                    }
                },
            )

        pre_lock_hook.append(_flip_to_layered)
        resp_b = await client.patch(
            "/v1/me/keep-warm", headers={"x-test-user": user_b}, json=ag_patch
        )
        assert resp_b.status_code == 200, resp_b.text
        doc_b = store.get(user_b)["settings"]["keep_warm"]
        assert doc_b["layers"]["corner"]["keepMeta"] == "layered"
        resolved_b = read_keep_warm_settings(store, user_b)
        claude_b = keep_warm_row(
            resolved_b, host_id="host-a", agent_id="agent-claude", harness="claude-native"
        )
        assert claude_b.main is True
        assert claude_b.child is True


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
