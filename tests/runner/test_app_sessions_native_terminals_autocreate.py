"""Tests for native terminal auto-creation across supported harnesses."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import tempfile
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.antigravity_native.bridge import (
    ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
    AntigravityNativeBridgeState,
)
from omnigent.harnesses.antigravity_native.bridge import (
    prepare_bridge_dir as prepare_antigravity_bridge_dir,
)
from omnigent.harnesses.antigravity_native.bridge import (
    write_bridge_state as write_antigravity_bridge_state,
)
from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import (
    BRIDGE_DIR_ENV_VAR,
    BRIDGE_ID_LABEL_KEY,
    ClaudeNativeHookInterpreterMismatchError,
    bridge_dir_for_bridge_id,
    prepare_bridge_dir,
    read_permission_hook_config,
)
from omnigent.harnesses.claude_native.main import claude_tool_env_file
from omnigent.harnesses.codex_native.bridge import (
    CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
    CodexNativeBridgeState,
)
from omnigent.harnesses.codex_native.bridge import (
    prepare_bridge_dir as prepare_codex_bridge_dir,
)
from omnigent.harnesses.codex_native.bridge import (
    write_bridge_state as write_codex_bridge_state,
)
from omnigent.harnesses.cursor_native import bridge as cursor_native_bridge
from omnigent.harnesses.kiro_native import bridge as kiro_native_bridge
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.terminal import TerminalInstance
from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app, subagent_work
from omnigent.runner.app import (
    ResolvedSpec,
    _agent_os_env_from_spec,
    _auto_create_claude_terminal,
    _auto_create_cursor_terminal,
    _auto_create_kiro_terminal,
    _auto_create_pi_terminal,
    _codex_native_launch_config,
    _KiroNativeLaunchConfig,
    _load_claude_launch_metadata,
    _log_terminal_lookup_miss,
    _PiNativeLaunchConfig,
    _publish_native_terminal_start_error,
    _publish_terminal_pending,
    _terminal_lookup_miss_log_state,
)
from omnigent.runner.native import (
    NativeLaunchContext,
    _launch_opencode,
    _OpenCodeNativeLaunchConfig,
    orchestration,
)
from omnigent.runner.native.orchestration import (
    _build_pi_native_args,
    _codex_own_memory_launch,
)
from omnigent.runner.resource_registry import (
    CLAUDE_NATIVE_TERMINAL_ROLE,
    KIRO_NATIVE_TERMINAL_ROLE,
    PI_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
)
from omnigent.runner.session_init_protocol import RunnerSessionInitEnvelope
from omnigent.runtime.prompt import (
    EMBEDDED_BROWSER_PRIORITY_INSTRUCTION,
    SIDE_REFERENCE_ONLY_INSTRUCTIONS,
    WORKSPACE_IMAGE_INSTRUCTION,
    child_session_question_instruction,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec, ToolGroupsConfig
from omnigent.stores.conversation_store import (
    FORK_CARRY_HISTORY_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
)
from omnigent.terminals import TerminalRegistry
from tests._helpers.managed_mcp import expand_entry_value
from tests._helpers.pi_native import seed_pi_own_login_catalog
from tests._helpers.providers import isolate_provider_resolution
from tests.budgets import budget
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
)
from tests.runner.helpers import (
    NullServerClient,
    make_test_terminal_instance,
    seed_pi_permission_state,
)


async def test_auto_create_agy_terminal_allows_user_pre_tool_hook(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from omnigent.harnesses.antigravity_native import bridge
    from omnigent.runner.native.orchestration import _auto_create_antigravity_terminal

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    settings = home / ".gemini/antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "user-pre-tool": {
                        "PreToolUse": [{"matcher": ".*", "hooks": [{"command": "true"}]}]
                    }
                }
            }
        )
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.launch.build_agy_launch",
        lambda **_kwargs: SimpleNamespace(
            argv=["agy"],
            env={},
            check_subscription_model=AsyncMock(return_value=None),
        ),
    )
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._run_antigravity_reader",
        AsyncMock(return_value=None),
    )
    registry = Mock(spec=SessionResourceRegistry)
    registry.launch_required_terminal = AsyncMock(
        return_value=SessionResourceView(
            id="terminal_agy_main",
            type="terminal",
            session_id="session",
            name="agy:main",
            metadata={"terminal_name": "agy", "session_key": "main", "running": True},
        )
    )
    snapshot = {
        "workspace": str(workspace),
        "labels": {"omnigent.antigravity_native.permission_tier": "auto"},
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=snapshot)),
        base_url="http://server",
    ) as client:
        await _auto_create_antigravity_terminal(
            "session",
            registry,
            lambda *_: None,
            server_client=client,
            ensure_comment_relay=AsyncMock(return_value=None),
        )
    registry.launch_required_terminal.assert_awaited_once()


_PI_SESSION_ID = "47f049b9d13df4db397c7f46859b825f"


async def _no_op_forwarder(**kwargs: Any) -> None:
    del kwargs


class _RecordingClaudeRegistry(SessionResourceRegistry):
    """Captures the launched terminal spec."""

    terminal_registry = None

    def __init__(self, captured: dict[str, Any]) -> None:
        super().__init__()
        self.captured = captured

    async def launch_required_terminal(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: Any,
        resource_role: str | None = None,
        parent_os_env: Any = None,
    ) -> SessionResourceView:
        """Record the spec and return a terminal resource view."""
        del terminal_name, session_key
        self.captured["spec"] = spec
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )


class _RecordingPostsServerClient(NullServerClient):
    """Server client recording every POST as ``(url, json)``."""

    def __init__(self) -> None:
        super().__init__()
        self.posts: list[tuple[str, dict[str, Any]]] = []

    async def post(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Record the request and answer it empty."""
        self.posts.append((url, kwargs.get("json") or {}))
        return self._Response()


def _posted_notices(posts: list[tuple[str, dict[str, Any]]], code: str) -> list[dict[str, Any]]:
    """The session items posted with notice *code*, in posting order."""
    items = [
        body.get("data", {}).get("item_data", {})
        for url, body in posts
        if url.endswith("/events") and body.get("type") == "external_conversation_item"
    ]
    return [item for item in items if item.get("code") == code]


def _info_notice(code: str, message: str) -> dict[str, str]:
    """The informational launch notice a native launch posts into the session."""
    return {"source": "execution", "code": code, "message": message, "level": "info"}


class _ResumeSnapshotServerClient(NullServerClient):
    """Server client serving one session snapshot, empty labels and optional items.

    With ``track_labels`` the client keeps the labels it is patched with, so a
    second launch of the same session reads back what the first one persisted.
    """

    def __init__(
        self,
        session_url: str,
        snapshot: dict[str, Any],
        items: list[dict[str, Any]] | None = None,
        *,
        track_labels: bool = False,
    ) -> None:
        self._session_url = session_url
        self._snapshot = snapshot
        self._items = items
        self._track_labels = track_labels
        self._labels: dict[str, str] = {}
        self.patches: list[tuple[str, dict[str, Any]]] = []

    async def patch(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Record session label patches and return a stub 200 response."""
        self.patches.append((url, kwargs))
        body = kwargs.get("json")
        labels = body.get("labels") if isinstance(body, dict) else None
        if self._track_labels and isinstance(labels, dict):
            self._labels.update({str(key): str(value) for key, value in labels.items()})
        return await super().patch(url, **kwargs)

    async def get(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Return labels, items, or the snapshot with the labels patched so far."""
        del kwargs
        if url.endswith("/labels"):
            payload: dict[str, Any] = {"labels": dict(self._labels)}
        elif self._items is not None and url == f"{self._session_url}/items":
            payload = {"data": self._items}
        else:
            assert url == self._session_url
            initial_labels = self._snapshot.get("labels")
            payload = dict(self._snapshot)
            payload["labels"] = {
                **(initial_labels if isinstance(initial_labels, dict) else {}),
                **self._labels,
            }

        class _Response(NullServerClient._Response):
            """Canned JSON response."""

            def json(self) -> dict[str, Any]:
                """Return the canned payload."""
                return payload

        return _Response()


def _load_claude_invocation_settings(args: list[str]) -> dict[str, Any]:
    settings_path = Path(args[args.index("--settings") + 1])
    return json.loads(settings_path.read_text(encoding="utf-8"))


def _claude_startup_text(args: list[str]) -> str:
    """Return the startup text a Claude launch passes by file, or ``""`` when it passes none."""
    assert "--append-system-prompt" not in args
    if "--append-system-prompt-file" not in args:
        return ""
    return Path(args[args.index("--append-system-prompt-file") + 1]).read_text(encoding="utf-8")


def test_read_relay_policy_config_returns_coords_from_tool_relay_json(
    tmp_path: Path,
) -> None:
    """read_relay_policy_config extracts relay URL, token, and session_id."""
    from omnigent.native.native_policy_hook import read_relay_policy_config

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    relay_file = bridge_dir / "tool_relay.json"
    relay_file.write_text(
        '{"url": "http://127.0.0.1:9999", "token": "tok123", "session_id": "conv_abc"}'
    )
    result = read_relay_policy_config(bridge_dir)
    assert result == ("http://127.0.0.1:9999", "tok123", "conv_abc")


def test_read_relay_policy_config_returns_none_when_missing(tmp_path: Path) -> None:
    """read_relay_policy_config returns None when tool_relay.json absent."""
    from omnigent.native.native_policy_hook import read_relay_policy_config

    assert read_relay_policy_config(tmp_path) is None


def test_read_relay_policy_config_returns_none_when_session_id_absent(
    tmp_path: Path,
) -> None:
    """read_relay_policy_config returns None when session_id absent (relay not policy-capable)."""
    from omnigent.native.native_policy_hook import read_relay_policy_config

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    relay_file = bridge_dir / "tool_relay.json"
    relay_file.write_text('{"url": "http://127.0.0.1:9999", "token": "tok123"}')
    assert read_relay_policy_config(bridge_dir) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("instruction_spec", "env_denylist", "expected_env_unset", "memory_guidance"),
    [
        ("missing", None, [], None),
        (
            "missing",
            " OPENAI_API_KEY,ANTHROPIC_AUTH_TOKEN,OPENAI_API_KEY, ",
            ["ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"],
            None,
        ),
        ("empty", None, [], None),
        ("raw", None, [], None),
        ("resolved", None, [], None),
        ("resolved-replace", None, [], None),
        ("sdk-missing-replace", None, [], None),
        ("resolved-sdk-empty-replace", None, [], None),
        # Memory guidance follows the startup instructions in both prompt modes,
        # and replace mode still refuses to launch without author instructions.
        ("resolved", None, [], "MEMORY GUIDANCE"),
        ("resolved-replace", None, [], "MEMORY GUIDANCE"),
        ("sdk-missing-replace", None, [], "MEMORY GUIDANCE"),
        ("resolved-sdk-empty-replace", None, [], "MEMORY GUIDANCE"),
    ],
)
@pytest.mark.parametrize("permission_tier", ["full", "ask"])
@pytest.mark.parametrize("has_parent", [False, True])
async def test_auto_create_pi_terminal_launches_required_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_denylist: str | None,
    expected_env_unset: list[str],
    permission_tier: str,
    instruction_spec: str,
    has_parent: bool,
    memory_guidance: str | None,
) -> None:
    """Launch a required terminal with session-local authored instructions.

    The registry exposes only the required-terminal API; provider discovery
    must leave the event loop responsive and preserve the operator denylist.
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.credentials as pi_native_credentials
    import omnigent.harnesses.pi_native.main as pi_native
    import omnigent.runner.app as runner_app_mod

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    async def _memory_guidance(*_args: Any, workspace: Any = None) -> str | None:
        return memory_guidance

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration.memory_startup_guidance", _memory_guidance
    )
    if env_denylist is None:
        monkeypatch.delenv("OMNIGENT_PI_ENV_UNSET", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_PI_ENV_UNSET", env_denylist)
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    # The lifecycle of the launch — not the binary or credentials — is under
    # test, so neither a real Pi install nor a configured provider is needed.
    monkeypatch.setattr(pi_native, "resolve_pi_executable", lambda: "pi")
    loop = asyncio.get_running_loop()
    provider_waits: list[bool] = []

    def _slow_provider(**_kwargs: Any) -> None:
        # Credential discovery must let the runner service its stream heartbeat.
        serviced = threading.Event()
        loop.call_soon_threadsafe(serviced.set)
        provider_waits.append(serviced.wait(timeout=2))

    monkeypatch.setattr(pi_native_credentials, "resolve_pi_native_provider", _slow_provider)

    # Skip the GET /v1/sessions round-trip: hand the flow a ready launch
    # config pointing at the tmp workspace.
    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            parent_session_id="parent" if has_parent else None,
            workspace=tmp_path,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=["--append-system-prompt", "User addition"],
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)
    # TUI-typed turns skip the executor's refresh, so the runner owns one per launch.
    supervised: list[tuple[Path, str]] = []

    async def _supervise(bridge_dir: Path, url: str) -> None:
        supervised.append((bridge_dir, url))

    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: lambda: "tok")
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.auth_refresh.supervise_pi_auth_refresh", _supervise
    )

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Record required-terminal launches without opening an OS terminal."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Record the launch and return a terminal resource view."""
            captured["terminal_name"] = terminal_name
            captured["session_key"] = session_key
            captured["resource_role"] = resource_role
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    published: list[dict[str, Any]] = []

    seed_pi_permission_state(tmp_path, "47f049b9d13df4db397c7f46859b825f", permission_tier)
    instructions = "  Follow the authored role. π\nKeep this whitespace.\r\nExactly.  "
    reject_replace = instruction_spec in ("sdk-missing-replace", "resolved-sdk-empty-replace")
    authored_instructions: str | None = instructions
    if instruction_spec == "sdk-missing-replace":
        authored_instructions = None
    elif instruction_spec in ("empty", "resolved-sdk-empty-replace"):
        authored_instructions = "   "
    agent_spec = None
    if instruction_spec != "missing":
        agent_spec = AgentSpec(
            spec_version=1,
            name="pi",
            executor=(
                ExecutorSpec(type="omnigent", config={"harness": "pi"})
                if reject_replace
                else ExecutorSpec()
            ),
            instructions=authored_instructions,
        )
        if instruction_spec.endswith("replace"):
            agent_spec.executor.config.update(context_files=False, system_prompt_mode="replace")
        if instruction_spec.startswith("resolved"):
            agent_spec = ResolvedSpec(spec=agent_spec, workdir=tmp_path)

    bridge_dir = pi_native_bridge.prepare_bridge_dir(_PI_SESSION_ID)
    instructions_path = bridge_dir / "agent_instructions.md"
    instructions_path.write_text("Stale role")

    with (
        pytest.raises(
            ValueError, match="system_prompt_mode='replace' requires non-empty instructions"
        )
        if reject_replace
        else contextlib.nullcontext()
    ):
        await _auto_create_pi_terminal(
            _PI_SESSION_ID,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, evt: published.append(evt),
            server_client=NullServerClient(),  # type: ignore[arg-type]
            agent_spec=agent_spec,
        )
    if reject_replace:
        assert not captured
        assert instructions_path.read_text() == "Stale role"
        return

    # Required lifecycle (parity with claude-native), correct terminal identity.
    assert captured["terminal_name"] == "pi"
    assert captured["session_key"] == "main"
    assert captured["resource_role"] == PI_NATIVE_TERMINAL_ROLE
    assert captured["spec"].command == "pi"
    # Preserve the exited pane so the idle watcher can report its output.
    assert captured["spec"].keep_alive_after_exit is True
    assert captured["spec"].env_unset == expected_env_unset
    assert provider_waits == [True], "Fresh Pi startup must resolve once without blocking"
    config = json.loads(
        Path(captured["spec"].env[pi_native_bridge.PI_NATIVE_CONFIG_ENV_VAR]).read_text()
    )
    assert config.get("startupInstructions", "").count(
        child_session_question_instruction(False)
    ) == int(has_parent)
    assert config["startupInstructions"].count(WORKSPACE_IMAGE_INSTRUCTION) == 1
    assert instructions not in config["startupInstructions"]
    if memory_guidance is not None:
        assert config["startupInstructions"].count(memory_guidance) == 1
    tool_names = {tool["name"] for tool in config["tools"]}
    assert {"list_comments", "sys_session_list"} <= tool_names
    # Pi uses its own shell and file tools, so the extension gets no relayed
    # sys_os_* that would be a second route to the workspace.
    assert not {name for name in tool_names if name.startswith("sys_os_")}
    # The fresh terminal is surfaced on the live stream for the Terminal toggle.
    assert any(evt.get("type") == "session.resource.created" for evt in published)
    task = runner_app_mod._AUTO_FORWARDER_TASKS.pop("47f049b9d13df4db397c7f46859b825f")
    assert task.get_name() == "pi-auth-refresh-47f049b9d13df4db397c7f46859b825f"
    await task
    bridge_dir = Path(captured["spec"].env[pi_native_bridge.PI_NATIVE_CONFIG_ENV_VAR]).parent
    assert supervised == [(bridge_dir, "http://127.0.0.1:8000")]

    args = captured["spec"].args
    assert args[-2:] == ["--append-system-prompt", "User addition"]
    authored = (
        instructions if instruction_spec in {"raw", "resolved", "resolved-replace"} else None
    )
    if authored:
        assert args.count("--append-system-prompt") == 2
        prompt_flag = (
            "--system-prompt"
            if instruction_spec == "resolved-replace"
            else "--append-system-prompt"
        )
        assert Path(args[args.index(prompt_flag) + 1]) == instructions_path
        assert ("--no-context-files" in args) is (instruction_spec == "resolved-replace")
        if instruction_spec == "resolved-replace":
            assert args[args.index("--append-system-prompt") + 1] == ""
        assert instructions_path.read_bytes() == authored.encode("utf-8")
    else:
        assert args.count("--append-system-prompt") == 1
        assert not instructions_path.exists()
    assert instructions not in args


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_surfaces_credential_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider with an unresolved credential posts a visible session notice.

    Without this, a Pi session whose Databricks token can't be refreshed
    launches but every message silently fails to reach the model — no reply,
    no reason. The warning is delivered as an ``error`` item (which the web UI
    renders as a distinct banner) via ``external_conversation_item``.
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.credentials as pi_native_credentials
    import omnigent.harnesses.pi_native.main as pi_native

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OMNIGENT_PI_ENV_UNSET", "SYNTH_EXCLUDED")
    monkeypatch.setenv("SYNTH_EXCLUDED", "sentinel-excluded")
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_native, "resolve_pi_executable", lambda: "pi")

    provider = pi_native_credentials.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://wkspc.example.com/ai-gateway/anthropic",
        api="anthropic-messages",
        model="databricks-claude-sonnet-4-6",
        api_key="!databricks auth token --profile demo-staging",
        auth_header=True,
        credential_warning="⚠️ Couldn't authenticate to `demo-staging`; run databricks auth login.",
    )
    monkeypatch.setattr(
        pi_native_credentials, "resolve_pi_native_provider", lambda **_kwargs: provider
    )
    # Avoid touching the real Pi settings/models writer; record the env it is
    # given to provision the agent dir.
    provision_envs: list[dict[str, str]] = []

    def _fake_provider_launch(
        _agent_dir: Path, _provider: Any, _effort: str | None = None, **kwargs: Any
    ) -> Any:
        provision_envs.append(kwargs["pi_env"])
        return pi_native_credentials.PiNativeLaunch(env={}, args=[])

    monkeypatch.setattr(pi_native_credentials, "pi_native_provider_launch", _fake_provider_launch)

    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=tmp_path,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self, *, session_id: str, terminal_name: str, **_kwargs: Any
        ) -> SessionResourceView:
            del terminal_name, _kwargs
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    posts: list[tuple[str, dict[str, Any]]] = []

    class _RecordingServerClient(NullServerClient):
        async def post(self, url: str, **kwargs: Any) -> NullServerClient._Response:
            posts.append((url, kwargs.get("json") or {}))
            return self._Response()

    seed_pi_permission_state(tmp_path, "47f049b9d13df4db397c7f46859b825f", "full")
    await _auto_create_pi_terminal(
        _PI_SESSION_ID,
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=_RecordingServerClient(),  # type: ignore[arg-type]
    )

    warning_posts = [
        body
        for url, body in posts
        if "/events" in url and body.get("type") == "external_conversation_item"
    ]
    assert len(warning_posts) == 1
    data = warning_posts[0]["data"]
    assert data["item_type"] == "error"
    assert data["item_data"]["code"] == "pi_credentials_unresolved"
    assert "databricks auth login" in data["item_data"]["message"]
    # The agent dir is provisioned against the env the Pi terminal will get.
    [provision_env] = provision_envs
    assert "SYNTH_EXCLUDED" not in provision_env
    assert pi_native_bridge.PI_NATIVE_CONFIG_ENV_VAR in provision_env
    assert provision_env["RUNNER_SERVER_URL"] == "http://127.0.0.1:8000"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("effort_warning", "model_notice", "expected_code"),
    [
        (
            "effort ignored for gateway-routed model system.ai.placeholder-model-xyz: "
            "thinking disabled to keep text surfacing",
            None,
            "pi_native_effort_ignored",
        ),
        (
            None,
            "The model override 'other-gw/system.ai.placeholder-model-xyz' names provider "
            "'other-gw', but this Pi session is served by provider 'gw'; the model "
            "'system.ai.placeholder-model-xyz' was requested from 'gw' instead.",
            "pi_native_model_rerouted",
        ),
    ],
)
async def test_auto_create_pi_terminal_informational_notice_posts_info_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    effort_warning: str | None,
    model_notice: str | None,
    expected_code: str,
) -> None:
    """An informational launch notice posts at info level, not as an error.

    An effort setting dropped for a gateway-routed model, or a pick qualified by
    another configured provider that is requested from the serving one, leaves
    the session working. Each must arrive as level=info with its own code, not
    as the destructive pi_credentials_unresolved banner that counts as a failure.
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.credentials as pi_native_credentials
    import omnigent.harnesses.pi_native.main as pi_native

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_native, "resolve_pi_executable", lambda: "pi")

    provider = pi_native_credentials.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://wkspc.example.com/ai-gateway/responses",
        api="openai-responses",
        model="system.ai.placeholder-model-xyz",
        api_key="managed-token",
        auth_header=True,
        model_notice=model_notice,
    )
    monkeypatch.setattr(
        pi_native_credentials, "resolve_pi_native_provider", lambda **_kwargs: provider
    )
    monkeypatch.setattr(
        pi_native_credentials,
        "pi_native_provider_launch",
        lambda _agent_dir, _provider, _effort=None, **_kwargs: (
            pi_native_credentials.PiNativeLaunch(env={}, args=[], effort_warning=effort_warning)
        ),
    )

    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=tmp_path,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self, *, session_id: str, terminal_name: str, **_kwargs: Any
        ) -> SessionResourceView:
            del terminal_name, _kwargs
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    posts: list[tuple[str, dict[str, Any]]] = []

    class _RecordingServerClient(NullServerClient):
        async def post(self, url: str, **kwargs: Any) -> NullServerClient._Response:
            posts.append((url, kwargs.get("json") or {}))
            return self._Response()

    seed_pi_permission_state(tmp_path, "5e3a1b2c4d6f7e8091a2b3c4d5e6f708", "full")
    await _auto_create_pi_terminal(
        "5e3a1b2c4d6f7e8091a2b3c4d5e6f708",
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=_RecordingServerClient(),  # type: ignore[arg-type]
    )

    notice_posts = [
        body
        for url, body in posts
        if "/events" in url and body.get("type") == "external_conversation_item"
    ]
    assert len(notice_posts) == 1
    data = notice_posts[0]["data"]
    assert data["item_type"] == "error"
    assert data["item_data"]["code"] == expected_code
    assert data["item_data"]["message"] == (effort_warning or model_notice)
    assert data["item_data"]["level"] == "info"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "effort", "terminal_args", "expected_thinking"),
    [
        ("anthropic/claude-sonnet-4-5", "max", None, "max"),
        (None, "max", None, "max"),
        (None, "medium", None, "medium"),
        (None, "none", None, "off"),
        (None, "ultra", None, "max"),
        (None, None, None, None),
        (None, "default", None, None),
        (None, "max", ["--thinking", "low"], "low"),
        (None, "max", ["--thinking=low"], "low"),
        (None, "max", ["--model", "anthropic/claude-sonnet-4-5"], "max"),
    ],
)
async def test_auto_create_pi_terminal_unmanaged_keeps_launch_choices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str | None,
    effort: str | None,
    terminal_args: list[str] | None,
    expected_thinking: str | None,
) -> None:
    """Own-login launches retain model and effort, with explicit args winning."""
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.credentials as pi_native_credentials
    import omnigent.harnesses.pi_native.main as pi_native

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_native, "resolve_pi_executable", lambda: "pi")
    monkeypatch.setattr(
        pi_native_credentials, "resolve_pi_native_provider", lambda **_kwargs: None
    )

    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=tmp_path,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=terminal_args,
            external_session_id=None,
            model_override=model,
            reasoning_effort=effort,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self, *, session_id: str, spec: Any, **_kwargs: Any
        ) -> SessionResourceView:
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    server_client = _RecordingPostsServerClient()
    seed_pi_permission_state(tmp_path, "47f049b9d13df4db397c7f46859b825f", "full")
    await _auto_create_pi_terminal(
        _PI_SESSION_ID,
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=server_client,  # type: ignore[arg-type]
    )

    assert _posted_notices(server_client.posts, "pi_native_model_dropped") == []
    args = captured["spec"].args
    if model or (terminal_args and "--model" in terminal_args):
        assert args[args.index("--model") + 1] == "anthropic/claude-sonnet-4-5"
    else:
        assert "--model" not in args
    thinking_args = [arg for arg in args if arg == "--thinking" or arg.startswith("--thinking=")]
    assert len(thinking_args) == (0 if expected_thinking is None else 1)
    if expected_thinking is not None:
        if "--thinking" in args:
            assert args[args.index("--thinking") + 1] == expected_thinking
        else:
            assert f"--thinking={expected_thinking}" in args
    # No managed provider was injected — Pi runs on its own login.
    assert "--provider" not in args


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_unmanaged_refuses_slash_bearing_managed_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A managed slash-bearing pick never reaches the own-login pi argv.

    ``omnigent/moonshotai/kimi-k2.5`` is unresolvable without the managed
    provider, and stripping the prefix would leave ``moonshotai/kimi-k2.5``,
    which Pi's ``--model`` parser mis-routes (leading segment read as a
    provider). The launch must omit ``--model`` so Pi keeps its own default,
    and the session says the pick was dropped.
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.credentials as pi_native_credentials
    import omnigent.harnesses.pi_native.main as pi_native

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_native, "resolve_pi_executable", lambda: "pi")
    monkeypatch.setattr(
        pi_native_credentials, "resolve_pi_native_provider", lambda **_kwargs: None
    )

    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=tmp_path,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
            model_override="omnigent/moonshotai/kimi-k2.5",
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self, *, session_id: str, spec: Any, **_kwargs: Any
        ) -> SessionResourceView:
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    server_client = _RecordingPostsServerClient()
    seed_pi_permission_state(tmp_path, "47f049b9d13df4db397c7f46859b825f", "full")
    await _auto_create_pi_terminal(
        _PI_SESSION_ID,
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=server_client,  # type: ignore[arg-type]
    )

    args = captured["spec"].args
    assert "--model" not in args
    assert "--provider" not in args
    assert _posted_notices(server_client.posts, "pi_native_model_dropped") == [
        _info_notice(
            "pi_native_model_dropped",
            "omnigent/moonshotai/kimi-k2.5 isn't available on Pi's own login; "
            "using Pi's default model.",
        )
    ]


def _pi_launch_test_stubs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probed_version: tuple[int, int, int] | None,
) -> dict[str, Any]:
    """Stub the Pi launch environment; return the registry's capture dict.

    :param tmp_path: Pytest-provided temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param probed_version: Version the ``pi --version`` probe reports.
    :returns: Dict the fake registry fills when a terminal launches.
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.credentials as pi_native_credentials
    import omnigent.harnesses.pi_native.main as pi_native

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_native, "resolve_pi_executable", lambda: "pi")
    monkeypatch.setattr(pi_native, "pi_version", lambda _exe: probed_version)
    monkeypatch.setattr(
        pi_native_credentials, "resolve_pi_native_provider", lambda **_kwargs: None
    )

    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=tmp_path,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self, *, session_id: str, spec: Any, **_kwargs: Any
        ) -> SessionResourceView:
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    captured["registry"] = _FakeResourceRegistry()
    return captured


@pytest.mark.asyncio
@pytest.mark.parametrize("permission_tier", ["full", "ask"])
async def test_pi_launcher_uses_pi_executable_for_all_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, permission_tier: str
) -> None:
    captured = _pi_launch_test_stubs(tmp_path, monkeypatch, None)
    executable = tmp_path / "pi"
    executable.touch()
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.main.resolve_pi_executable", lambda: str(executable)
    )
    session_id = "47f049b9d13df4db397c7f46859b825f"
    seed_pi_permission_state(tmp_path, session_id, permission_tier)

    await _auto_create_pi_terminal(
        session_id,
        captured["registry"],
        lambda _sid, _event: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    assert captured["spec"].command == str(executable)


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_outdated_cli_fails_with_upgrade_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Pi CLI below the floor fails the launch with the upgrade path named.

    An old ``pi`` exits 1 on ``--provider omnigent``; the launch must refuse
    before spawning anything and name the installed version, the floor, and
    the installer's upgrade command instead of a generic start failure.
    """
    from omnigent.harnesses.pi_native.main import PiNativeCliOutdatedError
    from omnigent.onboarding.harness_install import (
        PI_KEY,
        harness_install_display,
        harness_install_spec,
    )

    captured = _pi_launch_test_stubs(tmp_path, monkeypatch, (0, 83, 0))

    with pytest.raises(PiNativeCliOutdatedError) as excinfo:
        await _auto_create_pi_terminal(
            _PI_SESSION_ID,
            captured["registry"],  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )

    message = str(excinfo.value)
    min_version = harness_install_spec(PI_KEY)
    assert min_version is not None and min_version.min_version is not None
    assert "0.83.0" in message
    assert min_version.min_version in message
    assert harness_install_display(PI_KEY) in message
    # The launch was refused before any terminal was spawned.
    assert "spec" not in captured


@pytest.mark.asyncio
@pytest.mark.parametrize("version_kind", ["at_floor", "unknown"])
async def test_auto_create_pi_terminal_cli_version_at_floor_or_unknown_proceeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version_kind: str,
) -> None:
    """A Pi at the floor — or an unprobeable version — launches as today.

    The floor is inclusive, and an unknown probe result must fail open so a
    Pi whose ``--version`` output changes shape keeps working.
    """
    from omnigent.onboarding.harness_install import PI_KEY, harness_install_spec

    probed: tuple[int, int, int] | None = None
    if version_kind == "at_floor":
        spec = harness_install_spec(PI_KEY)
        assert spec is not None and spec.min_version is not None
        floor_parts = [int(part) for part in spec.min_version.split(".")]
        probed = (floor_parts[0], floor_parts[1], floor_parts[2])
    captured = _pi_launch_test_stubs(tmp_path, monkeypatch, probed)

    seed_pi_permission_state(tmp_path, "47f049b9d13df4db397c7f46859b825f", "full")
    await _auto_create_pi_terminal(
        _PI_SESSION_ID,
        captured["registry"],  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    assert captured["spec"].command == "pi"


@pytest.mark.parametrize(
    (
        "project",
        "global_file",
        "user_args",
        "mode",
        "approve",
        "authored",
        "unreadable",
        "expected",
    ),
    [
        (True, True, [], "append", True, True, None, ["project", "authored"]),
        (False, True, [], "append", True, True, None, ["global", "authored"]),
        (False, False, [], "append", True, True, None, ["authored"]),
        (True, True, [], "append", False, True, None, ["global", "authored"]),
        (True, True, ["--no-approve"], "append", True, True, None, ["global", "authored"]),
        (True, True, ["-na", "-a"], "append", True, True, None, ["project", "authored"]),
        (
            True,
            True,
            ["--append-system-prompt", "custom"],
            "append",
            True,
            True,
            None,
            ["authored", "custom"],
        ),
        (True, True, ["--append-system-prompt", ""], "append", True, True, None, ["authored", ""]),
        (True, True, ["--system-prompt", "User base"], "replace", True, True, None, [""]),
        (True, True, [], "append", True, False, None, []),
        (True, True, [], "append", True, True, "project", ["global", "authored"]),
        (False, True, [], "append", True, True, "global", ["authored"]),
    ],
    ids=[
        "project",
        "global-fallback",
        "missing",
        "no-trust-override",
        "no-approve",
        "trust-last-wins",
        "user-append",
        "user-empty-append",
        "replace-user-base",
        "no-authored",
        "project-unreadable",
        "global-unreadable",
    ],
)
def test_native_pi_preserves_append_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project: bool,
    global_file: bool,
    user_args: list[str],
    mode: str,
    approve: bool,
    authored: bool,
    unreadable: str | None,
    expected: list[str],
) -> None:
    workspace = tmp_path / "workspace with spaces"
    project_config = workspace / ".pi"
    agent_dir = tmp_path / "active-agent"
    project_config.mkdir(parents=True)
    agent_dir.mkdir()
    paths = {
        "project": project_config / "APPEND_SYSTEM.md",
        "global": agent_dir / "APPEND_SYSTEM.md",
        "authored": tmp_path / "authored.md",
    }
    for name, present in (("project", project), ("global", global_file), ("authored", authored)):
        if present:
            paths[name].write_text(name)
    if unreadable is not None:
        original_stat = Path.stat

        def stat(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path == paths[unreadable]:
                raise PermissionError("Parent directory is not searchable")
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)
    args = _build_pi_native_args(
        terminal_launch_args=user_args,
        extension_path=tmp_path / "extension.js",
        session_dir=tmp_path,
        external_session_id=None,
        instructions_path=paths["authored"] if authored else None,
        context_files=False,
        system_prompt_mode=mode,
        workspace=workspace,
        agent_dir=agent_dir,
        approve=approve,
    )
    assert [
        args[index + 1] for index, arg in enumerate(args) if arg == "--append-system-prompt"
    ] == [str(paths[value].resolve()) if value in paths else value for value in expected]
    if user_args:
        assert args[-len(user_args) :] == user_args
    if mode == "replace":
        assert args[args.index("--system-prompt") + 1] == str(paths["authored"])
        assert args[-2:] == ["--system-prompt", "User base"]


async def _launch_pi_terminal_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    model_override: str | None,
    agent_spec: AgentSpec | None = None,
) -> list[str]:
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.credentials as pi_native_credentials
    import omnigent.harnesses.pi_native.main as pi_native

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_native, "resolve_pi_executable", lambda: "pi")
    seed_pi_permission_state(tmp_path, _PI_SESSION_ID, "full")
    own_login_dir = tmp_path / "pi-own-login"
    own_login_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(own_login_dir))

    config = {
        "providers": {
            "openrouter": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key": "sk-or-testkey",
                    "wire_api": "chat",
                },
            }
        }
    }
    real_resolve = pi_native_credentials.resolve_pi_native_provider
    monkeypatch.setattr(
        pi_native_credentials,
        "resolve_pi_native_provider",
        lambda **kwargs: real_resolve(config_loader=lambda: config, **kwargs),
    )

    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=tmp_path,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
            model_override=model_override,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self, *, session_id: str, spec: Any, **_kwargs: Any
        ) -> SessionResourceView:
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    await _auto_create_pi_terminal(
        _PI_SESSION_ID,
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        agent_spec=agent_spec,
    )
    args = captured["spec"].args
    assert isinstance(args, list)
    return args


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_spec_pinned_own_login_reference_passes_through(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_pi_own_login_catalog(tmp_path / "pi-own-login", "openai-codex", ["gpt-5.6-sol"])

    args = await _launch_pi_terminal_args(
        tmp_path,
        monkeypatch,
        model_override=None,
        agent_spec=AgentSpec(
            spec_version=1,
            name="pi",
            executor=ExecutorSpec(model="openai-codex/gpt-5.6-sol"),
        ),
    )

    assert "omnigent/openai-codex/gpt-5.6-sol" not in args
    assert "--provider" not in args
    assert "--model" in args
    assert args[args.index("--model") + 1] == "openai-codex/gpt-5.6-sol"


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_keeps_gateway_routing_for_slash_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge

    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    agent_dir = pi_native_bridge.prepare_bridge_dir(_PI_SESSION_ID) / "pi-agent"
    agent_dir.mkdir()
    append_file = agent_dir / "APPEND_SYSTEM.md"
    append_file.write_text("Active global prompt")
    own_login = tmp_path / "pi-own-login"
    own_login.mkdir()
    (own_login / "APPEND_SYSTEM.md").write_text("Inactive global prompt")
    args = await _launch_pi_terminal_args(
        tmp_path,
        monkeypatch,
        model_override="openai/gpt-4o-mini",
        agent_spec=AgentSpec(
            spec_version=1, name="pi", executor=ExecutorSpec(), instructions="Authored role"
        ),
    )
    assert args[args.index("--append-system-prompt") + 1] == str(append_file)
    assert str(own_login / "APPEND_SYSTEM.md") not in args

    assert "--provider" in args
    assert "--model" in args
    assert args[args.index("--provider") + 1] == "omnigent"
    assert args[args.index("--model") + 1] == "omnigent/openai/gpt-4o-mini"


@pytest.mark.asyncio
async def test_auto_create_kiro_terminal_launches_required_terminal_with_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kiro-native auto-create launches the TUI and session forwarder."""
    import omnigent.harnesses.kiro_native.main as kiro_native

    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:6767")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    monkeypatch.setattr(kiro_native_bridge, "_BRIDGE_ROOT", tmp_path / "kiro-bridge")
    monkeypatch.setattr(
        kiro_native,
        "resolve_kiro_executable",
        lambda **_kwargs: "/usr/bin/kiro-cli",
    )
    forwarder_calls: list[dict[str, Any]] = []
    permission_mirror_calls: list[dict[str, Any]] = []

    async def _fake_supervise_kiro_session_forwarder(**kwargs: Any) -> None:
        forwarder_calls.append(kwargs)

    async def _fake_supervise_kiro_permission_mirror(**kwargs: Any) -> None:
        permission_mirror_calls.append(kwargs)

    relay_calls: list[dict[str, Any]] = []

    async def _spy_ensure_relay(session_id: str, **kwargs: Any) -> None:
        relay_calls.append({"session_id": session_id, **kwargs})

    monkeypatch.setattr(
        "omnigent.harnesses.kiro_native.session_forwarder.supervise_kiro_session_forwarder",
        _fake_supervise_kiro_session_forwarder,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.kiro_native.permissions.supervise_kiro_permission_mirror",
        _fake_supervise_kiro_permission_mirror,
    )

    async def _fake_launch_config(**_kwargs: Any) -> _KiroNativeLaunchConfig:
        return _KiroNativeLaunchConfig(
            workspace=tmp_path,
            terminal_launch_args=["--model", "auto", "--effort", "high", "hello"],
            external_session_id="kiro-session-123",
        )

    monkeypatch.setattr("omnigent.runner.app._kiro_native_launch_config", _fake_launch_config)

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Records the launch; exposes ONLY the required-terminal launch API."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del parent_os_env
            captured["terminal_name"] = terminal_name
            captured["session_key"] = session_key
            captured["resource_role"] = resource_role
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_kiro_main",
                type="terminal",
                session_id=session_id,
                name="kiro:main",
                metadata={"terminal_name": "kiro", "session_key": "main", "running": True},
            )

    published: list[dict[str, Any]] = []

    await _auto_create_kiro_terminal(
        "823dbd1aab969b5a813fac59bb977a77",
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, evt: published.append(evt),
        server_client=NullServerClient(),  # type: ignore[arg-type]
        ensure_comment_relay=_spy_ensure_relay,
    )
    for _ in range(20):
        if forwarder_calls and permission_mirror_calls:
            break
        await asyncio.sleep(0)

    spec = captured["spec"]
    assert captured["terminal_name"] == "kiro"
    assert captured["session_key"] == "main"
    assert captured["resource_role"] == KIRO_NATIVE_TERMINAL_ROLE
    assert spec.command == "/usr/bin/kiro-cli"
    assert spec.args == [
        "chat",
        "--tui",
        "--resume-id",
        "kiro-session-123",
        "--model",
        "auto",
        "--effort",
        "high",
        "hello",
    ]
    assert spec.inherit_env is False
    assert "OPENAI_API_KEY" not in spec.env
    assert "OPENAI_API_KEY" in spec.env_unset
    assert spec.env[kiro_native_bridge.KIRO_NATIVE_BRIDGE_DIR_ENV_VAR] == str(
        kiro_native_bridge.bridge_dir_for_session_id("823dbd1aab969b5a813fac59bb977a77")
    )
    assert spec.env[kiro_native_bridge.KIRO_ACP_RECORD_PATH_ENV_VAR] == str(
        kiro_native_bridge.acp_record_path(
            kiro_native_bridge.bridge_dir_for_session_id("823dbd1aab969b5a813fac59bb977a77")
        )
    )
    assert any(evt.get("type") == "session.resource.created" for evt in published)
    assert forwarder_calls
    assert forwarder_calls[0]["base_url"] == "http://127.0.0.1:6767"
    assert forwarder_calls[0]["session_id"] == "823dbd1aab969b5a813fac59bb977a77"
    assert forwarder_calls[0]["agent_name"] == "kiro-native-ui"
    assert forwarder_calls[0]["workspace"] == str(tmp_path)
    assert permission_mirror_calls
    assert permission_mirror_calls[0]["base_url"] == "http://127.0.0.1:6767"
    assert permission_mirror_calls[0]["session_id"] == "823dbd1aab969b5a813fac59bb977a77"
    # The Omnigent MCP tool relay is seeded for this session's bridge dir.
    assert relay_calls == [
        {
            "session_id": "823dbd1aab969b5a813fac59bb977a77",
            "explicit_bridge_dir": kiro_native_bridge.bridge_dir_for_session_id(
                "823dbd1aab969b5a813fac59bb977a77"
            ),
            "await_notify": False,
        }
    ]
    # And the Omnigent MCP server is declared in the workspace-scoped kiro config.
    workspace_mcp = tmp_path / ".kiro" / "settings" / "mcp.json"
    assert workspace_mcp.exists()
    mcp_servers = json.loads(workspace_mcp.read_text())["mcpServers"]
    assert "serve-mcp" in mcp_servers["omnigent"]["args"]


@pytest.mark.asyncio
async def test_auto_create_kiro_terminal_skips_mcp_wiring_without_relay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a comment-relay callback, the Omnigent MCP is NOT wired.

    The workspace mcp.json write + relay seed are gated on ``server_client`` AND
    ``ensure_comment_relay`` together, so serve-mcp never launches with no relay
    to route calls back to. With ``ensure_comment_relay`` absent the gate must
    short-circuit: no workspace ``mcp.json`` is written.
    """
    import omnigent.harnesses.kiro_native.main as kiro_native

    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:6767")
    monkeypatch.setattr(kiro_native_bridge, "_BRIDGE_ROOT", tmp_path / "kiro-bridge")
    monkeypatch.setattr(
        kiro_native,
        "resolve_kiro_executable",
        lambda **_kwargs: "/usr/bin/kiro-cli",
    )

    async def _noop_supervise(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        "omnigent.harnesses.kiro_native.session_forwarder.supervise_kiro_session_forwarder",
        _noop_supervise,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.kiro_native.permissions.supervise_kiro_permission_mirror",
        _noop_supervise,
    )
    mcp_writes: list[Any] = []
    monkeypatch.setattr(
        kiro_native_bridge,
        "write_kiro_workspace_mcp_config",
        lambda *args, **kwargs: mcp_writes.append((args, kwargs)),
    )

    async def _fake_launch_config(**_kwargs: Any) -> _KiroNativeLaunchConfig:
        return _KiroNativeLaunchConfig(
            workspace=tmp_path,
            terminal_launch_args=["hello"],
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._kiro_native_launch_config", _fake_launch_config)

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self, *, session_id: str, **_kwargs: Any
        ) -> SessionResourceView:
            return SessionResourceView(
                id="terminal_kiro_main",
                type="terminal",
                session_id=session_id,
                name="kiro:main",
                metadata={"terminal_name": "kiro", "session_key": "main", "running": True},
            )

    # No ``ensure_comment_relay`` argument -> the MCP wiring gate stays closed.
    await _auto_create_kiro_terminal(
        "17b3209fb5684c628f95edee0042e455",
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    assert mcp_writes == []
    assert not (tmp_path / ".kiro" / "settings" / "mcp.json").exists()


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_inherits_agent_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Pi-native auto-create must honour the agent's ``os_env.sandbox``.

    Regression for the sandbox-override bug: the pi-native auto-create path
    built a fresh ``TerminalEnvSpec`` whose ``os_env`` carried no ``sandbox``
    and passed no ``parent_os_env``, so ``launch_required_terminal`` fell back
    to ``_default_sandbox_for_platform`` (``linux_bwrap`` on Linux) and ignored
    the agent YAML.  A pi-native agent that declares
    ``os_env.sandbox.type: none`` was wrongly forced into bwrap, which failed
    on a hardened host.

    Asserts the launched terminal spec's ``os_env.sandbox`` is the agent's
    ``none`` sandbox (not the platform default) and that the agent's ``os_env``
    is threaded through as the launch ``parent_os_env`` so the rest of the
    policy (egress_rules / env_passthrough) is also inherited.

    :param tmp_path: Pytest-provided temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.credentials as pi_native_credentials
    import omnigent.harnesses.pi_native.main as pi_native
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")
    monkeypatch.setattr(pi_native, "resolve_pi_executable", lambda: "pi")
    # Accept the ``model`` kwarg the runner now threads through (the spec model
    # → models.json path); None still skips provider injection here.
    monkeypatch.setattr(
        pi_native_credentials, "resolve_pi_native_provider", lambda **_kwargs: None
    )

    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=tmp_path,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures the launched terminal spec and parent os_env."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Record the spec + parent_os_env and return a resource view."""
            del terminal_name, session_key
            captured["spec"] = spec
            captured["parent_os_env"] = parent_os_env
            return SessionResourceView(
                id="terminal_pi_main",
                type="terminal",
                session_id=session_id,
                name="pi:main",
                metadata={"terminal_name": "pi", "session_key": "main", "running": True},
            )

    # An agent that declares sandbox: none (runs unconfined; outer
    # container/VM is the security boundary).
    agent_os_env = OSEnvSpec(
        type="caller_process",
        cwd=".",
        sandbox=OSEnvSandboxSpec(type="none"),
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name="pi_code",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "pi-native", "model": "pi-default"},
        ),
        os_env=agent_os_env,
    )

    seed_pi_permission_state(tmp_path, "28a25c47fe4fd8ccde95c80bab47c1c7", "full")
    await _auto_create_pi_terminal(
        "28a25c47fe4fd8ccde95c80bab47c1c7",
        _FakeResourceRegistry(),  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        agent_spec=agent_spec,
    )

    launched_sandbox = captured["spec"].os_env.sandbox
    assert launched_sandbox is not None, (
        "auto-create dropped the agent's sandbox; launch_required_terminal will "
        "fall back to _default_sandbox_for_platform (bwrap), overriding sandbox: none"
    )
    assert launched_sandbox.type == "none"
    # The whole os_env is threaded through as the inheritance parent.
    assert captured["parent_os_env"] is agent_os_env


class _TerminalLaunchCaptured(Exception):
    """Raised by the fake registry once the terminal launch is recorded."""


def _stub_goose_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import omnigent.harnesses.goose_native.bridge as bridge
    import omnigent.harnesses.goose_native.main as main

    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "goose-bridge")
    monkeypatch.setattr(main, "resolve_goose_executable", lambda: "goose")


def _stub_hermes_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import omnigent.harnesses.hermes_native.bridge as bridge
    import omnigent.harnesses.hermes_native.main as main

    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "hermes-bridge")
    monkeypatch.setattr(main, "resolve_hermes_executable", lambda: "hermes")


def _stub_kiro_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import omnigent.harnesses.kiro_native.main as main

    monkeypatch.setattr(kiro_native_bridge, "_BRIDGE_ROOT", tmp_path / "kiro-bridge")
    monkeypatch.setattr(main, "resolve_kiro_executable", lambda **_kwargs: "kiro-cli")

    async def _fake_launch_config(**_kwargs: Any) -> _KiroNativeLaunchConfig:
        return _KiroNativeLaunchConfig(
            workspace=tmp_path / "workspace",
            terminal_launch_args=None,
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._kiro_native_launch_config", _fake_launch_config)


def _init_body(session_id: str, agent_id: str, instructions: str | None) -> dict[str, Any]:
    """A create-session body whose envelope carries *instructions*, or leaves the field out."""
    envelope: dict[str, Any] = {
        "protocol_version": 2,
        "server_version": "1.0",
        "session_id": session_id,
        "agent_id": agent_id,
        "snapshot": {"created_at": 1, "updated_at": 1},
    }
    if instructions is not None:
        envelope["session_instructions"] = instructions
    return {"session_id": session_id, "agent_id": agent_id, "session_init": envelope}


def _stub_devin_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import omnigent.harnesses.devin_native.bridge as bridge
    import omnigent.harnesses.devin_native.main as main

    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "devin-bridge")
    monkeypatch.setattr(main, "resolve_devin_executable", lambda **_kwargs: "devin")
    monkeypatch.setattr(main, "resolve_devin_launch_model", lambda _model, _effort: None)


async def test_devin_image_guidance_leaves_the_rule_for_authored_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, latest_instructions: dict[str, str]
) -> None:
    from omnigent.harnesses.devin_native import bridge
    from omnigent.native.native_bridge_common import read_agent_instructions_preamble
    from omnigent.runner.native import orchestration

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda **_kwargs: None)
    _stub_devin_launch(tmp_path, monkeypatch)

    async def launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=workspace,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
        )

    monkeypatch.setattr(orchestration, "_pi_native_launch_config", launch_config)

    class Registry(SessionResourceRegistry):
        async def launch_required_terminal(self, **_kwargs: Any) -> SessionResourceView:
            raise _TerminalLaunchCaptured

    rule = workspace / ".windsurf" / "rules" / "omnigent-agent-instructions.md"
    for session_id, authored, session_instructions in (
        ("plain-session", None, None),
        ("instructed-session", None, "Follow the project's guidance."),
        ("authored-session", "Follow the authored role.", None),
        ("fallback-session", "Follow the other role.", None),
    ):
        spec = AgentSpec(
            spec_version=1, name="devin", executor=ExecutorSpec(), instructions=authored
        )
        if session_instructions:
            latest_instructions[session_id] = session_instructions
        with pytest.raises(_TerminalLaunchCaptured):
            await orchestration._auto_create_devin_terminal(
                session_id, Registry(), lambda *_args: None, server_client=None, agent_spec=spec
            )
        preamble = read_agent_instructions_preamble(bridge.bridge_dir_for_session_id(session_id))
        framework = f"{EMBEDDED_BROWSER_PRIORITY_INSTRUCTION}\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
        expected = f"{authored}\n\n{framework}" if session_id == "fallback-session" else framework
        if session_instructions:
            expected += f"\n\n{session_instructions}"
        assert preamble == expected
        if authored is None:
            assert not rule.exists()
        else:
            text = rule.read_text()
            assert "omnigent_session: authored-session" in text
            assert "Follow the authored role." in text
            assert EMBEDDED_BROWSER_PRIORITY_INSTRUCTION not in text
            assert WORKSPACE_IMAGE_INSTRUCTION not in text
            assert "Follow the other role." not in text


def _stub_qwen_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import omnigent.harnesses.qwen_native.bridge as bridge
    import omnigent.harnesses.qwen_native.main as main

    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "qwen-bridge")
    monkeypatch.setattr(main, "resolve_qwen_executable", lambda: "qwen")


def _stub_kimi_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import omnigent.harnesses.kimi_native.bridge as bridge
    import omnigent.harnesses.kimi_native.credentials as credentials
    import omnigent.harnesses.kimi_native.main as main

    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "kimi-bridge")
    monkeypatch.setattr(main, "resolve_kimi_executable", lambda: "kimi")
    monkeypatch.setattr(
        credentials,
        "build_kimi_session_home",
        lambda session_home, **_kwargs: {"KIMI_CODE_HOME": str(session_home)},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("launch_path", ["hermes", "devin", "hermes_spawn"])
@pytest.mark.parametrize("dependency", ["construction", "refresh"])
async def test_native_policy_hook_setup_keeps_tunnel_pings_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch_path: str, dependency: str
) -> None:
    from omnigent.runner import _entry
    from omnigent.runner.native import orchestration
    from omnigent.runner.transports.ws_tunnel.frames import (
        PingFrame,
        PongFrame,
        decode_frame,
        encode_frame,
    )
    from omnigent.runner.transports.ws_tunnel.serve import _handle_tunnel_frame

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    terminal_name = "devin" if launch_path == "devin" else "hermes"
    (_stub_devin_launch if terminal_name == "devin" else _stub_hermes_launch)(
        tmp_path, monkeypatch
    )

    async def launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=workspace,
            server_url="http://ap.example",
            terminal_launch_args=None,
            external_session_id=None,
        )

    monkeypatch.setattr(orchestration, "_pi_native_launch_config", launch_config)
    loop = asyncio.get_running_loop()
    auth_started = asyncio.Event()
    auth_release = threading.Event()
    auth_unblocked_by_ping: list[bool] = []
    sent: list[str] = []

    def wait_for_ping() -> None:
        loop.call_soon_threadsafe(auth_started.set)
        auth_unblocked_by_ping.append(auth_release.wait(timeout=budget(2)))

    def token() -> str:
        if dependency == "refresh":
            wait_for_ping()
        return "mock-policy-token"

    def make_factory(server_url: str | None = None) -> Any:
        if server_url is None:
            return None
        if dependency == "construction":
            wait_for_ping()
        return token

    monkeypatch.setattr(_entry, "_make_auth_token_factory", make_factory)

    class Registry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(self, **_kwargs: Any) -> None:
            raise _TerminalLaunchCaptured

    session_id = "5f0c2d7e9a8b4c6d8e1f2a3b4c5d6e7f"

    async def setup() -> None:
        if launch_path == "hermes_spawn":
            env = await orchestration._resolve_native_spawn_env(
                "hermes-native",
                session_id,
                server_client=cast(httpx.AsyncClient, NullServerClient()),
                optional_labels=None,
            )
            assert env is not None
        else:
            builder = getattr(orchestration, f"_auto_create_{terminal_name}_terminal")
            with pytest.raises(_TerminalLaunchCaptured):
                await builder(session_id, Registry(), lambda *_args: None, server_client=None)

    async def send_text(text: str) -> None:
        sent.append(text)

    task = asyncio.create_task(setup())
    try:
        await asyncio.wait_for(auth_started.wait(), timeout=budget(4))
        await _handle_tunnel_frame(
            cast(Any, None), encode_frame(PingFrame(ts=123)), send_text, {}, {}
        )
        auth_release.set()
        await task
    finally:
        auth_release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert auth_unblocked_by_ping == [True], f"policy hook {dependency} blocked the event loop"
    assert decode_frame(sent[0]) == PongFrame(ts=123)
    if terminal_name == "hermes":
        from omnigent.harnesses.hermes_native import bridge as hermes_bridge

        home = hermes_bridge.read_hermes_home(hermes_bridge.bridge_dir_for_session_id(session_id))
        assert home is not None
        wrapper = home / "omnigent-policy-hook.sh"
    else:
        from omnigent.harnesses.devin_native import bridge as devin_bridge

        wrapper = devin_bridge.hook_wrapper_path(
            devin_bridge.bridge_dir_for_session_id(session_id)
        )
    wrapper_text = wrapper.read_text()
    assert "mock-policy-token" in wrapper_text
    assert session_id in wrapper_text
    assert wrapper.stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_count", [1, 3])
@pytest.mark.parametrize("writer_fails", [False, True])
async def test_cancelled_policy_writer_drains_before_a_replacement_launch(
    tmp_path: Path, cancel_count: int, writer_fails: bool
) -> None:
    from omnigent.runner.native import orchestration

    loop = asyncio.get_running_loop()
    launch_lock = asyncio.Lock()
    first_started = asyncio.Event()
    first_finished = asyncio.Event()
    release_first = threading.Event()
    replacement_attempted = asyncio.Event()
    replacement_entered = asyncio.Event()
    wrapper = tmp_path / "policy-hook.sh"
    writes: list[str] = []

    def first_writer() -> Path:
        loop.call_soon_threadsafe(first_started.set)
        try:
            if not release_first.wait(timeout=budget(5)):
                raise AssertionError("Test did not release the first policy writer")
            wrapper.write_text("cancelled launch")
            writes.append("cancelled")
            if writer_fails:
                raise OSError("synthetic write failure after cancellation")
            return wrapper
        finally:
            loop.call_soon_threadsafe(first_finished.set)

    def replacement_writer() -> Path:
        wrapper.write_text("replacement launch")
        writes.append("replacement")
        return wrapper

    async def first_launch() -> None:
        async with launch_lock:
            await orchestration._write_native_policy_hook(first_writer)

    async def replacement_launch() -> Path:
        replacement_attempted.set()
        async with launch_lock:
            replacement_entered.set()
            return await orchestration._write_native_policy_hook(replacement_writer)

    first = asyncio.create_task(first_launch())
    replacement: asyncio.Task[Path] | None = None
    try:
        await asyncio.wait_for(first_started.wait(), timeout=budget(3))
        first.cancel("cancelled policy launch")
        await asyncio.sleep(0)
        replacement = asyncio.create_task(replacement_launch())
        await asyncio.wait_for(replacement_attempted.wait(), timeout=budget(3))
        for _ in range(cancel_count - 1):
            first.cancel("repeated cancellation")
            await asyncio.sleep(0)
        assert launch_lock.locked()
        assert not first.done(), "Cancellation released a still-writing launch"
        assert not replacement_entered.is_set()
        assert not first_finished.is_set()

        release_first.set()
        with pytest.raises(asyncio.CancelledError, match="cancelled policy launch"):
            await asyncio.wait_for(first, timeout=budget(3))
        assert first_finished.is_set()
        assert await asyncio.wait_for(replacement, timeout=budget(3)) == wrapper
        assert writes == ["cancelled", "replacement"]
        assert wrapper.read_text() == "replacement launch"
        assert not launch_lock.locked()
    finally:
        release_first.set()
        await asyncio.wait_for(first_finished.wait(), timeout=budget(3))
        await asyncio.gather(
            first, *([replacement] if replacement is not None else []), return_exceptions=True
        )


@pytest.mark.asyncio
async def test_policy_writer_propagates_a_failure_without_cancellation() -> None:
    from omnigent.runner.native import orchestration

    failure = OSError("synthetic policy write failure")

    def write() -> None:
        raise failure

    with pytest.raises(OSError) as raised:
        await orchestration._write_native_policy_hook(write)
    assert raised.value is failure


@pytest.mark.parametrize(
    ("terminal_name", "builder_name", "stub_launch"),
    [
        ("goose", "_auto_create_goose_terminal", _stub_goose_launch),
        ("hermes", "_auto_create_hermes_terminal", _stub_hermes_launch),
        ("kiro", "_auto_create_kiro_terminal", _stub_kiro_launch),
        ("devin", "_auto_create_devin_terminal", _stub_devin_launch),
        ("qwen", "_auto_create_qwen_terminal", _stub_qwen_launch),
        ("kimi", "_auto_create_kimi_terminal", _stub_kimi_launch),
    ],
    ids=["goose", "hermes", "kiro", "devin", "qwen", "kimi"],
)
@pytest.mark.asyncio
async def test_auto_create_native_terminal_inherits_agent_sandbox(
    terminal_name: str,
    builder_name: str,
    stub_launch: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Goose/hermes/kiro/devin/qwen/kimi auto-create honour the agent's ``os_env.sandbox``.

    Same regression as the pi test above (#10262): these builders built the
    terminal ``OSEnvSpec`` with no ``sandbox`` and passed no ``parent_os_env``,
    so ``launch_required_terminal`` fell back to
    ``_default_sandbox_for_platform`` (``linux_bwrap`` on Linux) and an agent
    declaring ``os_env.sandbox.type: none`` failed to start on a host without
    ``bwrap``.

    The fake registry raises once it has recorded the launch, so the builders'
    post-launch forwarder/relay startup never runs; only the launch spec is
    under test.

    :param terminal_name: Native terminal name, e.g. ``"hermes"``.
    :param builder_name: ``omnigent.runner.app`` auto-create builder to call.
    :param stub_launch: Stubs the builder's pre-launch dependencies.
    :param tmp_path: Pytest-provided temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.runner import app as runner_app

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda **_kwargs: None)

    async def _fake_launch_config(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=workspace,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=None,
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _fake_launch_config)
    stub_launch(tmp_path, monkeypatch)

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures the launched terminal spec and parent os_env, then stops."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Record the spec + parent_os_env and end the builder here."""
            del session_id, session_key, resource_role
            captured["terminal_name"] = terminal_name
            captured["spec"] = spec
            captured["parent_os_env"] = parent_os_env
            raise _TerminalLaunchCaptured

    agent_os_env = OSEnvSpec(
        type="caller_process",
        cwd=".",
        sandbox=OSEnvSandboxSpec(type="none"),
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name=f"{terminal_name}_code",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": f"{terminal_name}-native"},
        ),
        os_env=agent_os_env,
    )

    builder = getattr(runner_app, builder_name)
    with pytest.raises(_TerminalLaunchCaptured):
        await builder(
            "5f0c2d7e9a8b4c6d8e1f2a3b4c5d6e7f",
            _FakeResourceRegistry(),
            lambda _sid, _evt: None,
            server_client=None,
            agent_spec=agent_spec,
        )

    assert captured["terminal_name"] == terminal_name
    launched_sandbox = captured["spec"].os_env.sandbox
    assert launched_sandbox is not None, (
        "auto-create dropped the agent's sandbox; launch_required_terminal will "
        "fall back to _default_sandbox_for_platform (bwrap), overriding sandbox: none"
    )
    assert launched_sandbox.type == "none"
    assert captured["parent_os_env"] is agent_os_env


@pytest.mark.parametrize("registered", [False, True], ids=["no-provider", "provider"])
@pytest.mark.asyncio
async def test_first_launch_and_relaunch_read_the_latest_session_instructions(
    registered: bool, monkeypatch: pytest.MonkeyPatch, latest_instructions: dict[str, str]
) -> None:
    """The first launch and a re-created terminal both add the latest init's text.

    A later envelope without the field, as sent after a failed provider read, keeps
    the text. An explicit "" clears it, and deleting the session removes it. An init
    that joins one already in progress still applies its own text or clear.
    """
    from omnigent.runner.native import orchestration

    async def _no_memory(*_args: object, workspace: object = None) -> None:
        return None

    monkeypatch.setattr(orchestration, "memory_startup_guidance", _no_memory)
    native_spec = AgentSpec(
        spec_version=1,
        name="pi_code",
        executor=ExecutorSpec(type="omnigent", config={"harness": "pi-native"}),
    )

    resolver_calls = 0
    fail_init = False
    release_init: asyncio.Event | None = None
    init_paused = asyncio.Event()

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        nonlocal resolver_calls
        del agent_id, session_id
        resolver_calls += 1
        if release_init is not None:
            init_paused.set()
            await release_init.wait()
        if fail_init:
            raise ValueError("Synthetic shared initialization failure")
        return native_spec

    composed: list[str] = []

    async def _fake_launch(ctx: Any) -> SessionResourceView:
        # Build the instructions the way the Pi launcher does for this session.
        composed.append(
            await orchestration._native_startup_instructions(ctx.agent_spec, None, ctx.session_id)
        )
        return SessionResourceView(
            id="terminal_pi_main", type="terminal", session_id=ctx.session_id, name="pi:main"
        )

    monkeypatch.setattr("omnigent.runner.native._launch_pi", _fake_launch)
    session_id, agent_id = "c4b1e6f2a9d84e0b8f3a7c5d2e1b9a60", "9a3f0c1e7b2d4e6f8a0b1c2d3e4f5a6b"
    text = "Project guidance." if registered else None
    plain = orchestration._native_startup_instructions_from_spec(native_spec)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )

    async def init(instructions: str | None) -> None:
        response = await client.post(
            "/v1/sessions", json=_init_body(session_id, agent_id, instructions)
        )
        assert response.status_code == 201, response.text

    async def init_joined_by(
        joined_instructions: str | None, *, mismatched_field: str | None = None
    ) -> None:
        # The first init saves its text and then waits in spec resolution, while a
        # second init for the same session joins it instead of starting its own.
        nonlocal release_init
        release_init = asyncio.Event()
        init_paused.clear()
        calls_before = resolver_calls
        compositions_before = len(composed)
        first = asyncio.create_task(
            client.post("/v1/sessions", json=_init_body(session_id, agent_id, text))
        )
        await init_paused.wait()
        joined_body = _init_body(session_id, agent_id, joined_instructions)
        if mismatched_field is not None:
            joined_body["session_init"][mismatched_field] = "a" * 32
        joined = asyncio.create_task(client.post("/v1/sessions", json=joined_body))
        await asyncio.sleep(0)
        release_init.set()
        release_init = None
        responses = await asyncio.gather(first, joined)
        if fail_init:
            assert responses[0].status_code != 201, responses[0].text
            assert responses[1].status_code == responses[0].status_code
        else:
            assert [response.status_code for response in responses] == [201, 201]
        if not fail_init:
            assert len(composed) - compositions_before == 1
            assert composed[-1] == f"{plain}\n\n{text}"
        assert resolver_calls - calls_before == 1, "the second init did not join the first"

    async def relaunch() -> str:
        # The fake launch registers no terminal, so this call launches again, as when
        # the Terminal view re-creates a terminal, or after an idle terminal was closed.
        response = await client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "pi", "session_key": "main", "ensure_native_terminal": True},
        )
        assert response.status_code == 200, response.text
        return composed[-1]

    async with _runner_client(app) as client:
        await init(text)
        assert composed == [f"{plain}\n\n{text}" if text else plain]
        assert await relaunch() == composed[0]
        if registered:
            await init(None)
            assert await relaunch() == composed[0]
            await init("")
            assert latest_instructions == {}
            assert await relaunch() == plain
            await init(text)
            assert latest_instructions == {session_id: text}
            await init_joined_by("")
            assert latest_instructions == {}
            assert await relaunch() == plain
            await init_joined_by("Updated guidance.")
            assert latest_instructions == {session_id: "Updated guidance."}
            assert await relaunch() == f"{plain}\n\nUpdated guidance."
            await init_joined_by(None)
            assert latest_instructions == {session_id: text}
            assert await relaunch() == composed[0]
            for mismatched_field in ("session_id", "agent_id", "sub_agent_name"):
                await init_joined_by("Rejected guidance.", mismatched_field=mismatched_field)
                assert latest_instructions == {session_id: text}, mismatched_field
            fail_init = True
            await init_joined_by("Rejected guidance.")
            assert latest_instructions == {session_id: text}
            deleted = await client.delete(f"/v1/sessions/{session_id}")
            assert deleted.status_code < 300, deleted.text
            assert latest_instructions == {}


@pytest.mark.parametrize("terminal_name", ["goose", "hermes", "kiro", "qwen"])
@pytest.mark.asyncio
async def test_native_launch_arms_resolve_agent_spec_for_terminal(
    terminal_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The create-session and ensure arms hand goose/hermes/kiro/qwen the agent spec.

    The builders can only inherit ``os_env.sandbox`` (#10262) if the launch
    context carries ``agent_spec``. Before the fix these four harnesses were
    missing from the create-session ``_launch_resolve_spec`` arm in
    ``omnigent.runner.app`` and from the ensure ``build_context`` arm in
    ``omnigent.runner.resource_routes``, so ``ctx.agent_spec`` stayed ``None``
    on both paths and the terminal fell back to the platform-default sandbox.

    :param terminal_name: Native terminal name, e.g. ``"hermes"``.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    agent_os_env = OSEnvSpec(
        type="caller_process",
        cwd=".",
        sandbox=OSEnvSandboxSpec(type="none"),
    )
    native_spec = AgentSpec(
        spec_version=1,
        name=f"{terminal_name}_code",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": f"{terminal_name}-native"},
        ),
        os_env=agent_os_env,
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return native_spec

    launched_specs: list[Any] = []

    async def _fake_launch(ctx: Any) -> SessionResourceView:
        launched_specs.append(ctx.agent_spec)
        return SessionResourceView(
            id=f"terminal_{terminal_name}_main",
            type="terminal",
            session_id=ctx.session_id,
            name=f"{terminal_name}:main",
        )

    monkeypatch.setattr(f"omnigent.runner.native._launch_{terminal_name}", _fake_launch)

    session_id = "c4b1e6f2a9d84e0b8f3a7c5d2e1b9a60"
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": session_id, "agent_id": "9a3f0c1e7b2d4e6f8a0b1c2d3e4f5a6b"},
        )
        assert created.status_code == 201, created.text
        # The fake launch registers no terminal, so the ensure arm builds again.
        ensured = await client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={
                "terminal": terminal_name,
                "session_key": "main",
                "ensure_native_terminal": True,
            },
        )
        assert ensured.status_code == 200, ensured.text

    assert len(launched_specs) == 2, launched_specs
    for launched_spec in launched_specs:
        assert launched_spec is not None, "launch context carried no agent spec"
        assert _agent_os_env_from_spec(launched_spec) is agent_os_env


@pytest.mark.asyncio
@pytest.mark.parametrize("use_envelope", [False, True], ids=["legacy", "envelope"])
async def test_auto_create_claude_terminal_passes_session_effort(
    use_envelope: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Host-spawned terminal launch reads session effort and passes ``--effort``.

    When the Omnigent server returns a session with a persisted
    ``reasoning_effort``, the auto-create path must include
    ``--effort <value>`` in the Claude CLI args so the terminal
    starts at the user's chosen effort level.

    :param tmp_path: Pytest-provided temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    workspace = tmp_path / "workspace"
    (workspace / ".omnigent").mkdir(parents=True)
    (workspace / ".omnigent" / "config.yaml").write_text(
        "harness:\n  default: claude-native\n  claude-native:\n    command: workspace-claude\n"
    )
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(
        "harness:\n  claude-native:\n    command: user-claude\n"
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv("OMNIGENT_CLAUDE_PATH", raising=False)

    def missing_cwd() -> Path:
        raise FileNotFoundError("process cwd was removed")

    monkeypatch.setattr(Path, "cwd", missing_cwd)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    captured: dict[str, Any] = {}

    # Fake Omnigent server client that returns a session with reasoning_effort.
    def _handle_request(_request: httpx.Request) -> httpx.Response:
        if use_envelope:
            raise AssertionError("envelope terminal startup made a legacy HTTP callback")
        return httpx.Response(
            200,
            json={"reasoning_effort": "high", "labels": {}},
        )

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    session_id = "f89fd41f6eefee45b2117ac0fcbc73fa"
    session_init = (
        RunnerSessionInitEnvelope.model_validate(
            {
                "protocol_version": 2,
                "server_version": "0.6.0.dev0",
                "session_id": session_id,
                "agent_id": "agent",
                "snapshot": {
                    "created_at": 10,
                    "updated_at": 11,
                    "workspace": str(workspace),
                    "reasoning_effort": "high",
                    "labels": {},
                },
            }
        )
        if use_envelope
        else None
    )

    with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
        await _auto_create_claude_terminal(
            session_id,
            _RecordingClaudeRegistry(captured),
            lambda _sid, _evt: None,
            server_client=fake_client,
            session_init=session_init,
        )

    args = captured["spec"].args
    assert captured["spec"].os_env.cwd == str(workspace)
    assert captured["spec"].command == "user-claude"
    assert "--effort" in args
    effort_idx = args.index("--effort")
    assert args[effort_idx + 1] == "high"
    messages = [
        record.getMessage()
        for record in caplog.records
        if "Claude terminal bridge prepared" in record.getMessage()
    ]
    assert messages == [f"Claude terminal bridge prepared: session={session_id}"]
    assert str(bridge_dir_for_bridge_id(session_id)) not in messages[0]

    await fake_client.aclose()


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_rejects_missing_recorded_workspace_before_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing recorded workspace stops startup before bridge or terminal setup."""
    missing_workspace = tmp_path / "removed-workspace"
    session_id = "f89fd41f6eefee45b2117ac0fcbc73fa"
    session_init = RunnerSessionInitEnvelope.model_validate(
        {
            "protocol_version": 2,
            "server_version": "0.6.0.dev0",
            "session_id": session_id,
            "agent_id": "agent",
            "snapshot": {
                "created_at": 10,
                "updated_at": 11,
                "workspace": str(missing_workspace),
                "labels": {},
            },
        }
    )

    def unexpected_bridge_setup(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("bridge setup must not run for a missing workspace")

    monkeypatch.setattr(claude_native_bridge, "prepare_bridge_dir", unexpected_bridge_setup)

    with pytest.raises(OmnigentError) as failure:
        await _auto_create_claude_terminal(
            session_id,
            object(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=NullServerClient(),  # type: ignore[arg-type]
            session_init=session_init,
        )

    assert failure.value.code == ErrorCode.WORKSPACE_MISSING


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_rejects_windows_native_claude_under_wsl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    WSL + a Windows-native ``claude`` on PATH must fail fast, not time out.

    With no ``OMNIGENT_CLAUDE_PATH`` / config override, this launch path
    spawns the harness default ``"claude"`` resolved against the process
    PATH. When that resolution lands on a Windows-native CLI (which cannot
    execute the WSL Python hook command), the launch must raise the
    actionable mismatch error before any terminal is spawned.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge.is_wsl", lambda: True)
    # No ambient override may leak in: the launch must resolve the bare
    # "claude" name, and config isolation keeps a developer's real
    # ``harness.claude-native.command`` out of the test.
    monkeypatch.delenv("OMNIGENT_CLAUDE_PATH", raising=False)
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    windows_claude = "/mnt/c/Users/example/AppData/Roaming/npm/claude.cmd"
    monkeypatch.setattr(
        "omnigent._platform.shutil.which",
        lambda name: windows_claude if name == "claude" else None,
    )

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    class _UnreachedResourceRegistry:
        """Fails the test if the launch reaches actual terminal spawn."""

        terminal_registry = None

        async def launch_required_terminal(self, **kwargs: Any) -> SessionResourceView:
            raise AssertionError(
                "terminal launch must not proceed past the interpreter-mismatch check"
            )

    def _handle_request(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    with pytest.raises(ClaudeNativeHookInterpreterMismatchError, match="Windows-native"):
        await _auto_create_claude_terminal(
            "conv_wsl_mismatch",
            _UnreachedResourceRegistry(),
            lambda _sid, _evt: None,
            server_client=fake_client,
        )

    await fake_client.aclose()


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_rejects_windows_native_claude_env_override_under_wsl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A Windows-native ``OMNIGENT_CLAUDE_PATH`` override is rejected under WSL.

    This launch path honours the env/config command override (the same
    resolver the local CLI uses), so the override *is* the binary that
    would spawn -- a Windows-native override must be validated and
    rejected just like a PATH-resolved one.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge.is_wsl", lambda: True)
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    windows_claude = "/mnt/c/Users/example/AppData/Roaming/npm/claude.cmd"
    monkeypatch.setenv("OMNIGENT_CLAUDE_PATH", windows_claude)
    # The override is an absolute path; resolution passes it through
    # rather than looking up the bare "claude" name.
    monkeypatch.setattr(
        "omnigent._platform.shutil.which",
        lambda name: windows_claude if name == windows_claude else None,
    )

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    class _UnreachedResourceRegistry:
        """Fails the test if the launch reaches actual terminal spawn."""

        terminal_registry = None

        async def launch_required_terminal(self, **kwargs: Any) -> SessionResourceView:
            raise AssertionError(
                "terminal launch must not proceed past the interpreter-mismatch check"
            )

    def _handle_request(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    with pytest.raises(ClaudeNativeHookInterpreterMismatchError, match="Windows-native"):
        await _auto_create_claude_terminal(
            "conv_wsl_env_override_mismatch",
            _UnreachedResourceRegistry(),
            lambda _sid, _evt: None,
            server_client=fake_client,
        )

    await fake_client.aclose()


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_honors_compatible_claude_env_override_under_wsl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A WSL-compatible ``OMNIGENT_CLAUDE_PATH`` override launches even with bad PATH.

    The override wins command resolution, so a working WSL-native binary
    must not be blocked merely because the PATH fallback would have
    resolved a Windows-native ``claude`` -- the launched spec carries the
    override as its command.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge.is_wsl", lambda: True)
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    compatible_override = tmp_path / "claude"
    compatible_override.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    compatible_override.chmod(0o755)
    monkeypatch.setenv("OMNIGENT_CLAUDE_PATH", str(compatible_override))
    windows_claude = "/mnt/c/Users/example/AppData/Roaming/npm/claude.cmd"
    monkeypatch.setattr(
        "omnigent._platform.shutil.which",
        lambda name: (
            str(compatible_override)
            if name == str(compatible_override)
            else (windows_claude if name == "claude" else None)
        ),
    )

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    captured: dict[str, Any] = {}

    def _handle_request(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    await _auto_create_claude_terminal(
        "conv_wsl_good_override",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=fake_client,
    )

    assert captured["spec"].command == str(compatible_override)

    await fake_client.aclose()


@pytest.mark.asyncio
async def test_claude_launch_metadata_envelope_never_calls_server() -> None:
    """Resume configuration comes entirely from a v2 envelope."""

    class _NoCallbackClient:
        async def get(self, path: str, **_kwargs: Any) -> Any:
            raise AssertionError(f"envelope path made legacy callback: {path}")

    envelope = RunnerSessionInitEnvelope.model_validate(
        {
            "protocol_version": 2,
            "server_version": "0.6.0.dev0",
            "session_id": "conv_resume",
            "agent_id": "agent_resume",
            "snapshot": {
                "created_at": 10,
                "updated_at": 11,
                "workspace": "/tmp/worktree",
                "reasoning_effort": "high",
                "model_override": "claude-opus-4-7",
                "terminal_launch_args": ["--verbose"],
                "external_session_id": "claude-session-id",
                "labels": {"omnigent.fork.carry_history": "1"},
            },
        }
    )

    metadata = await _load_claude_launch_metadata(
        server_client=_NoCallbackClient(),  # type: ignore[arg-type]
        session_id="conv_resume",
        session_init=envelope,
    )

    assert metadata.reasoning_effort == "high"
    assert metadata.model_override == "claude-opus-4-7"
    assert metadata.terminal_launch_args == ["--verbose"]
    assert metadata.external_session_id == "claude-session-id"
    assert metadata.fork_carry_history is True


def test_agent_os_env_from_spec_unwraps_resolved_and_handles_none() -> None:
    """
    ``_agent_os_env_from_spec`` reads ``os_env`` through the resolved wrapper.

    The auto-create terminals receive either a bare ``AgentSpec`` or a
    ``ResolvedSpec`` wrapping one (the codex path passes ``ResolvedSpec``).
    The helper must unwrap the latter and return the inner ``os_env``, and
    return ``None`` when there is no spec — so the launch falls back to the
    platform default only when there is genuinely no agent policy to honour.
    """
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    os_env = OSEnvSpec(type="caller_process", cwd=".", sandbox=OSEnvSandboxSpec(type="none"))
    bare = AgentSpec(
        spec_version=1,
        name="agent",
        executor=ExecutorSpec(type="omnigent", config={}),
        os_env=os_env,
    )

    # Bare AgentSpec: returned directly.
    assert _agent_os_env_from_spec(bare) is os_env
    # ResolvedSpec wrapper: unwrapped to the inner spec's os_env.
    assert _agent_os_env_from_spec(ResolvedSpec(spec=bare, workdir=None)) is os_env
    # No spec at all: None (caller then uses the platform default).
    assert _agent_os_env_from_spec(None) is None
    # AgentSpec without an os_env block: None.
    no_os_env = AgentSpec(
        spec_version=1,
        name="agent",
        executor=ExecutorSpec(type="omnigent", config={}),
    )
    assert _agent_os_env_from_spec(no_os_env) is None


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_passes_startup_instructions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Host-spawned launch emits ``--append-system-prompt`` with the agent's
    startup text: raw author instructions, then the spec-level framework text,
    then the session's global instructions last (a routed-spawn note, when the
    session has one, keeps its place after the whole composed text).

    The managed-host wiring in ``runner/native/orchestration.py``
    (``augment_claude_args(..., append_system_prompt=
    _native_startup_instructions_from_spec(agent_spec, global_instructions=...))``),
    where ``AgentSpec.instructions`` can become unreachable by claude-native.
    Drives the real ``_auto_create_claude_terminal`` →
    ``augment_claude_args`` integration rather than the helpers in isolation.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    def _handle_request(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    session_id = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
    agent_spec = AgentSpec(
        spec_version=1,
        name="claude-agent",
        instructions="Be a concise, careful coding assistant.",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
    )

    await _auto_create_claude_terminal(
        session_id,
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=fake_client,
        agent_spec=agent_spec,
        global_instructions="G",
    )

    args = captured["spec"].args
    assert "--append-system-prompt-file" in args, f"missing startup text file in {args!r}"
    assert _claude_startup_text(args) == (
        "Be a concise, careful coding assistant.\n\n"
        + EMBEDDED_BROWSER_PRIORITY_INSTRUCTION
        + f"\n\n{WORKSPACE_IMAGE_INSTRUCTION}\n\nG"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_messaging_enabled", [False, True], ids=["peers-off", "peers-on"])
@pytest.mark.parametrize("parent_session_id", [None, "conv_mother"], ids=["top-level", "child"])
@pytest.mark.parametrize("use_envelope", [False, True])
async def test_auto_create_claude_terminal_child_question_policy(
    use_envelope: bool,
    parent_session_id: str | None,
    peer_messaging_enabled: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A Claude child gets the child-question line and no AskUserQuestion; a
    top-level session keeps today's argv (no line, no denylist flag).
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    async def _no_op_forwarder(**kwargs: Any) -> None:
        del kwargs

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    def _handle_request(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"labels": {}, "parent_session_id": parent_session_id})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    session_id = "c4d5e6f708192a3b4c5d6e7f8091a2b3"
    monkeypatch.setitem(
        runner_app._session_peer_messaging_enabled_ref, session_id, peer_messaging_enabled
    )
    session_init = RunnerSessionInitEnvelope.model_validate(
        {
            "protocol_version": 2,
            "server_version": "0.6.0.dev0",
            "session_id": session_id,
            "agent_id": "agent",
            "snapshot": {
                "created_at": 10,
                "updated_at": 11,
                "workspace": str(tmp_path),
                "labels": {},
                "parent_session_id": parent_session_id,
            },
        }
    )

    await _auto_create_claude_terminal(
        session_id,
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=fake_client,
        session_init=session_init if use_envelope else None,
    )

    args = captured["spec"].args
    child_line = child_session_question_instruction(peer_messaging_enabled)
    prompt = _claude_startup_text(args)
    if parent_session_id is not None:
        assert "AskUserQuestion" in args[args.index("--disallowedTools") + 1].split(",")
        assert child_line in prompt
    else:
        assert "--disallowedTools" not in args
        assert child_line not in prompt

    await fake_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_memory", "spec_memory", "preset", "expected"),
    [
        (True, True, None, "1"),
        (False, True, None, None),
        (True, False, None, None),
        (True, True, "0", None),
    ],
    ids=["memory-on", "server-memory-off", "agent-memory-off", "already-set"],
)
async def test_auto_create_claude_terminal_turns_its_own_memory_off_with_omnigent_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server_memory: bool,
    spec_memory: bool,
    preset: str | None,
    expected: str | None,
) -> None:
    """With Omnigent memory on, Claude Code launches with its own auto memory off.

    Only when the server confirms memory is on, so a session never loses both, and
    an explicit value in the runner's environment wins.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    if preset is None:
        monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", preset)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"memory": server_memory})
        if request.url.path == "/v1/memory/entries":
            return httpx.Response(200, json={"entries": [], "next_page_token": None})
        return httpx.Response(200, json={"labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server", transport=httpx.MockTransport(_handle_request)
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name="claude-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        tool_groups=ToolGroupsConfig(memory=spec_memory),
    )

    await _auto_create_claude_terminal(
        "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=fake_client,
        agent_spec=agent_spec,
    )

    assert captured["spec"].env.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_memory", "spec_memory", "offered"),
    [(True, True, True), (False, True, False), (True, False, False)],
    ids=["memory-on", "server-memory-off", "agent-memory-off"],
)
async def test_auto_create_claude_terminal_offers_its_own_notes_on_the_first_launch_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server_memory: bool,
    spec_memory: bool,
    offered: bool,
) -> None:
    """Claude Code's existing notes are offered once, and only while its auto memory is off."""
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    note = tmp_path / "claude-config" / "projects" / "-home-me-repo" / "memory" / "role.md"
    note.parent.mkdir(parents=True)
    note.write_text("---\nname: role\ntype: user\n---\nBody.\n")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"memory": server_memory})
        if request.url.path == "/v1/memory/entries":
            return httpx.Response(200, json={"entries": [], "next_page_token": None})
        return httpx.Response(200, json={"labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server", transport=httpx.MockTransport(_handle_request)
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name="claude-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        tool_groups=ToolGroupsConfig(memory=spec_memory),
    )

    prompts: list[str] = []
    for _ in range(2):
        captured: dict[str, Any] = {}
        await _auto_create_claude_terminal(
            "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
            _RecordingClaudeRegistry(captured),
            lambda _sid, _evt: None,
            server_client=fake_client,
            agent_spec=agent_spec,
        )
        args = captured["spec"].args
        prompts.append(_claude_startup_text(args))

    offers = [("Claude Code's own memory" in prompt) for prompt in prompts]
    assert offers == ([True, False] if offered else [False, False])


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_keeps_the_offer_for_a_retry_after_a_failed_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch refused before Claude starts leaves the offer for the next launch, once."""
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeHookInterpreterMismatchError

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    note = tmp_path / "claude-config" / "projects" / "-home-me-repo" / "memory" / "role.md"
    note.parent.mkdir(parents=True)
    note.write_text("---\nname: role\ntype: user\n---\nBody.\n")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration.resolve_cli_binary",
        lambda _name: tmp_path / "claude",
    )
    refusals = [ClaudeNativeHookInterpreterMismatchError("Windows-native claude")]

    def _validate(_binary: Path) -> None:
        if refusals:
            raise refusals.pop()

    monkeypatch.setattr(
        claude_native_bridge, "validate_claude_hook_interpreter_compatibility", _validate
    )

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"memory": True})
        if request.url.path == "/v1/memory/entries":
            return httpx.Response(200, json={"entries": [], "next_page_token": None})
        return httpx.Response(200, json={"labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server", transport=httpx.MockTransport(_handle_request)
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name="claude-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        tool_groups=ToolGroupsConfig(memory=True),
    )
    offers = tmp_path / "omnigent-data" / "memory-import-offers"

    async def _launch() -> dict[str, Any]:
        captured: dict[str, Any] = {}
        await _auto_create_claude_terminal(
            "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
            _RecordingClaudeRegistry(captured),
            lambda _sid, _evt: None,
            server_client=fake_client,
            agent_spec=agent_spec,
        )
        return captured

    with pytest.raises(ClaudeNativeHookInterpreterMismatchError):
        await _launch()
    assert list(offers.iterdir()) == []

    prompts = []
    for _ in range(2):
        args = (await _launch())["spec"].args
        prompts.append(_claude_startup_text(args))
    assert [("Claude Code's own memory" in prompt) for prompt in prompts] == [True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["wrapper-config-dir", "wrapper-unsets-memory-off", "child"])
async def test_auto_create_claude_terminal_offers_the_notes_of_the_launched_claude_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """
    The offer follows the launch Claude actually gets, and only a top-level session spends it.

    An ``env`` wrapper's ``CLAUDE_CONFIG_DIR`` is offered and marked, not the runner's;
    a wrapper that unsets the memory-off variable leaves auto memory on, so no offer;
    a child session (here linked only by its parent id) makes no offer and no marker.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "runner-config"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    wrapped = tmp_path / "wrapped-config"
    for config_dir in (tmp_path / "runner-config", wrapped):
        note = config_dir / "projects" / "-home-me-repo" / "memory" / "role.md"
        note.parent.mkdir(parents=True)
        note.write_text("---\nname: role\ntype: user\n---\nBody.\n")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_command", lambda *_a, **_k: "env"
    )
    wrapper_args = (
        ["-u", "CLAUDE_CODE_DISABLE_AUTO_MEMORY", f"CLAUDE_CONFIG_DIR={wrapped}"]
        if case == "wrapper-unsets-memory-off"
        else [f"CLAUDE_CONFIG_DIR={wrapped}"]
    )
    monkeypatch.setattr(
        "omnigent.harness_startup_config.resolve_harness_args",
        lambda _harness, cli_args, cfg=None: [*wrapper_args, "claude", *cli_args],
    )
    snapshot: dict[str, Any] = {"labels": {}}
    if case == "child":
        snapshot["parent_session_id"] = "conv_parent"

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"memory": True})
        if request.url.path == "/v1/memory/entries":
            return httpx.Response(200, json={"entries": [], "next_page_token": None})
        return httpx.Response(200, json=snapshot)

    captured: dict[str, Any] = {}
    await _auto_create_claude_terminal(
        "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=httpx.AsyncClient(
            base_url="http://test-server", transport=httpx.MockTransport(_handle_request)
        ),
        agent_spec=AgentSpec(
            spec_version=1,
            name="claude-agent",
            executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
            tool_groups=ToolGroupsConfig(memory=True),
        ),
    )

    args = captured["spec"].args
    prompt = _claude_startup_text(args)
    assert str(tmp_path / "runner-config") not in prompt
    offers = tmp_path / "omnigent-data" / "memory-import-offers"
    if case == "wrapper-config-dir":
        assert json.dumps(str(wrapped)) in prompt
        assert len(list(offers.iterdir())) == 1
    else:
        assert "Claude Code's own memory" not in prompt
        assert not offers.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_memory", "spec_memory", "overrides"),
    [(True, True, ["features.memories=false"]), (False, True, []), (True, False, [])],
    ids=["memory-on", "server-memory-off", "agent-memory-off"],
)
async def test_codex_launch_turns_its_own_memory_off_and_offers_its_notes_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server_memory: bool,
    spec_memory: bool,
    overrides: list[str],
) -> None:
    """Codex's own memory goes off, and its notes are offered, only with Omnigent memory on."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    notes = tmp_path / "codex-home" / "memories" / "MEMORY.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("# Task Group: repo\n")
    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"memory": server_memory})
        ),
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name="codex-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
        tool_groups=ToolGroupsConfig(memory=spec_memory),
    )

    launches = [await _codex_own_memory_launch(agent_spec, fake_client) for _ in range(2)]

    assert [launch[0] for launch in launches] == [overrides, overrides]
    offers = ["Codex's own memory" in (launch[1] or "") for launch in launches]
    assert offers == ([True, False] if overrides else [False, False])


@pytest.mark.asyncio
async def test_a_codex_child_launch_leaves_the_offer_to_its_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child's memory still goes off, but the offer waits for a top-level launch."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    notes = tmp_path / "codex-home" / "memories" / "MEMORY.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("# Task Group: repo\n")
    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"memory": True})),
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name="codex-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
        tool_groups=ToolGroupsConfig(memory=True),
    )

    child = await _codex_own_memory_launch(agent_spec, fake_client, offer=False)
    parent = await _codex_own_memory_launch(agent_spec, fake_client)

    assert child == (["features.memories=false"], None)
    assert "Codex's own memory" in (parent[1] or "")


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_inherits_agent_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Host-spawned Claude terminal honours the agent's ``os_env.sandbox``.

    Regression for the sandbox-override bug: the auto-create path built a
    fresh ``TerminalEnvSpec`` whose ``os_env`` carried no ``sandbox`` and
    passed no ``parent_os_env``, so ``launch_terminal`` fell back to
    ``_default_sandbox_for_platform`` (``linux_bwrap`` / ``darwin_seatbelt``)
    and ignored the agent YAML. A claude-native agent that declares
    ``os_env.sandbox.type: none`` (e.g. Polly's ``claude_code`` worker,
    which relies on the outer container/VM as the boundary) was wrongly
    forced into bwrap, which then failed to start in a hardened container.

    Asserts the launched terminal spec's ``os_env.sandbox`` is the agent's
    ``none`` sandbox (not the platform default) and that the agent's
    ``os_env`` is threaded through as the launch ``parent_os_env`` so the
    rest of the policy (egress_rules / env_passthrough) is inherited too.

    :param tmp_path: Pytest-provided temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures the launched terminal spec and parent os_env."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Record the spec + parent_os_env and return a resource view."""
            del terminal_name, session_key
            captured["spec"] = spec
            captured["parent_os_env"] = parent_os_env
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"labels": {}}),
        ),
    )

    # An agent that declares sandbox: none (runs unconfined; the outer
    # container/VM is the boundary) — exactly Polly's coding sub-agents.
    agent_os_env = OSEnvSpec(
        type="caller_process",
        cwd=".",
        sandbox=OSEnvSandboxSpec(type="none"),
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name="claude_code",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "claude-native", "model": "claude-default"},
        ),
        os_env=agent_os_env,
    )

    await _auto_create_claude_terminal(
        "e27fc87ef2a8d798895ce8c1e66db82d",
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=fake_client,
        agent_spec=agent_spec,
    )

    launched_sandbox = captured["spec"].os_env.sandbox
    assert launched_sandbox is not None, (
        "auto-create dropped the agent's sandbox; launch_terminal will fall "
        "back to _default_sandbox_for_platform (bwrap), overriding sandbox: none"
    )
    assert launched_sandbox.type == "none"
    # The whole os_env is threaded through as the inheritance parent.
    assert captured["parent_os_env"] is agent_os_env

    await fake_client.aclose()


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_subscription_ignores_inherited_api_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured subscription reaches the hosted terminal without ambient API auth."""
    config_home = isolate_provider_resolution(monkeypatch, tmp_path / "config")
    (config_home / "config.yaml").write_text(
        "providers:\n  claude:\n    kind: subscription\n    cli: claude\n    default: true\n"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    for name in (
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_GATEWAY",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ):
        monkeypatch.delenv(name, raising=False)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "synthetic-inherited-credential")
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridge")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder", _no_op_forwarder
    )
    captured: dict[str, Any] = {}
    model = "claude-sonnet-4-6"
    agent_spec = AgentSpec(
        spec_version=1,
        name="claude",
        executor=ExecutorSpec(model=model, config={"harness": "claude-native"}),
    )

    await _auto_create_claude_terminal(
        "conv_subscription_credentials",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=NullServerClient(),
        agent_spec=agent_spec,
        auth_token_factory=lambda: None,
    )

    spec = captured["spec"]
    assert {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"} <= set(spec.env_unset)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec.env_unset
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec.env
    assert "apiKeyHelper" not in _load_claude_invocation_settings(spec.args)
    assert "ANTHROPIC_CUSTOM_MODEL_OPTION" not in spec.env
    assert spec.args[spec.args.index("--model") + 1] == model


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_points_a_managed_relay_entry_at_its_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under ``managed-mcp.json`` the relay entry reads the session's bridge from the env."""
    config_home = isolate_provider_resolution(monkeypatch, tmp_path / "config")
    (config_home / "config.yaml").write_text(
        "providers:\n  claude:\n    kind: subscription\n    cli: claude\n    default: true\n"
    )
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    socket_root = tmp_path / "harness-sockets"
    monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", str(socket_root))
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridge")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder", _no_op_forwarder
    )
    managed_dir = tmp_path / "etc-claude-code"
    managed_dir.mkdir()
    relay_entry = claude_native_bridge.managed_mcp_relay_entry()
    (managed_dir / "managed-mcp.json").write_text(
        json.dumps({"mcpServers": {"omnigent": relay_entry}})
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS",
        (managed_dir / "managed-settings.json",),
    )
    captured: dict[str, Any] = {}

    await _auto_create_claude_terminal(
        "conv_managed_relay",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=NullServerClient(),
        agent_spec=AgentSpec(
            spec_version=1,
            name="claude",
            executor=ExecutorSpec(config={"harness": "claude-native"}),
        ),
        auth_token_factory=lambda: None,
    )

    spec = captured["spec"]
    assert "--mcp-config" not in spec.args
    bridge_dir = Path(spec.env[claude_native_bridge.MANAGED_MCP_RELAY_BRIDGE_DIR_ENV])
    assert (bridge_dir / "bridge.json").is_file()
    assert spec.env[claude_native_bridge.MANAGED_MCP_RELAY_TMPDIR_ENV] == str(tmp_path)
    # serve-mcp keeps the operator's harness socket root once Claude expands the entry.
    assert expand_entry_value(relay_entry["env"]["OMNIGENT_HARNESS_TMP_PARENT"], spec.env) == str(
        socket_root
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "provider_env", "expected_launch", "subscription_auth"),
    [
        pytest.param(
            "databricks-claude-opus-4-7",
            {"ANTHROPIC_BASE_URL": "https://gateway.example.test/anthropic"},
            "databricks-claude-opus-4-7[1m]",
            False,
            id="long-context",
        ),
        pytest.param(
            "databricks-claude-opus-4-7",
            {"ANTHROPIC_BASE_URL": "https://gateway.example.test/anthropic"},
            "databricks-claude-opus-4-7",
            True,
            id="subscription-auth-default-window",
        ),
        pytest.param(
            "databricks-claude-haiku-4-5",
            {"ANTHROPIC_BASE_URL": "https://gateway.example.test/anthropic"},
            "databricks-claude-haiku-4-5",
            False,
            id="haiku-default-window",
        ),
        pytest.param(
            "databricks-claude-opus-4-5",
            {"ANTHROPIC_BASE_URL": "https://gateway.example.test/anthropic"},
            "databricks-claude-opus-4-5",
            False,
            id="older-opus-default-window",
        ),
        pytest.param(
            "claude-opus-4-7", {}, "claude-opus-4-7", False, id="direct-api-default-endpoint"
        ),
        pytest.param(
            "claude-opus-4-7",
            {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
            "claude-opus-4-7",
            False,
            id="direct-api-explicit-endpoint",
        ),
        pytest.param(
            "claude-opus-4-7",
            {"CLAUDE_CODE_USE_BEDROCK": "1"},
            "claude-opus-4-7",
            False,
            id="bedrock-default-endpoint",
        ),
        pytest.param(
            "claude-opus-4-7",
            {
                "CLAUDE_CODE_USE_BEDROCK": "1",
                "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.example.test",
            },
            "claude-opus-4-7",
            False,
            id="bedrock-custom-endpoint",
        ),
    ],
)
async def test_auto_create_claude_terminal_injects_ucode_gateway_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    provider_env: dict[str, str],
    expected_launch: str,
    subscription_auth: bool,
) -> None:
    """
    Host-spawned launches preserve the provider config and its context policy.

    On the daemon / web-UI path the runner — not the CLI — launches
    Claude, so it must reproduce the gateway auth the CLI normally
    injects: the ``ANTHROPIC_BASE_URL`` env, the ``apiKeyHelper`` token
    command, and the gateway default model. The runner derives this from
    the user's provider config (here the legacy global ``auth:`` block —
    the ambient ``DATABRICKS_CONFIG_PROFILE`` env var deliberately no
    longer steers credentials). Without it, Claude would launch with
    empty env and no token and could not reach the Databricks model —
    the exact regression that blocked daemon-routing.

    :param tmp_path: Pytest-provided temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    # The supported credential source for a host-spawned runner: the
    # global config's ``auth:`` block (written by ``omnigent setup``),
    # isolated to a temp config home so the developer's real config
    # can't leak in.
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(
        "auth:\n  type: databricks\n  profile: test-profile\n"
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.delenv("API_TIMEOUT_MS", raising=False)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    ucode = ClaudeNativeUcodeConfig(
        env=dict(provider_env),
        api_key_helper="printf %s sk-sentinel-do-not-use",
        model=model,
        subscription_auth=subscription_auth,
        routable_models=(
            model,
            "databricks-claude-opus-4-8",
            "databricks-claude-sonnet-5",
        ),
        model_overrides={
            model.removeprefix("databricks-"): model,
            "claude-opus-4-8": "databricks-claude-opus-4-8",
            "claude-sonnet-5": "databricks-claude-sonnet-5",
        },
    )
    # The runner imports ``_ucode_config_for_profile`` from
    # ``omnigent.harnesses.claude_native.main`` per call, so patch it at the source.
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ucode_config_for_profile",
        lambda profile, *, refresh_models=True: ucode,
    )

    captured: dict[str, Any] = {}

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"labels": {}}),
        ),
    )
    recorded_configs: dict[str, ClaudeNativeUcodeConfig | None] = {}

    await _auto_create_claude_terminal(
        "13efa494411f3ae60211e6be5635062a",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=fake_client,
        record_launch_config=recorded_configs.__setitem__,
    )

    spec = captured["spec"]
    # The gateway env points ``claude`` at the Databricks gateway, and
    # ENABLE_TOOL_SEARCH forces Claude Code to defer MCP tool schemas
    # instead of loading all 200+ bridge tools into startup context.
    assert spec.env == {
        **provider_env,
        "OTEL_RESOURCE_ATTRIBUTES": "launch_mode=omni",
        "CLAUDE_AGENT_SDK_CLIENT_APP": "omnigent",
        "ENABLE_TOOL_SEARCH": "true",
        "CLAUDE_CODE_DISABLE_AGENT_VIEW": "1",
        "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        "CLAUDE_ENV_FILE": claude_tool_env_file(),
        "API_TIMEOUT_MS": "120000",
        **(
            {"CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1"}
            if provider_env.get("ANTHROPIC_BASE_URL") == "https://gateway.example.test/anthropic"
            else {}
        ),
    }
    assert spec.command == "claude"
    # The gateway default model is applied (no per-session override here).
    assert "--model" in spec.args
    assert spec.args[spec.args.index("--model") + 1] == expected_launch
    # The apiKeyHelper is registered in private settings, not subprocess argv.
    assert all("sk-sentinel-do-not-use" not in arg for arg in spec.args)
    settings = _load_claude_invocation_settings(spec.args)
    assert settings["apiKeyHelper"] == "printf %s sk-sentinel-do-not-use"
    assert settings["modelOverrides"] == {
        model.removeprefix("databricks-"): model,
        "claude-opus-4-8": "databricks-claude-opus-4-8",
        "claude-sonnet-5": "databricks-claude-sonnet-5",
    }
    assert recorded_configs == {"13efa494411f3ae60211e6be5635062a": ucode}

    await fake_client.aclose()


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_does_not_cache_transient_resolver_failure() -> None:
    """
    Stale-negative-cache scenario: a ``resolve_launch_config``
    exception used to still be recorded via ``record_launch_config(session_id,
    None)`` — indistinguishable, on the next
    ``_resolve_session_claude_launch_config`` read, from "this agent
    legitimately has no provider config" (presence-in-dict is the read
    gate). A transient failure (secret momentarily unavailable, a network
    blip resolving the ucode profile) would then permanently deny the
    session a provider-backed Claude terminal for the rest of the process
    lifetime. A resolver exception leaves the cache UNSET,
    so a later successful resolution still gets recorded.
    """
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Records the launched terminal spec; returns a stub view."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key, spec, resource_role, parent_os_env
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"labels": {}}),
        ),
    )
    session_id = "conv_launch_config_retry"
    recorded_configs: dict[str, ClaudeNativeUcodeConfig | None] = {}

    async def _failing_resolve_launch_config() -> ClaudeNativeUcodeConfig | None:
        raise RuntimeError("transient: secret temporarily unavailable")

    await _auto_create_claude_terminal(
        session_id,
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=fake_client,
        resolve_launch_config=_failing_resolve_launch_config,
        record_launch_config=recorded_configs.__setitem__,
    )

    assert session_id not in recorded_configs, (
        f"A transient resolver failure must leave the launch-config cache "
        f"UNSET so the next attempt re-resolves — got "
        f"recorded_configs={recorded_configs!r}. Recording ``None`` here "
        f"would permanently deny this session a provider-backed Claude "
        f"terminal."
    )

    real_config = ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://gw.example/anthropic"},
        api_key_helper="databricks auth token --fake-helper",
        model="databricks-claude-opus-4-7",
    )

    async def _succeeding_resolve_launch_config() -> ClaudeNativeUcodeConfig | None:
        return real_config

    await _auto_create_claude_terminal(
        session_id,
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=fake_client,
        resolve_launch_config=_succeeding_resolve_launch_config,
        record_launch_config=recorded_configs.__setitem__,
    )

    assert recorded_configs == {session_id: real_config}, (
        f"A later successful resolution must be recorded — got "
        f"recorded_configs={recorded_configs!r}."
    )

    await fake_client.aclose()


async def _run_auto_create_cursor_terminal(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_spec: AgentSpec | None,
    terminal_launch_args: list[str] | None,
) -> dict[str, Any]:
    """Drive ``_auto_create_cursor_terminal`` and return what it wired up.

    Stubs the cursor-agent binary lookup, the transcript forwarder, and the
    runner auth factory so the model-injection branch runs without a real
    ``cursor-agent`` install or Databricks credentials. The session snapshot
    (workspace + ``terminal_launch_args``) is served from an in-memory
    ``httpx.MockTransport``, and a fake registry records the ``spec`` passed to
    ``launch_required_terminal`` so the test can assert on ``spec.args``.

    :returns: ``{"spec": <launch spec>, "elicitation_kwargs": <kwargs>}``, the
        latter captured from the elicitation supervisor the forwarder task
        gathers (empty if that task never got to start it).
    """
    from omnigent.runner import _entry as _runner_entry

    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", tmp_path / "cursor-bridge")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.main.resolve_cursor_executable", lambda: "cursor-agent"
    )

    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.forwarder.supervise_cursor_forwarder",
        _no_op_forwarder,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.usage.supervise_cursor_usage_forwarder",
        _no_op_forwarder,
    )
    # The forwarder is stubbed, so the auth it would carry is never used — keep
    # the factory from reaching for ambient Databricks credentials in tests.
    monkeypatch.setattr(_runner_entry, "_make_auth_token_factory", lambda *a, **k: None)

    captured: dict[str, Any] = {"elicitation_kwargs": {}}
    started = asyncio.Event()

    async def _capture_elicitation_supervisor(**kwargs: Any) -> None:
        captured["elicitation_kwargs"] = kwargs
        started.set()

    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.permissions.supervise_cursor_transcript_elicitations",
        _capture_elicitation_supervisor,
    )

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures the launched terminal spec; no real terminal registry."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Record the spec and return a terminal resource view."""
            del terminal_name, session_key, resource_role
            captured["parent_os_env"] = parent_os_env
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_cursor_main",
                type="terminal",
                session_id=session_id,
                name="cursor:main",
                metadata={"terminal_name": "cursor", "session_key": "main", "running": True},
            )

    snapshot = {"workspace": str(workspace), "terminal_launch_args": terminal_launch_args}
    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=snapshot)),
    )
    try:
        await _auto_create_cursor_terminal(
            "c42dbcb16fd3a87ee8f5d1fe4cabfdf8",
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=fake_client,
            ensure_comment_relay=None,
            agent_spec=agent_spec,
        )
        # The bridge supervisors are gathered in a background task, so give it
        # a beat to record the kwargs the wiring derived.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(started.wait(), timeout=2.0)
    finally:
        await fake_client.aclose()
    return captured


@pytest.mark.asyncio
async def test_auto_create_cursor_terminal_injects_spec_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spec-pinned cursor model is threaded into the cursor-agent launch args.

    The web-UI / daemon path launches ``cursor-agent`` from the runner, so the
    session's ``executor.model`` (from ``--model`` or config.yaml ``model:``)
    must reach the TUI as ``--model <id>`` — the regression #933 fixes.
    """
    captured = await _run_auto_create_cursor_terminal(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        agent_spec=AgentSpec(
            spec_version=1, name="cursor", executor=ExecutorSpec(model="sonnet-4-thinking")
        ),
        terminal_launch_args=None,
    )
    spec = captured["spec"]
    assert spec.command == "cursor-agent"
    assert "--model" in spec.args
    assert spec.args[spec.args.index("--model") + 1] == "sonnet-4-thinking"


@pytest.mark.asyncio
async def test_auto_create_cursor_terminal_inherits_agent_os_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor launches with the sandbox and environment declared by its agent."""
    agent_os_env = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none"))
    captured = await _run_auto_create_cursor_terminal(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        agent_spec=AgentSpec(spec_version=1, name="cursor", os_env=agent_os_env),
        terminal_launch_args=None,
    )

    assert captured["parent_os_env"] is agent_os_env
    assert captured["spec"].os_env.sandbox is agent_os_env.sandbox


@pytest.mark.parametrize(
    "passthrough",
    [
        # Both the split (``-- --model X``) and joined (``--model=X``) forms a
        # user can pass through must suppress injection — otherwise cursor-agent
        # sees two ``--model`` values and selection is ambiguous.
        ["--model", "gpt-5"],
        ["--model=gpt-5"],
        ["-m", "gpt-5"],
    ],
    ids=["split", "joined", "short"],
)
@pytest.mark.asyncio
async def test_auto_create_cursor_terminal_user_model_wins(
    passthrough: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user-pinned passthrough model wins; the spec model is not injected."""
    captured = await _run_auto_create_cursor_terminal(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        agent_spec=AgentSpec(
            spec_version=1, name="cursor", executor=ExecutorSpec(model="sonnet-4-thinking")
        ),
        terminal_launch_args=passthrough,
    )
    spec = captured["spec"]
    # Exactly the user's args survive — no second ``--model`` / spec model added.
    assert spec.args.count("--model") == passthrough.count("--model")
    assert "sonnet-4-thinking" not in spec.args


@pytest.mark.parametrize(
    "spec_model",
    [None, "", "databricks-claude-opus", "databricks/claude-opus"],
    ids=["none", "empty", "databricks-dash", "databricks-slash"],
)
@pytest.mark.asyncio
async def test_auto_create_cursor_terminal_omits_model_when_unusable(
    spec_model: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No usable cursor model id → no ``--model`` (cursor-agent keeps its default).

    Gateway-routed ``databricks-*`` ids are not cursor-agent model ids, so they
    are dropped rather than passed through (which would error on launch).
    """
    captured = await _run_auto_create_cursor_terminal(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        agent_spec=AgentSpec(
            spec_version=1, name="cursor", executor=ExecutorSpec(model=spec_model)
        ),
        terminal_launch_args=None,
    )
    assert "--model" not in captured["spec"].args


@pytest.mark.parametrize(
    ("terminal_launch_args", "expected"),
    [
        (None, False),
        (["--auto-review"], False),
        (["--yolo=false"], False),
        (["--yolo"], True),
        (["--force"], True),
        (["-f"], True),
    ],
    ids=["none", "auto-review", "yolo-off", "yolo", "force", "short-force"],
)
@pytest.mark.asyncio
async def test_auto_create_cursor_terminal_wires_yolo_auto_accept(
    terminal_launch_args: list[str] | None,
    expected: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The elicitation supervisor's yolo stance is derived from the launch args.

    This wiring is the only thing that turns the in-pane auto-accept on. It is
    a single kwarg in a large auto-create function, so without this assertion a
    rebase can drop it and leave the feature inert with the rest of the suite
    green.
    """
    captured = await _run_auto_create_cursor_terminal(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        agent_spec=None,
        terminal_launch_args=terminal_launch_args,
    )
    assert captured["elicitation_kwargs"]["auto_accept_approvals"] is expected


@pytest.mark.parametrize(
    (
        "snapshot_external_id",
        "fork_carry_history",
        "resume_transcript_available",
        "initial_prompt_recorded",
        "expected_start_at_end",
        "expected_initial_prompt_count",
    ),
    [
        ("02857840-6362-408f-b41f-309e396ed7c6", False, True, True, True, 0),
        ("02857840-6362-408f-b41f-309e396ed7c6", False, False, True, False, 0),
        (None, False, False, False, False, 1),
        (None, True, False, True, False, 0),
        ("02857840-6362-408f-b41f-309e396ed7c6", False, True, False, True, 1),
    ],
    ids=[
        "resume",
        "resume-without-transcript",
        "fresh",
        "history-carrying-fork-without-transcript",
        "older-client-explicit-resume-prompt",
    ],
)
@pytest.mark.parametrize("reuse_local", [False, True])
@pytest.mark.asyncio
async def test_auto_create_claude_terminal_forwarder_skips_replayed_transcript_on_resume(
    snapshot_external_id: str | None,
    fork_carry_history: bool,
    resume_transcript_available: bool,
    initial_prompt_recorded: bool,
    expected_start_at_end: bool,
    reuse_local: bool,
    expected_initial_prompt_count: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Host-spawned resume starts the forwarder past the replayed transcript.

    On cold resume the runner synthesizes Claude's local transcript from
    AP's committed history and launches ``claude --resume``, so the
    transcript file already holds every item Omnigent has at offset 0. The
    forwarder must therefore start at the transcript end
    (``start_at_end=True``); starting at offset 0 would re-post the whole
    history as new ``external_conversation_item`` records — which carry no
    server-side dedup — duplicating the visible conversation on every
    resume. A fresh session has no ``--resume`` and an empty
    transcript, so it must forward from the beginning
    (``start_at_end=False``). This mirrors the CLI client's
    ``prepared.cold_resumed`` handling in ``claude_native.py``.

    :param snapshot_external_id: ``external_session_id`` returned in the AP
        session snapshot, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"`` for a resume, or
        ``None`` for a fresh session.
    :param expected_start_at_end: The ``start_at_end`` the forwarder must
        be launched with for that snapshot.
    :param fork_carry_history: Whether the session is a history-carrying fork.
    :param resume_transcript_available: Whether prior history can be restored.
    :param initial_prompt_recorded: Whether history already holds the stored
        prompt; an older client's explicit resume prompt has not run yet.
    :param expected_initial_prompt_count: The stored prompt reaches the
        terminal once unless the session already ran it.
    :param tmp_path: Pytest-provided temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    # Pin the launch config to Claude's native auth so the test does not
    # depend on the runner process's ambient Databricks profile.
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    forwarder_kwargs: dict[str, Any] = {}

    async def _capture_forwarder(**kwargs: Any) -> None:
        """Record the forwarder launch kwargs without opening a stream."""
        forwarder_kwargs.update(kwargs)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _capture_forwarder,
    )

    # A missing transcript must not replay an already consumed initial prompt.
    synth_calls: list[str] = []
    synth_costs: list[float | None] = []

    async def _fake_synth(
        client: Any,
        *,
        session_id: str,
        external_session_id: str,
        workspace: Path,
        bridge_dir: Path,
        resume_copy: bool = False,
        resume_cost_usd: float | None = None,
        reference_boundary: str | None = None,
    ) -> Any:
        """Record the resume id and cost and optionally return structured result."""
        assert not resume_copy
        assert reference_boundary is None
        assert bridge_dir == bridge_dir_for_bridge_id(session_id)
        del client, session_id, workspace
        synth_calls.append(external_session_id)
        from omnigent.harnesses.claude_native.main import ClaudeResumeTranscriptResolution

        synth_costs.append(resume_cost_usd)
        if not resume_transcript_available:
            return ClaudeResumeTranscriptResolution(None, reused_local=False, synthesized=False)
        transcript = tmp_path / f"{external_session_id}.jsonl"
        transcript.write_text('{"type":"user","message":{"content":"fixture"}}\n')
        if reuse_local:
            from omnigent.harnesses.claude_native.forwarder import (
                TranscriptForwardState,
                _jsonl_cursor_fingerprint,
                _write_forward_state,
            )

            bridge = claude_native_bridge.bridge_dir_for_conversation_id(
                "5cdbea97a2fb0c659bc09605401e2bb2"
            )
            _write_forward_state(
                bridge,
                TranscriptForwardState(
                    transcript_path=transcript,
                    line_cursor=0,
                    byte_offset=0,
                    cursor_fingerprint=_jsonl_cursor_fingerprint(transcript, 0),
                ),
            )
        return ClaudeResumeTranscriptResolution(
            transcript,
            reused_local=reuse_local,
            synthesized=not reuse_local,
        )

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ensure_local_claude_resume_transcript",
        _fake_synth,
    )

    initial_prompt = "Reply with READY once.\nThen wait for a new instruction."
    snapshot: dict[str, Any] = {
        "terminal_launch_args": [initial_prompt, "--permission-mode", "auto", "--verbose"],
        "native_usage_baseline": {"cumulative_cost_usd": 1.25},
    }
    if snapshot_external_id is not None:
        snapshot["external_session_id"] = snapshot_external_id
    if fork_carry_history:
        snapshot["labels"] = {FORK_CARRY_HISTORY_LABEL_KEY: "1"}
    recorded_user_texts = [
        initial_prompt if initial_prompt_recorded else "An earlier instruction."
    ]

    launched_args: list[str] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that returns a terminal without launching."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Return a terminal resource view without spawning a TTY."""
            del terminal_name, session_key
            launched_args.extend(spec.args)
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    await _auto_create_claude_terminal(
        "5cdbea97a2fb0c659bc09605401e2bb2",
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=_ResumeSnapshotServerClient(  # type: ignore[arg-type]
            "/v1/sessions/5cdbea97a2fb0c659bc09605401e2bb2",
            snapshot,
            items=[
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                }
                for text in recorded_user_texts
            ],
        ),
    )

    # The forwarder runs as a scheduled task; yield so the stub records its
    # kwargs before asserting.
    await asyncio.sleep(0)

    # Crux of the fix: resume skips the replayed transcript, a fresh session
    # forwards from the start. A regression to the old hardcoded
    # ``start_at_end=False`` flips the resume case False and reintroduces
    # the duplicate-history bug; the ``is`` comparison also fails if a
    # truthy non-bool leaks through.
    assert forwarder_kwargs.get("start_at_end") is expected_start_at_end, (
        f"forwarder start_at_end={forwarder_kwargs.get('start_at_end')!r}; "
        f"expected {expected_start_at_end!r} for external_session_id="
        f"{snapshot_external_id!r}. False on resume means the whole "
        f"transcript is re-posted."
    )

    # ``start_at_end`` must be correct *because* the resume branch ran, not
    # by coincidence: synthesis happens exactly when (and only when) the
    # snapshot carried an external session id.
    if snapshot_external_id is not None:
        assert synth_calls == [snapshot_external_id]
        # A cold resume keeps counting from the session's own cost.
        assert synth_costs == [1.25]
    else:
        assert len(synth_calls) == int(fork_carry_history)
        # A fork's rebuild starts its own count.
        assert synth_costs == [None] * int(fork_carry_history)

    if snapshot_external_id is not None and reuse_local and resume_transcript_available:
        from omnigent.harnesses.claude_native.forwarder import _read_forward_state

        saved = _read_forward_state(
            claude_native_bridge.bridge_dir_for_conversation_id("5cdbea97a2fb0c659bc09605401e2bb2")
        )
        assert saved is not None and saved.byte_offset == 0
        assert forwarder_kwargs.get("start_at_offset") is None

    # Startup gets image guidance; session-title metadata stays out of it. A
    # resumed conversation can replay its recorded system prompt, so a resume
    # gets the guidance through SessionStart instead of the prompt file.
    resumed = snapshot_external_id is not None and resume_transcript_available
    assert ("--resume" in launched_args) is resumed
    bridge_dir = Path(launched_args[launched_args.index("--settings") + 1]).parent
    startup_context = bridge_dir / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
    if resumed:
        assert _claude_startup_text(launched_args) == ""
        assert startup_context.read_text(encoding="utf-8") == WORKSPACE_IMAGE_INSTRUCTION
    else:
        assert _claude_startup_text(launched_args) == WORKSPACE_IMAGE_INSTRUCTION
        assert not startup_context.exists()

    permission_mode_index = launched_args.index("--permission-mode")
    assert launched_args[permission_mode_index + 1] == "auto"
    assert "--verbose" in launched_args
    assert launched_args.count(initial_prompt) == expected_initial_prompt_count, (
        "The stored prompt must reach the terminal once and must not be "
        "submitted again after the session already ran it."
    )


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_resumes_a_copy_while_a_background_job_runs_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A cold resume of a session a background Claude job runs launches a copy.

    Claude refuses ``claude --resume <id>`` while its own background job still
    holds the session, so the Claude terminal would exit at startup. The
    runner must rebuild the history under a fresh id and resume that instead.
    """
    session_external_id = "02857840-6362-408f-b41f-309e396ed7c6"
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    config_dir = tmp_path / "claude-config"
    (config_dir / "sessions").mkdir(parents=True)
    (config_dir / "sessions" / f"{os.getppid()}.json").write_text(
        json.dumps({"sessionId": session_external_id, "kind": "bg", "jobId": "ab12cd34"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    synth_calls: list[str] = []

    async def _fake_synth(
        client: Any,
        *,
        session_id: str,
        external_session_id: str,
        workspace: Path,
        bridge_dir: Path,
        resume_copy: bool,
        resume_cost_usd: float | None = None,
        reference_boundary: str | None = None,
    ) -> Path:
        """Record the id the transcript is rebuilt under."""
        assert resume_copy
        assert reference_boundary is None
        del client, session_id, workspace, bridge_dir
        synth_calls.append(external_session_id)
        from omnigent.harnesses.claude_native.main import ClaudeResumeTranscriptResolution

        transcript = tmp_path / f"{external_session_id}.jsonl"
        transcript.touch()
        return ClaudeResumeTranscriptResolution(transcript, reused_local=False, synthesized=True)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ensure_local_claude_resume_transcript",
        _fake_synth,
    )

    captured: dict[str, Any] = {}

    await _auto_create_claude_terminal(
        "5cdbea97a2fb0c659bc09605401e2bb2",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=_ResumeSnapshotServerClient(  # type: ignore[arg-type]
            "/v1/sessions/5cdbea97a2fb0c659bc09605401e2bb2",
            {"external_session_id": session_external_id},
        ),
    )

    launched_args = list(captured["spec"].args)
    assert len(synth_calls) == 1
    copy_session_id = synth_calls[0]
    assert copy_session_id != session_external_id
    resume_index = launched_args.index("--resume")
    assert launched_args[resume_index + 1] == copy_session_id
    assert session_external_id not in launched_args


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_resumes_in_place_when_the_registry_check_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry probe that raises still resumes the session's own id, with its history."""
    session_external_id = "02857840-6362-408f-b41f-309e396ed7c6"
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    def broken_registry(session_id: str, **kwargs: object) -> None:
        raise RuntimeError("unreadable registry")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.find_background_holder", broken_registry
    )
    synth_calls: list[str] = []

    async def _fake_synth(
        client: Any,
        *,
        session_id: str,
        external_session_id: str,
        workspace: Path,
        bridge_dir: Path,
        resume_copy: bool,
        resume_cost_usd: float | None = None,
        reference_boundary: str | None = None,
    ) -> Path:
        """Record the id the transcript is rebuilt under."""
        assert not resume_copy
        assert reference_boundary is None
        del client, session_id, workspace, bridge_dir
        synth_calls.append(external_session_id)
        from omnigent.harnesses.claude_native.main import ClaudeResumeTranscriptResolution

        transcript = tmp_path / f"{external_session_id}.jsonl"
        transcript.touch()
        return ClaudeResumeTranscriptResolution(transcript, reused_local=False, synthesized=True)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ensure_local_claude_resume_transcript",
        _fake_synth,
    )
    captured: dict[str, Any] = {}

    await _auto_create_claude_terminal(
        "5cdbea97a2fb0c659bc09605401e2bb2",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=_ResumeSnapshotServerClient(  # type: ignore[arg-type]
            "/v1/sessions/5cdbea97a2fb0c659bc09605401e2bb2",
            {"external_session_id": session_external_id},
        ),
    )

    launched_args = list(captured["spec"].args)
    assert synth_calls == [session_external_id]
    assert launched_args[launched_args.index("--resume") + 1] == session_external_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reused_local", "synthesized", "prior_labels", "expected_mode", "expected_count"),
    [
        (True, False, {"omnigent.claude_native.resume_count": "2"}, "kept", "3"),
        (False, True, {}, "rebuilt", "1"),
    ],
)
async def test_auto_create_claude_terminal_records_cold_resume_transcript_outcome(
    reused_local: bool,
    synthesized: bool,
    prior_labels: dict[str, str],
    expected_mode: str,
    expected_count: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cold relaunch logs whether the local transcript was kept or rebuilt and stamps labels."""
    from omnigent.harnesses.claude_native.main import (
        CLAUDE_RESUME_COUNT_LABEL_KEY,
        CLAUDE_RESUME_TRANSCRIPT_LABEL_KEY,
        ClaudeResumeTranscriptResolution,
    )

    absent = ClaudeResumeTranscriptResolution(None, reused_local=False, synthesized=False)
    assert absent.mode is None
    assert (
        ClaudeResumeTranscriptResolution(
            tmp_path / "kept.jsonl",
            reused_local=True,
            synthesized=False,
        ).mode
        == "kept"
    )
    assert (
        ClaudeResumeTranscriptResolution(
            tmp_path / "rebuilt.jsonl",
            reused_local=False,
            synthesized=True,
        ).mode
        == "rebuilt"
    )

    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    session_external_id = "02857840-6362-408f-b41f-309e396ed7c6"
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    async def _fake_synth(
        client: Any,
        *,
        session_id: str,
        external_session_id: str,
        workspace: Path,
        bridge_dir: Path,
        resume_copy: bool,
        resume_cost_usd: float | None = None,
        reference_boundary: str | None = None,
    ) -> ClaudeResumeTranscriptResolution:
        del (
            client,
            session_id,
            workspace,
            bridge_dir,
            resume_copy,
            resume_cost_usd,
            reference_boundary,
        )
        transcript = tmp_path / f"{external_session_id}.jsonl"
        transcript.write_text('{"type":"user"}\n', encoding="utf-8")
        return ClaudeResumeTranscriptResolution(
            transcript,
            reused_local=reused_local,
            synthesized=synthesized,
        )

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ensure_local_claude_resume_transcript",
        _fake_synth,
    )
    captured: dict[str, Any] = {}
    client = _ResumeSnapshotServerClient(
        f"/v1/sessions/{session_id}",
        {"external_session_id": session_external_id, "labels": prior_labels},
    )

    with caplog.at_level(logging.INFO, logger="omnigent.harnesses.claude_native.main"):
        await _auto_create_claude_terminal(
            session_id,
            _RecordingClaudeRegistry(captured),
            lambda _sid, _evt: None,
            server_client=client,  # type: ignore[arg-type]
        )

    assert (
        f"claude-native: cold resume of {session_id} used the {expected_mode} transcript; "
        f"resume={expected_count}"
    ) in caplog.text
    expected_patch = (
        f"/v1/sessions/{session_id}",
        {
            "json": {
                "labels": {
                    CLAUDE_RESUME_TRANSCRIPT_LABEL_KEY: expected_mode,
                    CLAUDE_RESUME_COUNT_LABEL_KEY: expected_count,
                }
            },
            "params": {"include_usage": "false"},
            "timeout": 10.0,
        },
    )
    assert expected_patch in client.patches

    from omnigent.harnesses.claude_native import main as claude_native_main

    cli_client = _ResumeSnapshotServerClient(f"/v1/sessions/{session_id}", {})

    @contextlib.asynccontextmanager
    async def _fake_open_client(*_args: Any, **_kwargs: Any):
        yield cli_client

    async def _fake_find_running(_c: object, _sid: str) -> str | None:
        return None

    async def _fake_resolve_args(
        _c: object, _sid: str
    ) -> tuple[tuple[str, ...], ClaudeResumeTranscriptResolution]:
        return (
            ("--resume", session_external_id),
            ClaudeResumeTranscriptResolution(
                tmp_path / f"{session_external_id}.jsonl",
                reused_local=reused_local,
                synthesized=synthesized,
            ),
        )

    async def _fake_fetch_labels(_c: object, _sid: str) -> dict[str, str]:
        return dict(prior_labels)

    async def _fake_launch_terminal(*_args: object, **_kwargs: object) -> str:
        return "terminal_claude_main"

    async def _fake_read_tmux(_c: object, _sid: str) -> SimpleNamespace:
        return SimpleNamespace(socket=None, target=None)

    monkeypatch.setattr("omnigent.cli_auth.open_server_client", _fake_open_client)
    monkeypatch.setattr(claude_native_main, "_find_running_claude_terminal", _fake_find_running)
    monkeypatch.setattr(claude_native_main, "_resolve_cold_resume_args", _fake_resolve_args)
    monkeypatch.setattr(claude_native_main, "_fetch_claude_session_labels", _fake_fetch_labels)
    monkeypatch.setattr(claude_native_main, "_launch_claude_terminal", _fake_launch_terminal)
    monkeypatch.setattr(claude_native_main, "_read_claude_terminal_tmux", _fake_read_tmux)
    monkeypatch.setattr(
        claude_native_main,
        "_prepare_cold_resume_forward_state",
        lambda **_kw: False,
    )

    await claude_native_main._prepare_claude_terminal(
        base_url="http://127.0.0.1:8000",
        headers={},
        session_id=session_id,
        runner_id=None,
        session_bundle=None,
        claude_args=(),
        command="claude",
    )
    assert cli_client.patches == [expected_patch]


@pytest.mark.asyncio
@pytest.mark.parametrize("side_chat", [False, True], ids=["fork", "side-chat"])
@pytest.mark.parametrize("source_transcript", ["missing", "unreadable", "available"])
async def test_auto_create_claude_fork_preserves_history_in_another_workspace(
    source_transcript: str,
    side_chat: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A fork rebuilds missing local history and resumes it in the chosen directory.

    A side chat's copied history is marked as reference only, once and right
    after it, on its first launch, when a relaunch reuses the local transcript,
    and when a relaunch rebuilds its own turns. A rebuild after compaction keeps
    no note after the side chat's own instructions.
    """
    from unittest.mock import AsyncMock

    from omnigent.harnesses.claude_native import main as claude_native
    from omnigent.runner.native import orchestration
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitSnapshot,
    )

    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    source_uuid = "11111111-1111-1111-1111-111111111111"
    workspace = tmp_path / "chosen-workspace"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(
        claude_native_bridge, "ensure_claude_workspace_trusted", lambda *a, **k: None
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(orchestration, "resolve_cli_binary", lambda _: None)
    monkeypatch.setattr("omnigent.config.load_effective_config", lambda **_: {})
    forwarder = AsyncMock()
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder", forwarder
    )

    source_path = tmp_path / "projects" / "old-workspace" / f"{source_uuid}.jsonl"
    source_text = json.dumps(
        {
            "type": "user",
            "uuid": "source-message",
            "parentUuid": None,
            "sessionId": source_uuid,
            "cwd": "/missing-workspace",
            "message": {"role": "user", "content": "Remember the recovery context."},
        }
    )
    if source_transcript != "missing":
        source_path.parent.mkdir(parents=True)
        source_path.write_text(source_text + "\n", encoding="utf-8")
    if source_transcript == "unreadable":

        def unreadable_clone(**_: Any) -> None:
            raise OSError("Source transcript is unreadable")

        monkeypatch.setattr(claude_native, "_clone_claude_transcript", unreadable_clone)

    history_requests: list[str] = []
    patched_ids: list[str] = []
    history_items: list[dict[str, Any]] = [
        {
            # A side chat's copied items share its id's leading characters.
            "id": session_id[:12] + "0" * 20,
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Remember the recovery context."}],
        }
    ]

    history_unavailable = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            external_id = json.loads(request.content).get("external_session_id")
            if external_id:
                patched_ids.append(external_id)
            return httpx.Response(200, json={})
        if request.url.path.endswith("/resources/files"):
            return httpx.Response(200, json={"data": []})
        if request.method == "POST" and request.url.path.endswith("/events"):
            # Resuming the kept transcript without a forwarding cursor posts a notice.
            return httpx.Response(200, json={})
        assert request.url.path == f"/v1/sessions/{session_id}/items"
        history_requests.append(request.url.path)
        if history_unavailable:
            return httpx.Response(500, json={"error": {"code": "internal_error"}})
        return httpx.Response(200, json={"data": history_items, "has_more": False})

    labels = {
        "omnigent.fork.source_external_session_id": source_uuid,
        "omnigent.fork.carry_history": "1",
    }
    if side_chat:
        labels[SIDE_CHAT_LABEL_KEY] = "1"

    async def launch(external_session_id: str | None) -> Any:
        captured: dict[str, Any] = {}
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8000"
        ) as client:
            await _auto_create_claude_terminal(
                session_id,
                _RecordingClaudeRegistry(captured),
                lambda _sid, _evt: None,
                server_client=client,
                session_init=RunnerSessionInitEnvelope(
                    protocol_version=SESSION_INIT_PROTOCOL_VERSION,
                    server_version="test",
                    session_id=session_id,
                    agent_id="agent",
                    snapshot=RunnerSessionInitSnapshot(
                        created_at=0,
                        updated_at=0,
                        workspace=str(workspace),
                        external_session_id=external_session_id,
                        labels=labels,
                    ),
                ),
                auth_token_factory=lambda: None,
                resolve_launch_config=AsyncMock(return_value=None),
            )
            await asyncio.sleep(0)
        return captured["spec"]

    spec = await launch(None)
    assert spec.os_env.cwd == str(workspace)
    assert "--resume" in spec.args
    resume_id = spec.args[spec.args.index("--resume") + 1]
    assert resume_id != source_uuid
    assert patched_ids == [resume_id]
    transcript = claude_native._claude_project_dir_for_cwd(workspace) / f"{resume_id}.jsonl"
    records = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
    assert records and all(record["cwd"] == str(workspace) for record in records)
    assert all(record["sessionId"] == resume_id for record in records)
    assert "Remember the recovery context." in transcript.read_text(encoding="utf-8")
    assert bool(history_requests) is (source_transcript != "available")
    assert forwarder.call_args.kwargs["start_at_end"] is True
    # The forwarder starts past the whole synthesized prefix — the clone plus
    # its boundary record on the clone path — so the boundary is never posted
    # back as a new item. Measuring before the boundary write makes this fail.
    assert forwarder.call_args.kwargs["start_at_offset"] == transcript.stat().st_size
    if source_transcript != "missing":
        assert source_path.read_text(encoding="utf-8") == source_text + "\n"

    def transcript_texts() -> list[tuple[str, bool]]:
        lines = transcript.read_text(encoding="utf-8").splitlines()
        return [
            (record["message"]["content"], record.get("isMeta") is True)
            for record in map(json.loads, lines)
            if "message" in record
        ]

    copied = [("Remember the recovery context.", False)]
    boundary = [(SIDE_REFERENCE_ONLY_INSTRUCTIONS, True)] if side_chat else []
    assert transcript_texts() == copied + boundary
    if source_transcript == "available":
        # The clone is the parent's records plus exactly one appended boundary
        # record, chained onto the parent's leaf ("source-message") so a
        # resumed conversation walks parent history, then boundary, then the
        # side chat's own turns. The record carries the stable uuid both
        # transcript paths derive for this side chat.
        expected_boundary_uuid = claude_native._synthetic_claude_transcript_uuid(
            session_id=session_id,
            external_session_id=resume_id,
            item=claude_native._side_chat_reference_boundary_item(
                SIDE_REFERENCE_ONLY_INSTRUCTIONS
            ),
            index=0,
        )
        boundary_records = [
            record
            for record in map(json.loads, transcript.read_text(encoding="utf-8").splitlines())
            if record.get("uuid") == expected_boundary_uuid
        ]
        if side_chat:
            assert len(boundary_records) == 1
            assert boundary_records[0]["parentUuid"] == "source-message"
            assert boundary_records[0]["sessionId"] == resume_id
            assert boundary_records[0]["cwd"] == str(workspace)
            assert boundary_records[0]["message"] == {
                "role": "user",
                "content": SIDE_REFERENCE_ONLY_INSTRUCTIONS,
            }
        else:
            assert boundary_records == []

    # Without server history, the relaunch resumes the local transcript as it is.
    local_texts = transcript_texts()
    history_unavailable = True
    spec = await launch(resume_id)
    history_unavailable = False
    assert spec.args[spec.args.index("--resume") + 1] == resume_id
    assert transcript_texts() == local_texts

    history_items.append(
        {
            "id": "fb499e6b60525e56af49eff99a44dedf",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Hi"}],
        }
    )
    # A kept local transcript is authoritative; a relaunch without one (another
    # host) rebuilds the side chat's own turns from server history.
    spec = await launch(resume_id)
    assert spec.args[spec.args.index("--resume") + 1] == resume_id
    assert transcript_texts() == local_texts
    transcript.unlink()
    spec = await launch(resume_id)
    assert spec.args[spec.args.index("--resume") + 1] == resume_id
    assert transcript_texts() == [*copied, *boundary, ("Hi", False)]

    summary = "Summary of the conversation so far."
    history_items += [
        {
            "id": "cmp_side_chat",
            "type": "compaction",
            "token_count": 10,
            "compacted_messages": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": summary}],
                }
            ],
        },
        {
            "id": "b2e5c4f9a0d1e3f5a7b9c1d3e5f7a9b1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Now list the files."}],
        },
    ]
    transcript.unlink()
    spec = await launch(resume_id)
    assert spec.args[spec.args.index("--resume") + 1] == resume_id
    assert transcript_texts() == [(summary, False), ("Now list the files.", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clone_outcome", ["declined", "raised", "empty-history"], ids=["declined", "raised", "fresh"]
)
async def test_auto_create_claude_side_chat_never_resumes_unfenced_history(
    clone_outcome: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A side chat whose clone cannot carry the boundary falls back, never resumes raw.

    When the boundary placement is declined (the parent transcript holds no
    conversation to fence off) or raises (a failed write), the clone is
    discarded — no file is published — and the item-history rebuild inserts
    the boundary instead. With no history to rebuild either, the session
    launches fresh rather than resuming inherited history unfenced.
    """
    from unittest.mock import AsyncMock

    from omnigent.harnesses.claude_native import main as claude_native
    from omnigent.runner.native import orchestration
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitSnapshot,
    )

    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    source_uuid = "11111111-1111-1111-1111-111111111111"
    workspace = tmp_path / "chosen-workspace"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(
        claude_native_bridge, "ensure_claude_workspace_trusted", lambda *a, **k: None
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(orchestration, "resolve_cli_binary", lambda _: None)
    monkeypatch.setattr("omnigent.config.load_effective_config", lambda **_: {})
    forwarder = AsyncMock()
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder", forwarder
    )

    source_path = tmp_path / "projects" / "old-workspace" / f"{source_uuid}.jsonl"
    source_path.parent.mkdir(parents=True)
    if clone_outcome in ("declined", "empty-history"):
        # Bookkeeping-only rows: no chained record, so the clone is declined.
        source_path.write_text(
            json.dumps({"type": "summary", "leafUuid": "abc"})
            + "\n"
            + json.dumps({"type": "api-request", "request": {}})
            + "\n",
            encoding="utf-8",
        )
    else:
        source_path.write_text(
            json.dumps(
                {
                    "type": "user",
                    "uuid": "source-message",
                    "parentUuid": None,
                    "cwd": "/missing-workspace",
                    "sessionId": source_uuid,
                    "message": {"role": "user", "content": "Remember the recovery context."},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        if clone_outcome == "raised":
            import click

            def broken_append(self: object, *args: object, **kwargs: object) -> None:
                raise click.ClickException("boundary write exploded")

            monkeypatch.setattr(
                claude_native._SideChatCloneBoundaryScan, "append_to", broken_append
            )

    history_items: list[dict[str, Any]] = (
        []
        if clone_outcome == "empty-history"
        else [
            {
                # A side chat's copied items share its id's leading characters.
                "id": session_id[:12] + "0" * 20,
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Remember the recovery context."}],
            }
        ]
    )
    patched_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            external_id = json.loads(request.content).get("external_session_id")
            if external_id:
                patched_ids.append(external_id)
            return httpx.Response(200, json={})
        if request.url.path.endswith("/resources/files"):
            return httpx.Response(200, json={"data": []})
        assert request.url.path == f"/v1/sessions/{session_id}/items"
        return httpx.Response(200, json={"data": history_items, "has_more": False})

    captured: dict[str, Any] = {}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8000"
    ) as client:
        await _auto_create_claude_terminal(
            session_id,
            _RecordingClaudeRegistry(captured),
            lambda _sid, _evt: None,
            server_client=client,
            session_init=RunnerSessionInitEnvelope(
                protocol_version=SESSION_INIT_PROTOCOL_VERSION,
                server_version="test",
                session_id=session_id,
                agent_id="agent",
                snapshot=RunnerSessionInitSnapshot(
                    created_at=0,
                    updated_at=0,
                    workspace=str(workspace),
                    external_session_id=None,
                    labels={
                        "omnigent.fork.source_external_session_id": source_uuid,
                        "omnigent.fork.carry_history": "1",
                        SIDE_CHAT_LABEL_KEY: "1",
                    },
                ),
            ),
            auth_token_factory=lambda: None,
            resolve_launch_config=AsyncMock(return_value=None),
        )
        await asyncio.sleep(0)
    spec = captured["spec"]

    if clone_outcome == "empty-history":
        # Nothing inherited and nothing owned: launch fresh, never --resume.
        assert "--resume" not in spec.args
        assert patched_ids == []
        return

    # The clone was discarded, so the item-history rebuild inserted the boundary.
    assert "--resume" in spec.args
    resume_id = spec.args[spec.args.index("--resume") + 1]
    assert resume_id != source_uuid
    assert patched_ids == [resume_id]
    transcript = claude_native._claude_project_dir_for_cwd(workspace) / f"{resume_id}.jsonl"
    texts = [
        (record["message"]["content"], record.get("isMeta") is True)
        for record in map(json.loads, transcript.read_text(encoding="utf-8").splitlines())
        if "message" in record
    ]
    assert texts == [
        ("Remember the recovery context.", False),
        (SIDE_REFERENCE_ONLY_INSTRUCTIONS, True),
    ]
    # No half-written clone was published alongside the rebuilt transcript.
    project_dir = claude_native._claude_project_dir_for_cwd(workspace)
    assert [path.name for path in project_dir.glob("*.jsonl")] == [f"{resume_id}.jsonl"]
    assert not list(project_dir.glob("*.tmp"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history_kind",
    ["empty-message", "hidden-instruction"],
    ids=["empty-message", "hidden-instruction"],
)
async def test_auto_create_claude_side_chat_boundary_follows_copied_history_that_reaches_the_model(
    history_kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The rebuild's boundary follows copied history that reaches the model.

    The clone is declined (a bookkeeping-only parent), so the rebuild decides.
    An empty copied message produces no record at all: nothing is resumable
    and the session launches fresh. A hidden instruction still reaches the
    model, so the rebuilt transcript carries the boundary between it and the
    side chat's own greeting.
    """
    from unittest.mock import AsyncMock

    from omnigent.harnesses.claude_native import main as claude_native
    from omnigent.runner.native import orchestration
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitSnapshot,
    )

    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    source_uuid = "11111111-1111-1111-1111-111111111111"
    workspace = tmp_path / "chosen-workspace"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(
        claude_native_bridge, "ensure_claude_workspace_trusted", lambda *a, **k: None
    )
    monkeypatch.setattr(claude_native, "_CLAUDE_PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(orchestration, "resolve_cli_binary", lambda _: None)
    monkeypatch.setattr("omnigent.config.load_effective_config", lambda **_: {})
    forwarder = AsyncMock()
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder", forwarder
    )

    # A bookkeeping-only parent declines the clone, so the rebuild decides.
    source_path = tmp_path / "projects" / "old-workspace" / f"{source_uuid}.jsonl"
    source_path.parent.mkdir(parents=True)
    source_path.write_text(
        json.dumps({"type": "summary", "leafUuid": "abc"})
        + "\n"
        + json.dumps({"type": "api-request", "request": {}})
        + "\n",
        encoding="utf-8",
    )
    copied_text = (
        "" if history_kind == "empty-message" else "Use the parent's skill to run the checks."
    )
    copied_item: dict[str, Any] = {
        "id": session_id[:12] + "0" * 20,
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": copied_text}],
    }
    if history_kind == "hidden-instruction":
        copied_item["is_meta"] = True
        history_items = [
            copied_item,
            {
                "id": "fb499e6b60525e56af49eff99a44dedf",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Hi"}],
            },
        ]
    else:
        history_items = [copied_item]
    patched_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            external_id = json.loads(request.content).get("external_session_id")
            if external_id:
                patched_ids.append(external_id)
            return httpx.Response(200, json={})
        if request.url.path.endswith("/resources/files"):
            return httpx.Response(200, json={"data": []})
        assert request.url.path == f"/v1/sessions/{session_id}/items"
        return httpx.Response(200, json={"data": history_items, "has_more": False})

    captured: dict[str, Any] = {}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8000"
    ) as client:
        await _auto_create_claude_terminal(
            session_id,
            _RecordingClaudeRegistry(captured),
            lambda _sid, _evt: None,
            server_client=client,
            session_init=RunnerSessionInitEnvelope(
                protocol_version=SESSION_INIT_PROTOCOL_VERSION,
                server_version="test",
                session_id=session_id,
                agent_id="agent",
                snapshot=RunnerSessionInitSnapshot(
                    created_at=0,
                    updated_at=0,
                    workspace=str(workspace),
                    external_session_id=None,
                    labels={
                        "omnigent.fork.source_external_session_id": source_uuid,
                        "omnigent.fork.carry_history": "1",
                        SIDE_CHAT_LABEL_KEY: "1",
                    },
                ),
            ),
            auth_token_factory=lambda: None,
            resolve_launch_config=AsyncMock(return_value=None),
        )
        await asyncio.sleep(0)
    spec = captured["spec"]

    if history_kind == "empty-message":
        # No record came of the copied history: nothing to resume, launch fresh.
        assert "--resume" not in spec.args
        assert patched_ids == []
        return

    # The hidden instruction is fenced: the boundary separates it from the
    # side chat's own greeting.
    assert "--resume" in spec.args
    resume_id = spec.args[spec.args.index("--resume") + 1]
    assert patched_ids == [resume_id]
    transcript = claude_native._claude_project_dir_for_cwd(workspace) / f"{resume_id}.jsonl"
    texts = [
        (record["message"]["content"], record.get("isMeta") is True)
        for record in map(json.loads, transcript.read_text(encoding="utf-8").splitlines())
        if "message" in record
    ]
    assert texts == [
        ("Use the parent's skill to run the checks.", False),
        (SIDE_REFERENCE_ONLY_INSTRUCTIONS, True),
        ("Hi", False),
    ]


@pytest.mark.parametrize(
    ("server_claude_sid", "current_bridge", "expect_server_sid", "second_attempt"),
    [
        (None, True, False, None),
        ("02857840-6362-408f-b41f-309e396ed7c6", True, False, None),
        ("02857840-6362-408f-b41f-309e396ed7c6", False, True, None),
        ("02857840-6362-408f-b41f-309e396ed7c6", True, False, "failed-launch"),
        ("02857840-6362-408f-b41f-309e396ed7c6", True, False, "idle-release"),
    ],
    ids=[
        "missing-server-binding",
        "current-bridge-newer-than-server",
        "foreign-bridge-does-not-override",
        "retry-after-failed-launch",
        "resume-after-idle-release",
    ],
)
@pytest.mark.asyncio
async def test_auto_create_claude_terminal_cold_resume_retains_confirmed_sid(
    server_claude_sid: str | None,
    current_bridge: bool,
    expect_server_sid: bool,
    second_attempt: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold resume retains the owner-confirmed id across retries and cleanup.

    A current-owned pre-wipe bridge supplies the newest id without letting a
    successor rebind the old session. Failed launches retain it in bridge
    state, while bridge-deleting resumable cleanup retains it in labels.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    # Write the previous claude_session_id into the bridge state.json *before*
    # auto-create runs so the pre-wipe read can find it.
    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    prior_claude_sid = "3d10247d-c3c0-4689-8cbd-862d7453bf70"
    pre_bridge_dir = bridge_dir_for_bridge_id(session_id)
    pre_bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (pre_bridge_dir / "state.json").write_text(
        json.dumps({"claude_session_id": prior_claude_sid}), encoding="utf-8"
    )
    (pre_bridge_dir / "bridge.json").write_text(
        json.dumps(
            {
                "active_session_id": (
                    session_id if current_bridge else "16b56b3db496417b4413c44e9a7a6478"
                )
            }
        ),
        encoding="utf-8",
    )

    synth_calls: list[str] = []

    async def _fake_synth(
        client: Any,
        *,
        session_id: str,
        external_session_id: str,
        workspace: Path,
        bridge_dir: Path,
        resume_copy: bool,
        resume_cost_usd: float | None = None,
        reference_boundary: str | None = None,
    ) -> Any:
        assert bridge_dir == bridge_dir_for_bridge_id(session_id)
        assert not resume_copy
        assert reference_boundary is None
        del client, session_id, workspace
        synth_calls.append(external_session_id)
        from omnigent.harnesses.claude_native.main import ClaudeResumeTranscriptResolution

        transcript = tmp_path / f"{external_session_id}.jsonl"
        transcript.write_text('{"type":"user","message":{"content":"fixture"}}\n')
        return ClaudeResumeTranscriptResolution(transcript, reused_local=False, synthesized=True)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ensure_local_claude_resume_transcript",
        _fake_synth,
    )

    forwarder_kwargs: dict[str, Any] = {}

    async def _capture_forwarder(**kwargs: Any) -> None:
        forwarder_kwargs.update(kwargs)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _capture_forwarder,
    )

    class _NullBindingServerClient(NullServerClient):
        """Server client with a stale external id and optionally durable labels."""

        def __init__(self, external_session_id: str | None, *, track_labels: bool) -> None:
            self._external_session_id = external_session_id
            self._track_labels = track_labels
            self._labels: dict[str, str] = {}
            self.patch_bodies: list[dict[str, Any]] = []

        async def get(self, url: str, **kwargs: Any) -> NullServerClient._Response:
            del kwargs
            if url.endswith("/labels"):
                labels = dict(self._labels)

                class _LabelsResponse(NullServerClient._Response):
                    def json(self) -> dict[str, Any]:
                        return {"labels": labels}

                return _LabelsResponse()

            snapshot: dict[str, Any] = {"labels": dict(self._labels)}
            if self._external_session_id is not None:
                snapshot["external_session_id"] = self._external_session_id

            class _SnapResponse(NullServerClient._Response):
                def json(self) -> dict[str, Any]:
                    return snapshot

            return _SnapResponse()

        async def patch(self, url: str, **kwargs: Any) -> NullServerClient._Response:
            del url
            body = kwargs.get("json")
            if isinstance(body, dict):
                self.patch_bodies.append(body)
                labels = body.get("labels")
                if self._track_labels and isinstance(labels, dict):
                    self._labels.update({str(key): str(value) for key, value in labels.items()})
            return self._Response()

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        def __init__(self, *, fail_first: bool) -> None:
            super().__init__()
            self._fail_first = fail_first
            self.launch_args: list[list[str]] = []

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key, resource_role, parent_os_env
            self.launch_args.append(list(spec.args))
            if self._fail_first:
                self._fail_first = False
                raise RuntimeError("simulated launch failure before Claude hook")
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    client = _NullBindingServerClient(
        server_claude_sid,
        track_labels=second_attempt != "failed-launch",
    )
    registry = _FakeResourceRegistry(fail_first=second_attempt == "failed-launch")
    attempt_count = 2 if second_attempt is not None else 1
    state_after_failure: dict[str, Any] | None = None
    for attempt in range(attempt_count):
        try:
            await _auto_create_claude_terminal(
                session_id,
                registry,
                lambda _sid, _evt: None,
                server_client=client,  # type: ignore[arg-type]
            )
        except RuntimeError as exc:
            assert second_attempt == "failed-launch" and attempt == 0
            assert str(exc) == "simulated launch failure before Claude hook"
        else:
            assert second_attempt != "failed-launch" or attempt == 1
        await asyncio.sleep(0)
        if second_attempt == "failed-launch" and attempt == 0:
            state_path = pre_bridge_dir / "state.json"
            state_after_failure = (
                json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None
            )
        if second_attempt == "idle-release" and attempt == 0:
            import shutil

            shutil.rmtree(pre_bridge_dir)

    expected_resume_sid = server_claude_sid if expect_server_sid else prior_claude_sid
    assert synth_calls == [expected_resume_sid] * attempt_count
    assert len(registry.launch_args) == attempt_count
    for launch_args in registry.launch_args:
        assert launch_args[launch_args.index("--resume") + 1] == expected_resume_sid
    if second_attempt == "failed-launch":
        assert state_after_failure is not None
        assert state_after_failure["claude_session_id"] == expected_resume_sid

    binding_label_key = "omnigent.claude_native.confirmed_session"
    binding_payloads = [
        body["labels"][binding_label_key]
        for body in client.patch_bodies
        if isinstance(body.get("labels"), dict) and binding_label_key in body["labels"]
    ]
    assert binding_payloads
    for raw_binding in binding_payloads:
        assert json.loads(raw_binding) == {
            "omnigent_session_id": session_id,
            "claude_session_id": expected_resume_sid,
        }
    assert forwarder_kwargs.get("start_at_end") is True


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_does_not_promote_foreign_bridge_sid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successor's bridge hint must never become this session's durable binding.

    Upstream #11836: after repeated ``/clear`` runs, session A's bridge label can
    point at replacement C's live bridge. When the server snapshot is missing
    ``external_session_id``, the cold-resume fallback still resumes C once; that
    id belongs to another conversation and must not outlive the launch. Otherwise
    a later start — after bridge cleanup and with the server naming this
    session's own transcript — would resume C again.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)

    session_id = "5cdbea97a2fb0c659bc09605401e2bb2"
    successor_owner = "16b56b3db496417b4413c44e9a7a6478"
    foreign_claude_sid = "c6e0f48a-1a4e-4f57-9a03-8f0cd8b1e0c4"
    own_claude_sid = "02857840-6362-408f-b41f-309e396ed7c6"
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (bridge_dir / "state.json").write_text(
        json.dumps({"claude_session_id": foreign_claude_sid}), encoding="utf-8"
    )
    (bridge_dir / "bridge.json").write_text(
        json.dumps({"active_session_id": successor_owner}), encoding="utf-8"
    )

    synth_calls: list[str] = []

    async def _fake_synth(
        client: Any,
        *,
        session_id: str,
        external_session_id: str,
        workspace: Path,
        bridge_dir: Path,
        resume_copy: bool,
        resume_cost_usd: float | None = None,
        reference_boundary: str | None = None,
    ) -> Any:
        assert not resume_copy
        assert reference_boundary is None
        del client, session_id, workspace, bridge_dir, resume_cost_usd
        synth_calls.append(external_session_id)
        from omnigent.harnesses.claude_native.main import ClaudeResumeTranscriptResolution

        transcript = tmp_path / f"{external_session_id}.jsonl"
        transcript.write_text('{"type":"user","message":{"content":"fixture"}}\n')
        return ClaudeResumeTranscriptResolution(transcript, reused_local=False, synthesized=True)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ensure_local_claude_resume_transcript",
        _fake_synth,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    # Attempt 1 reaches a server snapshot that never recorded a binding; attempt
    # 2 runs after cleanup, when the server names this session's own transcript.
    snapshot: dict[str, Any] = {}
    client = _ResumeSnapshotServerClient(
        f"/v1/sessions/{session_id}",
        snapshot,
        track_labels=True,
    )

    binding_label_key = "omnigent.claude_native.confirmed_session"
    confirmed_bindings: list[dict[str, Any]] = []

    def _record_confirmed_bindings() -> None:
        for _, kwargs in client.patches:
            body = kwargs.get("json")
            labels = body.get("labels") if isinstance(body, dict) else None
            raw = labels.get(binding_label_key) if isinstance(labels, dict) else None
            if isinstance(raw, str):
                confirmed_bindings.append(json.loads(raw))

    captured: dict[str, Any] = {}
    await _auto_create_claude_terminal(
        session_id,
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=client,  # type: ignore[arg-type]
    )
    first_args = list(captured["spec"].args)
    state_after_launch = (
        (bridge_dir / "state.json").read_text(encoding="utf-8")
        if (bridge_dir / "state.json").exists()
        else ""
    )
    _record_confirmed_bindings()

    import shutil

    shutil.rmtree(bridge_dir)
    snapshot["external_session_id"] = own_claude_sid
    captured.clear()
    await _auto_create_claude_terminal(
        session_id,
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=client,  # type: ignore[arg-type]
    )
    second_args = list(captured["spec"].args)
    _record_confirmed_bindings()

    # The pre-existing fallback still resumes the successor's transcript once.
    assert synth_calls[:1] == [foreign_claude_sid]
    assert first_args[first_args.index("--resume") + 1] == foreign_claude_sid
    # After cleanup the server's own binding decides again; the foreign hint is
    # not carried over.
    assert synth_calls == [foreign_claude_sid, own_claude_sid], (
        "After cleanup the launch must resume this session's own transcript; "
        f"resumed ids: {synth_calls!r}"
    )
    assert second_args[second_args.index("--resume") + 1] == own_claude_sid
    assert [binding["claude_session_id"] for binding in confirmed_bindings] == [own_claude_sid]
    assert foreign_claude_sid not in state_after_launch


@dataclass
class _PublishedEvent:
    """
    One event captured from the runner's per-session publisher.

    :param session_id: Routing session id the event was published under,
        e.g. ``"c74c7a36c4736e2153ed6046d16bcf76"``.
    :param event: The published SSE event dict.
    """

    session_id: str
    event: dict[str, Any]


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_emits_resource_created_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Host-spawned terminal launch publishes a live ``session.resource.created``.

    The web UI sources its terminal list purely from SSE
    ``session.resource.created`` events, so the auto-create path must
    emit one (the agent-tool / REST launch paths already do via
    ``_emit_terminal_resource_event``). Without it the Terminal toggle
    stays gray until a refresh re-lists terminals via
    snapshot-on-connect.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    class _ViewResourceRegistry(SessionResourceRegistry):
        """Returns a terminal resource view; no live terminal registry."""

        # ``_publish_tmux_target_for_bridge`` early-returns when this is None.
        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Return the terminal resource view the runner would launch."""
            del spec
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name=f"{terminal_name}:{session_key}",
                metadata={
                    "terminal_name": terminal_name,
                    "session_key": session_key,
                    "running": True,
                },
            )

    published: list[_PublishedEvent] = []

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        published.append(_PublishedEvent(session_id=session_id, event=event))

    await _auto_create_claude_terminal(
        "c74c7a36c4736e2153ed6046d16bcf76",
        _ViewResourceRegistry(),
        _capture,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    # Exactly one session.resource.created for the auto-created terminal.
    # 0 means the live publish was dropped (the bug: the toggle would stay
    # gray until a refresh triggers snapshot-on-connect).
    created = [p for p in published if p.event.get("type") == "session.resource.created"]
    assert len(created) == 1, (
        f"auto-create must publish exactly one session.resource.created; got {published}"
    )
    # Routed under the session id so the Omnigent relay forwards it to that
    # session's web stream.
    assert created[0].session_id == "c74c7a36c4736e2153ed6046d16bcf76"
    resource = created[0].event["resource"]
    assert resource["type"] == "terminal"
    assert resource["id"] == "terminal_claude_main"
    # metadata.running is what the web rail reads for the live terminal.
    assert resource["metadata"]["running"] is True


def test_publish_terminal_pending_emits_pending_then_clear() -> None:
    """
    ``_publish_terminal_pending`` emits the wire shape the Omnigent relay
    consumes for the Terminal-pill spinner.

    The session-creation handler calls this with ``True`` before
    auto-creating a terminal-first session's terminal and ``False`` in a
    ``finally`` (so a failed launch also clears the spinner). The AP
    relay matches on ``type == "session.terminal_pending"`` and reads
    the ``pending`` flag, so both fields must be present and correct, or
    the spinner would never appear (or never clear).
    """
    published: list[_PublishedEvent] = []

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        published.append(_PublishedEvent(session_id=session_id, event=event))

    _publish_terminal_pending(_capture, "7cef62c6518d5591cc7991974e33ec4c", True)
    _publish_terminal_pending(_capture, "7cef62c6518d5591cc7991974e33ec4c", False)

    assert [p.event for p in published] == [
        {"type": "session.terminal_pending", "pending": True},
        {"type": "session.terminal_pending", "pending": False},
    ]
    # Routed under the session id so the Omnigent relay forwards it to that
    # session's web stream.
    assert all(p.session_id == "7cef62c6518d5591cc7991974e33ec4c" for p in published)


def test_publish_native_terminal_start_error_emits_failed_status_only(
    caplog: pytest.LogCaptureFixture,
    pinned_runner_log: Path,
) -> None:
    """
    Native terminal startup failure publishes a generic ``failed`` status.

    The runner must stay alive when terminal auto-create fails, but the
    affected session should only receive ``session.status: failed`` from
    this startup path. A bare ``response.error`` is turn-scoped; if the
    runner publishes one here, Omnigent can persist an orphan transcript error
    and then publish/persist a second error when the user message
    fast-fails against the same terminal.

    The published/returned message names the runner's log file — the raw
    exception text (which can embed paths/CLI details) is logged there for
    operators, not surfaced on the session stream.

    :param caplog: Pytest log capture fixture, used to confirm the raw
        cause is logged server-side.
    :param pinned_runner_log: The log path the message must name.
    """
    published: list[_PublishedEvent] = []

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        published.append(_PublishedEvent(session_id=session_id, event=event))

    with caplog.at_level(logging.WARNING):
        error = _publish_native_terminal_start_error(
            _capture,
            "415c9954e2fe4b9276083a4d2c66f689",
            "Codex",
            ImportError("Native Codex requires the 'codex' CLI on PATH."),
        )

    # Client-safe payload pointing at the runner log — no raw exception text.
    error_id = error["error_id"]
    assert error_id.startswith("err_")
    assert len(error_id) == 36
    int(error_id.removeprefix("err_"), 16)
    assert error == {
        "code": "native_terminal_start_failed",
        "error_id": error_id,
        "message": (
            "Native Codex terminal failed to start (ImportError); "
            f"see the runner log for details: {pinned_runner_log} "
            f"Error ID: {error_id}."
        ),
    }
    # The raw cause must NOT leak into the surfaced message, but MUST be
    # logged for operators. If this fails, the redaction regressed (raw
    # text back in the payload) or the server-side log was dropped.
    assert "requires the 'codex' CLI" not in error["message"]
    # The structured, non-sensitive cause (exception type only, here) still
    # names the failure kind without the free-form message.
    assert "(ImportError)" in error["message"]
    assert "requires the 'codex' CLI on PATH." in caplog.text
    assert error_id in caplog.text
    assert [p.event for p in published] == [
        {
            "type": "session.status",
            "status": "failed",
            "error": error,
            "failure_context": {
                "failure_source": "native_terminal_start",
                "failure_id": error_id,
                "exception_type": "ImportError",
            },
        },
    ]
    assert all(p.session_id == "415c9954e2fe4b9276083a4d2c66f689" for p in published)


def test_publish_native_terminal_start_error_redacts_mismatch_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The actionable WSL mismatch response omits the rejected executable path."""
    published: list[_PublishedEvent] = []
    sensitive_path = "/mnt/c/Users/private/AppData/Roaming/npm/claude.cmd"

    def _capture(session_id: str, event: dict[str, Any]) -> None:
        published.append(_PublishedEvent(session_id=session_id, event=event))

    with caplog.at_level(logging.WARNING):
        error = _publish_native_terminal_start_error(
            _capture,
            "415c9954e2fe4b9276083a4d2c66f690",
            "Claude",
            ClaudeNativeHookInterpreterMismatchError(
                f"Claude Code executable {sensitive_path!r} is Windows-native"
            ),
        )

    error_id = error["error_id"]
    assert error_id.startswith("err_")
    assert len(error_id) == 36
    int(error_id.removeprefix("err_"), 16)
    assert error == {
        "code": "native_terminal_start_failed",
        "error_id": error_id,
        "message": (
            "Claude Code is Windows-native, but Omnigent is running under WSL. "
            "Install @anthropic-ai/claude-code from WSL so a WSL-native `claude` "
            f"binary wins PATH resolution, then retry. Error ID: {error_id}."
        ),
    }
    assert sensitive_path not in error["message"]
    assert sensitive_path in caplog.text
    assert error_id in caplog.text
    assert published[0].event["error"] == error


def test_terminal_lookup_miss_log_explains_stopped_registered_terminal(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Terminal GET miss logs identify a stopped registered terminal.

    The CLI polls ``GET /resources/terminals/terminal_claude_main`` while
    waiting to attach. If a tmux pane was registered and then failed the
    liveness probe, the runner log must say that instead of looking like
    auto-create never ran.

    :param tmp_path: Temporary directory for the fake tmux socket path.
    :param caplog: Pytest log capture fixture.
    :returns: None.
    """
    terminal_registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        running=False,
    )
    terminal_registry._by_conversation["49b1b4ef0f1c9ba81d232a6f31dfeb24"] = {
        ("claude", "main"): instance
    }
    resource_registry = SessionResourceRegistry(terminal_registry=terminal_registry)

    _terminal_lookup_miss_log_state.clear()
    try:
        with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
            _log_terminal_lookup_miss(
                resource_registry,
                "49b1b4ef0f1c9ba81d232a6f31dfeb24",
                "terminal_claude_main",
            )
            _log_terminal_lookup_miss(
                resource_registry,
                "49b1b4ef0f1c9ba81d232a6f31dfeb24",
                "terminal_claude_main",
            )
    finally:
        _terminal_lookup_miss_log_state.clear()

    messages = [
        record.getMessage()
        for record in caplog.records
        if "Terminal resource lookup miss" in record.getMessage()
    ]
    assert len(messages) == 1, (
        f"lookup miss logging should be throttled per reason; got {messages!r}"
    )
    assert "terminal_registered_but_not_running" in messages[0]
    assert "terminal_claude_main" in messages[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_envelope", [False, True], ids=["legacy", "envelope"])
async def test_auto_create_claude_terminal_keeps_successor_bridge_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_envelope: bool,
) -> None:
    """A restarted /clear successor launches in its stored shared bridge."""
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._schedule_terminal_interactive_observer",
        lambda **_kwargs: None,
    )

    class _FakeTerminalRegistry:
        def get_native(self, conversation_id: str, terminal_name: str, session_key: str) -> Any:
            del conversation_id, terminal_name, session_key
            return type(
                "Terminal",
                (),
                {
                    "running": True,
                    "socket_path": "/opt/work/claude.sock",
                    "tmux_target": "claude:0.0",
                },
            )()

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Returns a minimal terminal view; no live terminal registry."""

        terminal_registry = _FakeTerminalRegistry()

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Return a minimal terminal view so the launch doesn't error."""
            del spec
            # Guards that _auto_create_claude_terminal tags the agent
            # terminal with the claude-native role — the runner gates
            # PTY-activity → session.status emission on this role, so
            # dropping it would silently disable working-status updates.
            assert resource_role == CLAUDE_NATIVE_TERMINAL_ROLE
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name=f"{terminal_name}:{session_key}",
                metadata={
                    "terminal_name": terminal_name,
                    "session_key": session_key,
                    "running": True,
                },
            )

    # Capture all HTTP requests made to the fake Omnigent server.
    recorded_requests: list[httpx.Request] = []

    def _handle(req: httpx.Request) -> httpx.Response:
        """Record every request; return 200 with minimal session payload."""
        recorded_requests.append(req)
        return httpx.Response(
            200,
            json={
                "reasoning_effort": None,
                "labels": {BRIDGE_ID_LABEL_KEY: "bridge_from_clear_source"},
            },
            request=req,
        )

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle),
    )

    session_id = "9a0bec6675dc7ac693d7bf6f53cfb984"
    labels = {BRIDGE_ID_LABEL_KEY: "bridge_from_clear_source"}
    envelope = (
        RunnerSessionInitEnvelope(
            protocol_version=2,
            server_version="test",
            session_id=session_id,
            agent_id="agent",
            snapshot={
                "created_at": 0,
                "updated_at": 0,
                "workspace": str(tmp_path),
                "labels": labels,
            },
        )
        if use_envelope
        else None
    )
    from omnigent.runner.native import _resolve_native_spawn_env

    spawn_env = await _resolve_native_spawn_env(
        "claude-native",
        session_id,
        server_client=fake_client,
        optional_labels=envelope.snapshot.labels if envelope is not None else None,
    )
    await _auto_create_claude_terminal(
        session_id,
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=fake_client,
        session_init=envelope,
    )

    await fake_client.aclose()

    bridge_dir = claude_native_bridge.bridge_dir_for_bridge_id("bridge_from_clear_source")
    natural_dir = claude_native_bridge.bridge_dir_for_bridge_id(session_id)
    assert spawn_env is not None
    assert spawn_env[BRIDGE_DIR_ENV_VAR] == str(bridge_dir)
    assert (bridge_dir / "tmux.json").exists()
    assert not natural_dir.exists()
    assert (
        envelope is None
        or envelope.snapshot.labels[BRIDGE_ID_LABEL_KEY] == "bridge_from_clear_source"
    )

    patch_requests = [r for r in recorded_requests if r.method == "PATCH"]
    assert len(patch_requests) == (0 if use_envelope else 1)

    import json as _json

    if patch_requests:
        patch_body = _json.loads(patch_requests[0].content)
        assert patch_body["labels"][BRIDGE_ID_LABEL_KEY] == "bridge_from_clear_source"


@pytest.mark.asyncio
@pytest.mark.parametrize("successor_tails_stale_label", [False, True])
@pytest.mark.parametrize("cleared_dir_owner", [None, "forwarder", "launch"])
async def test_auto_create_claude_terminal_honours_cleared_bridge_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    successor_tails_stale_label: bool,
    cleared_dir_owner: str | None,
) -> None:
    """
    A session re-keyed to "{id}-cleared" by /clear resumes in its OWN dir.

    The /clear rotation hands the live pane to the new session and re-keys the
    superseded session's bridge_id label to ``{session_id}-cleared``. When that
    session is later resumed, ``_auto_create_claude_terminal`` must honour the
    marker and prepare the isolated ``D({session_id}-cleared)`` — NOT the
    natural ``D(session_id)`` (the new session's live dir, which would
    double-mirror the transcript and trip the executor guard). A label not yet
    re-keyed gets the same dir while the successor's live forwarder tails it.
    A session resumed in its cleared dir and cleared again left that dir to a
    second successor, so it moves on to ``{session_id}-cleared-2``, also while
    that successor is mid-relaunch with no forwarder yet. Its own pick is
    claimed across the label write, so a concurrent launch picks around it.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    forwarder_kwargs: dict[str, Any] = {}

    async def _recording_forwarder(**kwargs: Any) -> None:
        forwarder_kwargs.update(kwargs)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _recording_forwarder,
    )
    old_id = "b3e788af0ecd4516439ee859b8c74536"
    successor_id = "c4f899b01fde5627540ff96ac9d85647"
    natural_dir = claude_native_bridge.bridge_dir_for_bridge_id(old_id)
    successor_forwarder = asyncio.create_task(asyncio.Event().wait())
    if successor_tails_stale_label:
        claude_native_bridge.prepare_bridge_dir(successor_id, bridge_id=old_id, workspace=tmp_path)
        claude_native_bridge.record_hook_event(natural_dir, {"hook_event_name": "Stop"})
        orchestration._register_auto_forwarder_task(successor_id, successor_forwarder)
        orchestration._CLAUDE_FORWARDER_BRIDGE_DIRS[successor_forwarder] = natural_dir
    second_successor_id = "d5a9ac12e0ef6738651aa07bd0ea9758"
    cleared_dir = claude_native_bridge.bridge_dir_for_bridge_id(f"{old_id}-cleared")
    second_successor_forwarder = asyncio.create_task(asyncio.Event().wait())
    second_successor_launch = object()
    if cleared_dir_owner is not None:
        claude_native_bridge.prepare_bridge_dir(
            second_successor_id, bridge_id=f"{old_id}-cleared", workspace=tmp_path
        )
        claude_native_bridge.record_hook_event(cleared_dir, {"hook_event_name": "Stop"})
    if cleared_dir_owner == "forwarder":
        orchestration._register_auto_forwarder_task(
            second_successor_id, second_successor_forwarder
        )
        orchestration._CLAUDE_FORWARDER_BRIDGE_DIRS[second_successor_forwarder] = cleared_dir
    if cleared_dir_owner == "launch":
        # Mid-relaunch: picked and prepared, its forwarder not registered yet.
        orchestration._CLAUDE_BRIDGE_LAUNCH_CLAIMS[second_successor_launch] = (
            cleared_dir,
            second_successor_id,
        )
    expected_bridge_id = f"{old_id}-cleared-2" if cleared_dir_owner else f"{old_id}-cleared"
    expected_dir = claude_native_bridge.bridge_dir_for_bridge_id(expected_bridge_id)

    class _FakeInstance:
        """Minimal live terminal instance for the tmux-target publish."""

        running = True
        socket_path = "/tmp/fake-claude.sock"
        tmux_target = "claude:0.0"

    class _FakeTerminalRegistry:
        """Returns the live instance for any (session, terminal, key) lookup."""

        def get_native(self, conversation_id: str, terminal_name: str, session_key: str) -> Any:
            """Return the fake live instance."""
            del conversation_id, terminal_name, session_key
            return _FakeInstance()

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry exposing a live terminal registry."""

        terminal_registry = _FakeTerminalRegistry()

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Return a minimal terminal view so the launch doesn't error."""
            del spec, resource_role
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name=f"{terminal_name}:{session_key}",
                metadata={
                    "terminal_name": terminal_name,
                    "session_key": session_key,
                    "running": True,
                },
            )

    recorded_requests: list[httpx.Request] = []
    claims_during_label_write: list[list[str]] = []
    label = old_id if successor_tails_stale_label else f"{old_id}-cleared"

    def _handle(req: httpx.Request) -> httpx.Response:
        """Report the session's bridge_id label as the cleared marker."""
        recorded_requests.append(req)
        if req.method == "PATCH":
            claims_during_label_write.append(
                [
                    owner
                    for claimed, owner in orchestration._CLAUDE_BRIDGE_LAUNCH_CLAIMS.values()
                    if claimed == expected_dir
                ]
            )
        return httpx.Response(
            200,
            json={
                "reasoning_effort": None,
                "labels": {BRIDGE_ID_LABEL_KEY: label},
            },
            request=req,
        )

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle),
    )

    try:
        await _auto_create_claude_terminal(
            old_id,
            _FakeResourceRegistry(),
            lambda _sid, _evt: None,
            server_client=fake_client,
        )
        await orchestration._AUTO_FORWARDER_TASKS[old_id]
        await fake_client.aclose()
        # The successor keeps its forwarder; the old session's own tails the cleared dir.
        assert not successor_forwarder.done()
        assert (
            orchestration._AUTO_FORWARDER_TASKS.get(successor_id) is successor_forwarder
        ) == successor_tails_stale_label
        assert not second_successor_forwarder.done()
        assert (
            orchestration._AUTO_FORWARDER_TASKS.get(second_successor_id)
            is second_successor_forwarder
        ) == (cleared_dir_owner == "forwarder")
        # Claimed across the label write; released once its forwarder tails the dir.
        assert claims_during_label_write == [[old_id]]
        assert all(
            claimed != expected_dir
            for claimed, _owner in orchestration._CLAUDE_BRIDGE_LAUNCH_CLAIMS.values()
        )
        assert (second_successor_launch in orchestration._CLAUDE_BRIDGE_LAUNCH_CLAIMS) == (
            cleared_dir_owner == "launch"
        )
    finally:
        successor_forwarder.cancel()
        second_successor_forwarder.cancel()
        orchestration._AUTO_FORWARDER_TASKS.pop(successor_id, None)
        orchestration._AUTO_FORWARDER_TASKS.pop(second_successor_id, None)
        orchestration._CLAUDE_BRIDGE_LAUNCH_CLAIMS.pop(second_successor_launch, None)

    assert forwarder_kwargs["session_id"] == old_id
    assert forwarder_kwargs["bridge_dir"] == expected_dir
    # The isolated cleared dir is prepared; the natural (live-sibling) dir is not.
    assert expected_dir.exists()
    assert natural_dir.exists() == successor_tails_stale_label
    if successor_tails_stale_label:
        assert claude_native_bridge.read_active_session_id(natural_dir) == successor_id
        assert (natural_dir / "hooks.jsonl").exists()
    if cleared_dir_owner is not None:
        assert claude_native_bridge.read_active_session_id(cleared_dir) == second_successor_id
        assert (cleared_dir / "hooks.jsonl").exists()
        assert not (cleared_dir / "tmux.json").exists()
    # tmux.json (what the executor reads to inject) must land in the SAME dir the
    # executor + forwarder use — the cleared dir — NOT the natural session_id dir.
    # Hardcoding session_id there was the "tmux target not advertised yet" bug.
    assert (expected_dir / "tmux.json").exists()
    assert not (natural_dir / "tmux.json").exists()

    import json as _json

    patch_requests = [r for r in recorded_requests if r.method == "PATCH"]
    assert len(patch_requests) == 1
    patch_body = _json.loads(patch_requests[0].content)
    assert patch_body.get("labels", {}).get(BRIDGE_ID_LABEL_KEY) == expected_bridge_id


@pytest.mark.asyncio
@pytest.mark.parametrize("overlapping_relaunch", [False, True])
async def test_a_cancelled_claude_launch_leaves_no_claim_on_a_successors_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overlapping_relaunch: bool
) -> None:
    """
    A launch cancelled before its forwarder starts drops its own bridge claim.

    After a runner restart a retired session and its successor can both name one
    cleared dir. The retired session's launch claims it and is cancelled during
    its label write. The successor then still resumes in that dir with its own
    local Claude session id, also over an abandoned claim of its own. A second
    launch of the retired session that overlaps the first (a resource reset drops
    the ensure lock) keeps its claim when the first exits.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    retired_id = "b3e788af0ecd4516439ee859b8c74536"
    successor_id = "c4f899b01fde5627540ff96ac9d85647"
    successor_claude_sid = "3d10247d-c3c0-4689-8cbd-862d7453bf70"
    shared_bridge_id = f"{retired_id}-cleared"
    shared_dir = bridge_dir_for_bridge_id(shared_bridge_id)
    claude_native_bridge.prepare_bridge_dir(
        successor_id, bridge_id=shared_bridge_id, workspace=tmp_path / "workspace"
    )
    claude_native_bridge.write_claude_session_id(shared_dir, successor_claude_sid)

    resumed: list[tuple[str, Path]] = []

    async def _fake_synth(
        client: Any,
        *,
        session_id: str,
        external_session_id: str,
        workspace: Path,
        bridge_dir: Path,
        resume_copy: bool,
        resume_cost_usd: float | None = None,
        reference_boundary: str | None = None,
    ) -> Any:
        del client, session_id, workspace, resume_copy, resume_cost_usd, reference_boundary
        resumed.append((external_session_id, bridge_dir))
        from omnigent.harnesses.claude_native.main import ClaudeResumeTranscriptResolution

        transcript = tmp_path / f"{external_session_id}.jsonl"
        transcript.write_text('{"type":"user","message":{"content":"fixture"}}\n')
        return ClaudeResumeTranscriptResolution(transcript, reused_local=False, synthesized=True)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ensure_local_claude_resume_transcript",
        _fake_synth,
    )
    forwarder_kwargs: dict[str, Any] = {}

    async def _capture_forwarder(**kwargs: Any) -> None:
        forwarder_kwargs.update(kwargs)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _capture_forwarder,
    )

    class _SharedBridgeServerClient(NullServerClient):
        """Both sessions name the shared dir; the retired session's label write hangs."""

        def __init__(self) -> None:
            self.retired_label_writes: asyncio.Queue[str] = asyncio.Queue()
            self.label_writes: list[tuple[str, str]] = []

        async def get(self, url: str, **kwargs: Any) -> NullServerClient._Response:
            del url, kwargs
            payload = {"labels": {BRIDGE_ID_LABEL_KEY: shared_bridge_id}}

            class _Response(NullServerClient._Response):
                def json(self) -> dict[str, Any]:
                    return payload

            return _Response()

        async def patch(self, url: str, **kwargs: Any) -> NullServerClient._Response:
            body = kwargs.get("json")
            labels = body.get("labels") if isinstance(body, dict) else None
            if isinstance(labels, dict) and BRIDGE_ID_LABEL_KEY in labels:
                self.label_writes.append((url, labels[BRIDGE_ID_LABEL_KEY]))
                if retired_id in url:
                    self.retired_label_writes.put_nowait(url)
                    await asyncio.Event().wait()
            return await super().patch(url, **kwargs)

    client = _SharedBridgeServerClient()
    captured: dict[str, Any] = {}

    def _context(session_id: str) -> NativeLaunchContext:
        return NativeLaunchContext(
            session_id=session_id,
            resource_registry=_RecordingClaudeRegistry(captured),
            publish_event=lambda _sid, _evt: None,
            server_client=client,  # type: ignore[arg-type]
        )

    def _shared_dir_claims() -> list[str]:
        return [
            owner
            for claimed, owner in orchestration._CLAUDE_BRIDGE_LAUNCH_CLAIMS.values()
            if claimed == shared_dir
        ]

    retired_launches = [asyncio.create_task(orchestration._launch_claude(_context(retired_id)))]
    abandoned_launch = object()
    try:
        await asyncio.wait_for(client.retired_label_writes.get(), timeout=30)
        if overlapping_relaunch:
            retired_launches.append(
                asyncio.create_task(orchestration._launch_claude(_context(retired_id)))
            )
            await asyncio.wait_for(client.retired_label_writes.get(), timeout=30)
        assert _shared_dir_claims() == [retired_id] * len(retired_launches)
        retired_launches[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await retired_launches[0]
        if overlapping_relaunch:
            # The overlapping launch keeps its claim, so the successor still picks around it.
            assert _shared_dir_claims() == [retired_id]
            assert orchestration._claude_bridge_tailed_by_other_session(shared_dir, successor_id)
            retired_launches[1].cancel()
            with pytest.raises(asyncio.CancelledError):
                await retired_launches[1]
        assert _shared_dir_claims() == []
        # An abandoned claim of the successor's own does not move it either.
        orchestration._CLAUDE_BRIDGE_LAUNCH_CLAIMS[abandoned_launch] = (shared_dir, successor_id)
        await orchestration._launch_claude(_context(successor_id))
        await orchestration._AUTO_FORWARDER_TASKS[successor_id]
        # The successor's launch released only its own claim.
        assert _shared_dir_claims() == [successor_id]
    finally:
        for retired_launch in retired_launches:
            retired_launch.cancel()
        orchestration._AUTO_FORWARDER_TASKS.pop(successor_id, None)
        orchestration._CLAUDE_BRIDGE_LAUNCH_CLAIMS.pop(abandoned_launch, None)

    assert forwarder_kwargs["session_id"] == successor_id
    assert forwarder_kwargs["bridge_dir"] == shared_dir
    assert resumed == [(successor_claude_sid, shared_dir)]
    args = captured["spec"].args
    assert args[args.index("--resume") + 1] == successor_claude_sid
    assert claude_native_bridge.read_active_session_id(shared_dir) == successor_id
    assert [bridge_id for url, bridge_id in client.label_writes if successor_id in url] == [
        shared_bridge_id
    ]


_RELAUNCHED_SESSION_ID = "6fe4feaa4dc772577c234c9f48c30dda"
_SOURCE_BRIDGE_ID = "971d4249f0c874d2718c0ea35ed53ef5"


class _LiveClaudeInstance:
    """Minimal live terminal instance for the tmux-target publish."""

    running = True
    socket_path = "/tmp/fake-claude.sock"
    tmux_target = "main"


class _LiveClaudeTerminalRegistry:
    """Returns the live instance for any (session, terminal, key) lookup."""

    def get_native(self, conversation_id: str, terminal_name: str, session_key: str) -> Any:
        """Return the fake live instance."""
        del conversation_id, terminal_name, session_key
        return _LiveClaudeInstance()


class _LiveClaudeResourceRegistry(SessionResourceRegistry):
    """Resource registry whose launched Claude pane is live."""

    terminal_registry = _LiveClaudeTerminalRegistry()

    async def launch_required_terminal(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: Any,
        resource_role: str | None = None,
        parent_os_env: Any = None,
    ) -> SessionResourceView:
        """Return a running terminal view."""
        del spec, resource_role, parent_os_env
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name=f"{terminal_name}:{session_key}",
            metadata={"terminal_name": terminal_name, "session_key": session_key, "running": True},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bridge_id_label", "moves"),
    [(_SOURCE_BRIDGE_ID, True), (_RELAUNCHED_SESSION_ID, False)],
    ids=["inherited_label", "own_label"],
)
async def test_auto_create_claude_terminal_rebinds_a_moved_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bridge_id_label: str,
    moves: bool,
) -> None:
    """
    A newer server bridge binding moves a harness spawned from an older snapshot.

    A runner may spawn its harness before a bridge move reaches its snapshot.
    The server's current binding selects the pane's directory. The launch must
    persist the label, since turns after the
    init envelope expires read it from the server, and pass the move to
    ``rebind_bridge`` so the harness is respawned in the new dir. A session
    already on its own bridge id makes neither call.
    """
    from unittest.mock import AsyncMock

    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitSnapshot,
    )

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id=_RELAUNCHED_SESSION_ID,
        agent_id="agent",
        snapshot=RunnerSessionInitSnapshot(
            created_at=0,
            updated_at=0,
            workspace=str(workspace),
            labels={BRIDGE_ID_LABEL_KEY: bridge_id_label},
        ),
    )
    requests: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, json={"labels": {BRIDGE_ID_LABEL_KEY: _RELAUNCHED_SESSION_ID}}, request=request
        )

    rebinds: list[tuple[str, str]] = []

    async def _rebind(session_id: str, bridge_id: str) -> None:
        rebinds.append((session_id, bridge_id))

    async with httpx.AsyncClient(
        base_url="http://test-server", transport=httpx.MockTransport(_handle)
    ) as client:
        await _auto_create_claude_terminal(
            _RELAUNCHED_SESSION_ID,
            _LiveClaudeResourceRegistry(),
            lambda _sid, _evt: None,
            server_client=client,
            session_init=envelope,
            auth_token_factory=lambda: None,
            resolve_launch_config=AsyncMock(return_value=None),
            rebind_bridge=_rebind,
        )

    # The pane is advertised in the session's own dir either way.
    assert (bridge_dir_for_bridge_id(_RELAUNCHED_SESSION_ID) / "tmux.json").exists()
    assert envelope.snapshot.labels[BRIDGE_ID_LABEL_KEY] == _RELAUNCHED_SESSION_ID
    label_patches = [
        body["labels"]
        for request in requests
        if request.method == "PATCH"
        and BRIDGE_ID_LABEL_KEY in (body := json.loads(request.content)).get("labels", {})
    ]
    if moves:
        assert label_patches == [{BRIDGE_ID_LABEL_KEY: _RELAUNCHED_SESSION_ID}]
        assert rebinds == [(_RELAUNCHED_SESSION_ID, _RELAUNCHED_SESSION_ID)]
    else:
        assert label_patches == []
        assert rebinds == []
        # Only the launch-time read of the owner's official rules reaches the server.
        assert [request.url.path for request in requests] == [
            f"/v1/sessions/{_RELAUNCHED_SESSION_ID}/official-permission-rules"
        ]


@pytest.mark.asyncio
async def test_a_moved_claude_forwarder_without_routers_leaves_its_old_sessions_new_routers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A forwarder launched without routers closes none when it stops after a move.

    The pane moved to a successor and the old session relaunched with routers of
    its own. The successor's release cancels the moved forwarder; its cleanup must
    leave the old session's routers, advertisement and endpoint working.
    """
    from unittest.mock import AsyncMock

    from omnigent.inner.hook_scripts.subagent_router import read_router_endpoint, request_decision
    from omnigent.runner import subagent_routing, turn_routing
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitSnapshot,
    )

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    forwarding = asyncio.Event()

    async def _running_forwarder(**kwargs: Any) -> None:
        del kwargs
        forwarding.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _running_forwarder,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old_id = _RELAUNCHED_SESSION_ID
    successor_id = "c4f899b01fde5627540ff96ac9d85647"
    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id=old_id,
        agent_id="agent",
        snapshot=RunnerSessionInitSnapshot(
            created_at=0,
            updated_at=0,
            workspace=str(workspace),
            labels={BRIDGE_ID_LABEL_KEY: old_id},
        ),
    )

    class _RecordingRelayClient:
        """Records the session each relay names; the server is down."""

        def __init__(self) -> None:
            self.paths: list[str] = []

        async def post(self, path: str, *args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            self.paths.append(path)
            raise RuntimeError("server down")

    relay_client = _RecordingRelayClient()
    relaunch_dir = tmp_path / "relaunch"
    async with httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"labels": {BRIDGE_ID_LABEL_KEY: old_id}}, request=request
            )
        ),
    ) as client:
        await orchestration._auto_create_claude_terminal(
            old_id,
            _LiveClaudeResourceRegistry(),
            lambda _sid, _evt: None,
            server_client=client,
            session_init=envelope,
            auth_token_factory=lambda: None,
            resolve_launch_config=AsyncMock(return_value=None),
        )
    forwarder = orchestration._AUTO_FORWARDER_TASKS[old_id]
    try:
        await asyncio.wait_for(forwarding.wait(), timeout=30)
        assert forwarder not in orchestration._CLAUDE_FORWARDER_ROUTERS
        orchestration._rekey_auto_forwarder_task(old_id, successor_id)
        subagent_router = subagent_routing.ensure_session_router(
            old_id,
            bridge_dir=relaunch_dir,
            server_client=relay_client,  # type: ignore[arg-type]
        )
        turn_router = turn_routing.ensure_session_turn_router(
            old_id,
            bridge_dir=relaunch_dir,
            server_client=relay_client,  # type: ignore[arg-type]
            harness="claude-native",
        )
        assert turn_router is not None
        # The successor's CLI release cancels the moved forwarder first.
        assert await orchestration._cancel_auto_forwarder_task(successor_id)
        assert forwarder.cancelled()
        assert subagent_routing._session_routers.get(old_id) is subagent_router
        assert not subagent_router._closed
        assert turn_routing._session_routers.get(old_id) is turn_router
        assert not turn_router._closed
        endpoint = read_router_endpoint(relaunch_dir)
        assert endpoint is not None and endpoint.url == subagent_router.url
        body = {"harness": "claude-native", "task_name": "review"}
        assert await asyncio.to_thread(request_decision, endpoint, old_id, body)
        assert relay_client.paths == [subagent_routing.SERVER_ROUTE_PATH.format(session_id=old_id)]
    finally:
        forwarder.cancel()
        orchestration._AUTO_FORWARDER_TASKS.pop(old_id, None)
        orchestration._AUTO_FORWARDER_TASKS.pop(successor_id, None)
        subagent_routing.shutdown_session_router(old_id)
        turn_routing.shutdown_session_turn_router(old_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("materialized_bundle", [False, True])
async def test_claude_skill_bundle_survives_retries_and_transfer_until_bridge_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    materialized_bundle: bool,
) -> None:
    """Generated skills share the bridge lifetime; supplied bundles remain caller-owned."""
    import time

    isolate_provider_resolution(monkeypatch, tmp_path / "config-home")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    user_file = workspace / "notes.txt"
    user_file.write_text("Keep this workspace data.")
    supplied_bundle = tmp_path / "agent-bundle"
    supplied_bundle.mkdir()
    supplied_skill = supplied_bundle / "skills" / "example" / "SKILL.md"
    supplied_skill.parent.mkdir(parents=True)
    supplied_skill.write_text("---\nname: example\ndescription: Example\n---\nExample skill.")
    spec = AgentSpec(
        spec_version=1,
        name="example",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        skills_filter="none",
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> ResolvedSpec:
        del agent_id, session_id
        return ResolvedSpec(spec=spec, workdir=supplied_bundle if materialized_bundle else None)

    terminal_registry = TerminalRegistry()
    resource_registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    bundles: list[Path] = []

    async def _launch(**kwargs: Any) -> SessionResourceView:
        args = kwargs["spec"].args
        bundle = Path(args[args.index("--plugin-dir") + 1])
        bundles.append(bundle)
        assert (bundle / "skills" / "build-omnigent" / "SKILL.md").is_file()
        assert args[args.index("--setting-sources") + 1] == ""
        assert "PermissionRequest" in _load_claude_invocation_settings(args)["hooks"]
        if len(bundles) == 1:
            raise OSError(errno.ENOSPC, "Synthetic terminal startup failure")
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=kwargs["session_id"],
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(resource_registry, "launch_required_terminal", _launch)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        resource_registry=resource_registry,
        auth_token_factory=lambda: None,
    )
    session_id = "skill-lifetime-source"
    async with _runner_client(app) as client:
        for attempt in range(3):
            response = await client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": "example-agent",
                    "session_init": {
                        "protocol_version": 2,
                        "server_version": "test",
                        "session_id": session_id,
                        "agent_id": "example-agent",
                        "snapshot": {
                            "created_at": 0,
                            "updated_at": 0,
                            "workspace": str(workspace),
                            "labels": {},
                        },
                    },
                },
            )
            assert response.status_code == 201, response.text
            assert response.json()["terminal_ready"] is (attempt > 0)

    assert len(bundles) == 3
    assert len(set(bundles)) == 1, "launch retries must not leave unowned skill bundles"
    bundle = bundles[0]
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    assert bundle == (
        supplied_bundle
        if materialized_bundle
        else resource_registry.claude_skill_bundle_dir(session_id)
    )

    instance = make_test_terminal_instance("claude", "main", tmp_path)
    terminal_registry._by_conversation[session_id] = {("claude", "main"): instance}
    await resource_registry.observe_required_terminal(
        session_id, "claude", "main", instance, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
    )
    moved = await resource_registry.transfer_terminal(
        session_id, "skill-lifetime-target", "terminal_claude_main"
    )
    assert moved is not None
    await resource_registry.cleanup_session(session_id)
    assert claude_native_bridge.prune_orphaned_bridge_dirs() == 0
    assert (bundle / "skills" / "build-omnigent" / "SKILL.md").is_file()

    instance.running = False
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    assert claude_native_bridge.prune_orphaned_bridge_dirs() == 0
    assert bridge_dir.exists()
    eight_days_ago = time.time() - 8 * 24 * 60 * 60
    os.utime(bridge_dir / "owner.pid", (eight_days_ago, eight_days_ago))
    forwarder_state = bridge_dir / "transcript_forwarder.json"
    if forwarder_state.exists():
        os.utime(forwarder_state, (eight_days_ago, eight_days_ago))
    assert claude_native_bridge.prune_orphaned_bridge_dirs() == 1
    assert not bridge_dir.exists()
    await resource_registry.cleanup_session("skill-lifetime-target")
    assert bundle.exists() is materialized_bundle
    assert supplied_skill.is_file()
    assert user_file.read_text() == "Keep this workspace data."


@pytest.mark.asyncio
async def test_relaunch_that_moves_the_bridge_respawns_the_harness_there(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The turn after a relaunch moved the Claude bridge spawns its harness in the new dir.

    Session init spawns the harness from the inherited bridge id label before the
    terminal launch moves the bridge. The runner's ``rebind_bridge`` must release
    that harness and update the cached init labels, so the next turn's spawn env
    names the dir the pane advertises in. Before, every web message waited 30 s
    in the old dir and failed with "tmux target is not advertised yet".
    """
    from omnigent.harnesses.claude_native.bridge import BRIDGE_DIR_ENV_VAR

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    agent_id = "b1428afa05a7169b76a73ae805a6f71f"
    launches: list[str] = []

    async def _moving_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        # The real launch moves a session off an inherited bridge id this way.
        del resource_registry, publish_event
        launches.append(session_id)
        if len(launches) == 1:
            await kwargs["rebind_bridge"](session_id, session_id)
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal",
        _moving_auto_create,
    )
    spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={
                "session_id": _RELAUNCHED_SESSION_ID,
                "agent_id": agent_id,
                "session_init": {
                    "protocol_version": 2,
                    "server_version": "0.19.0.dev0",
                    "session_id": _RELAUNCHED_SESSION_ID,
                    "agent_id": agent_id,
                    "snapshot": {
                        "created_at": 10,
                        "updated_at": 11,
                        "workspace": str(tmp_path),
                        "labels": {BRIDGE_ID_LABEL_KEY: _SOURCE_BRIDGE_ID},
                    },
                },
            },
        )
        assert created.status_code == 201, created.text
        # Init spawned the harness from the inherited label, then the launch
        # released it.
        assert pm.get_client_calls[0][2][BRIDGE_DIR_ENV_VAR] == str(
            bridge_dir_for_bridge_id(_SOURCE_BRIDGE_ID)
        )
        assert pm.released == [_RELAUNCHED_SESSION_ID]

        sent = await client.post(
            f"/v1/sessions/{_RELAUNCHED_SESSION_ID}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": agent_id,
                "content": [{"type": "input_text", "text": "hello"}],
            },
        )
        assert sent.status_code == 202, sent.text
        for _ in range(100):
            if len(pm.get_client_calls) > 1:
                break
            await asyncio.sleep(0.02)

    turn_spawns = [
        env for _conv, harness, env in pm.get_client_calls[1:] if harness == "claude-native"
    ]
    assert turn_spawns, f"the turn never acquired its harness: {pm.get_client_calls!r}"
    assert turn_spawns[0][BRIDGE_DIR_ENV_VAR] == str(
        bridge_dir_for_bridge_id(_RELAUNCHED_SESSION_ID)
    )


@dataclass
class _AutoCreateScenario:
    """
    One parametrized case for the claude-native auto-create guard.

    :param case_id: Human-readable scenario id used as the pytest id,
        e.g. ``"clear_rotation_target_skips"``.
    :param active_session_id: ``active_session_id`` to seed into the
        shared bridge config, e.g. ``"3bb59abc6e20b834cbb2269f28880895"``. ``None`` seeds no
        bridge dir at all (models a genuinely fresh session).
    :param terminal_under: Session id to seed a live ``claude:main``
        terminal under in the registry, e.g. ``"3bb59abc6e20b834cbb2269f28880895"``. ``None``
        seeds no terminal (models a dead/absent original terminal).
    :param bridge_id_label: Value returned for the new session's
        ``BRIDGE_ID_LABEL_KEY`` label, e.g. ``"bridge_shared"`` for a
        rotation target (shares the original's bridge) or ``"2d1b1a96e3e08f2cd43c0cc4b695ac5d"``
        for a fresh session (own bridge).
    :param expect_auto_create: Whether the guard should invoke
        ``_auto_create_claude_terminal`` for the new session.
    """

    case_id: str
    active_session_id: str | None
    terminal_under: str | None
    bridge_id_label: str
    expect_auto_create: bool


class _LabelsAndEmptyHistoryServerClient:
    """
    Server-client stub for the auto-create guard route test.

    Answers the two GETs ``create_session`` issues for a claude-native
    session: the session snapshot (returns a ``BRIDGE_ID_LABEL_KEY``
    label so the guard can resolve the bridge id) and the items page
    (returns empty history so no crash-recovery turn starts). A real
    stub class — not ``MagicMock`` — so an unexpected call shape fails
    loudly instead of silently returning a mock.
    """

    def __init__(self, bridge_id_label: str) -> None:
        """
        :param bridge_id_label: Bridge id to report on the session's
            ``labels``, e.g. ``"bridge_shared"``.
        """
        self._bridge_id_label = bridge_id_label

    async def get(self, url: str, **kwargs: Any) -> Any:
        """
        Return a canned snapshot or empty items page for *url*.

        :param url: Request path, e.g. ``"/v1/sessions/2d1b1a96e3e08f2cd43c0cc4b695ac5d"`` or
            ``"/v1/sessions/2d1b1a96e3e08f2cd43c0cc4b695ac5d/items"``.
        :returns: A response object exposing ``status_code`` and
            ``json()`` matching the subset the runner reads.
        """
        del kwargs

        class _Response:
            """Minimal httpx-like response with the fields the runner reads."""

            def __init__(self, payload: dict[str, Any]) -> None:
                """:param payload: JSON body returned by ``json()``."""
                self.status_code = 200
                self._payload = payload

            def json(self) -> dict[str, Any]:
                """:returns: The canned JSON payload."""
                return self._payload

        if url.endswith("/items"):
            return _Response({"data": [], "has_more": False})
        return _Response({"labels": {BRIDGE_ID_LABEL_KEY: self._bridge_id_label}})


_AUTO_CREATE_SCENARIOS = [
    # Rotation target: the bridge's active session (conv_old) still owns
    # the live terminal that is about to be transferred onto conv_new.
    _AutoCreateScenario(
        case_id="clear_rotation_target_skips",
        active_session_id="3bb59abc6e20b834cbb2269f28880895",
        terminal_under="3bb59abc6e20b834cbb2269f28880895",
        bridge_id_label="bridge_shared",
        expect_auto_create=False,
    ),
    # Fresh host-spawned session: its own bridge has no recorded active
    # session and no terminal, so it must bootstrap its own Claude.
    _AutoCreateScenario(
        case_id="fresh_session_creates",
        active_session_id=None,
        terminal_under=None,
        bridge_id_label="2d1b1a96e3e08f2cd43c0cc4b695ac5d",
        expect_auto_create=True,
    ),
    # The bridge's active session is conv_new itself (e.g. a relaunch
    # after the terminal died) — not a rotation, so auto-create proceeds.
    _AutoCreateScenario(
        case_id="active_is_self_creates",
        active_session_id="2d1b1a96e3e08f2cd43c0cc4b695ac5d",
        terminal_under=None,
        bridge_id_label="bridge_shared",
        expect_auto_create=True,
    ),
    # The bridge names an active sibling (conv_old) but no live terminal
    # exists under it — nothing to transfer in, so auto-create proceeds.
    _AutoCreateScenario(
        case_id="dead_terminal_under_active_creates",
        active_session_id="3bb59abc6e20b834cbb2269f28880895",
        terminal_under=None,
        bridge_id_label="bridge_shared",
        expect_auto_create=True,
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", _AUTO_CREATE_SCENARIOS, ids=[s.case_id for s in _AUTO_CREATE_SCENARIOS]
)
@pytest.mark.parametrize("use_envelope", [False, True], ids=["legacy", "envelope"])
async def test_create_session_auto_create_guard_skips_rotation_targets(
    scenario: _AutoCreateScenario,
    use_envelope: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The claude-native auto-create guard skips ``/clear`` rotation targets.

    A ``/clear`` or ``/fork`` rotation binds the runner to a fresh AP
    session, then transfers the existing Claude terminal onto it. The
    bind reaches the runner's ``POST /v1/sessions`` before the transfer
    runs, so the new session momentarily has no terminal. Previously,
    ``create_session`` always auto-created a second Claude here, which
    made the subsequent transfer 409 and looped the rotation into
    unbounded session/process spawning. The guard now skips auto-create
    when the new session's bridge already has a *different* session
    owning a live ``claude:main`` terminal — the one about to be
    transferred in.

    Drives the real route with the real guard. Each scenario seeds the
    shared bridge's ``active_session_id`` and the terminal registry, then
    asserts whether ``_auto_create_claude_terminal`` ran. Reverting the
    guard turns the ``clear_rotation_target_skips`` case red (auto-create
    fires for a rotation target again).
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")

    # Seed the shared bridge config so the guard reads the original
    # (terminal-owning) session as the bridge's active session.
    if scenario.active_session_id is not None:
        prepare_bridge_dir(
            scenario.active_session_id,
            bridge_id=scenario.bridge_id_label,
            workspace=tmp_path,
        )

    # Seed a live claude:main terminal under the original session so the
    # guard's registry probe finds the terminal that would be transferred.
    # Poking ``_by_conversation`` directly is the established registry-test
    # idiom (see tests/terminals/test_registry.py) — a real TerminalInstance
    # without launching tmux.
    terminal_registry = TerminalRegistry()
    if scenario.terminal_under is not None:
        instance = TerminalInstance(
            name="claude",
            session_key="main",
            socket_path=tmp_path / "claude.sock",
            private_dir=tmp_path / "claude",
            running=True,
        )
        terminal_registry._by_conversation[scenario.terminal_under] = {
            ("claude", "main"): instance
        }

    created: list[str] = []

    async def _recording_auto_create(
        session_id: str, resource_registry: Any, publish_event: Any, **_kwargs: Any
    ) -> None:
        """
        Record the auto-create call instead of launching a real Claude.

        :param session_id: Session id the guard chose to auto-create for,
            e.g. ``"2d1b1a96e3e08f2cd43c0cc4b695ac5d"``.
        :param resource_registry: Unused — the real launch path is stubbed.
        :param publish_event: Unused — the real launch path is stubbed.
        :param _kwargs: Absorbs keyword args added to the real function
            (e.g. ``server_client``).
        :returns: None.
        """
        del resource_registry, publish_event
        created.append(session_id)

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal", _recording_auto_create
    )

    native_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """
        Return the claude-native spec for any agent id.

        :param agent_id: Requested agent id (unused — fixed spec).
        :param session_id: Requested session id (unused — fixed spec).
        :returns: The claude-native :class:`AgentSpec`.
        """
        del agent_id, session_id
        return native_spec

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_LabelsAndEmptyHistoryServerClient(  # type: ignore[arg-type]
            scenario.bridge_id_label
        ),
        terminal_registry=terminal_registry,
    )

    payload: dict[str, Any] = {
        "session_id": "2d1b1a96e3e08f2cd43c0cc4b695ac5d",
        "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
    }
    if use_envelope:
        payload["session_init"] = {
            "protocol_version": 2,
            "server_version": "0.6.0.dev0",
            "session_id": payload["session_id"],
            "agent_id": payload["agent_id"],
            "snapshot": {
                "created_at": 10,
                "updated_at": 11,
                "workspace": str(tmp_path),
                "labels": {BRIDGE_ID_LABEL_KEY: scenario.bridge_id_label},
            },
        }

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json=payload,
        )
    assert resp.status_code == 201, resp.text

    if scenario.expect_auto_create:
        # Fresh / no-live-sibling sessions must still bootstrap their own
        # Claude — the guard only suppresses true rotation targets. An
        # empty ``created`` here would mean the guard over-fired and a
        # host-spawned session would never get a terminal.
        assert created == ["2d1b1a96e3e08f2cd43c0cc4b695ac5d"], (
            f"Expected auto-create for {scenario.case_id}; got {created}"
        )
    else:
        # The rotation target's terminal arrives via transfer. Auto-create
        # here is the regression: it 409s the transfer and loops the
        # rotation into unbounded session spawning.
        assert created == [], f"Auto-create must be skipped for {scenario.case_id}; got {created}"


@dataclass
class _AntigravityAutoCreateScenario:
    """
    One parametrized case for the antigravity-native auto-create guard.

    :param case_id: Human-readable scenario id used as the pytest id,
        e.g. ``"clear_rotation_target_skips"``.
    :param bridge_state_session: ``session_id`` to seed into the shared
        bridge state, e.g. ``"3bb59abc6e20b834cbb2269f28880895"``. ``None`` seeds no bridge state
        at all (models a genuinely fresh session).
    :param terminal_under: Session id to seed a live ``antigravity:main``
        terminal under in the registry, e.g. ``"3bb59abc6e20b834cbb2269f28880895"``. ``None``
        seeds no terminal (models a dead/absent original terminal).
    :param bridge_id_label: Value returned for the new session's
        :data:`ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY` label, e.g.
        ``"bridge_shared"`` for a rotation target (shares the original's
        bridge) or ``"2d1b1a96e3e08f2cd43c0cc4b695ac5d"`` for a fresh session (own bridge).
    :param expect_auto_create: Whether the guard should invoke
        ``_auto_create_antigravity_terminal`` for the new session.
    """

    case_id: str
    bridge_state_session: str | None
    terminal_under: str | None
    bridge_id_label: str
    expect_auto_create: bool


class _AntigravitySnapshotServerClient:
    """
    Server-client stub for the antigravity auto-create guard route test.

    Answers the two GETs the antigravity branch issues for that session: the
    session snapshot (``/v1/sessions/2d1b1a96e3e08f2cd43c0cc4b695ac5d`` — non-``None`` so
    ``_session_payload_for_host_spawn_check`` reports the session needs a
    terminal) and the labels lookup (``/v1/sessions/<id>/labels`` — returns
    the bridge-id label so the transfer-inbound check can resolve the shared
    bridge dir). A real stub class — not ``MagicMock`` — so an unexpected call
    shape fails loudly instead of silently returning a mock.
    """

    def __init__(self, bridge_id_label: str) -> None:
        """
        :param bridge_id_label: Bridge id to report on the session's
            ``labels``, e.g. ``"bridge_shared"``.
        """
        self._bridge_id_label = bridge_id_label

    async def get(self, url: str, **kwargs: Any) -> Any:
        """
        Return a canned snapshot or labels payload for *url*.

        :param url: Request path, e.g. ``"/v1/sessions/2d1b1a96e3e08f2cd43c0cc4b695ac5d"`` or
            ``"/v1/sessions/2d1b1a96e3e08f2cd43c0cc4b695ac5d/labels"``.
        :returns: A response object exposing ``status_code`` and ``json()``
            matching the subset the runner reads.
        """
        del kwargs
        labels = {ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: self._bridge_id_label}

        class _Response:
            """Minimal httpx-like response with the fields the runner reads."""

            def __init__(self, payload: dict[str, Any]) -> None:
                """:param payload: JSON body returned by ``json()``."""
                self.status_code = 200
                self._payload = payload

            def json(self) -> dict[str, Any]:
                """:returns: The canned JSON payload."""
                return self._payload

        if url.endswith("/labels"):
            return _Response({"labels": labels})
        # The session snapshot: non-None so the host-spawn check reports the
        # session needs a terminal, and carries the same labels.
        return _Response(
            {
                "id": "2d1b1a96e3e08f2cd43c0cc4b695ac5d",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
                "labels": labels,
            }
        )


_ANTIGRAVITY_AUTO_CREATE_SCENARIOS = [
    # Rotation target: the bridge's active session (conv_old) still owns the
    # live agy terminal that is about to be transferred onto conv_new.
    _AntigravityAutoCreateScenario(
        case_id="clear_rotation_target_skips",
        bridge_state_session="3bb59abc6e20b834cbb2269f28880895",
        terminal_under="3bb59abc6e20b834cbb2269f28880895",
        bridge_id_label="bridge_shared",
        expect_auto_create=False,
    ),
    # Fresh host-spawned session: its own bridge has no recorded state and no
    # terminal, so it must bootstrap (cold-start) its own agy.
    _AntigravityAutoCreateScenario(
        case_id="fresh_session_creates",
        bridge_state_session=None,
        terminal_under=None,
        bridge_id_label="2d1b1a96e3e08f2cd43c0cc4b695ac5d",
        expect_auto_create=True,
    ),
    # The bridge's recorded session is conv_new itself (e.g. a relaunch after
    # the terminal died) — not a rotation, so auto-create proceeds.
    _AntigravityAutoCreateScenario(
        case_id="active_is_self_creates",
        bridge_state_session="2d1b1a96e3e08f2cd43c0cc4b695ac5d",
        terminal_under=None,
        bridge_id_label="bridge_shared",
        expect_auto_create=True,
    ),
    # The bridge names a sibling (conv_old) but no live terminal exists under
    # it — nothing to transfer in, so auto-create proceeds.
    _AntigravityAutoCreateScenario(
        case_id="dead_terminal_under_active_creates",
        bridge_state_session="3bb59abc6e20b834cbb2269f28880895",
        terminal_under=None,
        bridge_id_label="bridge_shared",
        expect_auto_create=True,
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    _ANTIGRAVITY_AUTO_CREATE_SCENARIOS,
    ids=[s.case_id for s in _ANTIGRAVITY_AUTO_CREATE_SCENARIOS],
)
async def test_create_session_antigravity_auto_create_guard_skips_rotation_targets(
    scenario: _AntigravityAutoCreateScenario,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The antigravity-native auto-create guard skips ``/clear`` rotation targets.

    A ``/clear`` rotation binds the runner to a fresh Omnigent session, then
    transfers the existing agy terminal onto it — agy is one long-lived process
    hosting many cascades, so the rotation re-homes the SAME process. The bind
    reaches the runner's ``POST /v1/sessions`` before the transfer runs, so the
    new session momentarily has no terminal. Auto-creating a second agy here
    cold-starts a brand-new process whose own ``external_session_id`` then 400s
    the rotation's PATCH and loops it into unbounded session/process spawning
    (the bug found by live e2e). The guard now skips auto-create when the new
    session's bridge already has a *different* session owning a live
    ``antigravity:main`` terminal — the one about to be transferred in. Mirrors
    the claude-native guard test above.

    Drives the real route with the real guard. Each scenario seeds the shared
    bridge state's ``session_id`` and the terminal registry, then asserts whether
    ``_auto_create_antigravity_terminal`` ran. Reverting the guard turns the
    ``clear_rotation_target_skips`` case red (auto-create fires for a rotation
    target again).
    """
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.bridge._BRIDGE_ROOT",
        tmp_path / "antigravity-native",
    )

    # Seed the shared bridge state so the guard reads the original
    # (terminal-owning) session as the bridge's active session.
    if scenario.bridge_state_session is not None:
        seed_dir = prepare_antigravity_bridge_dir(scenario.bridge_id_label)
        write_antigravity_bridge_state(
            seed_dir,
            AntigravityNativeBridgeState(
                session_id=scenario.bridge_state_session,
                conversation_id="cascade_old",
            ),
        )

    # Seed a live antigravity:main terminal under the original session so the
    # guard's registry probe finds the terminal that would be transferred.
    # Poking ``_by_conversation`` directly is the established registry-test
    # idiom — a real TerminalInstance without launching tmux.
    terminal_registry = TerminalRegistry()
    if scenario.terminal_under is not None:
        instance = TerminalInstance(
            name="antigravity",
            session_key="main",
            socket_path=tmp_path / "antigravity.sock",
            private_dir=tmp_path / "antigravity",
            running=True,
        )
        terminal_registry._by_conversation[scenario.terminal_under] = {
            ("antigravity", "main"): instance
        }

    created: list[str] = []

    async def _recording_auto_create(
        session_id: str, resource_registry: Any, publish_event: Any, **_kwargs: Any
    ) -> None:
        """
        Record the auto-create call instead of launching a real agy.

        :param session_id: Session id the guard chose to auto-create for,
            e.g. ``"2d1b1a96e3e08f2cd43c0cc4b695ac5d"``.
        :param resource_registry: Unused — the real launch path is stubbed.
        :param publish_event: Unused — the real launch path is stubbed.
        :param _kwargs: Absorbs keyword args added to the real function
            (e.g. ``server_client``).
        :returns: None.
        """
        del resource_registry, publish_event
        assert _kwargs.get("agent_spec") == native_spec
        created.append(session_id)

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_antigravity_terminal",
        _recording_auto_create,
    )

    native_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "antigravity-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """
        Return the antigravity-native spec for any agent id.

        :param agent_id: Requested agent id (unused — fixed spec).
        :param session_id: Requested session id (unused — fixed spec).
        :returns: The antigravity-native :class:`AgentSpec`.
        """
        del agent_id, session_id
        return native_spec

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_AntigravitySnapshotServerClient(  # type: ignore[arg-type]
            scenario.bridge_id_label
        ),
        terminal_registry=terminal_registry,
    )

    async with _runner_client(
        app,
        permission_harness="antigravity-native",
        permission_snapshot={
            "labels": {ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: scenario.bridge_id_label}
        },
    ) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "2d1b1a96e3e08f2cd43c0cc4b695ac5d",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        if not scenario.expect_auto_create:
            successor_id = "2d1b1a96e3e08f2cd43c0cc4b695ac5d"
            try:
                assert resp.status_code == 201, resp.text
                # Antigravity is not tier-managed on the runner; no guard state is installed.
                assert app.state.permission_tiers.state(successor_id) is None
            finally:
                await client.delete(f"/v1/sessions/{successor_id}")
    assert resp.status_code == 201, resp.text

    if scenario.expect_auto_create:
        # Fresh / no-live-sibling sessions must still bootstrap their own agy —
        # the guard only suppresses true rotation targets. An empty ``created``
        # here would mean the guard over-fired and a host-spawned session would
        # never get a terminal.
        assert created == ["2d1b1a96e3e08f2cd43c0cc4b695ac5d"], (
            f"Expected auto-create for {scenario.case_id}; got {created}"
        )
    else:
        # The rotation target's terminal arrives via transfer. Auto-create here
        # is the regression: it cold-starts a redundant agy that 400s the
        # rotation's external_session_id PATCH and loops the rotation.
        assert created == [], f"Auto-create must be skipped for {scenario.case_id}; got {created}"


@dataclass
class _CodexAutoCreateScenario:
    """
    One case for the codex-native auto-create guard route test.

    :param case_id: Pytest id, e.g. ``"new_rotation_target_skips"``.
    :param bridge_state_session: ``session_id`` recorded in the shared
        bridge state, e.g. ``"3bb59abc6e20b834cbb2269f28880895"``, or
        ``None`` to leave the bridge unseeded (fresh session).
    :param terminal_under: Session id that owns a live ``codex:main``
        terminal in the registry, or ``None`` for no live terminal.
    :param bridge_id_label: Value reported for the session's
        :data:`CODEX_NATIVE_BRIDGE_ID_LABEL_KEY` label, e.g.
        ``"bridge_shared"`` for a rotation target (shares the original's
        bridge) or the session's own id for a fresh session.
    :param expect_auto_create: Whether the guard should invoke
        ``_auto_create_codex_terminal`` for the new session.
    """

    case_id: str
    bridge_state_session: str | None
    terminal_under: str | None
    bridge_id_label: str
    expect_auto_create: bool
    succeeds: str | None = None


class _CodexSnapshotServerClient:
    """
    Server-client stub for the codex auto-create guard route test.

    Answers the GETs the codex branch issues: the session snapshot
    (non-``None`` so ``_codex_session_needs_runner_terminal`` reports the
    session needs a terminal) and the labels lookup (returns the bridge-id
    label so the transfer-inbound check resolves the shared bridge dir).
    A real stub class — not ``MagicMock`` — so an unexpected call shape
    fails loudly instead of silently returning a mock.
    """

    def __init__(self, bridge_id_label: str, succeeds: str | None) -> None:
        """
        :param bridge_id_label: Bridge id to report on the session's
            ``labels``, e.g. ``"bridge_shared"``.
        :param succeeds: Predecessor recorded in the session's labels.
        """
        self._bridge_id_label = bridge_id_label
        self._succeeds = succeeds

    async def get(self, url: str, **kwargs: Any) -> Any:
        """
        Return a canned snapshot or labels payload for *url*.

        :param url: Request path, e.g. ``"/v1/sessions/<id>"`` or
            ``"/v1/sessions/<id>/labels"``.
        :returns: A response object exposing ``status_code`` and ``json()``
            matching the subset the runner reads.
        """
        del kwargs
        labels = {CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: self._bridge_id_label}
        if self._succeeds is not None:
            labels[SUCCEEDS_LABEL_KEY] = self._succeeds

        class _Response:
            """Minimal httpx-like response with the fields the runner reads."""

            def __init__(self, payload: dict[str, Any]) -> None:
                """:param payload: JSON body returned by ``json()``."""
                self.status_code = 200
                self._payload = payload

            def json(self) -> dict[str, Any]:
                """:returns: The canned JSON payload."""
                return self._payload

        if url.endswith("/labels"):
            return _Response({"labels": labels})
        return _Response({"id": "2d1b1a96e3e08f2cd43c0cc4b695ac5d", "labels": labels})


class _BlockingCodexRecoveryServerClient:
    """Block durable inbox recovery while rejecting redundant init reads."""

    def __init__(self) -> None:
        self.recovery_started = asyncio.Event()
        self.release_recovery = asyncio.Event()
        self.recovery_completed = asyncio.Event()
        self.requests: list[str] = []
        self.launch_snapshot: dict[str, Any] | None = None

    async def get(self, url: str, **kwargs: Any) -> Any:
        """Serve recovery/history; metadata reads must be explicitly enabled."""
        del kwargs
        self.requests.append(url)
        if url.endswith("/child_sessions"):
            self.recovery_started.set()
            await self.release_recovery.wait()
            self.recovery_completed.set()
            return httpx.Response(
                200,
                json={"data": [], "has_more": False},
                request=httpx.Request("GET", url),
            )
        if url.endswith("/items"):
            return httpx.Response(
                200,
                json={"data": [], "has_more": False},
                request=httpx.Request("GET", url),
            )
        if (
            self.launch_snapshot is not None
            and url == f"/v1/sessions/{self.launch_snapshot['id']}"
        ):
            return httpx.Response(
                200, json=self.launch_snapshot, request=httpx.Request("GET", url)
            )
        raise AssertionError(f"unexpected runner-init GET: {url}")


class _DeletingCodexRecoveryServerClient:
    """Pause the first recovery after one child is delivered."""

    def __init__(self, parent_id: str, first_child_id: str, second_child_id: str) -> None:
        self.parent_id = parent_id
        self.first_child_id = first_child_id
        self.second_child_id = second_child_id
        self.scan_count = 0
        self.second_child_read_started = asyncio.Event()
        self.first_recovery_cancelled = asyncio.Event()

    def _child_summary(self, child_id: str, dispatch_id: str) -> dict[str, Any]:
        return {
            "id": child_id,
            "tool": "reviewer",
            "session_name": child_id,
            "current_task_status": "completed",
            "labels": {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: dispatch_id},
        }

    @staticmethod
    def _response(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            json=payload,
            request=httpx.Request("GET", "http://test-server"),
        )

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        del kwargs
        if url.endswith(f"/{self.parent_id}/child_sessions"):
            self.scan_count += 1
            return self._response(
                {
                    "data": [
                        self._child_summary(self.first_child_id, "dispatch-first"),
                        self._child_summary(self.second_child_id, "dispatch-second"),
                    ],
                    "has_more": False,
                }
            )
        if url.endswith(f"/{self.first_child_id}/items"):
            return self._response(
                {
                    "data": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "first result"}],
                        }
                    ],
                    "has_more": False,
                }
            )
        if url.endswith(f"/{self.second_child_id}/items"):
            if self.scan_count == 1:
                self.second_child_read_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.first_recovery_cancelled.set()
                    raise
            return self._response(
                {
                    "data": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "second result"}],
                        }
                    ],
                    "has_more": False,
                }
            )
        if url.endswith(f"/{self.parent_id}/items"):
            return self._response({"data": [], "has_more": False})
        raise AssertionError(f"unexpected runner-init GET: {url}")

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        del kwargs
        return httpx.Response(200, request=httpx.Request("POST", url))


_CODEX_AUTO_CREATE_SCENARIOS = [
    # Rotation target: the bridge's active session still owns the live codex
    # terminal that is about to be transferred onto the new session.
    _CodexAutoCreateScenario(
        case_id="new_rotation_target_skips",
        bridge_state_session="3bb59abc6e20b834cbb2269f28880895",
        terminal_under="3bb59abc6e20b834cbb2269f28880895",
        bridge_id_label="bridge_shared",
        expect_auto_create=False,
        succeeds="3bb59abc6e20b834cbb2269f28880895",
    ),
    _CodexAutoCreateScenario(
        case_id="old_session_rebind_creates",
        bridge_state_session="3bb59abc6e20b834cbb2269f28880895",
        terminal_under="3bb59abc6e20b834cbb2269f28880895",
        bridge_id_label="bridge_shared",
        expect_auto_create=True,
        succeeds="conv_earlier_predecessor",
    ),
    # Fresh host-spawned session: own bridge, no recorded state, no terminal —
    # it must bootstrap its own Codex.
    _CodexAutoCreateScenario(
        case_id="fresh_session_creates",
        bridge_state_session=None,
        terminal_under=None,
        bridge_id_label="2d1b1a96e3e08f2cd43c0cc4b695ac5d",
        expect_auto_create=True,
    ),
    # The bridge's recorded session is the new session itself (e.g. a relaunch
    # after the terminal died) — not a rotation, so auto-create proceeds.
    _CodexAutoCreateScenario(
        case_id="active_is_self_creates",
        bridge_state_session="2d1b1a96e3e08f2cd43c0cc4b695ac5d",
        terminal_under=None,
        bridge_id_label="bridge_shared",
        expect_auto_create=True,
    ),
    # The bridge names a sibling but no live terminal exists under it —
    # nothing to transfer in, so auto-create proceeds.
    _CodexAutoCreateScenario(
        case_id="dead_terminal_under_active_creates",
        bridge_state_session="3bb59abc6e20b834cbb2269f28880895",
        terminal_under=None,
        bridge_id_label="bridge_shared",
        expect_auto_create=True,
        succeeds="3bb59abc6e20b834cbb2269f28880895",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    _CODEX_AUTO_CREATE_SCENARIOS,
    ids=[s.case_id for s in _CODEX_AUTO_CREATE_SCENARIOS],
)
async def test_create_session_codex_auto_create_guard_skips_rotation_targets(
    scenario: _CodexAutoCreateScenario,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The codex-native auto-create guard skips ``/new`` rotation targets.

    A native Codex ``/new`` starts a fresh thread in the SAME terminal, and
    the forwarder rotates Omnigent ownership onto a fresh session before
    transferring that terminal onto it. The bind reaches the runner's
    ``POST /v1/sessions`` before the transfer runs, so the new session
    momentarily has no terminal. Auto-creating a second ``codex:main`` here
    makes the rotation's transfer 409, so the terminal — and the tmux status
    link it carries — stays owned by the superseded session while the web
    session streams from the new one.

    Drives the real route with the real guard. Each scenario seeds the shared
    bridge state's ``session_id`` and the terminal registry, then asserts
    whether ``_auto_create_codex_terminal`` ran. Reverting the guard turns the
    ``new_rotation_target_skips`` case red. Mirrors the claude-native and
    antigravity-native guard tests above.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT",
        tmp_path / "codex-native",
    )

    # Seed the shared bridge state so the guard reads the original
    # (terminal-owning) session as the bridge's active session.
    if scenario.bridge_state_session is not None:
        seed_dir = prepare_codex_bridge_dir(scenario.bridge_id_label)
        write_codex_bridge_state(
            seed_dir,
            CodexNativeBridgeState(
                session_id=scenario.bridge_state_session,
                socket_path="ws://127.0.0.1:9876",
                thread_id="thread_old",
                codex_home=str(tmp_path / "codex-home"),
            ),
        )

    # Seed a live codex:main terminal under the original session so the guard's
    # registry probe finds the terminal that would be transferred. Poking
    # ``_by_conversation`` directly is the established registry-test idiom — a
    # real TerminalInstance without launching tmux.
    terminal_registry = TerminalRegistry()
    if scenario.terminal_under is not None:
        instance = TerminalInstance(
            name="codex",
            session_key="main",
            socket_path=tmp_path / "codex.sock",
            private_dir=tmp_path / "codex",
            running=True,
        )
        terminal_registry._by_conversation[scenario.terminal_under] = {("codex", "main"): instance}

    created: list[str] = []

    async def _recording_auto_create(
        session_id: str, resource_registry: Any, publish_event: Any, **_kwargs: Any
    ) -> None:
        """
        Record the auto-create call instead of launching a real Codex.

        :param session_id: Session id the guard chose to auto-create for.
        :param resource_registry: Unused — the real launch path is stubbed.
        :param publish_event: Unused — the real launch path is stubbed.
        :param _kwargs: Absorbs keyword args added to the real function.
        :returns: None.
        """
        del resource_registry, publish_event
        created.append(session_id)

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal",
        _recording_auto_create,
    )

    native_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """
        Return the codex-native spec for any agent id.

        :param agent_id: Requested agent id (unused — fixed spec).
        :param session_id: Requested session id (unused — fixed spec).
        :returns: The codex-native :class:`AgentSpec`.
        """
        del agent_id, session_id
        return native_spec

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_CodexSnapshotServerClient(  # type: ignore[arg-type]
            scenario.bridge_id_label, scenario.succeeds
        ),
        terminal_registry=terminal_registry,
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "2d1b1a96e3e08f2cd43c0cc4b695ac5d",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
    assert resp.status_code == 201, resp.text

    if scenario.expect_auto_create:
        # Fresh / no-live-sibling sessions must still bootstrap their own
        # Codex — the guard only suppresses true rotation targets.
        assert created == ["2d1b1a96e3e08f2cd43c0cc4b695ac5d"], (
            f"Expected auto-create for {scenario.case_id}; got {created}"
        )
    else:
        # The rotation target's terminal arrives via transfer. Auto-create here
        # is the regression: it 409s the transfer, so the terminal and its tmux
        # status link stay on the superseded session.
        assert created == [], f"Auto-create must be skipped for {scenario.case_id}; got {created}"


@pytest.mark.asyncio
async def test_create_session_codex_envelope_avoids_reads_and_overlaps_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Init avoids metadata reads; a later terminal ensure reads changed config."""
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://test-server")
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT",
        tmp_path / "codex-native",
    )
    terminal_started = asyncio.Event()
    launch_configs: list[Any] = []

    async def _recording_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        del resource_registry, publish_event
        launch_configs.append(
            await _codex_native_launch_config(
                session_id=session_id,
                server_client=kwargs["server_client"],
                session_init=kwargs.get("session_init"),
            )
        )
        terminal_started.set()
        return SessionResourceView(
            id="terminal_codex_main", type="terminal", session_id=session_id, name="Codex"
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal",
        _recording_auto_create,
    )

    native_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return native_spec

    session_id = "f1a92609dd7840ae9f2c4c29127c2a61"
    agent_id = "7d594e9075c74249a846df420dfa7fcb"
    server_client = _BlockingCodexRecoveryServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )

    async with _runner_client(app) as client:
        request_task = asyncio.create_task(
            client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": agent_id,
                    "session_init": {
                        "protocol_version": 2,
                        "server_version": "0.13.0.dev5",
                        "session_id": session_id,
                        "agent_id": agent_id,
                        "snapshot": {
                            "created_at": 10,
                            "updated_at": 11,
                            "workspace": str(tmp_path),
                            "labels": {CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: session_id},
                            "model_override": "gpt-5.4-mini",
                            "reasoning_effort": "high",
                            "external_session_id": None,
                            "terminal_launch_args": ["--config", "approval_policy=on-request"],
                            "harness_override": "codex-native",
                            "cost_control_mode_override": None,
                        },
                    },
                },
            )
        )
        recovery_wait = asyncio.create_task(server_client.recovery_started.wait())
        done, _ = await asyncio.wait(
            {request_task, recovery_wait},
            timeout=budget(1.0),
            return_when=asyncio.FIRST_COMPLETED,
        )
        assert done, "session init did not start recovery within the test budget"
        assert recovery_wait in done, (
            f"session init finished before recovery started: "
            f"{request_task.result().status_code} {request_task.result().text}"
        )
        await asyncio.wait_for(terminal_started.wait(), timeout=budget(1.0))
        assert not request_task.done()
        server_client.release_recovery.set()
        resp = await request_task

        assert resp.status_code == 201, resp.text
        assert len(launch_configs) == 1
        assert launch_configs[0].model_override == "gpt-5.4-mini"
        assert launch_configs[0].external_session_id is None
        assert server_client.requests == [
            f"/v1/sessions/{session_id}/child_sessions",
            f"/v1/sessions/{session_id}/items",
        ]

        server_client.launch_snapshot = {
            "id": session_id,
            "workspace": str(tmp_path),
            "model_override": "gpt-5.4",
            "external_session_id": "thread_current",
            "terminal_launch_args": ["--config", "approval_policy=never"],
        }
        ensured = await client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
        )

    assert ensured.status_code == 200, ensured.text
    assert len(launch_configs) == 2
    assert launch_configs[1].model_override == "gpt-5.4"
    assert launch_configs[1].external_session_id == "thread_current"
    assert launch_configs[1].terminal_launch_args == ["--config", "approval_policy=never"]
    assert server_client.requests[-1] == f"/v1/sessions/{session_id}"


@pytest.mark.asyncio
async def test_create_session_keeps_recovery_alive_when_pre_launch_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal pre-launch failure must not orphan concurrent inbox recovery."""

    async def _raise_pre_launch_error(**_kwargs: Any) -> bool:
        raise RuntimeError("pre-launch failed")

    monkeypatch.setattr(
        "omnigent.runner.app._codex_native_terminal_arrives_via_transfer",
        _raise_pre_launch_error,
    )
    native_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return native_spec

    session_id = "c46cf86fc9674eac9097e3fb260ce85f"
    agent_id = "5b491851c683439981e6c2188929fcc0"
    server_client = _BlockingCodexRecoveryServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )

    async with _runner_client(app) as client:
        with pytest.raises(RuntimeError, match="pre-launch failed"):
            await client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": agent_id,
                    "session_init": {
                        "protocol_version": 2,
                        "server_version": "0.13.0.dev5",
                        "session_id": session_id,
                        "agent_id": agent_id,
                        "snapshot": {
                            "created_at": 10,
                            "updated_at": 11,
                            "workspace": str(tmp_path),
                            "labels": {CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: session_id},
                        },
                    },
                },
            )
        await asyncio.wait_for(server_client.recovery_started.wait(), timeout=1.0)
        server_client.release_recovery.set()
        await asyncio.wait_for(server_client.recovery_completed.wait(), timeout=1.0)


@pytest.mark.asyncio
async def test_delete_cancels_recovery_before_same_session_reinitializes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deletion must stop stale recovery before a same-id session is recreated."""
    pre_launch_calls = 0

    async def _fail_first_pre_launch(**_kwargs: Any) -> bool:
        nonlocal pre_launch_calls
        pre_launch_calls += 1
        if pre_launch_calls == 1:
            raise RuntimeError("pre-launch failed")
        return False

    async def _skip_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **_kwargs: Any,
    ) -> None:
        del session_id, resource_registry, publish_event

    async def _skip_bridge_cleanup(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        "omnigent.runner.app._codex_native_terminal_arrives_via_transfer",
        _fail_first_pre_launch,
    )
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal",
        _skip_auto_create,
    )
    monkeypatch.setattr(
        "omnigent.runner.app._delete_native_bridge_dirs",
        _skip_bridge_cleanup,
    )

    native_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return native_spec

    session_id = "97a1ce7a249c4f64aacb9064f690e639"
    agent_id = "fe373ed32ac948d599d50b52680d1c62"
    first_child_id = "4f214b07944c436ea21c47eec87ecbb2"
    second_child_id = "053550e3650144248e99f77995976377"
    server_client = _DeletingCodexRecoveryServerClient(
        session_id,
        first_child_id,
        second_child_id,
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )
    body = {
        "session_id": session_id,
        "agent_id": agent_id,
        "session_init": {
            "protocol_version": 2,
            "server_version": "0.13.0.dev5",
            "session_id": session_id,
            "agent_id": agent_id,
            "snapshot": {
                "created_at": 10,
                "updated_at": 11,
                "workspace": str(tmp_path),
                "labels": {CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: session_id},
            },
        },
    }

    async with _runner_client(app) as client:
        with pytest.raises(RuntimeError, match="pre-launch failed"):
            await client.post("/v1/sessions", json=body)
        await asyncio.wait_for(server_client.second_child_read_started.wait(), timeout=1.0)
        first_entry = subagent_work.get_subagent_work(first_child_id)
        assert first_entry is not None and first_entry.delivered
        assert subagent_work._session_inboxes_ref[session_id].qsize() == 1

        delete_resp = await client.delete(f"/v1/sessions/{session_id}")
        assert delete_resp.status_code == 200, delete_resp.text
        assert server_client.first_recovery_cancelled.is_set()
        assert subagent_work.get_subagent_work(first_child_id) is None
        assert session_id not in subagent_work._session_inboxes_ref

        recreate_resp = await client.post("/v1/sessions", json=body)
        assert recreate_resp.status_code == 201, recreate_resp.text
        recovered = []
        inbox = subagent_work._session_inboxes_ref[session_id]
        while not inbox.empty():
            recovered.append(inbox.get_nowait())
        assert any(
            payload.get("task_id") == first_child_id and payload.get("output") == "first result"
            for payload in recovered
        )
        assert server_client.scan_count == 2

        cleanup_resp = await client.delete(f"/v1/sessions/{session_id}")
        assert cleanup_resp.status_code == 200, cleanup_resp.text


class _RecordingCodexRegistry:
    """Captures the launched Codex terminal spec."""

    terminal_registry = None

    def __init__(self, captured: dict[str, Any], launch_error: Exception | None = None) -> None:
        self.captured = captured
        self.captured["calls"] = []
        self.launch_error = launch_error

    async def close_terminal(self, session_id: str, terminal_id: str) -> bool:
        """Record the close and report the terminal closed."""
        self.captured["calls"].append(("close", session_id, terminal_id))
        return True

    async def launch_auxiliary_terminal(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: Any,
        resource_role: str | None = None,
        parent_os_env: Any = None,
    ) -> SessionResourceView:
        """Record the spec and return a terminal resource view."""
        del terminal_name, session_key, resource_role, parent_os_env
        self.captured["calls"].append(("launch", session_id))
        self.captured["spec"] = spec
        if self.launch_error is not None:
            raise self.launch_error
        return SessionResourceView(
            id="terminal_codex_main", type="terminal", session_id=session_id, name="codex:main"
        )


def _recorded_codex_launch_inputs(
    tmp_path: Path,
    *,
    workspace: Path,
    codex_cli_version: tuple[int, int, int] | None,
    terminal_launch_args: list[str] | None = None,
) -> tuple[Any, Any]:
    from omnigent.runner.native.orchestration import _CodexNativeLaunchConfig

    app_server = SimpleNamespace(
        listen_url="ws://127.0.0.1:9876",
        config_overrides=[],
        codex_cli_version=codex_cli_version,
        codex_path="/opt/codex/bin/codex",
        codex_home=tmp_path / "codex-home",
        env={},
        agent_pid=None,
        session_id=None,
    )
    launch_config = _CodexNativeLaunchConfig(
        workspace=workspace,
        policy_server_url="http://127.0.0.1:8000",
        terminal_launch_args=terminal_launch_args,
        model_override=None,
        external_session_id=None,
        fork_source_id=None,
        fork_source_external_id=None,
        fork_carry_history=False,
        bypass_sandbox=False,
    )
    return app_server, launch_config


async def _launch_recorded_codex_tui(
    tmp_path: Path,
    *,
    workspace: Path,
    thread_id: str | None,
    codex_cli_version: tuple[int, int, int] | None,
    terminal_launch_args: list[str] | None = None,
) -> Any:
    from omnigent.runner.native.orchestration import _launch_codex_native_tui

    captured: dict[str, Any] = {}
    app_server, launch_config = _recorded_codex_launch_inputs(
        tmp_path,
        workspace=workspace,
        codex_cli_version=codex_cli_version,
        terminal_launch_args=terminal_launch_args,
    )
    await _launch_codex_native_tui(
        "conv_codex_launch",
        _RecordingCodexRegistry(captured),  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        app_server=app_server,
        launch_config=launch_config,
        bridge_dir=tmp_path / "bridge",
        thread_id=thread_id,
        agent_spec=None,
    )
    return captured["spec"]


@pytest.mark.asyncio
async def test_codex_tui_relaunch_on_thread_replaces_the_pane_on_its_app_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving a session's TUI to another thread retracts its pane, then resumes that thread."""
    from omnigent.runner.native.orchestration import _relaunch_codex_native_tui_on_thread

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "config-home").mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config-home"))
    app_server, launch_config = _recorded_codex_launch_inputs(
        tmp_path, workspace=workspace, codex_cli_version=None
    )
    captured: dict[str, Any] = {}
    published: list[tuple[str, str]] = []

    await _relaunch_codex_native_tui_on_thread(
        "conv_new",
        "thread_fresh",
        resource_registry=_RecordingCodexRegistry(captured),  # type: ignore[arg-type]
        publish_event=lambda session_id, event: published.append((session_id, event["type"])),
        app_server=app_server,
        launch_config=launch_config,
        bridge_dir=tmp_path / "bridge",
        agent_spec=None,
    )

    assert captured["calls"] == [
        ("close", "conv_new", "terminal_codex_main"),
        ("launch", "conv_new"),
    ]
    assert captured["spec"].args[-4:] == [
        "resume",
        "--remote",
        "ws://127.0.0.1:9876",
        "thread_fresh",
    ]
    assert published == [
        ("conv_new", "session.resource.deleted"),
        ("conv_new", "session.resource.created"),
    ]


@pytest.mark.asyncio
async def test_codex_tui_relaunch_failure_retracts_the_closed_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed replacement launch re-raises with the closed pane already retracted."""
    from omnigent.runner.native.orchestration import _relaunch_codex_native_tui_on_thread

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "config-home").mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config-home"))
    app_server, launch_config = _recorded_codex_launch_inputs(
        tmp_path, workspace=workspace, codex_cli_version=None
    )
    captured: dict[str, Any] = {}
    published: list[tuple[str, dict[str, Any]]] = []

    with pytest.raises(RuntimeError, match="tmux spawn failed"):
        await _relaunch_codex_native_tui_on_thread(
            "conv_new",
            "thread_fresh",
            resource_registry=_RecordingCodexRegistry(  # type: ignore[arg-type]
                captured, launch_error=RuntimeError("tmux spawn failed")
            ),
            publish_event=lambda session_id, event: published.append((session_id, event)),
            app_server=app_server,
            launch_config=launch_config,
            bridge_dir=tmp_path / "bridge",
            agent_spec=None,
        )

    assert captured["calls"] == [
        ("close", "conv_new", "terminal_codex_main"),
        ("launch", "conv_new"),
    ]
    assert published == [
        (
            "conv_new",
            {
                "type": "session.resource.deleted",
                "resource_id": "terminal_codex_main",
                "resource_type": "terminal",
                "session_id": "conv_new",
            },
        )
    ]


@pytest.mark.asyncio
async def test_codex_tui_launch_keeps_user_config_when_process_cwd_is_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Codex TUI relaunch retains user launch settings after the runner cwd is gone."""
    workspace = tmp_path / "workspace"
    (workspace / ".omnigent").mkdir(parents=True)
    (workspace / ".omnigent" / "config.yaml").write_text(
        "harness:\n  codex-native:\n    command: workspace-codex\n    args: [--workspace-arg]\n"
    )
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(
        "harness:\n  codex-native:\n    command: user-codex\n    args: [--user-arg]\n"
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config-home"))

    def missing_cwd() -> Path:
        raise FileNotFoundError("process cwd was removed")

    monkeypatch.setattr(Path, "cwd", missing_cwd)

    spec = await _launch_recorded_codex_tui(
        tmp_path, workspace=workspace, thread_id=None, codex_cli_version=None
    )

    assert spec.command == "user-codex"
    assert spec.args[0] == "--user-arg"
    assert spec.os_env.cwd == str(workspace)


_FULL_ACCESS_ARGS = ["--sandbox", "danger-full-access", "--ask-for-approval", "never"]


@pytest.mark.asyncio
@pytest.mark.parametrize("permission_source", ["configured_args", "preset_with_newer_wrapper"])
async def test_codex_tui_resume_omits_permission_overrides_for_configured_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    permission_source: str,
) -> None:
    """Resuming through a configured Codex launch sends no flags Codex 0.154+ rejects."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    if permission_source == "configured_args":
        (config_home / "config.yaml").write_text(
            "harness:\n  codex-native:\n    args: [" + ", ".join(_FULL_ACCESS_ARGS) + "]\n"
        )
        terminal_launch_args = None
        probed_version = (0, 154, 0)
    else:
        # The wrapper runs a newer Codex than the PATH binary the app-server probed.
        wrapper = tmp_path / "codex-wrapper"
        wrapper.write_text('#!/bin/sh\necho "codex-cli 0.154.0"\n')
        wrapper.chmod(0o755)
        (config_home / "config.yaml").write_text(
            f"harness:\n  codex-native:\n    command: {wrapper}\n"
        )
        terminal_launch_args = list(_FULL_ACCESS_ARGS)
        probed_version = (0, 153, 4)

    spec = await _launch_recorded_codex_tui(
        tmp_path,
        workspace=workspace,
        thread_id="thread-resume",
        codex_cli_version=probed_version,
        terminal_launch_args=terminal_launch_args,
    )

    assert spec.args[-4:] == ["resume", "--remote", "ws://127.0.0.1:9876", "thread-resume"]
    assert not {"--sandbox", "--ask-for-approval"} & set(spec.args), spec.args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wrapper_version", "app_server_version", "bypasses_hook_trust"),
    [
        ((0, 130, 0), (0, 153, 4), False),
        ((0, 154, 0), (0, 130, 0), True),
        (None, (0, 130, 0), False),
    ],
    ids=["older-wrapper", "newer-wrapper", "failed-probe-uses-app-server"],
)
async def test_codex_tui_resume_gates_hook_trust_on_wrapper_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrapper_version: tuple[int, int, int] | None,
    app_server_version: tuple[int, int, int],
    bypasses_hook_trust: bool,
) -> None:
    """A wrapped resume gates hook trust on the wrapper's Codex, or the app-server's if unknown."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    wrapper = tmp_path / "codex-wrapper"

    async def probe(command: str, *prefix: str) -> tuple[int, int, int] | None:
        assert command == str(wrapper) and not prefix
        return wrapper_version

    monkeypatch.setattr("omnigent.inner.codex_executor._codex_cli_version", probe)
    (config_home / "config.yaml").write_text(
        f"harness:\n  codex-native:\n    command: {wrapper}\n"
    )

    spec = await _launch_recorded_codex_tui(
        tmp_path,
        workspace=workspace,
        thread_id="thread-resume",
        codex_cli_version=app_server_version,
    )

    assert ("--dangerously-bypass-hook-trust" in spec.args) is bypasses_hook_trust, spec.args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness_config", "resume", "expected", "probed_version"),
    [
        pytest.param(
            "args: [--sandbox, danger-full-access]",
            True,
            (None, (), ("--sandbox", "danger-full-access"), (0, 153, 4)),
            None,
            id="codex-args",
        ),
        pytest.param(
            "command: user-codex-wrapper\n    args: [codex, --]",
            True,
            ("user-codex-wrapper", ("codex", "--"), (), (0, 154, 0)),
            (0, 154, 0),
            id="wrapper-resume",
        ),
        pytest.param(
            "command: user-codex-wrapper\n    args: [codex, --]",
            True,
            ("user-codex-wrapper", ("codex", "--"), (), (0, 153, 4)),
            None,
            id="unknown-wrapper-keeps-existing-fallback",
        ),
        pytest.param(
            "command: user-codex-wrapper\n    args: [--, codex, --sandbox, wrapper-only]",
            True,
            ("user-codex-wrapper", ("--", "codex", "--sandbox", "wrapper-only"), (), (0, 173, 0)),
            (0, 173, 0),
            id="wrapper-without-codex-separator",
        ),
        pytest.param(
            "command: user-codex-wrapper\n    args: [codex, --, --sandbox, read-only]",
            False,
            ("user-codex-wrapper", ("codex", "--", "--sandbox", "read-only"), (), (0, 153, 4)),
            None,
            id="wrapper-fresh",
        ),
    ],
)
async def test_resolve_codex_terminal_cli_probes_wrapper_only_on_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness_config: str,
    resume: bool,
    expected: tuple[object, ...],
    probed_version: tuple[int, int, int] | None,
) -> None:
    """A resume probes a configured wrapper; configured args alone are Codex args."""
    from omnigent.runner.native.orchestration import _resolve_codex_terminal_cli

    config_home = tmp_path / "config-home"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(f"harness:\n  codex-native:\n    {harness_config}\n")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    probes: list[tuple[str, ...]] = []

    async def _probe(*argv: str) -> tuple[int, int, int] | None:
        probes.append(argv)
        return probed_version

    monkeypatch.setattr("omnigent.inner.codex_executor._codex_cli_version", _probe)

    terminal_cli = await _resolve_codex_terminal_cli(
        workspace=str(tmp_path),
        app_server=SimpleNamespace(codex_cli_version=(0, 153, 4)),  # type: ignore[arg-type]
        resume=resume,
    )

    assert (
        terminal_cli.command,
        terminal_cli.wrapper_args,
        terminal_cli.codex_args,
        terminal_cli.codex_cli_version,
    ) == expected
    assert probes == (
        [(terminal_cli.command, *terminal_cli.wrapper_args, *terminal_cli.codex_args)]
        if terminal_cli.command and resume
        else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_token", [None, "native-forwarder-binding-test"])
async def test_auto_create_claude_terminal_registers_permission_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    binding_token: str | None,
) -> None:
    """
    Host-spawned terminal launch wires the PermissionRequest hook.

    The runner's ``_auto_create_claude_terminal`` is the launch path
    used when a claude-native session is created with no CLI client
    present (web-UI sessions, the ``omnigent host`` host API). It
    must pass the Omnigent server URL into ``augment_claude_args`` so
    ``build_hook_settings`` registers the ``PermissionRequest`` command
    hook and writes permission_hook.json. Without it, approval prompts
    silently never reach the web UI even though every other hook is
    present (the regression observed in production: settings carried
    SessionStart/Stop/.../PreCompact + statusLine but no
    PermissionRequest).
    """
    from omnigent.runner.identity import (
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
        RUNNER_TUNNEL_TOKEN_HEADER,
    )

    if binding_token is None:
        monkeypatch.delenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, binding_token)
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    isolate_provider_resolution(monkeypatch, tmp_path / "config")
    token_calls: list[int] = []
    loop = asyncio.get_running_loop()
    loop_progressed: list[bool] = []

    def _shared_auth_factory() -> str:
        token_calls.append(1)
        released = threading.Event()
        loop.call_soon_threadsafe(released.set)
        loop_progressed.append(released.wait(timeout=1.0))
        return "shared-runner-token"

    def _unexpected_auth_resolution(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("terminal launch must reuse the runner auth factory")

    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory",
        _unexpected_auth_resolution,
    )

    # The real forwarder opens an HTTP stream to the server; stub it so
    # the auto-create flow runs without network. The created task is
    # scheduled and completes immediately. Capture the kwargs so the
    # test can assert the forwarder gets a refresh-capable auth.
    forwarder_kwargs: dict[str, Any] = {}

    async def _no_op_forwarder(**kwargs: Any) -> None:
        forwarder_kwargs.update(kwargs)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Captures the launched terminal spec; no live terminal registry."""

        # ``_publish_tmux_target_for_bridge`` early-returns when this is
        # None, so the test doesn't need a real terminal instance.
        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Record the spec and return a terminal resource view."""
            del terminal_name, session_key
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    await _auto_create_claude_terminal(
        "4e92b5a0c0ee6db3f874f9c4a3f855a5",
        _FakeResourceRegistry(),
        lambda _sid, _evt: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        auth_token_factory=_shared_auth_factory,
    )

    spec = captured["spec"]
    assert spec.command == "claude"
    assert spec.env["ENABLE_TOOL_SEARCH"] == "true"
    # The claude-native terminal must opt into keeping its private tmux server
    # alive past an inner-CLI exit, so a sub-agent worker whose `claude` exits
    # early no longer cascades into "no server running" (#540).
    assert spec.keep_alive_after_exit is True
    args = spec.args
    assert _claude_startup_text(args) == WORKSPACE_IMAGE_INSTRUCTION
    settings = _load_claude_invocation_settings(args)
    assert "PermissionRequest" in settings["hooks"]
    permission_hook = settings["hooks"]["PermissionRequest"][0]["hooks"][0]
    assert permission_hook["type"] == "command"
    assert "claude_native.hook permission-request" in permission_hook["command"]

    # The hook reads the server URL back out of this file at hook time,
    # so it must be written with the runner's Omnigent server URL.
    config = read_permission_hook_config(
        bridge_dir_for_bridge_id("4e92b5a0c0ee6db3f874f9c4a3f855a5")
    )
    assert config["ap_server_url"] == "http://127.0.0.1:8000"
    assert config["ap_auth_headers"]["Authorization"] == "Bearer shared-runner-token"
    assert token_calls == [1]
    assert loop_progressed == [True], "Claude hook token refresh blocked the runner event loop"

    # The forwarder must get a refresh-capable httpx.Auth (not just a
    # one-shot Authorization header) so a long-running host-spawned
    # session keeps forwarding after the ~1h OAuth token expires.
    # ``_auto_create_claude_terminal`` schedules the forwarder as a task;
    # yield once so the stub records its kwargs before asserting.
    from omnigent.runner._entry import _RunnerDatabricksAuth

    await asyncio.sleep(0)
    assert isinstance(forwarder_kwargs.get("auth"), _RunnerDatabricksAuth)
    assert forwarder_kwargs["headers"].get(RUNNER_TUNNEL_TOKEN_HEADER) == binding_token
    # The runner binding is for its in-process forwarder, not the vendor hook.
    assert RUNNER_TUNNEL_TOKEN_HEADER not in config["ap_auth_headers"]


# ── What a plain claude-native launch must NOT carry ─────────────────
#
# A session created without Smart Routing has to launch byte-for-byte like a
# pre-Smart-Routing one: no spawn-routing endpoint (so no loopback server, no
# bearer token on disk, and no ``Task`` PreToolUse hook paying a hook
# subprocess plus a round trip on every spawn), and no custom-picker-slot pin
# displacing the workspace's own picker row.
#
# Accepted consequence: the class is stamped at create, so flipping the gear's
# Subagent-routing toggle on for a plain session is inert until recreate.


async def _run_auto_create_claude_terminal_for_routing_class(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    routed: bool,
    auto_harness: bool = False,
    after_launch: Callable[[], None] | None = None,
    custom_slot: str = "workspace-picker-row",
) -> Any:
    """Drive the claude-native launch and return the captured terminal spec.

    :param routed: Stamp ``cost_control_mode_override="on"``, as the create
        path does for a session launched on Smart Routing.
    :param auto_harness: Stamp the auto-harness label and sentinel WITHOUT the
        cost-control field, which is the shape a sub-agent child of a routed
        parent is created with.
    :param after_launch: Called once the launch returns, before its routers stop.
    """
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(
        "auth:\n  type: databricks\n  profile: test-profile\n"
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )

    # ``opus`` resolves to the newer generation, so the launch model
    # (opus-4-7) has no spelling of its own — exactly the case the pin was
    # added for, and the case that overwrites the workspace's picker row.
    ucode = ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_BASE_URL": "https://gw.example/anthropic",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-5",
            "ANTHROPIC_CUSTOM_MODEL_OPTION": custom_slot,
            "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME": "Workspace pick",
        },
        api_key_helper="printf %s sk-sentinel-do-not-use",
        model="databricks-claude-opus-4-7",
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._ucode_config_for_profile",
        lambda profile, *, refresh_models=True: ucode,
    )

    captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            del terminal_name, session_key
            captured["spec"] = spec
            return SessionResourceView(
                id="terminal_claude_main",
                type="terminal",
                session_id=session_id,
                name="claude:main",
                metadata={"terminal_name": "claude", "session_key": "main", "running": True},
            )

    snapshot: dict[str, Any] = {"labels": {}}
    if routed:
        snapshot["cost_control_mode_override"] = "on"
    if auto_harness:
        from omnigent.runner.subagent_routing import AUTO_HARNESS_LABEL_KEY

        snapshot["labels"][AUTO_HARNESS_LABEL_KEY] = "1"
        snapshot["harness_override"] = "auto"
    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=snapshot)),
    )
    try:
        await _auto_create_claude_terminal(
            session_id,
            _FakeResourceRegistry(),
            lambda _sid, _evt: None,
            server_client=fake_client,
        )
        if after_launch is not None:
            after_launch()
    finally:
        from omnigent.runner import subagent_routing, turn_routing

        subagent_routing.shutdown_session_router(session_id)
        turn_routing.shutdown_session_turn_router(session_id)
        await fake_client.aclose()
    return captured["spec"]


def _claude_pretooluse_matchers(spec: Any) -> list[str | None]:
    settings = _load_claude_invocation_settings(spec.args)
    return [entry.get("matcher") for entry in settings["hooks"].get("PreToolUse", [])]


def _claude_hook_commands(spec: Any) -> list[str]:
    settings = _load_claude_invocation_settings(spec.args)
    return [
        hook.get("command", "")
        for entries in settings["hooks"].values()
        for entry in entries
        for hook in entry.get("hooks", [])
    ]


async def test_auto_create_claude_terminal_loads_workspace_agents_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    skill = workspace / ".agents" / "skills" / "portable" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: portable\ndescription: Portable skill\n---\nUse this skill.\n")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    spec = await _run_auto_create_claude_terminal_for_routing_class(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        session_id="4a1c9b1d1f0e4c5da0a1b2c3d4e5f604",
        routed=False,
    )

    overlay = Path(spec.args[spec.args.index("--add-dir") + 1])
    exposed = list((overlay / ".claude" / "skills").glob("*/SKILL.md"))
    assert [path.parent.name for path in exposed] == ["portable"]
    assert [path.read_text() for path in exposed] == [skill.read_text()]


async def test_a_plain_claude_native_launch_carries_no_spawn_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = await _run_auto_create_claude_terminal_for_routing_class(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        session_id="4a1c9b1d1f0e4c5da0a1b2c3d4e5f601",
        routed=False,
    )

    assert claude_native_bridge.CLAUDE_SUBAGENT_TOOL_MATCHER not in _claude_pretooluse_matchers(
        spec
    )
    assert all("claude_router_hook" not in command for command in _claude_hook_commands(spec))
    # The workspace's own picker row survives untouched.
    assert spec.env["ANTHROPIC_CUSTOM_MODEL_OPTION"] == "workspace-picker-row"


@pytest.mark.parametrize("custom_slot", ["workspace-picker-row", "databricks-claude-opus-4-7"])
async def test_a_routed_claude_native_launch_keeps_the_spawn_gate_and_the_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custom_slot: str
) -> None:
    from omnigent.models.claude_model_vocabulary import claude_model_command_arg
    from omnigent.runner import subagent_routing

    session_id = "4a1c9b1d1f0e4c5da0a1b2c3d4e5f602"
    pane_routers: list[tuple[object, object]] = []

    def _record_pane_router() -> None:
        forwarder = orchestration._AUTO_FORWARDER_TASKS[session_id]
        pane_routers.append(
            (
                orchestration._CLAUDE_FORWARDER_ROUTERS.get(forwarder),
                subagent_routing._session_routers.get(session_id),
            )
        )

    spec = await _run_auto_create_claude_terminal_for_routing_class(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        session_id=session_id,
        routed=True,
        after_launch=_record_pane_router,
        custom_slot=custom_slot,
    )

    # A pane transfer moves the router recorded with its forwarder: this launch's own.
    [(pane_router, launched_router)] = pane_routers
    assert pane_router is not None and pane_router is launched_router

    assert claude_native_bridge.CLAUDE_SUBAGENT_TOOL_MATCHER in _claude_pretooluse_matchers(spec)
    assert any("claude_router_hook" in command for command in _claude_hook_commands(spec))
    # The custom-slot pin tracks the launched 1M-capable Opus, so it carries the
    # same [1m] window marker the launch model does.
    assert spec.env["ANTHROPIC_CUSTOM_MODEL_OPTION"] == "databricks-claude-opus-4-7[1m]"
    assert (
        claude_model_command_arg("databricks-claude-opus-4-7[1m]", spec.env)
        == "databricks-claude-opus-4-7[1m]"
    )
    # A pinned session's spawns stay on the claude family, so it gets neither
    # the routed-spawn note nor the pre-approvals the cross-family hop needs.
    assert _claude_startup_text(spec.args) == WORKSPACE_IMAGE_INSTRUCTION


async def test_an_auto_harness_launch_without_a_cost_control_stamp_is_still_routed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sub-agent child of a routed parent: auto-harness label, no cost stamp.

    Such a child is created with ``harness_override="auto"`` and the
    auto-harness label but no ``cost_control_mode_override``. Deriving
    ``routing_enabled`` from the cost field alone launched it with the
    routed-spawn note and the four pre-approved tools while starting no router
    and pinning no arms — an argv that tells Claude to route spawns through a
    hook nothing answers.
    """
    spec = await _run_auto_create_claude_terminal_for_routing_class(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        session_id="4a1c9b1d1f0e4c5da0a1b2c3d4e5f603",
        routed=False,
        auto_harness=True,
    )

    # The whole routed apparatus, not just the spawn note.
    assert claude_native_bridge.CLAUDE_SUBAGENT_TOOL_MATCHER in _claude_pretooluse_matchers(spec)
    assert any("claude_router_hook" in command for command in _claude_hook_commands(spec))
    # The custom-slot pin tracks the launched 1M-capable Opus and carries [1m].
    assert spec.env["ANTHROPIC_CUSTOM_MODEL_OPTION"] == "databricks-claude-opus-4-7[1m]"
    # And the auto-harness extras, which only make sense alongside the router.
    assert "mcp__omnigent__sys_session_create" in _claude_startup_text(spec.args)
    allowed = spec.args[spec.args.index("--allowedTools") + 1]
    assert "mcp__omnigent__sys_session_create" in allowed


def test_routed_spawn_launch_args_need_a_router() -> None:
    """The note and pre-approvals never ship without the router that serves them."""
    from omnigent.runner.native.orchestration import _routed_spawn_launch_args

    note, tools = _routed_spawn_launch_args(True)
    assert note and tools
    assert _routed_spawn_launch_args(True, router_started=False) == (None, ())
    assert _routed_spawn_launch_args(False) == (None, ())


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["subscription", "gateway", "bound"])
async def test_auto_create_claude_terminal_launch_gate_folds_a_canonical_override(
    endpoint: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A persisted canonical id the catalog lists only by family still launches.

    A live ``/model`` persists the pane's exact id (``claude-opus-4-8``) while
    the catalog spells that family as alias rows and the 1M default. On a
    canonical endpoint the relaunch must pass the id through as ``--model``
    rather than refuse the resume; a gateway, which routes only its own
    spellings, launches on its own default instead and resets the pick to Default.
    """
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
    from omnigent.inference_config import inference_config_scope

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    prefix = "" if endpoint == "subscription" else "system.ai."
    catalog = [
        {"id": "opus", "model": f"{prefix}claude-opus-5", "displayName": "Opus 5"},
        {
            "id": f"{prefix}claude-opus-4-8[1m]",
            "model": f"{prefix}claude-opus-4-8[1m]",
            "displayName": "Opus 4.8 (1M context)",
            "isDefault": True,
        },
    ]

    async def _catalog(config: object, *, include_efforts: bool = True) -> list[dict[str, object]]:
        del config, include_efforts
        return catalog

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.claude_launch_catalog", _catalog)

    captured: dict[str, Any] = {}

    patches: list[dict[str, Any]] = []
    selected_model = "private/model-b[large]" if endpoint == "bound" else "claude-opus-4-8"

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patches.append(json.loads(request.content))
        return httpx.Response(200, json={"model_override": selected_model, "labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )
    config = (
        None
        if endpoint == "subscription"
        else ClaudeNativeUcodeConfig(
            env={"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
            api_key_helper="printf %s sk-gateway",
            model="system.ai.claude-opus-5",
        )
    )

    async def _resolve() -> ClaudeNativeUcodeConfig | None:
        return config

    session_id = "0f2d3d5c9a6b4e1f8c7d6e5f4a3b2c1d"
    inference = (
        {
            "providers": {"gateway": {"kind": "gateway"}},
            "inference": {
                "harnesses": {
                    "claude-native": {
                        "provider": "gateway",
                        "default_model": "private/model-a",
                        "model_allowlist": ["private/model-a", selected_model],
                    }
                }
            },
        }
        if endpoint == "bound"
        else {}
    )
    with inference_config_scope(inference):
        await _auto_create_claude_terminal(
            session_id,
            _RecordingClaudeRegistry(captured),
            lambda _sid, _evt: None,
            server_client=fake_client,
            resolve_launch_config=_resolve,
        )
    args = captured["spec"].args
    pick_resets = [body for body in patches if "model_override" in body]
    if endpoint in ("subscription", "bound"):
        assert args[args.index("--model") + 1] == selected_model
        assert pick_resets == []
    else:
        # The folded reset lands on the gateway default Opus, marked [1m].
        assert args[args.index("--model") + 1] == "system.ai.claude-opus-5[1m]"
        assert pick_resets == [{"model_override": "default"}]

    await fake_client.aclose()


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_unserved_pick_resets_to_the_catalog_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A pick no row can serve launches on the catalog's default and resets the pick.

    The pick outlives the provider it was made under, so a relaunch that
    cannot honor it must still bring the session back: it takes the Default
    launch (the fresh catalog's ``isDefault`` row), clears the persisted
    pick, so the picker shows the Default the session now runs, and says so
    in the session.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    catalog = [
        {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
        {
            "id": "claude-opus-4-8[1m]",
            "model": "claude-opus-4-8[1m]",
            "displayName": "Opus 4.8 (1M context)",
            "isDefault": True,
        },
    ]

    async def _catalog(config: object, *, include_efforts: bool = True) -> list[dict[str, object]]:
        del config, include_efforts
        return catalog

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.claude_launch_catalog", _catalog)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog_is_stale",
        lambda config: False,
    )

    captured: dict[str, Any] = {}

    patches: list[dict[str, Any]] = []
    posts: list[tuple[str, dict[str, Any]]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patches.append(json.loads(request.content))
        if request.method == "POST" and request.url.path.endswith("/events"):
            posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"model_override": "gpt-5.4", "labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    async def _resolve() -> None:
        return None

    await _auto_create_claude_terminal(
        "1a2b3c4d5e6f47a8b9c0d1e2f3a4b5c6",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=fake_client,
        resolve_launch_config=_resolve,
    )
    args = captured["spec"].args
    assert args[args.index("--model") + 1] == "claude-opus-4-8[1m]"
    assert [body for body in patches if "model_override" in body] == [
        {"model_override": "default"}
    ]
    assert _posted_notices(posts, "claude_native_model_unavailable") == [
        _info_notice(
            "claude_native_model_unavailable",
            "gpt-5.4 isn't served by this provider; using claude-opus-4-8[1m].",
        )
    ]

    await fake_client.aclose()


@pytest.mark.asyncio
async def test_auto_create_claude_terminal_keeps_the_pick_when_the_terminal_fails_to_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A pick is reset, and the swap announced, only once the fallback terminal is up.

    The reset would otherwise outlive a launch that failed after the gate, so
    a tmux or bridge failure must leave the persisted pick untouched.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    catalog = [
        {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5", "isDefault": True}
    ]

    async def _catalog(config: object, *, include_efforts: bool = True) -> list[dict[str, object]]:
        del config, include_efforts
        return catalog

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.claude_launch_catalog", _catalog)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog_is_stale",
        lambda config: False,
    )

    class _FailingResourceRegistry(SessionResourceRegistry):
        """Fails the tmux launch after the gate has run."""

        terminal_registry = None

        async def launch_required_terminal(self, **kwargs: Any) -> SessionResourceView:
            """Raise the way a tmux launch failure does."""
            del kwargs
            raise RuntimeError("tmux exited")

    patches: list[dict[str, Any]] = []
    posts: list[tuple[str, dict[str, Any]]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patches.append(json.loads(request.content))
        if request.method == "POST" and request.url.path.endswith("/events"):
            posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"model_override": "gpt-5.4", "labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    async def _resolve() -> None:
        return None

    with pytest.raises(RuntimeError, match="tmux exited"):
        await _auto_create_claude_terminal(
            "3c4d5e6f7a8b49c0d1e2f3a4b5c6d7e8",
            _FailingResourceRegistry(),
            lambda _sid, _evt: None,
            server_client=fake_client,
            resolve_launch_config=_resolve,
        )
    assert [body for body in patches if "model_override" in body] == []
    assert _posted_notices(posts, "claude_native_model_unavailable") == []

    await fake_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", ["serves_pick", "lacks_pick", "fails"])
async def test_auto_create_claude_terminal_refreshes_a_stale_catalog_before_resetting_the_pick(
    refresh: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A pick the stale catalog does not serve is re-checked against a fresh probe.

    The stored rows may predate a provider change, so resetting the pick on
    them alone could discard a model the provider serves today. The launch
    awaits the re-probe: a fresh row serving the pick keeps it, only a fresh
    catalog that still lacks it resets the pick, and a failed probe launches
    on the default while keeping the pick for the next relaunch.
    """
    import os
    import time

    from omnigent.harnesses.claude_native.main import claude_catalog_fingerprint
    from omnigent.models import model_catalog_store
    from tests.runner.conftest import (
        REAL_CLAUDE_LAUNCH_CATALOG,
        REAL_CLAUDE_REPROBED_LAUNCH_CATALOG,
    )

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog", REAL_CLAUDE_LAUNCH_CATALOG
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_reprobed_launch_catalog",
        REAL_CLAUDE_REPROBED_LAUNCH_CATALOG,
    )
    stale_rows = [
        {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
        {
            "id": "claude-opus-4-8[1m]",
            "model": "claude-opus-4-8[1m]",
            "displayName": "Opus 4.8 (1M context)",
            "isDefault": True,
        },
    ]
    refreshed_rows = list(stale_rows)
    if refresh == "serves_pick":
        refreshed_rows.append({"id": "haiku", "model": "claude-haiku-4-5-20251001"})
    probes: list[int] = []

    async def _probe(config: object) -> list[dict[str, object]]:
        del config
        probes.append(1)
        if refresh == "fails":
            raise OSError("provider unreachable")
        return refreshed_rows

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.claude_model_catalog", _probe)
    fingerprint = claude_catalog_fingerprint(None)
    model_catalog_store.write_catalog("claude-native", fingerprint, stale_rows)
    path = model_catalog_store.catalog_path("claude-native", fingerprint)
    old = time.time() - (model_catalog_store.CATALOG_STALE_AFTER_S + 60)
    os.utime(path, (old, old))

    captured: dict[str, Any] = {}

    patches: list[dict[str, Any]] = []
    posts: list[tuple[str, dict[str, Any]]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patches.append(json.loads(request.content))
        if request.method == "POST" and request.url.path.endswith("/events"):
            posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"model_override": "claude-haiku-4-5", "labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    async def _resolve() -> None:
        return None

    await _auto_create_claude_terminal(
        "2b3c4d5e6f7a48b9c0d1e2f3a4b5c6d7",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=fake_client,
        resolve_launch_config=_resolve,
    )
    args = captured["spec"].args
    assert probes == [1], "the launch must await exactly one re-probe"
    pick_resets = [body for body in patches if "model_override" in body]
    notices = _posted_notices(posts, "claude_native_model_unavailable")
    if refresh == "serves_pick":
        assert model_catalog_store.read_catalog("claude-native", fingerprint) == refreshed_rows
        assert args[args.index("--model") + 1] == "claude-haiku-4-5"
        assert pick_resets == []
        assert notices == []
    elif refresh == "lacks_pick":
        assert model_catalog_store.read_catalog("claude-native", fingerprint) == refreshed_rows
        assert args[args.index("--model") + 1] == "claude-opus-4-8[1m]"
        assert pick_resets == [{"model_override": "default"}]
        assert notices == [
            _info_notice(
                "claude_native_model_unavailable",
                "claude-haiku-4-5 isn't served by this provider; using claude-opus-4-8[1m].",
            )
        ]
    else:
        # No fresh rows: the stale entry stays, the Default launch of a stale
        # catalog goes bare, and the pick survives for the next relaunch.
        assert model_catalog_store.read_catalog("claude-native", fingerprint) == stale_rows
        assert "--model" not in args
        assert pick_resets == []
        assert notices == [
            _info_notice(
                "claude_native_model_unavailable",
                "claude-haiku-4-5 isn't served by this provider; using the provider default.",
            )
        ]

    await fake_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pin", "custom_option", "expected_launch"),
    [
        ("system.ai.claude-opus-4-8[1m]", None, "claude-opus-4-8[1m]"),
        ("sonnet_5", "system.ai.claude-sonnet-5", "claude-sonnet-5[1m]"),
    ],
    ids=["gateway-namespace-pin", "custom-slot-pin"],
)
async def test_auto_create_claude_terminal_launch_gate_folds_a_gateway_namespace_pin(
    pin: str,
    custom_option: str | None,
    expected_launch: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A pin spelling a served model in the gateway namespace still launches.

    A deployed agent-spec pin or an orchestrator pick persists the catalog
    spelling (``system.ai.claude-opus-4-8[1m]``) while the launch catalog
    lists the same model bare (``claude-opus-4-8[1m]``). The gate must fold
    the mechanical prefix away and launch on the catalog's own spelling
    rather than refuse — the refusal bricks every session of that agent.
    The custom picker slot (``sonnet_5``) only reaches the gateway spelling
    through its resolved provider option, so the fold must consult the
    resolved spelling too, and the pick must survive the launch un-reset.
    """
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    catalog = [
        {"id": "opus[1m]", "model": "claude-opus-4-8[1m]", "displayName": "Opus 4.8 (1M)"},
        {"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5", "isDefault": True},
    ]

    async def _catalog(config: object, *, include_efforts: bool = True) -> list[dict[str, object]]:
        del config, include_efforts
        return catalog

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.claude_launch_catalog", _catalog)

    captured: dict[str, Any] = {}

    patches: list[dict[str, Any]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patches.append(json.loads(request.content))
        return httpx.Response(200, json={"model_override": pin, "labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )
    env = {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"}
    if custom_option is not None:
        env["ANTHROPIC_CUSTOM_MODEL_OPTION"] = custom_option
    config = ClaudeNativeUcodeConfig(
        env=env,
        api_key_helper="printf %s sk-gateway",
        model="claude-sonnet-5",
    )

    async def _resolve() -> ClaudeNativeUcodeConfig | None:
        return config

    await _auto_create_claude_terminal(
        "1a2b3c4d5e6f47899a0b1c2d3e4f5061",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=fake_client,
        resolve_launch_config=_resolve,
    )
    args = captured["spec"].args
    assert args[args.index("--model") + 1] == expected_launch, (
        "the gate must launch the catalog's own spelling of the pinned model"
    )
    assert [body for body in patches if "model_override" in body] == [], (
        "a foldable pin must survive the launch un-reset"
    )
    await fake_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pick", "expected_model", "reset_pick"),
    [
        ("claude-opus-4-8", "system.ai.claude-opus-5-5[1m]", True),
        ("claude-sonnet-5-5[1m]", "system.ai.claude-sonnet-5-5[1m]", False),
        ("system.ai.claude-sonnet-5-5[1m]", "system.ai.claude-sonnet-5-5[1m]", False),
    ],
)
async def test_auto_create_claude_terminal_validates_managed_gateway_pick(
    pick: str,
    expected_model: str,
    reset_pick: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder", _no_op_forwarder
    )
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"}})
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._CLAUDE_CODE_MANAGED_SETTINGS_PATHS",
        (managed_settings,),
    )
    catalog = [
        {"id": "opus", "model": "system.ai.claude-opus-5-5[1m]", "isDefault": True},
        {"id": "sonnet", "model": "system.ai.claude-sonnet-5-5[1m]"},
    ]

    async def _catalog(config: object, *, include_efforts: bool = True) -> list[dict[str, object]]:
        assert config is None
        del include_efforts
        return catalog

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.claude_launch_catalog", _catalog)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog_is_stale",
        lambda config: False,
    )
    captured: dict[str, Any] = {}
    patches: list[dict[str, Any]] = []
    posts: list[tuple[str, dict[str, Any]]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patches.append(json.loads(request.content))
        if request.method == "POST" and request.url.path.endswith("/events"):
            posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"model_override": pick, "labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server", transport=httpx.MockTransport(_handle_request)
    )

    async def _resolve() -> None:
        return None

    await _auto_create_claude_terminal(
        "1a2b3c4d5e6f47899a0b1c2d3e4f5061",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=fake_client,
        resolve_launch_config=_resolve,
    )
    args = captured["spec"].args
    assert args[args.index("--model") + 1] == expected_model
    assert [body for body in patches if "model_override" in body] == (
        [{"model_override": "default"}] if reset_pick else []
    )
    assert _posted_notices(posts, "claude_native_model_unavailable") == (
        [
            _info_notice(
                "claude_native_model_unavailable",
                f"{pick} isn't served by this provider; using {expected_model}.",
            )
        ]
        if reset_pick
        else []
    )
    await fake_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("freshness", ["fresh", "stale"])
async def test_auto_create_claude_terminal_default_pin_requires_a_fresh_catalog(
    freshness: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A Default launch pins the stored default only while the entry is fresh.

    The store never forgets an entry, so its ``isDefault`` row can outlive
    the model it names (a retirement or an entitlement change); pinning it
    as ``--model`` then hard-fails every Default launch on the host. A
    stale entry defers to the CLI's own default — no ``--model`` at all —
    while the store re-probes in the background.
    """
    import os
    import time

    from omnigent.harnesses.claude_native.main import claude_catalog_fingerprint
    from omnigent.models import model_catalog_store
    from tests.runner.conftest import REAL_CLAUDE_LAUNCH_CATALOG

    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    # The real store-backed resolver, against the conftest-isolated store
    # dir; the background re-probe is stubbed so no real CLI ever runs.
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog", REAL_CLAUDE_LAUNCH_CATALOG
    )
    refreshed = [{"id": "sonnet", "model": "claude-sonnet-5", "isDefault": True}]

    async def _fake_probe_catalog(config: object) -> list[dict[str, object]]:
        del config
        return refreshed

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_model_catalog", _fake_probe_catalog
    )
    fingerprint = claude_catalog_fingerprint(None)
    model_catalog_store.write_catalog(
        "claude-native",
        fingerprint,
        [
            {"id": "opus", "model": "claude-opus-5", "displayName": "Opus 5"},
            {
                "id": "claude-3-5-sonnet-20241022",
                "model": "claude-3-5-sonnet-20241022",
                "displayName": "Claude 3.5 Sonnet",
                "isDefault": True,
            },
        ],
    )
    if freshness == "stale":
        path = model_catalog_store.catalog_path("claude-native", fingerprint)
        old = time.time() - (model_catalog_store.CATALOG_STALE_AFTER_S + 60)
        os.utime(path, (old, old))

    captured: dict[str, Any] = {}

    posts: list[tuple[str, dict[str, Any]]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/events"):
            posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"labels": {}})

    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(_handle_request),
    )

    async def _resolve() -> None:
        return None

    await _auto_create_claude_terminal(
        "9b1d2c3e4f5a6b7c8d9e0f1a2b3c4d5e",
        _RecordingClaudeRegistry(captured),
        lambda _sid, _evt: None,
        server_client=fake_client,
        resolve_launch_config=_resolve,
    )
    args = captured["spec"].args
    if freshness == "fresh":
        assert args[args.index("--model") + 1] == "claude-3-5-sonnet-20241022"
    else:
        assert "--model" not in args, f"a stale default was still pinned: {args}"
        task = model_catalog_store._inflight.get(("claude-native", fingerprint))
        if task is not None:
            await task
        # The background re-probe healed the store for the next launch.
        assert model_catalog_store.read_catalog("claude-native", fingerprint) == refreshed
    assert _posted_notices(posts, "claude_native_model_unavailable") == [], (
        "a Default launch names no model, so nothing was swapped"
    )

    await fake_client.aclose()


class _OpenCodeStartSentinel(Exception):
    """Raised by the fake server so the launch stops right after the config write."""


async def _run_opencode_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent_spec: AgentSpec,
    global_instructions: str | None,
    on_start: Callable[[Any], Awaitable[None]] | None = None,
) -> tuple[Path, Path]:
    """Drive ``_launch_opencode`` up to the server start.

    Stops at the fake server's ``start()`` and returns ``(bridge_dir,
    config_path)`` so callers can inspect the synthesized ``opencode.json``.
    """
    from uuid import uuid4

    from omnigent.harnesses.opencode_native import app_server as opencode_app_server
    from omnigent.harnesses.opencode_native import bridge as opencode_bridge
    from omnigent.harnesses.opencode_native import provider as opencode_provider
    from omnigent.runner.native import orchestration as orchestration_mod

    monkeypatch.setattr(opencode_bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    monkeypatch.setattr(opencode_bridge, "seed_opencode_auth", lambda *a, **k: None)
    monkeypatch.setattr(opencode_provider, "resolve_bound_opencode_gateway", lambda *a, **k: None)
    monkeypatch.setattr(opencode_provider, "resolve_databricks_gateway", lambda *a, **k: None)
    monkeypatch.setattr(opencode_provider, "managed_connect_opencode_config", lambda *a, **k: None)
    monkeypatch.setattr(
        opencode_provider,
        "maybe_merge_user_provider_config",
        lambda config, *, include_user_mcp_servers=True: config,
    )
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)

    async def _fake_launch_config(*, session_id: str, server_client: Any) -> Any:
        return _OpenCodeNativeLaunchConfig(
            workspace=tmp_path / "ws",
            policy_server_url="http://127.0.0.1:1",
            terminal_launch_args=None,
            model_override=None,
            external_session_id=None,
        )

    monkeypatch.setattr(orchestration_mod, "_opencode_native_launch_config", _fake_launch_config)

    class _FakeServer:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs
            self.resident_incarnation_id = uuid4().hex
            self.process_exit_confirmed = False
            self.exit_confirmed = False

        async def start(self) -> None:
            if on_start is not None:
                await on_start(self)
            raise _OpenCodeStartSentinel

    monkeypatch.setattr(opencode_app_server, "OpenCodeNativeServer", _FakeServer)

    session_id = "opencode-launch-session"
    with pytest.raises(_OpenCodeStartSentinel):
        await _launch_opencode(
            NativeLaunchContext(
                session_id=session_id,
                resource_registry=SessionResourceRegistry(),
                publish_event=lambda *_: None,
                agent_spec=agent_spec,
                global_instructions=global_instructions,
            )
        )
    bridge_dir = opencode_bridge.bridge_dir_for_bridge_id(session_id)
    config_path = (
        opencode_bridge.xdg_config_home_for_bridge_dir(bridge_dir) / "opencode" / "opencode.json"
    )
    return bridge_dir, config_path


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["sentinel", "spawn-error", "cancel", "collision", "alias"])
async def test_native_inventory_keeps_opencode_start_and_unknown_unwind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from omnigent.runner.native import orchestration
    from tests.runner.native_helpers import _harness_spec

    monkeypatch.setattr(orchestration, "_AUTO_CODEX_APP_SERVERS", {})
    monkeypatch.setattr(orchestration, "_AUTO_OPENCODE_SERVERS", {})
    entered, release = asyncio.Event(), asyncio.Event()
    backends = []

    async def on_start(backend):
        backends.append(backend)
        if outcome in {"alias", "collision"}:
            orchestration._AUTO_OPENCODE_SERVERS["known-association"] = (
                backend
                if outcome == "alias"
                else SimpleNamespace(
                    resident_incarnation_id=backend.resident_incarnation_id,
                    exit_confirmed=False,
                    process_exit_confirmed=False,
                )
            )
        entered.set()
        await release.wait()
        if outcome == "spawn-error":
            backend.resident_incarnation_id = "b" * 32
            raise RuntimeError("backend spawn failed")

    launch = asyncio.create_task(
        _run_opencode_launch(
            tmp_path,
            monkeypatch,
            agent_spec=_harness_spec("opencode-native"),
            global_instructions=None,
            on_start=on_start,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        snapshot = orchestration.native_backend_resident_inventory()
        if outcome == "collision":
            assert snapshot.owners == () and not snapshot.exit_coverage_complete
        else:
            (owner,) = snapshot.owners
            assert owner.incarnation_id == backends[0].resident_incarnation_id
            assert owner.harness == "opencode-native"
            assert owner.session_ids == (
                ("known-association", "opencode-launch-session")
                if outcome == "alias"
                else ("opencode-launch-session",)
            )
            assert owner.registered is (outcome == "alias")
            assert not owner.closing and not owner.exit_confirmed
            assert not owner.process_exit_confirmed and not owner.aliases_complete
            assert orchestration.native_backend_resident_inventory() == snapshot
        app = create_runner_app(server_client=NullServerClient(), auth_token="inventory-auth")
        async with _runner_client(app) as client:
            route = "/v1/startup/owner-inventory?read_id=starting"
            assert (await client.get(route)).status_code == 401
            response = await client.get(route, headers={"Authorization": "Bearer inventory-auth"})
            assert response.status_code == 200
            body = response.json()
            assert body["read_id"] == "starting"
            assert body["executor_contexts_complete"] is False
            assert body["external_owners_complete"] is False
            native = body["native_backends"]
            assert native["aliases_complete"] is False
            if outcome == "collision":
                assert native["owners"] == [] and native["exit_coverage_complete"] is False
            else:
                (observed,) = native["owners"]
                assert observed["incarnation_id"] == backends[0].resident_incarnation_id
                assert observed["registered"] is (outcome == "alias")
                assert observed["closing"] is observed["exit_confirmed"] is False
        if outcome == "cancel":
            launch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await launch
        else:
            release.set()
            if outcome == "spawn-error":
                with pytest.raises(RuntimeError, match="backend spawn failed"):
                    await launch
            else:
                await launch
        assert not orchestration._STARTING_NATIVE_BACKENDS
        assert not orchestration.native_backend_resident_inventory().exit_coverage_complete
        orchestration._AUTO_OPENCODE_SERVERS.clear()
        final = orchestration.native_backend_resident_inventory()
        (retired,) = final.owners
        assert retired.incarnation_id == backends[0].resident_incarnation_id
        assert retired.session_ids == (
            ("known-association", "opencode-launch-session")
            if outcome == "alias"
            else ("opencode-launch-session",)
        )
        assert retired.closing and not retired.registered and not retired.exit_confirmed
        assert not final.exit_coverage_complete
    finally:
        release.set()
        if not launch.done():
            launch.cancel()
        await asyncio.gather(launch, return_exceptions=True)


@pytest.mark.asyncio
async def test_launch_opencode_registers_session_instructions_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The launch registers the composed session text as a config instructions file."""
    agent_spec = AgentSpec(
        spec_version=1,
        name="opencode-agent",
        instructions="Be a concise, careful coding assistant.",
        executor=ExecutorSpec(type="omnigent", config={"harness": "opencode-native"}),
    )

    bridge_dir, config_path = await _run_opencode_launch(
        tmp_path, monkeypatch, agent_spec=agent_spec, global_instructions="G"
    )

    config = json.loads(config_path.read_text(encoding="utf-8"))
    instructions_file = bridge_dir / "xdg-config" / "opencode" / "AGENTS.md"
    assert config["instructions"] == [str(instructions_file)]
    assert instructions_file.read_text(encoding="utf-8") == (
        "Be a concise, careful coding assistant.\n\n"
        + EMBEDDED_BROWSER_PRIORITY_INSTRUCTION
        + f"\n\n{WORKSPACE_IMAGE_INSTRUCTION}\n\nG\n"
    )


@pytest.mark.asyncio
async def test_launch_opencode_overwrites_stale_instructions_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Framework-only text is written even with no author/global text, overwriting stale."""
    from omnigent.harnesses.opencode_native import bridge as opencode_bridge

    monkeypatch.setattr(opencode_bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    stale_bridge_dir = opencode_bridge.bridge_dir_for_bridge_id("opencode-launch-session")
    stale_bridge_dir.mkdir(parents=True, exist_ok=True)
    stale_file = stale_bridge_dir / "xdg-config" / "opencode" / "AGENTS.md"
    stale_file.parent.mkdir(parents=True, exist_ok=True)
    stale_file.write_text("stale text from an earlier launch", encoding="utf-8")

    agent_spec = AgentSpec(
        spec_version=1,
        name="opencode-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "opencode-native"}),
    )

    bridge_dir, config_path = await _run_opencode_launch(
        tmp_path, monkeypatch, agent_spec=agent_spec, global_instructions=None
    )

    config = json.loads(config_path.read_text(encoding="utf-8"))
    instructions_file = bridge_dir / "xdg-config" / "opencode" / "AGENTS.md"
    assert config["instructions"] == [str(instructions_file)]
    assert instructions_file.read_text(encoding="utf-8") == (
        f"{EMBEDDED_BROWSER_PRIORITY_INSTRUCTION}\n\n{WORKSPACE_IMAGE_INSTRUCTION}\n"
    )


def test_build_pi_native_args_adds_and_merges_tool_search(tmp_path: Path) -> None:
    """``tool_search=True`` adds ``--tools +tool_search`` or merges into user ``--tools``."""
    from omnigent.runner.native.orchestration import _build_pi_native_args

    ext = tmp_path / "ext.js"
    sdir = tmp_path / "sessions"
    ws = tmp_path / "workspace"
    adir = tmp_path / "agent"

    default_args = _build_pi_native_args(
        terminal_launch_args=None,
        extension_path=ext,
        session_dir=sdir,
        external_session_id=None,
        tool_search=True,
        workspace=ws,
        agent_dir=adir,
    )
    assert default_args[default_args.index("--tools") + 1] == "+tool_search"

    legacy_args = _build_pi_native_args(
        terminal_launch_args=None,
        extension_path=ext,
        session_dir=sdir,
        external_session_id=None,
        tool_search=False,
        workspace=ws,
        agent_dir=adir,
    )
    assert "--tools" not in legacy_args

    merged_modifiers = _build_pi_native_args(
        terminal_launch_args=["--tools", "+read,-bash"],
        extension_path=ext,
        session_dir=sdir,
        external_session_id=None,
        tool_search=True,
        workspace=ws,
        agent_dir=adir,
    )
    assert merged_modifiers.count("--tools") == 1
    assert merged_modifiers[merged_modifiers.index("--tools") + 1] == "+read,-bash,+tool_search"

    merged_allowlist = _build_pi_native_args(
        terminal_launch_args=["-t", "read,grep"],
        extension_path=ext,
        session_dir=sdir,
        external_session_id=None,
        tool_search=True,
        workspace=ws,
        agent_dir=adir,
    )
    assert "--tools" not in merged_allowlist
    assert merged_allowlist[merged_allowlist.index("-t") + 1] == "read,grep,tool_search"

    explicit_no_tools = _build_pi_native_args(
        terminal_launch_args=["--no-tools"],
        extension_path=ext,
        session_dir=sdir,
        external_session_id=None,
        tool_search=True,
        workspace=ws,
        agent_dir=adir,
    )
    assert "--tools" not in explicit_no_tools
    assert "--no-tools" in explicit_no_tools

    no_ext_args = _build_pi_native_args(
        terminal_launch_args=["--no-extensions"],
        extension_path=ext,
        session_dir=sdir,
        external_session_id=None,
        tool_search=True,
        workspace=ws,
        agent_dir=adir,
    )
    ext_values = [
        no_ext_args[i + 1] for i, flag in enumerate(no_ext_args[:-1]) if flag == "--extension"
    ]
    assert ext_values == ["builtin:tool-search", str(ext)]

    # M1: explicit `-e builtin:tool-search` with `-ne` stays before extension without duplicates.
    explicit_builtin_args = _build_pi_native_args(
        terminal_launch_args=["-ne", "-e", "builtin:tool-search", "-e", "builtin:tool-search"],
        extension_path=ext,
        session_dir=sdir,
        external_session_id=None,
        tool_search=True,
        workspace=ws,
        agent_dir=adir,
    )
    explicit_ext_vals = [
        explicit_builtin_args[i + 1]
        for i, flag in enumerate(explicit_builtin_args[:-1])
        if flag in ("--extension", "-e")
    ]
    assert explicit_ext_vals == ["builtin:tool-search", str(ext)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("probed_version", "tool_search_available", "terminal_launch_args", "expect_deferred"),
    [
        ((1, 7, 0), True, None, True),
        ((0, 84, 2), True, None, False),
        ((0, 99, 9), True, None, False),
        (None, True, None, False),
        ((1, 7, 0), False, None, False),
        ((1, 7, 0), True, ["--tools", "+read,-tool_search"], False),
        ((1, 7, 0), True, ["--no-tools"], False),
        ((1, 7, 0), True, ["--exclude-tools", "tool_search"], False),
        ((1, 7, 0), True, ["--tools=read"], False),
        ((1, 7, 0), True, ["-xt=tool_search"], False),
        ((1, 7, 0), True, ["--extension=custom.js"], False),
        ((1, 7, 0), True, ["--tools", "read", "-t", "grep"], False),
    ],
)
async def test_auto_create_pi_terminal_deferred_exposure_version_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probed_version: tuple[int, int, int] | None,
    tool_search_available: bool,
    terminal_launch_args: list[str] | None,
    expect_deferred: bool,
) -> None:
    """Deferred loading requires verified non-prerelease Pi >= 1.0 and search enabled."""
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.main as pi_native

    captured = _pi_launch_test_stubs(tmp_path, monkeypatch, probed_version)
    monkeypatch.setattr(pi_native, "pi_supports_tool_search", lambda _exe: tool_search_available)
    if terminal_launch_args is not None:

        async def _launch_with_args(**_kwargs: Any) -> _PiNativeLaunchConfig:
            return _PiNativeLaunchConfig(
                workspace=tmp_path,
                server_url="http://127.0.0.1:8000",
                terminal_launch_args=list(terminal_launch_args),
                external_session_id=None,
            )

        monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _launch_with_args)
    seed_pi_permission_state(tmp_path, _PI_SESSION_ID, "full")

    await _auto_create_pi_terminal(
        _PI_SESSION_ID,
        captured["registry"],  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    spec = captured["spec"]
    config = json.loads(
        Path(spec.env[pi_native_bridge.PI_NATIVE_CONFIG_ENV_VAR]).read_text(encoding="utf-8")
    )
    bridge_dir = Path(spec.env["OMNIGENT_PI_NATIVE_BRIDGE_DIR"])
    if expect_deferred:
        assert config.get("deferNonCoreTools") is True
        assert "tool_search" in config["planVisibleTools"]
        assert spec.args[spec.args.index("--tools") + 1] == "+tool_search"
        ext_vals = [
            spec.args[i + 1]
            for i, token in enumerate(spec.args[:-1])
            if token in ("--extension", "-e")
        ]
        assert ext_vals[0] == "builtin:tool-search"
        assert ext_vals[-1].endswith("omnigent_pi_native_extension.js")
        assert (
            pi_native_bridge.pi_builtin_tool_search_expected(
                bridge_dir, session_id=_PI_SESSION_ID, harness="pi-native"
            )
            is True
        )
    else:
        assert "deferNonCoreTools" not in config
        assert "coreTools" not in config
        assert "tool_search" not in config["planVisibleTools"]
        assert pi_native_bridge.pi_builtin_tool_search_expected(bridge_dir) is False
        if terminal_launch_args is None:
            assert "--tools" not in spec.args
        else:
            assert "+tool_search" not in spec.args
            assert "builtin:tool-search" not in spec.args


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_prerelease_and_extension_order_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H1/M1: prerelease 1.0.0-rc.1 stays eager and -e builtin:tool-search precedes guard."""
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.main as pi_native

    rc_version = pi_native._PiVersionTuple((1, 0, 0), prerelease="rc.1")
    captured_rc = _pi_launch_test_stubs(tmp_path / "rc", monkeypatch, rc_version)
    monkeypatch.setattr(pi_native, "pi_supports_tool_search", lambda _exe: True)
    seed_pi_permission_state(tmp_path / "rc", _PI_SESSION_ID, "full")
    await _auto_create_pi_terminal(
        _PI_SESSION_ID,
        captured_rc["registry"],  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    rc_spec = captured_rc["spec"]
    rc_cfg = json.loads(
        Path(rc_spec.env[pi_native_bridge.PI_NATIVE_CONFIG_ENV_VAR]).read_text(encoding="utf-8")
    )
    assert "deferNonCoreTools" not in rc_cfg
    assert "--tools" not in rc_spec.args
    assert (
        pi_native_bridge.pi_builtin_tool_search_expected(
            Path(rc_spec.env["OMNIGENT_PI_NATIVE_BRIDGE_DIR"])
        )
        is False
    )

    # M1: explicit `-e builtin:tool-search` with `--no-extensions` places builtin before guard.
    m1_dir = tmp_path / "m1"
    captured_m1 = _pi_launch_test_stubs(m1_dir, monkeypatch, (1, 7, 0))
    monkeypatch.setattr(pi_native, "pi_supports_tool_search", lambda _exe: True)

    async def _launch_m1(**_kwargs: Any) -> _PiNativeLaunchConfig:
        return _PiNativeLaunchConfig(
            workspace=m1_dir,
            server_url="http://127.0.0.1:8000",
            terminal_launch_args=["--no-extensions", "-e", "builtin:tool-search"],
            external_session_id=None,
        )

    monkeypatch.setattr("omnigent.runner.app._pi_native_launch_config", _launch_m1)
    seed_pi_permission_state(m1_dir, _PI_SESSION_ID, "full")
    await _auto_create_pi_terminal(
        _PI_SESSION_ID,
        captured_m1["registry"],  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    m1_args = captured_m1["spec"].args
    ext_values = [
        m1_args[i + 1] for i, token in enumerate(m1_args[:-1]) if token in ("--extension", "-e")
    ]
    assert ext_values[0] == "builtin:tool-search"
    assert ext_values.count("builtin:tool-search") == 1
    assert ext_values[-1].endswith("omnigent_pi_native_extension.js")


@pytest.mark.asyncio
async def test_auto_create_pi_terminal_clears_prior_tool_search_allowance_at_launch_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H3: launch start clears stale allow_builtin_tool_search before probe/config steps."""
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    import omnigent.harnesses.pi_native.main as pi_native

    captured = _pi_launch_test_stubs(tmp_path, monkeypatch, (1, 7, 0))
    monkeypatch.setattr(pi_native, "pi_supports_tool_search", lambda _exe: True)
    bridge_dir = pi_native_bridge.bridge_dir_for_session_id(_PI_SESSION_ID)
    pi_native_bridge.write_extension_files(
        bridge_dir,
        session_id=_PI_SESSION_ID,
        server_url="http://127.0.0.1:8000",
        conversation_url=f"http://127.0.0.1:8000/c/{_PI_SESSION_ID}",
        tools=[
            {"name": "sys_read_inbox", "description": "Read", "parameters": {"type": "object"}},
            {"name": "sys_host_load", "description": "Load", "parameters": {"type": "object"}},
        ],
        deferred_exposure=True,
    )
    assert pi_native_bridge.pi_builtin_tool_search_expected(bridge_dir) is True
    seed_pi_permission_state(tmp_path, _PI_SESSION_ID, "plan")

    def _abort_during_probe(_exe: str) -> bool:
        assert pi_native_bridge.pi_builtin_tool_search_expected(bridge_dir) is False
        raise RuntimeError("simulated probe failure")

    monkeypatch.setattr(pi_native, "pi_supports_tool_search", _abort_during_probe)
    with pytest.raises(RuntimeError, match="simulated probe failure"):
        await _auto_create_pi_terminal(
            _PI_SESSION_ID,
            captured["registry"],  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )
    assert pi_native_bridge.pi_builtin_tool_search_expected(bridge_dir) is False
