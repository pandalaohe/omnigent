"""Server integration tests for agent_controls API, preferences isolation, and AG Omni auto."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from omnigent.agent_controls import (
    AGY_STAMPED_SETTING_LABEL_KEY,
    PERMISSION_ENTRY_LABEL_KEY,
    decode_permission_entry_label,
)
from omnigent.db.db_models import SqlPreference
from omnigent.db.utils import builtin_agent_id
from omnigent.runtime import pending_elicitations
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes._antigravity_elicitation import to_elicitation_params
from omnigent.server.routes._sessions.common import set_server_runner_router
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

pytestmark = pytest.mark.usefixtures("runtime_init")


def _make_app(
    tmp_path: Path,
    db_uri: str | None = None,
) -> tuple[Any, SqlAlchemyUserPreferencesStore, SqlAlchemyConversationStore]:
    uri = db_uri or f"sqlite:///{tmp_path / 'test.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    agent_store = SqlAlchemyAgentStore(uri)
    file_store = SqlAlchemyFileStore(uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    prefs_store = SqlAlchemyUserPreferencesStore(uri)
    app = create_app(
        conversation_store=conv_store,
        agent_store=agent_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        user_preferences_store=prefs_store,
    )
    return app, prefs_store, conv_store


def test_agent_controls_endpoint_patch_and_reset(tmp_path: Path, db_uri: str) -> None:
    app, _prefs, _convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        resp = client.get("/v1/agent-controls")
        assert resp.status_code == 200
        body = resp.json()
        assert body["unreadable"] is False
        assert "omni-auto" in body["tiers"]
        ag_entries = {e["id"]: e for e in body["agents"]["antigravity-native"]["entries"]}
        assert ag_entries["auto"]["label"] == "Auto"
        assert ag_entries["auto"]["description"] == "Antigravity's official Auto mode"
        assert ag_entries["omni-auto"]["label"] == "Omni auto"
        assert ag_entries["omni-auto"]["base"] == "accept-edits"
        pi_entries = {e["id"]: e for e in body["agents"]["pi-native"]["entries"]}
        assert pi_entries["auto"]["label"] == "Omni auto"
        assert pi_entries["auto"]["description"] == (
            "Allow tools by default; the auto reviewer, then you, decide severe-risk calls;"
            " no OS sandbox"
        )
        assert "omni-auto" not in pi_entries
        pi_sdk_entries = {e["id"]: e for e in body["agents"]["pi"]["entries"]}
        assert pi_sdk_entries["auto"]["description"] == pi_entries["auto"]["description"]
        claude_entries = {e["id"]: e for e in body["agents"]["claude-native"]["entries"]}
        assert "auto" in claude_entries
        assert claude_entries["auto"]["description"] == "Claude's official Auto mode"
        assert "omni-auto" not in claude_entries
        claude_sdk_entries = {e["id"]: e for e in body["agents"]["claude-sdk"]["entries"]}
        assert claude_sdk_entries["auto"]["description"] == (
            "Auto-runs; a classifier blocks risky actions; pre-approves Omnigent tools"
        )
        for codex_key in ("codex-native", "codex"):
            codex_entries = {e["id"]: e for e in body["agents"][codex_key]["entries"]}
            assert codex_entries["read-only"]["description"] == (
                "Read files only; approval required to edit files or access the internet"
            )

        # Edit AG auto mode and hide plan
        patch_resp = client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {
                        "antigravity-native": {
                            "permission": {
                                "entries": {"auto": {"native": {"mode": "custom-auto"}}},
                                "hidden": ["plan"],
                            }
                        }
                    },
                }
            },
        )
        assert patch_resp.status_code == 200

        updated = client.get("/v1/agent-controls").json()
        ag_after = {e["id"]: e for e in updated["agents"]["antigravity-native"]["entries"]}
        assert updated["agents"]["antigravity-native"]["customized"] is True
        assert ag_after["auto"]["mode"] == "custom-auto"
        assert ag_after["auto"]["source"] == "custom"
        assert "unverified" in ag_after["auto"]["marks"]
        assert "start_only" in ag_after["auto"]["marks"]
        assert ag_after["plan"]["hidden"] is True

        # Reject invalid Codex mode id with helpful error
        bad = client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {
                        "codex-native": {
                            "permission": {
                                "entries": {"approve-for-me": {"native": {"mode": "unknown"}}}
                            }
                        }
                    },
                }
            },
        )
        assert bad.status_code == 422
        assert "use Launch arguments" in bad.json()["detail"]

        # Reset via null restores defaults
        reset = client.patch("/v1/me/preferences/agent_controls", json={"value": None})
        assert reset.status_code == 200
        restored = client.get("/v1/agent-controls").json()
        assert restored["agents"]["antigravity-native"]["customized"] is False


def test_corrupt_agent_controls_row_isolated_and_resettable(tmp_path: Path, db_uri: str) -> None:
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        # Save another namespace + valid agent_controls
        r1 = client.patch("/v1/me/preferences/context_indicator", json={"value": "always"})
        assert r1.status_code == 200
        r2 = client.patch(
            "/v1/me/preferences/agent_controls",
            json={"value": {"version": 1, "agents": {}}},
        )
        assert r2.status_code == 200

        # Corrupt the stored bytes for settings.agent_controls directly in DB
        with prefs._write_session("corrupt_test_row") as session:
            session.execute(
                update(SqlPreference)
                .where(
                    SqlPreference.user_id == RESERVED_USER_LOCAL,
                    SqlPreference.key == "settings.agent_controls",
                )
                .values(value="{not-valid-json")
            )

        # Other preferences still read and patch normally
        me = client.get("/v1/me")
        assert me.status_code == 200
        assert me.json()["preferences"]["settings"]["context_indicator"] == "always"
        assert "agent_controls" not in me.json()["preferences"]["settings"]

        # /v1/agent-controls reports unreadable=True and serves built-ins
        controls = client.get("/v1/agent-controls").json()
        assert controls["unreadable"] is True
        assert any(
            e["id"] == "omni-auto" for e in controls["agents"]["antigravity-native"]["entries"]
        )

        # Reset (value=null) deletes the corrupt row without decoding
        reset = client.patch("/v1/me/preferences/agent_controls", json={"value": None})
        assert reset.status_code == 200
        after_reset = client.get("/v1/agent-controls").json()
        assert after_reset["unreadable"] is False

        # Valid JSON with malformed fields in DB still keeps /v1/me & sibling writes healthy
        with prefs._write_session("malformed_field_row") as session:
            session.execute(
                update(SqlPreference)
                .where(
                    SqlPreference.user_id == RESERVED_USER_LOCAL,
                    SqlPreference.key == "settings.context_indicator",
                )
                .values(value='"always"')
            )
        client.patch(
            "/v1/me/preferences/agent_controls",
            json={"value": {"version": 1}},
        )
        with prefs._write_session("malformed_field_row_write") as session:
            session.execute(
                update(SqlPreference)
                .where(
                    SqlPreference.user_id == RESERVED_USER_LOCAL,
                    SqlPreference.key == "settings.agent_controls",
                )
                .values(value='{"version":1,"tiers":{"omni-auto":{"answerer":["bad"]}}}')
            )
        assert client.get("/v1/me").status_code == 200
        assert (
            client.patch(
                "/v1/me/preferences/context_indicator", json={"value": "auto"}
            ).status_code
            == 200
        )
        lenient_snap = client.get("/v1/agent-controls").json()
        assert lenient_snap["unreadable"] is False
        assert any("answerer" in w for w in lenient_snap["warnings"])


def test_session_create_permission_mode_and_ag_omni_auto(tmp_path: Path, db_uri: str) -> None:
    app, _prefs, convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        # Override claude-native "auto" -> custom mode "my-auto"
        client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {
                        "claude-native": {
                            "permission": {"entries": {"auto": {"native": {"mode": "my-auto"}}}}
                        }
                    },
                }
            },
        )
        claude_id = builtin_agent_id("claude-native-ui")
        created_claude = client.post(
            "/v1/sessions",
            json={"agent_id": claude_id, "permission_mode": "auto"},
        )
        assert created_claude.status_code == 201, created_claude.text
        c_conv = convs.get_conversation(created_claude.json()["id"])
        assert c_conv is not None
        assert c_conv.terminal_launch_args == ["--permission-mode", "my-auto"]

        # Create AG session at omni-auto via permission_tier
        ag_id = builtin_agent_id("antigravity-native-ui")
        created_ag = client.post(
            "/v1/sessions",
            json={"agent_id": ag_id, "permission_tier": "omni-auto"},
        )
        assert created_ag.status_code == 201, created_ag.text
        ag_json = created_ag.json()
        assert ag_json["permission_tier"] == "accept-edits"
        assert ag_json["permission_entry"] == "omni-auto"
        ag_conv = convs.get_conversation(ag_json["id"])
        assert ag_conv is not None
        assert PERMISSION_ENTRY_LABEL_KEY in ag_conv.labels
        assert AGY_STAMPED_SETTING_LABEL_KEY in ag_conv.labels
        decoded = decode_permission_entry_label(ag_conv.labels[PERMISSION_ENTRY_LABEL_KEY])
        assert decoded is not None and decoded["tier"] == "omni-auto"

        # Create Pi session at omni-auto -> maps to Pi's internal "auto"
        pi_id = builtin_agent_id("pi-native-ui")
        created_pi = client.post(
            "/v1/sessions",
            json={"agent_id": pi_id, "permission_tier": "omni-auto"},
        )
        assert created_pi.status_code == 201, created_pi.text
        assert created_pi.json()["permission_tier"] == "auto"

        # Agent-originated create resolving to bypassPermissions is refused (Scenario 9)
        client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {
                        "claude-native": {
                            "permission": {
                                "entries": {"default": {"native": {"mode": "bypassPermissions"}}}
                            }
                        }
                    },
                }
            },
        )
        refused = client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent"},
            json={"reasoning_effort": "high", "agent_id": claude_id, "permission_mode": "default"},
        )
        assert refused.status_code == 400
        assert "skips approval" in refused.text


@pytest.mark.asyncio
async def test_ag_omni_auto_elicitation_hook_allows_benign_and_escalates_severe(
    tmp_path: Path, db_uri: str
) -> None:
    app, _prefs, _convs = _make_app(tmp_path, db_uri)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        ag_id = builtin_agent_id("antigravity-native-ui")
        created = await client.post(
            "/v1/sessions",
            json={"agent_id": ag_id, "permission_tier": "omni-auto"},
        )
        assert created.status_code == 201
        session_id = created.json()["id"]

        # 0. Before runner launch-confirm, benign command MUST park (not auto-accept)
        benign_params = to_elicitation_params(
            {
                "kind": "permission",
                "trajectory_id": "traj-1",
                "step_index": 1,
                "spec": {
                    "resource": {"action": "command", "target": "pwd"},
                    "actionDescription": "Running pwd",
                },
            }
        )
        unconfirmed_task = asyncio.create_task(
            client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json={
                    "elicitation_id": "elicit_agy_before_confirm",
                    "params": benign_params.model_dump(mode="json"),
                },
            )
        )
        deadline_pre = time.monotonic() + 3.0
        while (
            not any(
                ev.get("elicitation_id") == "elicit_agy_before_confirm"
                for ev in pending_elicitations.snapshot_for(session_id)
            )
            and time.monotonic() < deadline_pre
        ):
            await asyncio.sleep(0.02)
        assert any(
            ev.get("elicitation_id") == "elicit_agy_before_confirm"
            for ev in pending_elicitations.snapshot_for(session_id)
        )
        await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "approval",
                "data": {"elicitation_id": "elicit_agy_before_confirm", "action": "accept"},
            },
        )
        pre_resp = await asyncio.wait_for(unconfirmed_task, timeout=5.0)
        assert pre_resp.status_code == 200

        # Confirm AG's launched base tier as ready
        confirm = await client.post(
            f"/v1/sessions/{session_id}/hooks/agent-control-launch-confirm",
            json={"tier": "accept-edits"},
        )
        assert confirm.status_code == 200, confirm.text

        # 1. After confirmation, benign command is answered once immediately by rules
        res = await client.post(
            f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
            json={
                "elicitation_id": "elicit_agy_benign_1",
                "params": benign_params.model_dump(mode="json"),
            },
        )
        assert res.status_code == 200
        assert res.json()["action"] == "accept"
        assert res.json().get("_meta") is None

        # 2. Severe command (rm -rf /) parks as a pending elicitation for the user
        severe_params = to_elicitation_params(
            {
                "kind": "permission",
                "trajectory_id": "traj-1",
                "step_index": 2,
                "spec": {
                    "resource": {"action": "command", "target": "rm -rf /"},
                    "actionDescription": "Deleting root",
                },
            }
        )
        hook_task = asyncio.create_task(
            client.post(
                f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
                json={
                    "elicitation_id": "elicit_agy_severe_2",
                    "params": severe_params.model_dump(mode="json"),
                },
            )
        )
        deadline = time.monotonic() + 5.0
        while (
            not any(
                ev.get("elicitation_id") == "elicit_agy_severe_2"
                for ev in pending_elicitations.snapshot_for(session_id)
            )
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.02)
        pending = pending_elicitations.snapshot_for(session_id)
        assert any(ev.get("elicitation_id") == "elicit_agy_severe_2" for ev in pending)

        verdict = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "approval",
                "data": {
                    "elicitation_id": "elicit_agy_severe_2",
                    "action": "decline",
                },
            },
        )
        assert verdict.status_code == 202, verdict.text
        severe_resp = await asyncio.wait_for(hook_task, timeout=5.0)
        assert severe_resp.status_code == 200
        assert severe_resp.json()["action"] == "decline"


def test_ag_live_switch_to_and_from_omni_auto(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult

    app, _prefs, convs = _make_app(tmp_path, db_uri)
    forwarded: list[dict[str, Any]] = []

    async def _fake_forward(
        session_id: str,
        runner_router: Any,
        payload: dict[str, Any],
        timeout_s: float = 5.0,
        **_kwargs: Any,
    ) -> _RunnerForwardResult:
        del session_id, runner_router, timeout_s
        forwarded.append(payload)
        return _RunnerForwardResult(
            status_code=200,
            body=json.dumps(
                {
                    "committed": True,
                    "transaction_id": payload["transaction_id"],
                    "permission_tier": payload["permission_mode"],
                    "tier_revision": payload["revision"],
                    "permission_tiers_capability": "permission_tiers_v1",
                }
            ),
        )

    monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", _fake_forward)

    with TestClient(app) as client:
        set_server_runner_router(object())
        try:
            ag_id = builtin_agent_id("antigravity-native-ui")
            created = client.post(
                "/v1/sessions",
                json={"agent_id": ag_id, "permission_tier": "ask"},
            )
            assert created.status_code == 201
            session_id = created.json()["id"]
            rev = created.json()["permission_tier_revision"]

            # Switch ask -> omni-auto (runner receives base tier accept-edits)
            sw1 = client.patch(
                f"/v1/sessions/{session_id}",
                json={"permission_mode": "omni-auto", "expected_permission_tier_revision": rev},
            )
            assert sw1.status_code == 200, sw1.text
            assert sw1.json()["permission_tier"] == "accept-edits"
            assert sw1.json()["permission_entry"] == "omni-auto"
            assert forwarded[-1]["permission_mode"] == "accept-edits"
            rev2 = sw1.json()["permission_tier_revision"]

            # Switch omni-auto -> plan (runner receives plan, composite label cleared)
            sw2 = client.patch(
                f"/v1/sessions/{session_id}",
                json={"permission_mode": "plan", "expected_permission_tier_revision": rev2},
            )
            assert sw2.status_code == 200, sw2.text
            assert sw2.json()["permission_tier"] == "plan"
            assert sw2.json()["permission_entry"] is None
            assert forwarded[-1]["permission_mode"] == "plan"
            conv = convs.get_conversation(session_id)
            assert conv is not None
            assert conv.labels.get(PERMISSION_ENTRY_LABEL_KEY, "") == ""
        finally:
            set_server_runner_router(None)


def test_agent_control_fallback_hook_records_failure_and_notice(
    tmp_path: Path, db_uri: str
) -> None:
    app, _prefs, convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        ag_id = builtin_agent_id("antigravity-native-ui")

        # Unstamped built-in session cannot record a fallback failure (tampering boundary)
        unstamped = client.post(
            "/v1/sessions",
            json={"agent_id": ag_id, "permission_tier": "auto"},
        )
        assert unstamped.status_code == 201
        rejected = client.post(
            f"/v1/sessions/{unstamped.json()['id']}/hooks/agent-control-fallback",
            json={"host": "workstation-01", "message": "spoofed"},
        )
        assert rejected.status_code == 400

        # Customised entry stamps a fallback plan -> fallback hook derives entry from stamp
        patch_r = client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {
                        "antigravity-native": {
                            "permission": {
                                "entries": {"auto": {"native": {"mode": "future-auto"}}}
                            }
                        }
                    },
                }
            },
        )
        assert patch_r.status_code == 200
        created = client.post(
            "/v1/sessions",
            json={"agent_id": ag_id, "permission_tier": "auto"},
        )
        assert created.status_code == 201
        session_id = created.json()["id"]

        hook = client.post(
            f"/v1/sessions/{session_id}/hooks/agent-control-fallback",
            json={
                "host": "workstation-01",
                "message": "unknown mode 'future-auto'",
                "retry_succeeded": True,
            },
        )
        assert hook.status_code == 200, hook.text
        assert hook.json()["recorded"] is True
        assert "workstation-01" in hook.json()["notice"]

        snap = client.get("/v1/agent-controls").json()
        ag_auto = next(
            e for e in snap["agents"]["antigravity-native"]["entries"] if e["id"] == "auto"
        )
        assert "failed" in ag_auto["marks"]
        assert ag_auto["failure"]["host"] == "workstation-01"
        assert "future-auto" in ag_auto["failure"]["message"]

        items = convs.list_items(session_id).data
        assert any(
            "future-auto" in json.dumps(getattr(item, "data", {}), default=str) for item in items
        )


def test_agent_controls_allow_terminals_api_mcp_refusal_and_init_refresh(
    tmp_path: Path, db_uri: str
) -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    import httpx

    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.routes._sessions.helpers import resolve_session_allow_terminals
    from omnigent.server.runner_session_init import RunnerSessionInitializer

    app, prefs, convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        # Default is on for all agents.
        initial = client.get("/v1/agent-controls")
        assert initial.status_code == 200
        assert initial.json()["agents"]["pi-native"]["allow_terminals"] is True
        assert initial.json()["agents"]["claude-native"]["allow_terminals"] is True

        pi_id = builtin_agent_id("pi-native-ui")
        claude_id = builtin_agent_id("claude-native-ui")
        sdk_id = builtin_agent_id("claude-sdk")
        pi_sess = client.post("/v1/sessions", json={"agent_id": pi_id})
        claude_sess = client.post("/v1/sessions", json={"agent_id": claude_id})
        sdk_sess = client.post("/v1/sessions", json={"agent_id": sdk_id})
        assert pi_sess.status_code == 201
        assert claude_sess.status_code == 201
        assert sdk_sess.status_code == 201
        pi_sid = pi_sess.json()["id"]
        claude_sid = claude_sess.json()["id"]
        sdk_sid = sdk_sess.json()["id"]

        # Turn off terminal use for pi-native only.
        patch_off = client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {"pi-native": {"allow_terminals": False}},
                }
            },
        )
        assert patch_off.status_code == 200, patch_off.text
        after_off = client.get("/v1/agent-controls").json()
        assert after_off["agents"]["pi-native"]["allow_terminals"] is False
        assert after_off["agents"]["claude-native"]["allow_terminals"] is True

        # Direct MCP terminal calls on pi-native are refused clearly before dispatch.
        captured_runner_calls: list[dict[str, object]] = []

        async def _fake_runner_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            captured_runner_calls.append(payload)
            return httpx.Response(
                200,
                json={"result": {"output": json.dumps({"status": "ok"})}},
            )

        fake_client = httpx.AsyncClient(
            transport=httpx.MockTransport(_fake_runner_handler),
            base_url="http://runner.invalid",
        )
        from omnigent.runtime import set_runner_client

        fake_router = MagicMock()
        fake_router.get_client = AsyncMock(return_value=fake_client)
        fake_router.get_client_for_session = AsyncMock(return_value=fake_client)

        set_server_runner_router(fake_router)
        set_runner_client(fake_client)
        try:
            for tool_name in (
                "sys_terminal_launch",
                "sys_terminal_send",
                "sys_terminal_request_access",
                "sys_terminal_read",
                "sys_terminal_list",
                "sys_terminal_close",
            ):
                resp = client.post(
                    f"/v1/sessions/{pi_sid}/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": {}},
                    },
                )
                assert resp.status_code == 200
                body = resp.json()
                assert "error" in body, f"{tool_name} should be refused for pi-native: {body}"
                assert "Terminal tools are disabled" in body["error"]["message"]
                assert "pi-native" in body["error"]["message"]
            assert captured_runner_calls == []

            # Another agent (claude-native) is unaffected and reaches runner dispatch.
            claude_resp = client.post(
                f"/v1/sessions/{claude_sid}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "sys_terminal_list", "arguments": {}},
                },
            )
            assert claude_resp.status_code == 200
            assert "error" not in claude_resp.json()
            assert len(captured_runner_calls) == 1

            # RunnerSessionInitializer tracks allow_terminals staleness across flips.
            conv_pi = convs.get_conversation(pi_sid)
            assert conv_pi is not None
            conv_pi.runner_id = "runner-1"

            init_payloads: list[dict[str, object]] = []

            async def _init_handler(request: httpx.Request) -> httpx.Response:
                init_payloads.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"ok": True})

            init_client = httpx.AsyncClient(
                transport=httpx.MockTransport(_init_handler),
                base_url="http://runner.invalid",
            )
            initializer = RunnerSessionInitializer(
                TunnelRegistry(),
                server_version="test",
                allow_terminals_resolver=lambda c: resolve_session_allow_terminals(
                    c,
                    conversation_store=convs,
                    user_preferences_store=prefs,
                ),
            )

            async def _exercise_init() -> None:
                r1 = await initializer.initialize(conv_pi, init_client, timeout=5.0)
                assert r1.status_code == 200
                assert init_payloads[-1]["session_init"]["snapshot"]["allow_terminals"] is False
                assert await initializer.allow_terminals_flag_stale(conv_pi, init_client) is False

                # Re-enable terminals for pi-native -> flag becomes stale and re-init sends True.
                client.patch(
                    "/v1/me/preferences/agent_controls",
                    json={
                        "value": {"version": 1, "agents": {"pi-native": {"allow_terminals": True}}}
                    },
                )
                assert await initializer.allow_terminals_flag_stale(conv_pi, init_client) is True
                r2 = await initializer.initialize(conv_pi, init_client, timeout=5.0)
                assert r2.status_code == 200
                assert init_payloads[-1]["session_init"]["snapshot"]["allow_terminals"] is True
                assert await initializer.allow_terminals_flag_stale(conv_pi, init_client) is False

                # Alternate prompt paths (scheduled/initial_items) call shared dispatch without
                # allow_terminals: it must resolve the owner's saved False (never reopen to True)
                # and omit the key when no server resolver is registered.
                from omnigent.server.routes._sessions.helpers import (
                    set_server_allow_terminals_resolver,
                )
                from omnigent.server.routes._sessions.orchestration import (
                    _dispatch_session_event_to_runner_impl,
                )
                from omnigent.server.schemas import SessionEventInput

                client.patch(
                    "/v1/me/preferences/agent_controls",
                    json={
                        "value": {
                            "version": 1,
                            "agents": {"pi-native": {"allow_terminals": False}},
                        }
                    },
                )
                dispatched_bodies: list[dict[str, object]] = []

                async def _dispatch_handler(request: httpx.Request) -> httpx.Response:
                    dispatched_bodies.append(json.loads(request.content.decode("utf-8")))
                    return httpx.Response(200, json={"accepted": True})

                dispatch_client = httpx.AsyncClient(
                    transport=httpx.MockTransport(_dispatch_handler),
                    base_url="http://runner.invalid",
                )
                conv_sdk = convs.get_conversation(sdk_sid)
                assert conv_sdk is not None
                client.patch(
                    "/v1/me/preferences/agent_controls",
                    json={
                        "value": {
                            "version": 1,
                            "agents": {
                                "pi-native": {"allow_terminals": False},
                                "claude-sdk": {"allow_terminals": False},
                            },
                        }
                    },
                )
                await _dispatch_session_event_to_runner_impl(
                    conv_sdk.id,
                    conv_sdk,
                    SessionEventInput(
                        type="message",
                        data={"role": "user", "content": [{"type": "input_text", "text": "ping"}]},
                    ),
                    convs,
                    dispatch_client,
                    agent_name="claude-sdk",
                    file_store=None,
                    artifact_store=None,
                )
                assert dispatched_bodies[-1]["allow_terminals"] is False

                # Legacy session-init fallback (used by scheduled fires without initializer)
                # also resolves live allow_terminals from the server resolver, and honors
                # routed concrete harnesses when conv.harness_override == "auto".
                from omnigent.server.routes._sessions.helpers import (
                    resolve_server_session_allow_terminals,
                )
                from omnigent.server.routes._sessions.orchestration import (
                    _ensure_runner_session_initialized,
                )

                legacy_init_payloads: list[dict[str, object]] = []

                async def _legacy_init_handler(request: httpx.Request) -> httpx.Response:
                    legacy_init_payloads.append(json.loads(request.content.decode("utf-8")))
                    return httpx.Response(200, json={"session_id": conv_sdk.id})

                legacy_init_client = httpx.AsyncClient(
                    transport=httpx.MockTransport(_legacy_init_handler),
                    base_url="http://runner.invalid",
                )
                await _ensure_runner_session_initialized(
                    conv_sdk.id,
                    conv_sdk,
                    legacy_init_client,
                    convs,
                    initializer=None,
                )
                assert (
                    legacy_init_payloads[-1]["session_init"]["snapshot"]["allow_terminals"]
                    is False
                )

                import dataclasses

                auto_conv = dataclasses.replace(conv_sdk, harness_override="auto")
                assert (
                    await resolve_server_session_allow_terminals(
                        auto_conv, harness_override="pi-native"
                    )
                    is False
                )
                assert (
                    await resolve_server_session_allow_terminals(
                        auto_conv, harness_override="codex-native"
                    )
                    is True
                )

                set_server_allow_terminals_resolver(None)
                await _ensure_runner_session_initialized(
                    conv_sdk.id,
                    conv_sdk,
                    legacy_init_client,
                    convs,
                    initializer=None,
                )
                assert (
                    "allow_terminals" not in legacy_init_payloads[-1]["session_init"]["snapshot"]
                )
                await _dispatch_session_event_to_runner_impl(
                    conv_sdk.id,
                    conv_sdk,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": "ping2"}],
                        },
                    ),
                    convs,
                    dispatch_client,
                    agent_name="claude-sdk",
                    file_store=None,
                    artifact_store=None,
                )
                assert "allow_terminals" not in dispatched_bodies[-1]

            asyncio.run(_exercise_init())
        finally:
            set_runner_client(None)
            set_server_runner_router(None)


def test_agent_controls_patch_refuses_chained_and_cyclic_model_maps(
    tmp_path: Path, db_uri: str
) -> None:
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        chain_resp = client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {"codex-native": {"model": {"map": {"A": "B", "B": "C"}}}},
                }
            },
        )
        assert chain_resp.status_code == 422, chain_resp.text
        assert "B is itself mapped; map A straight to the final model" in chain_resp.text

        cycle_resp = client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {"codex-native": {"model": {"map": {"A": "B", "B": "A"}}}},
                }
            },
        )
        assert cycle_resp.status_code == 422, cycle_resp.text
        assert "cycle" in cycle_resp.text

        # Legacy stored chains written directly to DB are skipped when reading controls.
        seed_resp = client.patch(
            "/v1/me/preferences/agent_controls",
            json={"value": {"version": 1, "agents": {}}},
        )
        assert seed_resp.status_code == 200
        with prefs._write_session("legacy_chain_row") as session:
            session.execute(
                update(SqlPreference)
                .where(
                    SqlPreference.user_id == RESERVED_USER_LOCAL,
                    SqlPreference.key == "settings.agent_controls",
                )
                .values(
                    value=json.dumps(
                        {
                            "version": 1,
                            "agents": {"codex-native": {"model": {"map": {"A": "B", "B": "C"}}}},
                        }
                    )
                )
            )

        snapshot = client.get("/v1/agent-controls").json()
        assert snapshot["agents"]["codex-native"]["model_map"] == {"B": "C"}
        assert any("Ignored chained" in w for w in snapshot["warnings"])


def test_agent_controls_patch_refuses_alias_chain_and_skips_in_snapshot(
    tmp_path: Path, db_uri: str
) -> None:
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        prefs.patch_namespace("local", "model_provider_aliases", {"pairs": [["old", "new"]]})
        resp = client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {"codex-native": {"model": {"map": {"A": "old/B", "new/B": "C"}}}},
                }
            },
        )
        assert resp.status_code == 422, resp.text
        assert "old/B (alias of new/B) is itself mapped; map A straight to the final model" in (
            resp.text
        )

        seed_resp = client.patch(
            "/v1/me/preferences/agent_controls",
            json={"value": {"version": 1, "agents": {}}},
        )
        assert seed_resp.status_code == 200
        with prefs._write_session("legacy_alias_chain_row") as session:
            session.execute(
                update(SqlPreference)
                .where(
                    SqlPreference.user_id == RESERVED_USER_LOCAL,
                    SqlPreference.key == "settings.agent_controls",
                )
                .values(
                    value=json.dumps(
                        {
                            "version": 1,
                            "agents": {
                                "codex-native": {"model": {"map": {"A": "old/B", "new/B": "C"}}}
                            },
                        }
                    )
                )
            )
        snapshot = client.get("/v1/agent-controls").json()
        assert snapshot["agents"]["codex-native"]["model_map"] == {"new/B": "C"}
        assert any("Ignored chained" in w for w in snapshot["warnings"])


def test_reset_then_stale_document_cannot_restore_model_failure(
    tmp_path: Path, db_uri: str
) -> None:
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        url = "/v1/me/preferences/agent_controls"
        document = {"version": 1, "agents": {"codex-native": {"model": {"map": {"A": "B"}}}}}
        assert client.patch(url, json={"value": document}).status_code == 200
        prefs.record_agent_control_failure(
            RESERVED_USER_LOCAL,
            harness="codex-native",
            entry_id="model:A",
            host="box",
            message="B missing",
            date_str="2026-12-01",
            expected_model_target="B",
        )
        stale = prefs.read_agent_controls(RESERVED_USER_LOCAL)[0]
        assert stale is not None and stale["failures"]["codex-native"]["model:A"]
        assert client.patch(url, json={"value": None}).status_code == 200
        response = client.patch(url, json={"value": stale})
        assert response.status_code == 200, response.text
        restored = prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {}
        assert restored["agents"] == document["agents"]
        assert "failures" not in restored


def test_model_failure_requires_matching_raw_target(tmp_path: Path, db_uri: str) -> None:
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        url = "/v1/me/preferences/agent_controls"

        def save(target: str) -> None:
            response = client.patch(
                url,
                json={
                    "value": {
                        "version": 1,
                        "agents": {
                            "codex-native": {"model": {"map": {"A": target}}},
                        },
                    }
                },
            )
            assert response.status_code == 200, response.text

        def failure(target: str) -> None:
            prefs.record_agent_control_failure(
                RESERVED_USER_LOCAL,
                harness="codex-native",
                entry_id="model:A",
                host="box",
                message="failed",
                date_str="2026-12-01",
                expected_model_target=target,
            )

        failure("alias/B")  # Missing namespace must not be recreated.
        assert prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] is None
        save("alias/B")
        failure("canonical/B")  # A concrete catalog alias is not the configured target.
        assert "failures" not in (prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {})
        save("C")
        failure("alias/B")  # Late failure for the old target.
        assert "failures" not in (prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {})
        failure("C")
        assert (prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {})["failures"][
            "codex-native"
        ]["model:A"]


def test_concurrent_patch_cannot_restore_a_retargeted_model_marker(
    tmp_path: Path, db_uri: str
) -> None:
    """M6: a second stale client re-sending A -> C cannot resurrect A's old marker."""
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        assert (
            client.patch(
                "/v1/me/preferences/agent_controls",
                json={
                    "value": {
                        "version": 1,
                        "agents": {"codex-native": {"model": {"map": {"A": "B"}}}},
                    }
                },
            ).status_code
            == 200
        )
        prefs.record_agent_control_failure(
            RESERVED_USER_LOCAL,
            harness="codex-native",
            entry_id="model:A",
            host="box",
            message="B missing",
            date_str="2026-12-01",
            expected_model_target="B",
        )
        fetched = prefs.read_agent_controls(RESERVED_USER_LOCAL)[0]
        assert fetched is not None
        carried_failures = fetched["failures"]
        retarget = {
            "version": 1,
            "agents": {"codex-native": {"model": {"map": {"A": "C"}}}},
        }

        # Client 1 retargets A and sends the marker it fetched.
        first = client.patch(
            "/v1/me/preferences/agent_controls",
            json={"value": {**retarget, "failures": carried_failures}},
        )
        assert first.status_code == 200, first.text
        assert "failures" not in (prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {})

        # Client 2 still holds the pre-retarget document and sends the SAME
        # retarget with the SAME stale marker. The locked row now says A -> C,
        # so the marker must not come back.
        second = client.patch(
            "/v1/me/preferences/agent_controls",
            json={"value": {**retarget, "failures": carried_failures}},
        )
        assert second.status_code == 200, second.text
        after = prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {}
        assert "failures" not in after
        assert after["agents"]["codex-native"]["model"]["map"] == {"A": "C"}

        # An unchanged rule still keeps its marker (the preserve rule is intact).
        prefs.record_agent_control_failure(
            RESERVED_USER_LOCAL,
            harness="codex-native",
            entry_id="model:A",
            host="box",
            message="C missing",
            date_str="2026-12-01",
            expected_model_target="C",
        )
        kept = prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {}
        assert kept["failures"]["codex-native"]["model:A"]["message"] == "C missing"
        same_rule = client.patch(
            "/v1/me/preferences/agent_controls",
            json={"value": {**retarget, "failures": kept["failures"]}},
        )
        assert same_rule.status_code == 200, same_rule.text
        final = prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {}
        assert final["failures"]["codex-native"]["model:A"]["message"] == "C missing"


def test_round_trip_patch_and_initialize_drop_stale_model_failure_markers(
    tmp_path: Path, db_uri: str
) -> None:
    """M6: round-tripping incoming failures drops stale model:<key> after delete or retarget."""
    app, prefs, _convs = _make_app(tmp_path, db_uri)
    with TestClient(app) as client:
        assert (
            client.patch(
                "/v1/me/preferences/agent_controls",
                json={
                    "value": {
                        "version": 1,
                        "agents": {"codex-native": {"model": {"map": {"A": "B"}}}},
                    }
                },
            ).status_code
            == 200
        )
        prefs.record_agent_control_failure(
            RESERVED_USER_LOCAL,
            harness="codex-native",
            entry_id="model:A",
            host="box",
            message="B missing",
            date_str="2026-12-01",
            expected_model_target="B",
        )
        saved_with_failure = prefs.read_agent_controls(RESERVED_USER_LOCAL)[0]
        assert saved_with_failure is not None
        stale_failures = saved_with_failure["failures"]

        # Retargeting A -> C while round-tripping the old failures block clears model:A.
        retarget_resp = client.patch(
            "/v1/me/preferences/agent_controls",
            json={
                "value": {
                    "version": 1,
                    "agents": {"codex-native": {"model": {"map": {"A": "C"}}}},
                    "failures": stale_failures,
                }
            },
        )
        assert retarget_resp.status_code == 200, retarget_resp.text
        assert "failures" not in (prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {})

        # Deleting rule A while round-tripping old failures also clears model:A.
        prefs.record_agent_control_failure(
            RESERVED_USER_LOCAL,
            harness="codex-native",
            entry_id="model:A",
            host="box",
            message="C missing",
            date_str="2026-12-01",
            expected_model_target="C",
        )
        carried = (prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {})["failures"]
        delete_resp = client.patch(
            "/v1/me/preferences/agent_controls",
            json={"value": {"version": 1, "agents": {}, "failures": carried}},
        )
        assert delete_resp.status_code == 200, delete_resp.text
        assert "failures" not in (prefs.read_agent_controls(RESERVED_USER_LOCAL)[0] or {})

        # Initializer also strips orphaned model:<key> markers.
        init_env = prefs.initialize(
            "fresh-user",
            {
                "version": 1,
                "settings": {
                    "agent_controls": {
                        "version": 1,
                        "agents": {},
                        "failures": {
                            "codex-native": {
                                "model:A": {
                                    "host": "box",
                                    "date": "2026-12-01",
                                    "message": "stale",
                                }
                            }
                        },
                    }
                },
            },
        )
        assert "failures" not in init_env["settings"]["agent_controls"]
