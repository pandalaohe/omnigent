"""Tests for host-configured runner environment overrides and launch contracts."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from omnigent.host.connect import _build_runner_env
from omnigent.host.harness_startup import describe_harness_startup
from omnigent.host.runner_env import apply_runner_env, load_runner_env_config, prepend_path_entries
from omnigent.inner import _proc
from omnigent.inner.agent_env import clean_agent_env
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import build_helper_env
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.runner.background_titles.service import BackgroundTitleContext
from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR


def _write_config(path: Path, body: object) -> Path:
    path.write_text(yaml.safe_dump(body), encoding="utf-8")
    return path


def test_prepend_path_entries_deduplicates_and_moves_to_front() -> None:
    assert (
        prepend_path_entries(
            "/usr/local/bin:/opt/tools/shims:/usr/bin",
            ["/opt/tools/shims", "/opt/extra/bin", "/opt/tools/shims"],
            path_sep=":",
            case_insensitive=False,
        )
        == "/opt/tools/shims:/opt/extra/bin:/usr/local/bin:/usr/bin"
    )
    assert (
        prepend_path_entries(
            r"C:\Windows\System32;C:\Opt\Shims",
            [r"c:\opt\shims", r"C:\Opt\Extra"],
            path_sep=";",
            case_insensitive=True,
        )
        == r"c:\opt\shims;C:\Opt\Extra;C:\Windows\System32"
    )


def test_apply_runner_env_expands_tilde_and_updates_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    shim_dir = str(fake_home / "tools" / "shims")
    config = _write_config(
        tmp_path / "config.yaml",
        {
            "host": {
                "runner_env": {
                    "path_prepend": ["~/tools/shims"],
                    "env": {"TOOL_GATE": shim_dir},
                }
            }
        },
    )
    env = {"PATH": "/usr/bin:/bin", "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "EXISTING_VAR"}

    apply_runner_env(env, config)

    assert env["TOOL_GATE"] == shim_dir
    assert env["PATH"] == f"{shim_dir}{os.pathsep}/usr/bin:/bin"
    assert env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] == "EXISTING_VAR,TOOL_GATE"


def test_load_runner_env_config_ignores_malformed_or_reserved_entries(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(": [unclosed", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert load_runner_env_config(bad_yaml) == load_runner_env_config(
            tmp_path / "missing.yaml"
        )

    config = _write_config(
        tmp_path / "config.yaml",
        {
            "host": {
                "runner_env": {
                    "path_prepend": ["", f"/opt/a{os.pathsep}/opt/b", "/opt/valid"],
                    "env": {
                        "PATH": "/opt/bad",
                        "RUNNER_ID": "spoof",
                        "OMNIGENT_RUNNER_FOO": "spoof",
                        "OMNIGENT_HOST_BAR": "spoof",
                        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "spoof",
                        "123BAD": "x",
                        "GOOD_VAR": "ok",
                        "BAD_NEWLINE": "a\nb",
                    },
                }
            }
        },
    )
    loaded = load_runner_env_config(config)
    assert loaded.path_prepend == ("/opt/valid",)
    assert loaded.env == (("GOOD_VAR", "ok"),)


def test_build_runner_env_applies_to_sessions_skips_host_terminals_and_reloads(
    tmp_path: Path,
) -> None:
    config = _write_config(
        tmp_path / "config.yaml",
        {
            "host": {
                "runner_env": {
                    "path_prepend": ["/opt/tools/shims"],
                    "env": {"TOOL_GATE": "/opt/tools/shims"},
                }
            }
        },
    )
    base = {"PATH": "/usr/bin:/bin", "HOME": "/opt/work"}

    session_env = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_1",
        binding_token="tok",
        workspace="/opt/work/repo",
        parent_pid=10,
        config_path=config,
    )
    assert session_env["TOOL_GATE"] == "/opt/tools/shims"
    assert session_env["PATH"] == f"/opt/tools/shims{os.pathsep}/usr/bin:/bin"
    assert "TOOL_GATE" in session_env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(",")

    # Downstream agent and sandboxed helper environments keep both values.
    agent_env = clean_agent_env(source=session_env)
    assert agent_env["TOOL_GATE"] == "/opt/tools/shims"
    assert agent_env["PATH"] == f"/opt/tools/shims{os.pathsep}/usr/bin:/bin"

    helper_env = build_helper_env(
        session_env,
        SandboxPolicy(
            backend_type="none",
            active=True,
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=True,
        ),
    )
    assert helper_env["TOOL_GATE"] == "/opt/tools/shims"
    assert helper_env["PATH"] == f"/opt/tools/shims{os.pathsep}/usr/bin:/bin"

    host_term_env = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_2",
        binding_token="tok",
        workspace="/opt/work/repo",
        parent_pid=10,
        purpose="host_terminals",
        config_path=config,
    )
    assert "TOOL_GATE" not in host_term_env
    assert host_term_env["PATH"] == "/usr/bin:/bin"

    # Removing the config key reverts immediately on the next launch.
    _write_config(config, {"host": {}})
    reverted = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_3",
        binding_token="tok",
        workspace="/opt/work/repo",
        parent_pid=10,
        config_path=config,
    )
    assert "TOOL_GATE" not in reverted
    assert reverted["PATH"] == "/usr/bin:/bin"


def test_describe_harness_startup_uses_configured_runner_path_prepend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    fake_codex = shim_dir / "codex"
    fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_codex.chmod(0o755)
    config = _write_config(
        tmp_path / "config.yaml",
        {"host": {"runner_env": {"path_prepend": [str(shim_dir)]}}},
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("OMNIGENT_CODEX_PATH", raising=False)
    monkeypatch.setattr("omnigent.host.harness_startup.load_global_config", lambda: {"host": {}})
    assert config.exists()

    startup = describe_harness_startup("codex-native")

    assert startup.resolved_path == str(fake_codex)


def test_start_cli_runner_process_applies_host_runner_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.cli import _start_cli_runner_process

    config_home = tmp_path / "cfg"
    config_home.mkdir()
    _write_config(
        config_home / "config.yaml",
        {
            "host": {
                "runner_env": {
                    "path_prepend": ["/opt/tools/shims"],
                    "env": {"TOOL_GATE": "/opt/tools/shims"},
                }
            }
        },
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr("omnigent.cli.secrets.token_urlsafe", lambda _n: "tok")

    captured: dict[str, object] = {}

    class _Proc:
        returncode: int | None = None

        def __init__(self, args: list[str], *, env: dict[str, str], **_kwargs: object) -> None:
            captured["env"] = env

        def poll(self) -> None:
            return None

    monkeypatch.setattr("omnigent.cli.subprocess.Popen", _Proc)
    _start_cli_runner_process(server_url="http://127.0.0.1:8000")

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["TOOL_GATE"] == "/opt/tools/shims"
    assert env["PATH"] == f"/opt/tools/shims{os.pathsep}/usr/bin:/bin"


def test_windows_launch_sites_use_create_no_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_flag = 0x08000000
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", fake_flag, raising=False)
    monkeypatch.setattr(_proc, "IS_POSIX", False)

    # 1. kimi_executor._create_subprocess_exec
    from omnigent.inner import kimi_executor

    kimi_calls: list[dict[str, object]] = []

    async def _fake_async_exec(*_args: object, **kwargs: object) -> object:
        kimi_calls.append(dict(kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(
        kimi_executor,
        "asyncio",
        SimpleNamespace(
            subprocess=asyncio.subprocess,
            create_subprocess_exec=_fake_async_exec,
        ),
    )
    asyncio.run(
        kimi_executor._create_subprocess_exec(
            "kimi",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=None,
            env={},
            limit=1024,
        )
    )
    assert kimi_calls and int(kimi_calls[0]["creationflags"]) & fake_flag

    # 2. hermes_executor
    from omnigent.inner import hermes_executor
    from omnigent.inner.hermes_executor import HermesExecutor

    hermes_mock = AsyncMock(
        return_value=SimpleNamespace(
            returncode=0,
            communicate=AsyncMock(return_value=(b"ok", b"")),
        )
    )
    monkeypatch.setattr(
        hermes_executor,
        "asyncio",
        SimpleNamespace(
            subprocess=asyncio.subprocess,
            create_subprocess_exec=hermes_mock,
            wait_for=asyncio.wait_for,
            CancelledError=asyncio.CancelledError,
        ),
    )
    hermes = HermesExecutor(
        hermes_path="hermes",
        cwd=str(tmp_path),
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")),
    )

    async def _drain_hermes() -> None:
        async for _ in hermes.run_turn([{"role": "user", "content": "hi"}], [], ""):
            pass

    asyncio.run(_drain_hermes())
    assert int(hermes_mock.call_args.kwargs["creationflags"]) & fake_flag

    # 3. claude_native background title
    from omnigent.runner.background_titles import claude_native as claude_titles

    title_calls: list[dict[str, object]] = []

    async def _fake_title_exec(*_args: object, **kwargs: object) -> object:
        title_calls.append(dict(kwargs))
        return SimpleNamespace(
            returncode=0, communicate=AsyncMock(return_value=(b'{"title":"ok"}', b""))
        )

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config",
        lambda *, spec=None: None,
    )
    monkeypatch.setattr(
        "omnigent.claude_launcher.resolve_claude_launch", lambda cmd, args: (cmd, list(args))
    )
    monkeypatch.setattr("omnigent._platform.resolve_cli_binary", lambda _cmd: None)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.build_native_claude_terminal_env",
        lambda *_a, **_kw: {},
    )
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._claude_terminal_env_unset", lambda _c: ()
    )
    monkeypatch.setattr(
        claude_titles,
        "asyncio",
        SimpleNamespace(
            subprocess=asyncio.subprocess,
            create_subprocess_exec=_fake_title_exec,
            to_thread=asyncio.to_thread,
            timeout=asyncio.timeout,
        ),
    )
    asyncio.run(
        claude_titles.generate_background_title(
            BackgroundTitleContext(
                prompt="investigate issue",
                harness="claude-native",
                spawn_env={},
                process_manager=None,
                cwd=tmp_path,
            )
        )
    )
    assert title_calls and int(title_calls[0]["creationflags"]) & fake_flag

    # 4. opencode_native resolve_opencode_version
    from omnigent.harnesses.opencode_native import app_server as oc_app_server

    oc_calls: list[dict[str, object]] = []

    def _fake_oc_run(*_args: object, **kwargs: object) -> SimpleNamespace:
        oc_calls.append(dict(kwargs))
        return SimpleNamespace(returncode=0, stdout="1.18.0\n", stderr="")

    monkeypatch.setattr(oc_app_server.subprocess, "run", _fake_oc_run)
    assert oc_app_server.resolve_opencode_version("/opt/bin/opencode") == "1.18.0"
    assert oc_calls and int(oc_calls[0]["creationflags"]) & fake_flag

    # 5. codex_executor verify_brokered_codex_native_tools_disabled
    from omnigent.inner import codex_executor

    codex_calls: list[dict[str, object]] = []

    disabled = codex_executor._BROKERED_DISABLED_FEATURES
    codex_stdout = ("\n".join(f"{name}  experimental  false" for name in disabled) + "\n").encode()

    def _fake_codex_run(*_args: object, **kwargs: object) -> SimpleNamespace:
        codex_calls.append(dict(kwargs))
        return SimpleNamespace(returncode=0, stdout=codex_stdout)

    monkeypatch.setattr(codex_executor.subprocess, "run", _fake_codex_run)
    codex_executor.verify_brokered_codex_native_tools_disabled("/opt/bin/codex", tmp_path)
    assert codex_calls and int(codex_calls[0]["creationflags"]) & fake_flag
    assert sys.executable  # keep import used
