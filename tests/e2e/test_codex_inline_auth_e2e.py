"""Real Codex requests authenticate to the endpoint declared by inline auth."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
import tomllib
from pathlib import Path

import pytest

from omnigent.harnesses.codex_native.app_server import resolve_native_codex_launch
from omnigent.inner.codex_harness import _build_codex_executor
from omnigent.inner.executor import ExecutorConfig, ExecutorError, TurnComplete
from omnigent.runtime.workflow import _build_codex_spawn_env
from omnigent.spec.types import AgentSpec, ApiKeyAuth, ExecutorSpec
from tests.e2e._codex_loopback_resume import LoopbackResponsesProvider
from tests.e2e._harness_probes import cli_unavailable_reason
from tests.e2e.test_codex_gateway_stale_bearer_e2e import FRESH_TOKEN, _FakeGateway


@pytest.mark.posix_only
@pytest.mark.timeout(90)
@pytest.mark.parametrize("selection", ["launch", "turn", "default"])
async def test_sdk_model_selection_reaches_subscription_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str
) -> None:
    reason = cli_unavailable_reason("codex")
    if reason is not None:
        pytest.skip(f"requires a runnable 'codex' CLI; {reason}")

    source_home = tmp_path / "codex-home"
    source_home.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    default_model = "relay/default-model"
    selected_model = "relay/selected-model"
    expected_model = default_model if selection == "default" else selected_model
    gateway = LoopbackResponsesProvider()
    thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    thread.start()
    try:
        source_config = source_home / "config.toml"
        original = (
            f'model = "{default_model}"\n'
            f'openai_base_url = "{gateway.base_url}"\n'
            "analytics.enabled = false\n"
        )
        source_config.write_text(original)
        (source_home / "auth.json").write_text('{"OPENAI_API_KEY": "test-only-credential"}')
        (tmp_path / "config.yaml").write_text(
            "providers:\n"
            "  subscription:\n"
            "    kind: subscription\n"
            "    cli: codex\n"
            "    default: true\n"
        )
        spec = AgentSpec(
            spec_version=1,
            name="relay-probe",
            instructions="Say hello.",
            skills_filter="none",
            executor=ExecutorSpec(
                type="omnigent",
                config={"harness": "codex", "web_search": False},
                model=selected_model if selection == "launch" else None,
            ),
        )
        env = _build_codex_spawn_env(spec, cwd=tmp_path)
        assert env["HARNESS_CODEX_MODEL_PROVIDER"] == "openai"
        assert "HARNESS_CODEX_GATEWAY" not in env
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        executor = _build_codex_executor()
        try:
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": "hello?", "session_id": "relay-probe"}],
                    [],
                    spec.instructions,
                    ExecutorConfig(model=selected_model if selection == "turn" else None),
                )
            ]
            assert not [event for event in events if isinstance(event, ExecutorError)]
            assert any(isinstance(event, TurnComplete) for event in events)
            assert {request["model"] for request in gateway.requests} == {expected_model}
            assert (
                executor._session_states["relay-probe"].app_session._thread_model == expected_model
            )
            private_home = executor._session_states["relay-probe"].app_session._codex_home_dir
            assert (
                tomllib.loads((private_home / "config.toml").read_text())["model"]
                == expected_model
            )
        finally:
            await executor.close()
        assert source_config.read_text() == original
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join(timeout=5)


@pytest.mark.posix_only
@pytest.mark.timeout(90)
@pytest.mark.parametrize("harness", ["codex", "codex-native"])
async def test_inline_auth_reaches_endpoint_with_expected_bearer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    """Both launch paths complete a turn using only the spec's key and endpoint."""
    reason = cli_unavailable_reason("codex")
    if reason is not None:
        pytest.skip(f"requires a runnable 'codex' CLI; {reason}")
    codex_path = shutil.which("codex")
    assert codex_path is not None

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    gateway = _FakeGateway()
    thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    thread.start()
    try:
        (tmp_path / "config.yaml").write_text(
            json.dumps(
                {
                    "providers": {
                        "other": {
                            "kind": "key",
                            "default": True,
                            "openai": {
                                "base_url": f"{gateway.host}/other",
                                "api_key": "wrong-provider-key",
                            },
                        }
                    }
                }
            )
        )
        spec = AgentSpec(
            spec_version=1,
            name="inline-auth-probe",
            instructions="Say hello.",
            skills_filter="none",
            executor=ExecutorSpec(
                type="omnigent",
                config={"harness": harness},
                model="mock-model",
                auth=ApiKeyAuth(api_key=FRESH_TOKEN, base_url=f"{gateway.host}/v1"),
            ),
        )
        if harness == "codex":
            env = _build_codex_spawn_env(spec, cwd=tmp_path)
            # Never let a regression send this probe to a real provider.
            assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{gateway.host}/v1"
            for name, value in env.items():
                monkeypatch.setenv(name, value)
            monkeypatch.setenv("HARNESS_CODEX_ENABLE_WEB_SEARCH", "false")
            executor = _build_codex_executor()
            try:
                events = [
                    event
                    async for event in executor.run_turn(
                        [{"role": "user", "content": "hello?", "session_id": "inline-auth"}],
                        [],
                        spec.instructions,
                    )
                ]
            finally:
                await executor.close()
            assert not [event for event in events if isinstance(event, ExecutorError)]
            completions = [event for event in events if isinstance(event, TurnComplete)]
            assert len(completions) == 1
            assert completions[0].response == "gateway says hello"
        else:
            launch = resolve_native_codex_launch(model=spec.executor.model, spec=spec)
            config = tomllib.loads("\n".join(launch.config_overrides))
            provider = config["model_providers"][config["model_provider"]]
            assert provider["base_url"] == f"{gateway.host}/v1"
            args = [codex_path, "exec", "--skip-git-repo-check", "--ephemeral", "--json"]
            for override in launch.config_overrides:
                args.extend(["-c", override])
            args.append("Say hello.")
            result = await asyncio.to_thread(
                subprocess.run,
                args,
                cwd=tmp_path,
                env={
                    "PATH": os.environ["PATH"],
                    "CODEX_HOME": str(codex_home),
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                capture_output=True,
                text=True,
                timeout=45,
            )
            assert result.returncode == 0, result.stderr
            assert "gateway says hello" in result.stdout

        assert gateway.auth_headers_seen
        assert set(gateway.auth_headers_seen) == {f"Bearer {FRESH_TOKEN}"}
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join(timeout=5)
