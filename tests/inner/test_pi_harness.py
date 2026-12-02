"""
Tests for the ``harness: pi`` wrap shape.

Mirror of ``tests/inner/test_codex_harness.py`` and
``tests/inner/test_claude_sdk_harness.py`` — verifies the wrap
module has the same shape (registry entry, FastAPI app routes,
env-var-driven lazy executor construction). Does NOT exercise
the real Pi CLI; the inner ``PiExecutor.__init__`` is mocked so
the tests pass without a ``pi`` binary on PATH.

End-to-end pi verification (real CLI, real API) lives in the
e2e suite, gated on the binary being available.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from omnigent.inner import pi_harness
from omnigent.runtime.harnesses import _HARNESS_MODULES


@pytest.mark.asyncio
async def test_pi_idle_event_callback_uses_bound_relay_without_active_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from omnigent.harnesses.claude_native.bridge import start_tool_relay
    from omnigent.harnesses.pi_native import bridge as pi_bridge
    from omnigent.inner.pi_executor import PiExecutor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    bridge_dir = pi_bridge.prepare_bridge_dir("bound-session")
    forwarded: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        forwarded.append(request)
        return httpx.Response(200, json={"pi_cache_warming_allowed": True})

    async def unused_tool(_name: str, _arguments: dict[str, object]) -> dict[str, object]:
        return {}

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://server"
    ) as client:
        relay = start_tool_relay(
            bridge_dir=bridge_dir,
            tools=[],
            tool_executor=unused_tool,
            loop=asyncio.get_running_loop(),
            policy_client=client,
            session_id="bound-session",
        )
        try:
            executor = PiExecutor(pi_path="/usr/bin/pi")
            adapters: list[ExecutorAdapter] = []

            def capture_adapter(**kwargs: Any) -> ExecutorAdapter:
                adapter = ExecutorAdapter(**kwargs)
                adapters.append(adapter)
                return adapter

            monkeypatch.setattr(pi_harness, "ExecutorAdapter", capture_adapter)
            monkeypatch.setattr(pi_harness, "_build_pi_executor", lambda: executor)
            app = pi_harness.create_app()
            app.state.conversation_id = "bound-session"
            assert adapters[0]._ensure_executor() is executor
            assert not adapters[0]._in_flight
            assert executor._pi_session_event is not None
            assert await executor._pi_session_event(
                "bound-session", {"pi_cache_warming_probe": True}
            ) == {"pi_cache_warming_allowed": True}
            assert [request.url.path for request in forwarded] == [
                "/v1/sessions/bound-session/events"
            ]
            with pytest.raises(RuntimeError, match="another session"):
                await executor._pi_session_event("other-session", {"pi_cache_warming_probe": True})
        finally:
            relay.close()
    with pytest.raises(RuntimeError, match="relay unavailable"):
        assert executor._pi_session_event is not None
        await executor._pi_session_event("bound-session", {"pi_cache_warming_probe": True})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("relay_url", "relay_session", "token"),
    [
        ("http://example.invalid:8000", "bound-session", "placeholder"),
        ("http://127.0.0.1:8000/other", "bound-session", "placeholder"),
        ("http://127.0.0.1:8000", "other-session", "placeholder"),
        ("http://127.0.0.1:8000", "bound-session", ""),
    ],
)
async def test_pi_session_usage_rejects_untrusted_relay_advertisement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relay_url: str,
    relay_session: str,
    token: str,
) -> None:
    from omnigent.harnesses.pi_native import bridge as pi_bridge

    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    bridge_dir = pi_bridge.prepare_bridge_dir("bound-session")
    (bridge_dir / "tool_relay.json").write_text(
        json.dumps({"url": relay_url, "session_id": relay_session, "token": token}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="relay binding invalid"):
        await pi_harness._post_pi_session_usage("bound-session", {"context_tokens": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
async def test_idle_settings_route_authenticates_and_defers_busy_turns(monkeypatch, busy) -> None:
    from unittest.mock import AsyncMock

    import httpx

    from omnigent.inner.pi_executor import PiExecutor, _PiSessionState
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    executor = PiExecutor(pi_path="/usr/bin/pi")
    executor._apply_thinking_level = AsyncMock()
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="session")
    adapter._executor = executor
    executor._session_states["session"] = _PiSessionState(rpc=object())
    if busy:
        adapter._in_flight["active"] = object()
    monkeypatch.setattr(pi_harness, "ExecutorAdapter", lambda **kwargs: adapter)
    app = pi_harness.create_app()
    app.state.conversation_id = "session"
    app.state.harness_auth_token = "test-harness"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        denied = await client.post("/v1/sessions/session/settings", json={"effort": "high"})
        assert denied.status_code == 401
        accepted = await client.post(
            "/v1/sessions/session/settings",
            json={"effort": "high"},
            headers={"Authorization": "Bearer test-harness"},
        )
        assert accepted.status_code == 200
        assert accepted.json() == {"applied": not busy}
    assert executor._apply_thinking_level.await_count == (0 if busy else 1)


def test_harness_module_registered_in_module_registry() -> None:
    """``"pi"`` resolves to the harness module path.

    Without this entry, the runner subprocess can't find the wrap
    when AP-side tries to spawn it for a ``harness: pi`` spec.
    """
    assert _HARNESS_MODULES.get("pi") == "omnigent.inner.pi_harness"


def test_create_app_returns_fastapi_with_required_routes() -> None:
    """``create_app()`` returns a FastAPI app exposing the harness API.

    Verifies the wrap successfully:
    - Imports the executor adapter + Pi executor module.
    - Builds the FastAPI app via ExecutorAdapter.build().
    - Mounts the standard harness routes.

    The actual PiExecutor is constructed lazily on the first
    turn (not at app build time), so this test passes without
    a real ``pi`` CLI on PATH.
    """
    app = pi_harness.create_app()
    paths = {route.path for route in app.routes}  # type: ignore[attr-defined]
    # Session-keyed harness API: liveness probe + single
    # discriminated-event endpoint per §The Harness API Subset.
    assert "/health" in paths
    assert "/v1/sessions/{conversation_id}/events" in paths
    assert "/v1/permission-tier/bootstrap" in paths


def test_permission_bootstrap_requires_harness_auth() -> None:
    app = pi_harness.create_app()
    app.state.conversation_id = "test-session"
    app.state.harness_auth_token = "test-token"
    with TestClient(app) as client:
        response = client.post(
            "/v1/permission-tier/bootstrap", json={"session_id": "test-session"}
        )
    assert response.status_code == 401


@pytest.mark.parametrize("phase", ["prepare", "configure"])
def test_scoped_prepare_uses_authenticated_harness_route_without_returning_capability(
    tmp_path, monkeypatch, phase
):
    from omnigent.inner.pi_executor import PiExecutor

    executor = PiExecutor(pi_path="/opt/bin/pi", permission_controlled=True)
    calls = []

    async def prepare(session_id, locator):
        calls.append((session_id, locator))
        return {"pid": 123, "started_at": 10.0, "handoff": str(locator)}

    async def configure(session_id, descriptor):
        calls.append((session_id, descriptor))

    async def bootstrap(_session_id):
        return True

    monkeypatch.setattr(executor, "prepare_scoped_bootstrap", prepare)
    monkeypatch.setattr(executor, "configure_scoped_bootstrap", configure)
    monkeypatch.setattr(executor, "bootstrap_permission_tier", bootstrap)
    monkeypatch.setattr(pi_harness, "_build_pi_executor", lambda: executor)
    app = pi_harness.create_app()
    app.state.conversation_id = "test-session"
    app.state.harness_auth_token = "test-token"
    locator = tmp_path / ("a" * 32 + ".json")
    value = str(locator) if phase == "prepare" else {"process_capability": "nonsecret-fixture"}
    payload = {
        "session_id": "test-session",
        "phase": phase,
        "handoff" if phase == "prepare" else "launcher": value,
    }
    with TestClient(app) as client:
        denied = client.post(
            "/v1/permission-tier/bootstrap",
            json=payload,
        )
        assert denied.status_code == 401
        assert calls == []
        response = client.post(
            "/v1/permission-tier/bootstrap",
            headers={"Authorization": "Bearer test-token"},
            json=payload,
        )
    assert response.status_code == 200
    if phase == "prepare":
        assert response.json() == {"pid": 123, "started_at": 10.0, "handoff": str(locator)}
        assert calls == [("test-session", locator)]
    else:
        assert response.json() == {"installed": True}
        assert calls == [("test-session", value)]


@pytest.mark.parametrize("failure", ["sdk", "ack", "scoped", "private", "unknown"])
def test_permission_bootstrap_reports_safe_startup_failure(tmp_path, monkeypatch, failure):
    from omnigent.inner.pi_executor import PiExecutor, PiPermissionBootstrapError
    from omnigent.inner.pi_settings import PiSdkLoaderUnavailableError

    executor = PiExecutor(pi_path="/opt/bin/pi", permission_controlled=True)

    async def fail_start(*args, **kwargs):
        if failure == "sdk":
            raise PiSdkLoaderUnavailableError
        if failure == "ack":
            raise PiPermissionBootstrapError("ack_mismatch (field=extension_sha256)")
        if failure == "scoped":
            raise PiPermissionBootstrapError("Pi scoped launcher transport unavailable")
        if failure == "private":
            raise PiPermissionBootstrapError("private host path and credential")
        raise OSError("private host path and credential must stay in logs")

    monkeypatch.setattr(executor, "_ensure_rpc", fail_start)
    monkeypatch.setattr(pi_harness, "_build_pi_executor", lambda: executor)
    app = pi_harness.create_app()
    app.state.conversation_id = "test-session"
    with TestClient(app) as client:
        response = client.post(
            "/v1/permission-tier/bootstrap", json={"session_id": "test-session"}
        )
    assert response.status_code == 503
    body = response.json()
    assert body["installed"] is False
    if failure == "sdk":
        assert body["error"] == "pi_sdk_loader_unavailable"
    elif failure == "ack":
        assert body["error"] == "pi_permission_bootstrap_failed"
        assert body["reason"] == "ack_mismatch (field=extension_sha256)"
    elif failure in ("scoped", "private"):
        assert body["error"] == "pi_permission_bootstrap_failed"
        assert body["reason"] == (
            "Pi scoped launcher transport unavailable" if failure == "scoped" else "unknown"
        )
    else:
        assert "private host path" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False])
async def test_recreated_pi_adapter_binds_trusted_conversation_before_turn(monkeypatch, bound):
    import asyncio

    from omnigent.inner.executor import MockExecutor, TurnComplete
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    adapters = []
    seen = []

    def capture_adapter(**kwargs):
        adapter = ExecutorAdapter(**kwargs)
        adapters.append(adapter)
        return adapter

    async def capture_turn(messages, tools, system_prompt, config=None):
        seen.append(messages[0]["session_id"])
        yield TurnComplete()

    executor = MockExecutor()
    monkeypatch.setattr(executor, "run_turn", capture_turn)
    monkeypatch.setattr(pi_harness, "_build_pi_executor", lambda: executor)
    monkeypatch.setattr(pi_harness, "ExecutorAdapter", capture_adapter)
    for _ in range(2):
        app = pi_harness.create_app()
        if bound:
            app.state.conversation_id = "trusted-pi-session"
        ctx = TurnContext(
            response_id="response",
            event_queue=asyncio.Queue(),
            cancelled=asyncio.Event(),
            session_id="trusted-pi-session",
        )
        request = CreateResponseRequest(model="test-agent", input="hello")
        if bound:
            await adapters[-1].run_turn(request, ctx)
        else:
            with pytest.raises(ValueError, match="trusted conversation"):
                await adapters[-1].run_turn(request, ctx)
    assert seen == (["trusted-pi-session"] * 2 if bound else [])


@pytest.mark.parametrize("value", [None, "true", "false"])
def test_executor_factory_reads_context_files(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("HARNESS_PI_CONTEXT_FILES", raising=False)
    else:
        monkeypatch.setenv("HARNESS_PI_CONTEXT_FILES", value)
    with patch("omnigent.inner.pi_harness.PiExecutor") as executor:
        pi_harness._build_pi_executor()
    assert executor.call_args.kwargs["context_files"] is (value != "false")


@pytest.mark.parametrize("mode", [None, "append", "replace"])
def test_executor_factory_reads_system_prompt_mode(
    monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    if mode is None:
        monkeypatch.delenv("HARNESS_PI_SYSTEM_PROMPT_MODE", raising=False)
    else:
        monkeypatch.setenv("HARNESS_PI_SYSTEM_PROMPT_MODE", mode)
    with patch("omnigent.inner.pi_harness.PiExecutor") as executor:
        pi_harness._build_pi_executor()
    assert executor.call_args.kwargs["system_prompt_mode"] == (mode or "append")


def test_executor_factory_reads_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Factory passes env-var values through to PiExecutor.

    Locks in the v1 config-flow contract: env vars set in AP's
    process before spawning the subprocess (which inherits
    them) are how the wrap learns its config. Verifies model,
    databricks, profile, cwd, pi_path all thread through.
    """
    monkeypatch.setenv("HARNESS_PI_MODEL", "test-model-id")
    monkeypatch.setenv("HARNESS_PI_GATEWAY", "true")
    monkeypatch.setenv("HARNESS_PI_DATABRICKS_PROFILE", "test-profile")
    monkeypatch.setenv("HARNESS_PI_GATEWAY_HOST", "https://example.databricks.com")
    monkeypatch.setenv(
        "HARNESS_PI_GATEWAY_BASE_URL",
        "https://example.databricks.com/ai-gateway/anthropic",
    )
    monkeypatch.setenv(
        "HARNESS_PI_GATEWAY_BASE_URLS",
        json.dumps(
            {
                "claude": "https://example.databricks.com/ai-gateway/anthropic",
                "openai": "https://example.databricks.com/ai-gateway/codex/v1",
            }
        ),
    )
    monkeypatch.setenv("HARNESS_PI_GATEWAY_OPENAI_WIRE_API", "responses")
    monkeypatch.setenv("HARNESS_PI_GATEWAY_AUTH_COMMAND", "printf token")
    monkeypatch.setenv("HARNESS_PI_GATEWAY_AUTH_REFRESH_INTERVAL_MS", "1234")
    monkeypatch.setenv("HARNESS_PI_CWD", "/tmp/test-cwd")
    monkeypatch.setenv("HARNESS_PI_PATH", "/usr/local/bin/pi")
    monkeypatch.delenv("OMNIGENT_PI_PATH", raising=False)

    captured: dict[str, Any] = {}

    def _fake_init(
        self: Any,
        *,
        cwd: str | None,
        os_env: Any,
        model: str | None,
        pi_path: str | None,
        gateway: bool,
        databricks_profile: str | None,
        gateway_host: str | None,
        base_url_override: str | None,
        base_urls_override: dict[str, str] | None,
        openai_wire_api: str | None,
        gateway_auth_command: str | None,
        gateway_auth_refresh_interval_ms: str | None,
        **_kwargs: Any,
    ) -> None:
        captured["cwd"] = cwd
        captured["os_env"] = os_env
        captured["model"] = model
        captured["pi_path"] = pi_path
        captured["gateway"] = gateway
        captured["databricks_profile"] = databricks_profile
        captured["gateway_host"] = gateway_host
        captured["base_url_override"] = base_url_override
        captured["base_urls_override"] = base_urls_override
        captured["openai_wire_api"] = openai_wire_api
        captured["gateway_auth_command"] = gateway_auth_command
        captured["gateway_auth_refresh_interval_ms"] = gateway_auth_refresh_interval_ms

    with patch(
        "omnigent.inner.pi_harness.PiExecutor.__init__",
        _fake_init,
    ):
        pi_harness._build_pi_executor()

    # Each env var threaded through to the corresponding
    # constructor kwarg.
    assert captured["model"] == "test-model-id"
    assert captured["gateway"] is True
    assert captured["databricks_profile"] == "test-profile"
    assert captured["gateway_host"] == "https://example.databricks.com"
    assert captured["base_url_override"] == "https://example.databricks.com/ai-gateway/anthropic"
    assert captured["base_urls_override"] == {
        "claude": "https://example.databricks.com/ai-gateway/anthropic",
        "openai": "https://example.databricks.com/ai-gateway/codex/v1",
    }
    assert captured["openai_wire_api"] == "responses"
    assert captured["gateway_auth_command"] == "printf token"
    assert captured["gateway_auth_refresh_interval_ms"] == "1234"
    assert captured["cwd"] == "/tmp/test-cwd"
    assert captured["pi_path"] == "/usr/local/bin/pi"
    # Default os_env when no HARNESS_PI_OS_ENV is set: the
    # parity-preserving caller_process + sandbox=none.
    os_env_value = captured["os_env"]
    assert os_env_value is not None
    assert os_env_value.type == "caller_process"
    assert os_env_value.sandbox is not None
    assert os_env_value.sandbox.type == "none"


def test_executor_factory_decodes_os_env_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_PI_OS_ENV`` decodes into the inner OSEnvSpec.

    Omnigent serializes ``spec.os_env`` via :func:`dataclasses.asdict`
    and JSON-encodes the result; the wrap must reconstruct an
    :class:`OSEnvSpec` (with nested sandbox spec) so
    :class:`PiExecutor` sees the same config a non-AP mode
    invocation would.
    """
    import json

    monkeypatch.setenv(
        "HARNESS_PI_OS_ENV",
        json.dumps(
            {
                "type": "caller_process",
                "cwd": "/tmp/projected-cwd",
                "sandbox": {
                    "type": "linux_bwrap",
                    "read_paths": ["/srv/data"],
                    "write_paths": None,
                    "write_files": None,
                    "allow_network": False,
                },
                "fork": False,
            }
        ),
    )

    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured["os_env"] = kwargs["os_env"]

    with patch(
        "omnigent.inner.pi_harness.PiExecutor.__init__",
        _fake_init,
    ):
        pi_harness._build_pi_executor()

    os_env_value = captured["os_env"]
    assert os_env_value is not None
    assert os_env_value.cwd == "/tmp/projected-cwd"
    assert os_env_value.sandbox is not None
    assert os_env_value.sandbox.type == "linux_bwrap"
    assert os_env_value.sandbox.allow_network is False
    assert os_env_value.sandbox.read_paths == ["/srv/data"]


@pytest.mark.parametrize(
    "raw_value,expected",
    [
        ("1", True),
        ("true", True),
        ("True", True),
        ("yes", True),
        ("0", False),
        ("false", False),
        ("", False),
        ("anything else", False),
    ],
)
def test_databricks_env_var_truthy_parsing(
    raw_value: str,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_PI_GATEWAY`` parses truthy strings only.

    Mirrors the claude-sdk and codex wraps' parsers so operators
    learn ONE set of truthy conventions, not five.
    """
    monkeypatch.setenv("HARNESS_PI_GATEWAY", raw_value)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.pi_harness.PiExecutor.__init__",
        _fake_init,
    ):
        pi_harness._build_pi_executor()

    assert captured["gateway"] is expected


@pytest.mark.parametrize(
    "raw_value, expected",
    [
        ('"all"', "all"),
        ('"none"', "none"),
        ('["alpha"]', ["alpha"]),
        ('["alpha","beta","gamma"]', ["alpha", "beta", "gamma"]),
    ],
)
def test_skills_filter_env_var_decodes(
    raw_value: str,
    expected: str | list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_PI_SKILLS_FILTER`` decodes JSON into ``str`` or
    ``list[str]``.

    Mirrors the claude-sdk and codex env-var bridges. Without
    this bridge the harness wrap falls back to the constructor's
    ``"all"`` default and silently overrides explicit
    ``skills: none`` from the spec — same regression that
    prompted the original bridge work.
    """
    monkeypatch.setenv("HARNESS_PI_SKILLS_FILTER", raw_value)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.pi_harness.PiExecutor.__init__",
        _fake_init,
    ):
        pi_harness._build_pi_executor()

    assert captured["skills_filter"] == expected


def test_skills_filter_env_var_missing_falls_back_to_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing ``HARNESS_PI_SKILLS_FILTER`` defaults to ``"all"``."""
    monkeypatch.delenv("HARNESS_PI_SKILLS_FILTER", raising=False)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.pi_harness.PiExecutor.__init__",
        _fake_init,
    ):
        pi_harness._build_pi_executor()

    assert captured["skills_filter"] == "all"


def test_bundle_dir_and_agent_name_env_vars_thread_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_PI_BUNDLE_DIR`` / ``_AGENT_NAME`` reach the inner
    executor.

    Bundle dir gates the Pi resolver's bundle source — without it
    the agent-shipped skills are invisible to the executor, so
    ``"all"`` and named-list cases would silently drop them.
    """
    from pathlib import Path

    monkeypatch.setenv("HARNESS_PI_BUNDLE_DIR", "/tmp/fake/pi/bundle")
    monkeypatch.setenv("HARNESS_PI_AGENT_NAME", "my_pi_agent")
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.pi_harness.PiExecutor.__init__",
        _fake_init,
    ):
        pi_harness._build_pi_executor()

    assert captured["bundle_dir"] == Path("/tmp/fake/pi/bundle")
    assert captured["agent_name"] == "my_pi_agent"


def test_bundle_dir_unset_passes_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing ``HARNESS_PI_BUNDLE_DIR`` resolves to ``None``,
    not ``Path("")`` — a bogus path would crash the resolver."""
    monkeypatch.delenv("HARNESS_PI_BUNDLE_DIR", raising=False)
    monkeypatch.delenv("HARNESS_PI_AGENT_NAME", raising=False)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.pi_harness.PiExecutor.__init__",
        _fake_init,
    ):
        pi_harness._build_pi_executor()

    assert captured["bundle_dir"] is None
    assert captured["agent_name"] is None


def test_pi_harness_synthetic_env_disables_permission_and_usage_reporting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synthetic title-generation env vars turn off permission checks and usage relay."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    monkeypatch.setenv("HARNESS_PI_PERMISSION_CONTROLLED", "0")
    monkeypatch.setenv("HARNESS_PI_USAGE_REPORTING", "0")
    captured: dict[str, Any] = {}
    adapters: list[ExecutorAdapter] = []

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)
        self._permission_controlled = kwargs["permission_controlled"]
        self._usage_reporting = kwargs["usage_reporting"]
        self._pi_session_event = None
        self._scoped_launchers = {}

    def _capture_adapter(**kwargs: Any) -> ExecutorAdapter:
        adapter = ExecutorAdapter(**kwargs)
        adapters.append(adapter)
        return adapter

    monkeypatch.setattr(pi_harness, "ExecutorAdapter", _capture_adapter)
    with patch("omnigent.inner.pi_harness.PiExecutor.__init__", _fake_init):
        executor = pi_harness._build_pi_executor()
        assert captured["permission_controlled"] is False
        assert captured["usage_reporting"] is False
        assert isinstance(executor, pi_harness.PiExecutor)

        app = pi_harness.create_app()
        app.state.conversation_id = "0" * 32
        built = adapters[0]._ensure_executor()
        assert isinstance(built, pi_harness.PiExecutor)
        assert built._permission_controlled is False
        assert built._usage_reporting is False
        assert built._pi_session_event is None


def test_pi_harness_defaults_keep_permission_and_usage_reporting_loud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative check: unset env keeps normal Pi permission checks and usage relay active."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    monkeypatch.delenv("HARNESS_PI_PERMISSION_CONTROLLED", raising=False)
    monkeypatch.delenv("HARNESS_PI_USAGE_REPORTING", raising=False)
    captured: dict[str, Any] = {}
    adapters: list[ExecutorAdapter] = []

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)
        self._permission_controlled = kwargs["permission_controlled"]
        self._usage_reporting = kwargs["usage_reporting"]
        self._pi_session_event = None
        self._scoped_launchers = {}

    def _capture_adapter(**kwargs: Any) -> ExecutorAdapter:
        adapter = ExecutorAdapter(**kwargs)
        adapters.append(adapter)
        return adapter

    monkeypatch.setattr(pi_harness, "ExecutorAdapter", _capture_adapter)
    with patch("omnigent.inner.pi_harness.PiExecutor.__init__", _fake_init):
        app = pi_harness.create_app()
        app.state.conversation_id = "1" * 32
        built = adapters[0]._ensure_executor()

    assert isinstance(built, pi_harness.PiExecutor)
    assert captured["permission_controlled"] is True
    assert captured["usage_reporting"] is True
    assert built._pi_session_event is not None


@pytest.mark.asyncio
async def test_pi_executor_usage_reporting_disabled_skips_usage_hooks_while_enabled_warns(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``usage_reporting=False`` omits Pi extensions on spawn; enabled bridge still warns."""
    from omnigent.inner import pi_executor as pi_exec_mod
    from omnigent.inner.pi_executor import PiExecutor, _ToolServer

    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.pi_version",
        lambda *_args, **_kwargs: (0, 68, 0),
    )

    synthetic = PiExecutor(
        cwd=str(tmp_path),
        pi_path="/opt/bin/pi",
        permission_controlled=False,
        usage_reporting=False,
    )
    assert synthetic._permission_controlled is False
    assert synthetic._usage_reporting is False

    spawned: list[tuple[list[str], str]] = []

    async def _fake_start(self: Any, *_args: Any, **kwargs: Any) -> None:
        extra = list(kwargs.get("extra_args") or ())
        ext_body = ""
        if "--extension" in extra:
            ext_path = pi_exec_mod.pathlib.Path(extra[extra.index("--extension") + 1])
            ext_body = ext_path.read_text(encoding="utf-8")
        spawned.append((extra, ext_body))

    async def _fake_close(self: Any) -> None:
        return None

    monkeypatch.setattr(pi_exec_mod._PiRpcSession, "start", _fake_start)
    monkeypatch.setattr(pi_exec_mod._PiRpcSession, "close", _fake_close)

    await synthetic._ensure_rpc("conv-bg", "", None, [])
    await synthetic.close()
    assert len(spawned) == 1
    bg_args, bg_ext_body = spawned[0]
    assert "--extension" not in bg_args
    assert "-e" not in bg_args
    assert bg_ext_body == ""

    # Enabled ordinary Pi spawn writes and passes the bridge extension with both hooks.
    enabled = PiExecutor(
        cwd=str(tmp_path),
        pi_path="/opt/bin/pi",
        permission_controlled=True,
        usage_reporting=True,
    )
    await enabled._ensure_rpc("conv-real", "", None, [])
    await enabled.close()
    assert len(spawned) == 2
    real_args, real_ext_body = spawned[1]
    assert "--extension" in real_args
    assert "pi_usage_event" in real_ext_body
    assert "extension_sha256" in real_ext_body

    # Negative: a real Pi session with usage reporting still logs WARNING when relay fails.
    server = _ToolServer()

    async def _boom(_sid: str, _data: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("Pi session usage relay unavailable")

    server._pi_session_event = _boom
    with caplog.at_level("WARNING", logger="omnigent.inner.pi_executor"):
        reply = await server._report_pi_session_event(
            {
                "id": "req-1",
                "kind": "pi_usage_event",
                "session_id": "conv-real",
                "data": {"context_tokens": 100},
            }
        )
    assert reply == {"id": "req-1", "accepted": False, "allowed": False}
    assert any("Pi session usage bridge failed" in rec.message for rec in caplog.records)


def test_ordinary_pi_launch_enables_permission_and_usage_despite_inherited_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inherited opt-out env vars cannot disable ordinary Pi; non-Pi harnesses stay untouched."""
    from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env
    from omnigent.runtime.workflow import _build_pi_spawn_env
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    monkeypatch.setenv("HARNESS_PI_PERMISSION_CONTROLLED", "0")
    monkeypatch.setenv("HARNESS_PI_USAGE_REPORTING", "0")

    spec = AgentSpec(spec_version=1, name="ordinary-pi", executor=ExecutorSpec(type="pi"))
    ordinary_env = _build_pi_spawn_env(spec)
    assert ordinary_env["HARNESS_PI_PERMISSION_CONTROLLED"] == "1"
    assert ordinary_env["HARNESS_PI_USAGE_REPORTING"] == "1"

    merged_ordinary = _build_harness_spawn_env(ordinary_env, harness="pi")
    assert merged_ordinary["HARNESS_PI_PERMISSION_CONTROLLED"] == "1"
    assert merged_ordinary["HARNESS_PI_USAGE_REPORTING"] == "1"

    # A bare Pi spawn without per-spawn overrides strips inherited opt-outs.
    merged_bare_pi = _build_harness_spawn_env(None, harness="pi")
    assert "HARNESS_PI_PERMISSION_CONTROLLED" not in merged_bare_pi
    assert "HARNESS_PI_USAGE_REPORTING" not in merged_bare_pi

    # Non-Pi harness spawns are NOT stripped of unrelated env vars.
    merged_codex = _build_harness_spawn_env(None, harness="codex")
    assert merged_codex["HARNESS_PI_PERMISSION_CONTROLLED"] == "0"
    assert merged_codex["HARNESS_PI_USAGE_REPORTING"] == "0"

    # Explicit per-spawn opt-out (background titles) still passes through for Pi.
    merged_bg = _build_harness_spawn_env(
        {
            "HARNESS_PI_PERMISSION_CONTROLLED": "0",
            "HARNESS_PI_USAGE_REPORTING": "0",
        },
        harness="pi",
    )
    assert merged_bg["HARNESS_PI_PERMISSION_CONTROLLED"] == "0"
    assert merged_bg["HARNESS_PI_USAGE_REPORTING"] == "0"
