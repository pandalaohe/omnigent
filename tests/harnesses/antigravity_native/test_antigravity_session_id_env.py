"""The native Antigravity terminal tells agy's shells which Omnigent session it is.

``agy`` mints its own conversation UUID and rotates it on ``/clear``, so a shell
keyed on the vendor conversation id loses the session the moment agy moves on.
``OMNIGENT_SESSION_ID`` carries the Omnigent conversation id, which the terminal
spec already knows at launch and which agy's rotation does not touch.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.runner.resource_registry import SessionResourceRegistry


def _terminal_spec(registry: Mock) -> object:
    """The one terminal spec a mocked registry was asked to launch."""
    kwargs = registry.launch_required_terminal.await_args.kwargs
    return kwargs["spec"]


async def test_the_runner_owned_agy_terminal_carries_the_omnigent_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The env the agy process starts with names this Omnigent session."""
    from omnigent.harnesses.antigravity_native import bridge
    from omnigent.runner.native.orchestration import _auto_create_antigravity_terminal

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.launch.build_agy_launch",
        lambda **_kwargs: Mock(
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
            session_id="conv_agy_session",
            name="agy:main",
            metadata={"terminal_name": "agy", "session_key": "main", "running": True},
        )
    )
    registry.client_surface_env = Mock(return_value={})
    snapshot = {
        "workspace": str(workspace),
        "labels": {"omnigent.antigravity_native.permission_tier": "auto"},
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=snapshot)),
        base_url="http://server",
    ) as client:
        await _auto_create_antigravity_terminal(
            "conv_agy_session",
            registry,
            lambda *_: None,
            server_client=client,
            ensure_comment_relay=AsyncMock(return_value=None),
        )

    spec = _terminal_spec(registry)
    assert spec.env["OMNIGENT_SESSION_ID"] == "conv_agy_session"


async def test_the_cli_launched_agy_terminal_carries_the_omnigent_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI fallback launch ends up in the same EnvSpec the runner path uses."""
    from omnigent.harnesses.antigravity_native import bridge
    from omnigent.harnesses.antigravity_native import main as _mod
    from omnigent.harnesses.antigravity_native.launch import AgyLaunchCommand

    real_home = tmp_path / "home"
    (real_home / ".gemini").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(
        _mod,
        "build_agy_launch",
        lambda **_kwargs: AgyLaunchCommand(["agy"], {}, subscription_model=None),
    )
    posted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/resources/terminals"):
            posted.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "terminal_antigravity_main", "metadata": {}})
        return httpx.Response(200, json={})

    snapshot = {
        "workspace": str(tmp_path),
        "labels": {"omnigent.antigravity_native.permission_tier": "auto"},
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: (
                handler(request)
                if request.method == "POST"
                else httpx.Response(200, json=snapshot)
            )
        ),
        base_url="http://server",
    ) as client:
        await _mod._launch_and_record(
            client,
            session_id="conv_cli_agy_session",
            bridge_id="bridge_cli",
            conversation_id="agy_conv_placeholder",
            resume=False,
            antigravity_args=(),
            command="agy",
            model=None,
            startup_progress=None,
        )

    (body,) = posted
    spec = body["spec"]
    assert spec["env"]["OMNIGENT_SESSION_ID"] == "conv_cli_agy_session"
