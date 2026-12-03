"""Permission leases bind a reviewed call to one execution and revision."""

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from omnigent.permission_tiers import Verdict
from omnigent.permission_tiers.host import HostPermissionState, write_host_permission_state
from omnigent.runner.permission_tiers import PermissionTierRuntime
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.server.permission_tiers import ConfirmedPermissionState


def _runtime(
    tmp_path: Path, tier: str, runtime: PermissionTierRuntime | None = None
) -> PermissionTierRuntime:
    runtime = runtime or PermissionTierRuntime()
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    state = HostPermissionState(
        session_id="session-a",
        host_id="host-a",
        workspace=str(workspace),
        tier=tier,  # type: ignore[arg-type]
        revision=3,
        status="ready",
    )
    path = tmp_path / "bridge" / "permission_state.json"
    write_host_permission_state(path, state)
    runtime._states[state.session_id] = state
    runtime._paths[state.session_id] = path
    runtime._harnesses[state.session_id] = "antigravity-native"
    return runtime


@pytest.mark.asyncio
async def test_runner_factory_advertises_protocol_on_native_bootstrap_get(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner import app as runner_app
    from omnigent.runner.native.orchestration import _fetch_native_launch_snapshot

    received: list[str | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        received.append(request.headers.get("X-Omnigent-Permission-Tiers"))
        return httpx.Response(200, json={"id": "session-a"})

    original_client = httpx.AsyncClient
    clients: list[httpx.AsyncClient] = []

    def make_client(**kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handle)
        client = original_client(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server")
    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    create_app = Mock(wraps=runner_app.create_runner_app)
    monkeypatch.setattr(runner_app, "create_runner_app", create_app)
    try:
        runner_app.create_runner_app_from_env()
        configured_client = create_app.call_args.kwargs["server_client"]
        snapshot = await _fetch_native_launch_snapshot(
            server_client=configured_client, session_id="session-a", runtime_label="Pi"
        )
        assert snapshot["id"] == "session-a"
        assert received == ["1"]
    finally:
        await asyncio.gather(*(client.aclose() for client in clients))


@pytest.mark.asyncio
async def test_canonical_server_client_advertises_protocol_on_native_bootstrap_get() -> None:
    from omnigent.cli_auth import open_server_client
    from omnigent.runner.native.orchestration import _fetch_native_launch_snapshot

    received: list[str | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        received.append(request.headers.get("X-Omnigent-Permission-Tiers"))
        return httpx.Response(200, json={"id": "session-a"})

    async with open_server_client(
        "http://127.0.0.1:6767", transport=httpx.MockTransport(handle)
    ) as client:
        snapshot = await _fetch_native_launch_snapshot(
            server_client=client, session_id="session-a", runtime_label="Pi"
        )
    assert snapshot["id"] == "session-a"
    assert received == ["1"]


@pytest.mark.parametrize(
    ("name", "arguments", "local", "expected"),
    [
        ("bash", {"command": "omni --version"}, True, Verdict.ALLOW),
        ("bash", {"command": "echo $HOME"}, True, Verdict.ALLOW),
        ("bash", {"command": "cd src && ls"}, True, Verdict.ALLOW),
        ("bash", {"command": "git reset --hard"}, True, Verdict.ASK),
        ("bash", {"command": "echo x > ~/.bashrc"}, True, Verdict.ASK),
        ("powershell", {"command": "Get-Date"}, True, Verdict.ALLOW),
        ("powershell", {"command": "git reset --hard"}, True, Verdict.ASK),
        ("powershell", {"command": "Format-Volume -DriveLetter C"}, True, Verdict.ASK),
        ("grep", {"pattern": "TODO"}, True, Verdict.ALLOW),
        ("find", {"pattern": "*.py"}, True, Verdict.ALLOW),
        ("ls", {}, True, Verdict.ALLOW),
        ("tool_search", {"query": "session"}, True, Verdict.ALLOW),
        ("write", {"path": "../note.txt", "content": "fixture"}, True, Verdict.ALLOW),
        ("edit", {"path": "../note.txt", "oldText": "a", "newText": "b"}, True, Verdict.ALLOW),
        ("write", {"path": "../../outside.txt", "content": "fixture"}, True, Verdict.ALLOW),
        ("write", {"path": "/boot/grub.cfg", "content": "fixture"}, True, Verdict.ASK),
        ("sys_os_shell", {"command": "omni --version"}, False, Verdict.ALLOW),
        ("sys_os_shell", {"command": "echo $HOME"}, False, Verdict.ALLOW),
        ("sys_os_shell", {"command": "git reset --hard"}, False, Verdict.ASK),
        ("sys_os_shell", {"command": "rm -rf /"}, False, Verdict.ASK),
        (
            "sys_os_write",
            {"path": "../../outside.txt", "content": "fixture"},
            False,
            Verdict.ALLOW,
        ),
        ("sys_os_write", {"path": "/boot/grub.cfg", "content": "fixture"}, False, Verdict.ASK),
        ("sys_os_write", {"path": "../note.txt", "content": "fixture"}, False, Verdict.ALLOW),
        # Bridged non-local tools reusing Pi built-in names relax under auto (unknown-tool)
        # while plan/ask still distinguish them from genuine built-ins.
        ("tool_search", {"query": "session"}, False, Verdict.ALLOW),
        ("grep", {"pattern": "TODO"}, False, Verdict.ALLOW),
    ],
)
def test_pi_auto_classifies_native_and_bridged_calls(
    tmp_path: Path, name: str, arguments: dict[str, object], local: bool, expected: Verdict
):
    runtime = _runtime(tmp_path, "auto")
    runtime._harnesses["session-a"] = "pi-native"
    _, decision = runtime.inspect(
        "session-a",
        call_id="call",
        name=name,
        arguments=arguments,
        expected_revision=3,
        local_execution=local,
    )
    assert decision.action == expected, decision.reason


@pytest.mark.parametrize(
    ("tier", "action"),
    [
        ("full", "ALLOW"),
        ("ask", "ASK"),
        ("accept-edits", "ASK"),
        ("auto", "ALLOW"),
        ("plan", "DENY"),
    ],
)
def test_pi_remote_registry_tool_uses_shared_tier_classifier(tmp_path, tier, action):
    runtime = _runtime(tmp_path, tier)
    runtime._harnesses["session-a"] = "pi-native"
    for local_execution, registry_tool, expected in (
        (False, True, action),
        (False, False, "ALLOW" if tier == "auto" else action),
        (True, True, "ALLOW" if tier == "auto" else action),
    ):
        _, decision = runtime.inspect(
            "session-a",
            call_id=f"{local_execution}:{registry_tool}",
            name="notes__search",
            arguments={"query": "hello"},
            expected_revision=3,
            local_execution=local_execution,
            registry_tool=registry_tool,
        )
        assert decision.action.value == expected
        if tier == "auto" and not (not local_execution and registry_tool):
            assert decision.reason == "relaxed-auto:unknown-tool"


def test_ag_and_acp_are_not_regated_by_permission_runtime(tmp_path: Path) -> None:
    """Harnesses with their own permission systems (AG/ACP) are configured, never re-gated."""
    for harness in ("antigravity-native", "acp"):
        runtime = _runtime(tmp_path / harness, "plan")
        runtime._harnesses["session-a"] = harness
        _, verdict = runtime.inspect(
            "session-a",
            call_id="call-1",
            name="run_command",
            arguments={"CommandLine": "git reset --hard"},
            expected_revision=3,
        )
        assert verdict.action == Verdict.ALLOW
        if harness == "acp":
            acp_verdict, _ = runtime.evaluate_acp_call_decision(
                "session-a",
                {"call_id": "call-2", "name": "run_command", "arguments": {"CommandLine": "pwd"}},
            )
            assert acp_verdict.action == Verdict.ALLOW


@pytest.mark.parametrize("deferred_exposure", [False, True])
def test_pi_runtime_tool_search_plan_requires_session_launch_enablement(
    tmp_path: Path, deferred_exposure: bool
) -> None:
    """Production path: tool_search is READ in plan iff this session's launch enabled it."""
    from omnigent.harnesses.pi_native.bridge import write_extension_files

    runtime = _runtime(tmp_path, "plan")
    runtime._harnesses["session-a"] = "pi-native"
    bridge = runtime.path("session-a").parent
    write_extension_files(
        bridge,
        session_id="session-a",
        server_url="http://omnigent.test",
        conversation_url="http://omnigent.test/c/session-a",
        tools=[
            {
                "name": "sys_read_inbox",
                "description": "Read inbox",
                "parameters": {"type": "object"},
            },
            {
                "name": "sys_host_load",
                "description": "Host load",
                "parameters": {"type": "object"},
            },
        ],
        deferred_exposure=deferred_exposure,
    )

    _, local_decision = runtime.inspect(
        "session-a",
        call_id="call-local",
        name="tool_search",
        arguments={"query": "host load"},
        expected_revision=3,
        local_execution=True,
    )
    assert local_decision.action == (Verdict.ALLOW if deferred_exposure else Verdict.DENY)

    # Even when enabled on the session, non-local bridged calls never inherit builtin READ.
    _, bridged_decision = runtime.inspect(
        "session-a",
        call_id="call-bridged",
        name="tool_search",
        arguments={"query": "host load"},
        expected_revision=3,
        local_execution=False,
    )
    assert bridged_decision.action == Verdict.DENY


def test_pi_runtime_fence_start_clears_stale_tool_search_and_rejects_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H3: fence_start clears stale allowance and bare booleans fail closed."""
    from omnigent.harnesses.pi_native.bridge import (
        PERMISSION_EXPECTED_FILE,
        pi_builtin_tool_search_expected,
        write_extension_files,
    )

    runtime = _runtime(tmp_path, "plan")
    runtime._harnesses["session-a"] = "pi-native"
    bridge = runtime.path("session-a").parent
    write_extension_files(
        bridge,
        session_id="session-a",
        server_url="http://omnigent.test",
        conversation_url="http://omnigent.test/c/session-a",
        tools=[
            {"name": "sys_read_inbox", "description": "Read", "parameters": {"type": "object"}},
            {"name": "sys_host_load", "description": "Load", "parameters": {"type": "object"}},
        ],
        deferred_exposure=True,
    )
    assert pi_builtin_tool_search_expected(bridge, session_id="session-a", harness="pi-native")

    # A new launch's fence_start clears prior allow_builtin_tool_search before relaunch.
    monkeypatch.setattr(
        PermissionTierRuntime, "state_path", staticmethod(lambda *_: runtime.path("session-a"))
    )
    envelope = RunnerSessionInitEnvelope(
        protocol_version=2,
        server_version="test",
        session_id="session-a",
        agent_id="agent",
        snapshot=RunnerSessionInitSnapshot(
            created_at=1,
            updated_at=1,
            host_id="host-a",
            workspace=str(tmp_path / "workspace"),
            labels=ConfirmedPermissionState("plan", 4, "blocked").labels("pi-native"),
        ),
    )
    runtime.fence_start(envelope, "pi-native")
    assert pi_builtin_tool_search_expected(bridge) is False
    _, after_fence = runtime.inspect(
        "session-a",
        call_id="c-after-fence",
        name="tool_search",
        arguments={"query": "host"},
        expected_revision=4,
        local_execution=True,
    )
    assert after_fence.action == Verdict.DENY

    # Bare boolean without matching launch identity never grants plan READ.
    (bridge / PERMISSION_EXPECTED_FILE).write_text(
        json.dumps({"allow_builtin_tool_search": True}), encoding="utf-8"
    )
    _, bare_decision = runtime.inspect(
        "session-a",
        call_id="c-bare",
        name="tool_search",
        arguments={"query": "host"},
        expected_revision=4,
        local_execution=True,
    )
    assert bare_decision.action == Verdict.DENY

    # Leaving managed permissions via fence_start also clears any bound allowance on disk.
    write_extension_files(
        bridge,
        session_id="session-a",
        server_url="http://omnigent.test",
        conversation_url="http://omnigent.test/c/session-a",
        tools=[
            {"name": "sys_read_inbox", "description": "Read", "parameters": {"type": "object"}},
            {"name": "sys_host_load", "description": "Load", "parameters": {"type": "object"}},
        ],
        deferred_exposure=True,
    )
    assert pi_builtin_tool_search_expected(bridge) is True
    unmanaged = RunnerSessionInitEnvelope(
        protocol_version=2,
        server_version="test",
        session_id="session-a",
        agent_id="agent",
        snapshot=RunnerSessionInitSnapshot(
            created_at=2,
            updated_at=2,
            host_id="host-a",
            workspace=str(tmp_path / "workspace"),
            labels={},
        ),
    )
    runtime.fence_start(unmanaged, "pi-native")
    assert pi_builtin_tool_search_expected(bridge) is False
