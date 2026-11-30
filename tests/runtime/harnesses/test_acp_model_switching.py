"""Real harness and ACP subprocesses preserve a session across model switches."""

from __future__ import annotations

import json
import shlex
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from omnigent.runner.app import _build_spawn_env_from_spec
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.spec.types import AgentSpec, ExecutorSpec, ProviderAuth

_FAKE_ACP_AGENT = r"""
import json
import os
import sys
import threading

record_path, protocol, *options = sys.argv[1:]
failure = options[0] if options else ""
failed_once = False
model = "model-a"
mode = "plan" if failure == "initial-plan" else "review"
effort = "low"
session_id = "fake-" + str(os.getpid())
turn = 0

def send(value):
    print(json.dumps(value), flush=True)

def apply_late_effort(request_id, value):
    global effort
    effort = value
    with open(record_path, "a") as record:
        record.write(json.dumps({"pid": os.getpid(), "method": "fixture/effort_applied"}) + "\n")
    send({"jsonrpc": "2.0", "id": request_id, "result": {"configOptions": model_options()}})

def model_options():
    options = [{"id": "model", "currentValue": model,
                "options": [{"value": value} for value in ("model-a", "model-b", "model-c")]}]
    if protocol == "mode-config":
        options.append({"id": "agent-mode", "category": "mode", "currentValue": mode,
                        "options": [{"value": "review", "name": "Review"},
                                    {"value": "go", "name": "Go"}]})
    if failure.startswith("live-controls"):
        options.append({"id": "think", "category": "thought_level", "type": "select",
                        "currentValue": effort, "options": [{"value": "low"}, {"value":
                        "high" if model == "model-b" else "medium"}]})
    return options

for line in sys.stdin:
    request = json.loads(line)
    with open(record_path, "a") as record:
        record.write(json.dumps({"pid": os.getpid(), **request}) + "\n")
    method, params = request.get("method"), request.get("params", {})
    refuse_mode = failure == "mode-notify-refusal" or (
        failure == "mode-multiple-readbacks" and turn == 0
    )
    if refuse_mode and method in ("session/set_mode", "session/set_config_option"):
        if protocol == "mode-config":
            update = {"sessionUpdate": "config_option_update", "configOptions": model_options()}
        else:
            update = {"sessionUpdate": "current_mode_update", "currentModeId": mode}
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"sessionId": session_id, "update": update}})
        send({"jsonrpc": "2.0", "id": request["id"], "result": {}})
        continue
    if method in ("session/set_model", "session/set_config_option") and not failed_once:
        if failure == "reject-once":
            failed_once = True
            send({"jsonrpc": "2.0", "id": request["id"],
                  "error": {"code": -32000, "message": "model temporarily unavailable"}})
            continue
        if failure == "different-echo-once":
            failed_once = True
            send({"jsonrpc": "2.0", "id": request["id"],
                  "result": {"configOptions": model_options()}})
            continue
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {}}
        if protocol.startswith("mode-"):
            result["_meta"] = {"omnigent": {"start_efforts": ["low", "high"]}}
    elif method == "session/new":
        model = params.get("model", model)
        result = {"sessionId": session_id}
        if protocol == "catalog":
            result["models"] = {
                "currentModelId": model,
                "availableModels": [
                    {"modelId": value} for value in ("model-a", "model-b", "model-c")
                ],
            }
        else:
            result["configOptions"] = model_options()
        if protocol == "mode-legacy":
            result["modes"] = {"currentModeId": mode, "availableModes": [
                {"id": "review", "name": "Review"}, {"id": "go", "name": "Go"}]}
    elif method == "session/set_model" and protocol == "catalog":
        assert params["sessionId"] == session_id
        model = params["modelId"]
        result = {}
    elif method == "session/set_config_option" and protocol in ("config", "mode-config"):
        assert params["sessionId"] == session_id
        if params.get("configId") == "agent-mode":
            mode = params["value"]
        elif params.get("configId") == "think":
            if failure == "live-controls-timeout" and not failed_once:
                failed_once = True
                late_reply = threading.Timer(
                    19, apply_late_effort, args=(request["id"], params["value"])
                )
                late_reply.start()
                continue
            effort = params["value"]
        else:
            model = params["value"]
            effort = "low"
        result = {"configOptions": model_options()}
    elif method == "session/set_mode" and protocol == "mode-legacy":
        mode = params["modeId"]
        result = {"modes": {"currentModeId": mode}}
    elif method == "session/prompt":
        assert params["sessionId"] == session_id
        turn += 1
        if failure == "mode-multiple-readbacks" and turn == 1:
            mode = "manual"
            update = ({"sessionUpdate": "config_option_update", "configOptions": model_options()}
                      if protocol == "mode-config" else
                      {"sessionUpdate": "current_mode_update", "currentModeId": mode})
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": session_id, "update": update}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": f"turn={turn};model={model};mode={mode}"}}}})
        result = {"stopReason": "end_turn"}
    else:
        send({"jsonrpc": "2.0", "id": request["id"],
              "error": {"code": -32601, "message": "unsupported method"}})
        continue
    send({"jsonrpc": "2.0", "id": request["id"], "result": result})
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protocol", "failure"),
    [
        ("mode-config", "live-controls"),
        ("catalog", "live-controls"),
        ("mode-config", "live-controls-timeout"),
    ],
)
async def test_acp_idle_settings_keep_the_session_and_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: str, failure: str
) -> None:
    """Apply through the harness socket and retain the same ACP session and history."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    script = tmp_path / "fake_acp.py"
    script.write_text(_FAKE_ACP_AGENT)
    record = tmp_path / "requests.jsonl"
    command = shlex.join([sys.executable, str(script), str(record), protocol, failure])
    env = {"HARNESS_ACP_COMMAND": command, "HARNESS_ACP_OMNIGENT_MCP": "0"}
    session = "conv_acp_idle_switch"
    endpoint = f"/v1/sessions/{session}/acp-settings"
    with tempfile.TemporaryDirectory(
        prefix="acp-pm-", dir="/tmp" if sys.platform != "win32" else None
    ) as socket_root:
        manager = HarnessProcessManager(tmp_parent=Path(socket_root))
        await manager.start(sweep_orphans=False)
        try:
            client = await manager.get_client(session, "acp", env=env)
            response = await client.post(endpoint, json={"model": "model-b"})
            assert response.json() == {"state": "deferred"}
            assert not record.exists()
            response = await client.post(
                f"/v1/sessions/{session}/events",
                json={"type": "message", "role": "user", "model": "fixture", "content": "First"},
            )
            assert "turn=1;model=model-a" in response.text
            proposed = {"model": "model-b"}
            if protocol == "mode-config":
                rejected = await client.post(endpoint, json={**proposed, "effort": "medium"})
                assert rejected.status_code == 400
                assert "not advertised" in rejected.json()["detail"]
                actual = await client.get("/v1/model-options")
                active = next(item for item in actual.json()["models"] if item["isActive"])
                assert active["acpSettings"] == {
                    "model": "model-a",
                    "effort": "low",
                    "permission_mode": "review",
                }
                proposed.update(effort="high", permission_mode="go")
            if failure == "live-controls-timeout":
                timeout = await client.post(endpoint, json=proposed, timeout=35)
                assert timeout.status_code == 504, timeout.text
                actual = await client.get("/v1/model-options")
                active = next(item for item in actual.json()["models"] if item["isActive"])
                assert active["acpSettings"] == {
                    "model": "model-a",
                    "effort": "low",
                    "permission_mode": "review",
                }
            applied = await client.post(endpoint, json=proposed)
            assert applied.status_code == 200, applied.text
            assert applied.json()["state"] == "applied"
            for key, value in proposed.items():
                assert applied.json()[key] == value
            duplicate = await client.post(endpoint, json=proposed)
            assert duplicate.json()["state"] == "unchanged"
            switched_client = await manager.get_client(
                session, "acp", env={**env, "HARNESS_ACP_MODEL": "model-b"}
            )
            assert switched_client is client
            response = await client.post(
                f"/v1/sessions/{session}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "fixture",
                    "content": "Second",
                    "model_override": "model-b",
                    **(
                        {"session_mode": "go", "reasoning": {"effort": "high"}}
                        if protocol == "mode-config"
                        else {}
                    ),
                },
            )
            assert "turn=2;model=model-b" in response.text
            reset = {"model": None, "effort": None}
            applied = await client.post(endpoint, json=reset)
            assert applied.status_code == 200, applied.text
            assert applied.json()["model"] == "model-a"
            if protocol == "mode-config":
                assert applied.json()["effort"] == "low"
        finally:
            await manager.shutdown()
    requests = [json.loads(line) for line in record.read_text().splitlines()]
    assert len({entry["pid"] for entry in requests}) == 1
    assert sum(entry.get("method") == "session/new" for entry in requests) == 1
    assert sum(entry.get("method") == "session/prompt" for entry in requests) == 2
    if failure == "live-controls-timeout":
        late_index = next(
            i for i, entry in enumerate(requests) if entry["method"] == "fixture/effort_applied"
        )
        assert requests[late_index + 1]["params"] | {"sessionId": None} == {
            "sessionId": None,
            "configId": "model",
            "value": "model-a",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protocol", "failure", "inference_bound"),
    [
        ("config", "", False),
        ("catalog", "", False),
        ("config", "reject-once", False),
        ("catalog", "reject-once", False),
        ("config", "different-echo-once", False),
        ("config", "", True),
    ],
)
async def test_acp_picker_switch_and_reset_preserve_process_and_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    failure: str,
    inference_bound: bool,
) -> None:
    """Picks, retries, and reset preserve the session without wrong-model turns."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "test-gateway": {
                        "kind": "gateway",
                        "openai": {
                            "base_url": "https://gateway.invalid/v1",
                            "api_key_ref": "env:UNSET_FAKE_GATEWAY_KEY",
                            "models": {
                                "default": "model-a",
                                "fast": "model-b",
                                "large": "model-c",
                            },
                        },
                    }
                }
            }
        )
    )
    if inference_bound:
        config = yaml.safe_load((tmp_path / "config.yaml").read_text())
        config["inference"] = {
            "harnesses": {
                "acp:fake": {
                    "provider": "test-gateway",
                    "default_model": "model-a",
                    "model_allowlist": ["model-a", "model-b", "model-c"],
                }
            }
        }
        profile = tmp_path / "profile.json"
        profile.write_text(json.dumps(config))
        monkeypatch.setenv("OMNIGENT_INFERENCE_CONFIG", str(profile))
    script = tmp_path / "fake_acp.py"
    script.write_text(_FAKE_ACP_AGENT)
    record_path = tmp_path / "requests.jsonl"
    spec = AgentSpec(
        spec_version=1,
        name="test-acp",
        instructions="Test agent",
        executor=ExecutorSpec(
            type="omnigent",
            auth=ProviderAuth(name="test-gateway"),
            config={
                "harness": "acp:fake",
                "acp_agent": {
                    "name": "Fake ACP",
                    "command": shlex.join(
                        [sys.executable, str(script), str(record_path), protocol, failure]
                    ),
                    "send_model": True,
                    "omnigent_mcp": False,
                },
            },
        ),
    )
    # macOS Unix sockets need a shorter path than pytest's default temp root.
    with tempfile.TemporaryDirectory(
        prefix="acp-pm-", dir="/tmp" if sys.platform != "win32" else None
    ) as socket_root:
        manager = HarnessProcessManager(tmp_parent=Path(socket_root))
        await manager.start(sweep_orphans=False)
        first_client = None
        first_pid = None
        try:
            turn = 0
            picks = (
                ("model-b", "model-c", "model-c", None)
                if failure
                else ("model-b", "model-c", None)
            )
            for attempt, override in enumerate(picks, start=1):
                env = _build_spawn_env_from_spec(spec, "acp:fake", model_override=override)
                assert env is not None and env["HARNESS_ACP_DEFAULT_MODEL"] == "model-a"
                client = await manager.get_client("conv_acp_switch", "acp", env=env)
                pid = manager._entries["conv_acp_switch"].process.pid
                if first_client is None:
                    first_client, first_pid = client, pid
                assert client is first_client
                assert pid == first_pid
                response = await client.post(
                    "/v1/sessions/conv_acp_switch/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "model": "test-acp",
                        "content": f"Attempt {attempt}",
                        "model_override": override,
                    },
                )
                response.raise_for_status()
                if failure and attempt == 2:
                    assert "event: response.failed" in response.text
                    assert "ACP model selection failed" in response.text
                    assert "No prompt was sent" in response.text
                    requests = [json.loads(line) for line in record_path.read_text().splitlines()]
                    assert sum(r.get("method") == "session/prompt" for r in requests) == 1
                    continue
                turn += 1
                assert "event: response.completed" in response.text
                assert f"turn={turn};model={override or 'model-a'}" in response.text
        finally:
            await manager.shutdown()

    requests = [json.loads(line) for line in record_path.read_text().splitlines()]
    assert len({request["pid"] for request in requests}) == 1
    new_sessions = [request for request in requests if request.get("method") == "session/new"]
    assert len(new_sessions) == 1
    assert new_sessions[0]["params"]["model"] == "model-b"
    switch_method = "session/set_model" if protocol == "catalog" else "session/set_config_option"
    switches = [
        request["params"] for request in requests if request.get("method") == switch_method
    ]
    model_field = "modelId" if protocol == "catalog" else "value"
    expected_switches = ["model-c", "model-c", "model-a"] if failure else ["model-c", "model-a"]
    assert [switch[model_field] for switch in switches] == expected_switches
    assert len({switch["sessionId"] for switch in switches}) == 1
    assert sum(r.get("method") == "session/prompt" for r in requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["config", "catalog"])
async def test_acp_history_resume_first_turn_applies_session_model_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
) -> None:
    """A history_resume turn on ACP switches to the session's model_override before prompt."""
    import asyncio
    from typing import Any

    import httpx

    from omnigent.entities import Conversation
    from omnigent.runner import create_runner_app
    from omnigent.runner.app import _session_histories_ref
    from omnigent.runner.session_init_protocol import build_runner_session_init_payload

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    script = tmp_path / "fake_acp.py"
    script.write_text(_FAKE_ACP_AGENT)
    record_path = tmp_path / "requests.jsonl"
    session_id = f"conv_acp_replay_{protocol}"
    agent_id = "ag_acp_replay"
    _session_histories_ref.pop(session_id, None)

    # send_model=False and no configured default_model mirrors ag-acp:
    # session/new starts on the agent's initial default ("model-a") and
    # HARNESS_ACP_DEFAULT_MODEL is "". The runner replay turn must still
    # forward model_override so AcpExecutor calls set_config_option/set_model
    # before sending session/prompt.
    spec = AgentSpec(
        spec_version=1,
        name="test-acp-replay",
        instructions="Test agent",
        executor=ExecutorSpec(
            type="omnigent",
            config={
                "harness": "acp:fake",
                "acp_agent": {
                    "name": "Fake ACP",
                    "command": shlex.join(
                        [sys.executable, str(script), str(record_path), protocol, ""]
                    ),
                    "send_model": False,
                    "omnigent_mcp": False,
                },
            },
        ),
    )

    class _PrePersistedServerClient:
        class _Resp:
            status_code = 200

            def __init__(self, payload: dict[str, Any]) -> None:
                self._payload = payload

            def json(self) -> dict[str, Any]:
                return self._payload

            def raise_for_status(self) -> None:
                pass

        async def get(self, url: str, **kwargs: Any) -> _Resp:
            del kwargs
            if url.rstrip("/").endswith("/items"):
                return self._Resp(
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": "msg_replay_001",
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "first turn"}],
                            }
                        ],
                        "has_more": False,
                    }
                )
            return self._Resp({})

        async def post(self, url: str, **kwargs: Any) -> _Resp:
            del url, kwargs
            return self._Resp({})

        async def patch(self, url: str, **kwargs: Any) -> _Resp:
            del url, kwargs
            return self._Resp({})

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        return spec

    with tempfile.TemporaryDirectory(
        prefix="acp-pm-", dir="/tmp" if sys.platform != "win32" else None
    ) as socket_root:
        manager = HarnessProcessManager(tmp_parent=Path(socket_root))
        await manager.start(sweep_orphans=False)
        try:
            app = create_runner_app(
                process_manager=manager,
                spec_resolver=_resolver,
                server_client=_PrePersistedServerClient(),  # type: ignore[arg-type]
            )
            conv = Conversation(
                id=session_id,
                agent_id=agent_id,
                runner_id="runner_test",
                created_at=0,
                updated_at=0,
                root_conversation_id=session_id,
                model_override="model-b",
            )
            payload = build_runner_session_init_payload(
                conv,
                server_version="0.0.0-test",
                suppress_recovery_turn=False,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testrunner",
            ) as client:
                init_resp = await client.post("/v1/sessions", json=payload)
                assert init_resp.status_code == 201, init_resp.text
                assert init_resp.json()["recovery_turn"] == "history_resume"
                turn = app.state.active_turns.get(session_id)
                assert turn is not None
                await asyncio.wait_for(turn, timeout=30)
        finally:
            _session_histories_ref.pop(session_id, None)
            await manager.shutdown()

    requests = [json.loads(line) for line in record_path.read_text().splitlines()]
    methods = [req.get("method") for req in requests]
    switch_method = "session/set_model" if protocol == "catalog" else "session/set_config_option"
    model_field = "modelId" if protocol == "catalog" else "value"
    assert switch_method in methods, f"expected {switch_method} before prompt; got {methods}"
    assert methods.index(switch_method) < methods.index("session/prompt")
    switches = [req["params"] for req in requests if req.get("method") == switch_method]
    assert [switch[model_field] for switch in switches] == ["model-b"]
    assert sum(method == "session/prompt" for method in methods) == 1
