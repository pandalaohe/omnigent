"""Real stdio boundary for the bounded, non-prompting catalog probe."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shlex
import sys
import time
from pathlib import Path

import psutil
import pytest

from omnigent.inner import _proc
from omnigent.inner.acp_harness import probe_acp_model_options
from omnigent.onboarding.acp_auth import AcpAgentEntry

# The existing fixed-reply primitive has no configurable advertisement or auth/hang
# faults. This peer records its protocol so a prompt or MCP relay is observable.
AGENT = """
import json, os, pathlib, signal, subprocess, sys, time
mode, trace = sys.argv[1:]
if mode in ("stubborn", "cleanup-stubborn"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path(trace + ".pid").write_text(str(os.getpid()))
for line in sys.stdin:
    message = json.loads(line)
    with open(trace, "a") as log:
        log.write(json.dumps(message) + "\\n")
    method = message["method"]
    if mode == "slow":
        time.sleep(25.407 if method == "initialize" else 6.890 if method == "session/new" else 0)
    if mode == "session-hang" and method == "session/new":
        print("x" * 70000, file=sys.stderr, flush=True)
        print("probe-secret-canary", file=sys.stderr, flush=True)
        time.sleep(60)
    if mode in ("hang", "stubborn"):
        time.sleep(60)
    elif mode == "exit":
        sys.exit(1)
    print("probe-secret-canary", file=sys.stderr, flush=True)
    print("probe-secret-canary", flush=True)
    if method == "initialize":
        result = {
            "protocolVersion": 1,
            "agentCapabilities": {"sessionCapabilities": {"close": {}}},
        }
        if mode not in ("empty", "agy-config"):
            result["_meta"] = {"omnigent": {"start_efforts": ["high"]}}
    elif method == "session/new":
        if mode == "orphan":
            child = subprocess.Popen([sys.executable, "-c",
                "import os, pathlib, signal, sys, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)",
                trace + ".child.pid"], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while not pathlib.Path(trace + ".child.pid").exists():
                time.sleep(0.01)
        if mode == "auth":
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                "error": {"code": -32000, "message": "probe-secret-canary"}}), flush=True)
            continue
        result = {"sessionId": "probe-session"}
        if mode in ("config", "agy-config"):
            result["configOptions"] = [
                {"id": "effort", "category": "thought_level",
                 "options": [{"value": "deliberate"}]},
                {"id": "variant", "category": "model", "currentValue": "model-a",
                 "options": [{"value": "model-a", "name": "Model A"}, {"value": "model-b"}]},
                {"id": "access", "category": "mode",
                 "options": [{"value": "review", "name": "Review"}]},
            ]
        if mode == "legacy":
            result["models"] = {"currentModelId": "model-a",
                "availableModels": [{"modelId": "model-a"}, {"modelId": "model-b"}]}
            result["modes"] = {"availableModes": [{"id": "review", "name": "Review"}]}
    elif method == "session/close":
        result = {}
    else:
        raise RuntimeError("unexpected request")
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
    if mode == "orphan" and method == "session/close":
        sys.exit(0)
if mode == "cleanup-stubborn":
    time.sleep(60)
"""


@pytest.mark.parametrize("timeout", [None, 40.0])
async def test_slow_probe_succeeds_with_default_and_explicit_budget(
    tmp_path, monkeypatch, timeout
):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    script = tmp_path / "agent.py"
    script.write_text(AGENT)
    entry = AcpAgentEntry(
        slug="neutral",
        name="Neutral",
        command=shlex.join([sys.executable, str(script), "slow", str(tmp_path / "trace")]),
    )
    result = await probe_acp_model_options(entry, **({"timeout_s": timeout} if timeout else {}))
    assert result["error"] is None
    assert result["models"]


async def test_agy_supplement_keeps_acp_choices_and_filtered_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    monkeypatch.setenv("EXAMPLE_BLOCKED", "denied")
    monkeypatch.setenv("EXAMPLE_ALLOWED", "allowed")
    monkeypatch.setenv("OMNIGENT_ACP_ENV_UNSET", "EXAMPLE_BLOCKED")
    monkeypatch.setattr("omnigent.inner.acp_harness.is_antigravity_acp_command", lambda _: True)
    script = tmp_path / "agent.py"
    script.write_text(AGENT)
    entry = AcpAgentEntry(
        slug="neutral",
        name="Neutral",
        command=shlex.join([sys.executable, str(script), "agy-config", str(tmp_path / "trace")]),
        env_passthrough=("EXAMPLE_ALLOWED", "EXAMPLE_BLOCKED"),
    )
    calls = []

    def vendor_catalog(*, env, deny_exact, executable):
        calls.append((executable, frozenset(env), deny_exact))
        return [
            {"id": "model-a", "efforts": ["superseded"]},
            {"id": "model-b", "efforts": ["low", "high"]},
            {"id": "not-advertised", "efforts": ["high"]},
        ]

    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.main.list_agy_model_options", vendor_catalog
    )
    result = await probe_acp_model_options(entry)
    assert result["error"] is None
    assert [
        (row["id"], row.get("efforts"), row.get("start_efforts")) for row in result["models"]
    ] == [
        ("model-a", ["deliberate"], None),
        ("model-b", None, ["low", "high"]),
    ]
    ((executable, forwarded, denied),) = calls
    assert executable == sys.executable
    assert "EXAMPLE_ALLOWED" in forwarded
    assert {"OPENAI_API_KEY", "EXAMPLE_BLOCKED"}.isdisjoint(forwarded)
    assert denied == ("EXAMPLE_BLOCKED",)


async def test_timeout_reports_stage_and_private_stderr(tmp_path, monkeypatch, caplog, capsys):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    script = tmp_path / "agent.py"
    script.write_text(AGENT)
    entry = AcpAgentEntry(
        slug="neutral",
        name="Neutral",
        command=shlex.join([sys.executable, str(script), "session-hang", str(tmp_path / "trace")]),
    )
    result = await probe_acp_model_options(entry, timeout_s=2)
    error = result["error"]
    assert error and "session/new" in error and "elapsed" in error and "budget" in error
    path_match = re.search(r"diagnostic: (\S+)", error)
    assert path_match
    path = Path(path_match.group(1))
    assert path.stat().st_mode & 0o077 == 0
    assert path.stat().st_size <= 65536
    assert "probe-secret-canary" in path.read_text()
    assert "probe-secret-canary" not in json.dumps(result) + caplog.text + capsys.readouterr().out
    second = await probe_acp_model_options(entry, timeout_s=2)
    assert second["error"] and str(path) in second["error"]
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.posix_only
async def test_cleanup_timeout_reports_stage(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    script = tmp_path / "agent.py"
    script.write_text(AGENT)
    entry = AcpAgentEntry(
        slug="neutral",
        name="Neutral",
        command=shlex.join(
            [sys.executable, str(script), "cleanup-stubborn", str(tmp_path / "trace")]
        ),
    )
    result = await probe_acp_model_options(entry, timeout_s=2)
    assert result["error"] and "cleanup" in result["error"]
    assert "elapsed" in result["error"] and "budget" in result["error"]


@pytest.mark.parametrize(
    "mode", ["config", "legacy", "start-only", "empty", "auth", "exit", "hang", "stubborn"]
)
async def test_probe_lifecycle_and_catalog(tmp_path, monkeypatch, caplog, mode):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    script = tmp_path / "catalog_agent.py"
    script.write_text(AGENT)
    trace = tmp_path / "protocol.jsonl"
    entry = AcpAgentEntry(
        slug="neutral",
        name="Neutral",
        command=shlex.join([sys.executable, str(script), mode, str(trace)]),
    )
    start = time.monotonic()
    with caplog.at_level(logging.DEBUG):
        result = await probe_acp_model_options(entry, timeout_s=2)
    assert time.monotonic() - start < 3
    assert "probe-secret-canary" not in caplog.text + json.dumps(result)
    pid = int((tmp_path / "protocol.jsonl.pid").read_text())
    assert not psutil.pid_exists(pid)
    messages = [json.loads(line) for line in trace.read_text().splitlines()]
    expected = ["initialize"]
    if mode not in ("exit", "hang", "stubborn"):
        expected.append("session/new")
    if mode in ("config", "legacy", "start-only", "empty"):
        expected.append("session/close")
    assert [message["method"] for message in messages] == expected
    if len(messages) >= 2:
        assert messages[1]["params"]["mcpServers"] == []
    if mode in ("auth", "exit", "hang", "stubborn"):
        assert result["error"]
    elif mode == "empty":
        assert result == {"models": [], "permission_options": [], "error": None}
    elif mode == "start-only":
        assert result["error"] is None
        assert result["models"] == [
            {
                "id": "__default__",
                "displayName": "Agent's default",
                "isDefault": True,
                "start_efforts": ["high"],
            }
        ]
    else:
        assert result["error"] is None
        assert [row["id"] for row in result["models"]] == ["model-a", "model-b"]
        assert result["models"][0]["isActive"] is True
        assert result["models"][0]["start_efforts"] == ["high"]
        assert result["permission_options"] == [{"value": "review", "label": "Review"}]
        if mode == "config":
            assert result["models"][0]["efforts"] == ["deliberate"]


@pytest.mark.parametrize("group_support", [True, False])
async def test_probe_cleans_helper_after_agent_exits(tmp_path, monkeypatch, group_support):
    if not group_support:
        monkeypatch.setattr(_proc, "_getpgid_fn", None)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    script = tmp_path / "catalog_agent.py"
    script.write_text(AGENT)
    trace = tmp_path / "protocol.jsonl"
    entry = AcpAgentEntry(
        slug="neutral",
        name="Neutral",
        command=shlex.join([sys.executable, str(script), "orphan", str(trace)]),
    )
    child = None
    try:
        result = await probe_acp_model_options(entry, timeout_s=2)
        child = psutil.Process(int((tmp_path / "protocol.jsonl.child.pid").read_text()))
        deadline = time.monotonic() + 1
        while child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
            if time.monotonic() >= deadline:
                pytest.fail("Model probe left the agent's helper running")
            await asyncio.sleep(0.01)
        assert result["error"] is None
    except psutil.NoSuchProcess:
        assert result["error"] is None
    finally:
        if child is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                child.kill()


@pytest.mark.parametrize(
    ("entry", "expected_timeout_s"),
    [
        (
            AcpAgentEntry(slug="default-custom", name="Default", command="neutral acp"),
            60.0,  # fits server's 65 s refresh deadline
        ),
        (
            AcpAgentEntry(
                slug="explicit-slow",
                name="Explicit",
                command="neutral acp",
                init_timeout_s=120.0,
                init_timeout_explicit=True,
            ),
            120.0,
        ),
        (
            AcpAgentEntry(
                slug="explicit-180",
                name="Explicit180",
                command="neutral acp",
                init_timeout_s=180.0,
                init_timeout_explicit=True,
            ),
            180.0,
        ),
    ],
)
def test_probe_keeps_default_budget_inside_server_refresh_window(
    entry: AcpAgentEntry, expected_timeout_s: float
) -> None:
    from omnigent.inner.acp_harness import _resolve_probe_timeout_s
    from omnigent.server.routes.hosts import _ACP_MODEL_REFRESH_TIMEOUT_S

    resolved = _resolve_probe_timeout_s(entry, None)
    assert resolved == expected_timeout_s
    if not entry.init_timeout_explicit:
        assert resolved < _ACP_MODEL_REFRESH_TIMEOUT_S
