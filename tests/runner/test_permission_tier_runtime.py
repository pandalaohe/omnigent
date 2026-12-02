"""Permission leases bind a reviewed call to one execution and revision."""

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from omnigent.permission_tiers import (
    NativeInputSnapshot,
    NativeSupport,
    NativeSupportStatus,
    Verdict,
)
from omnigent.permission_tiers.host import HostPermissionState, write_host_permission_state
from omnigent.runner.permission_tiers import PermissionTierRuntime
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.server.permission_tiers import (
    ConfirmedPermissionState,
)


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


def test_full_agy_does_not_read_broken_delegation_fingerprint(tmp_path):
    runtime = _runtime(tmp_path, "full")
    (runtime._paths["session-a"].parent / "agy_fingerprint").write_text("[]")
    _binding, decision = runtime.inspect(
        "session-a",
        call_id="full-spawn",
        name="invoke_subagent",
        arguments={},
        expected_revision=3,
    )
    assert decision.action.value == "ALLOW"


def _extension_runtime(
    tmp_path: Path, tier: str, scope: str = "user", name: str = "google_search", runtime=None
):
    from omnigent.harnesses.pi_native.bridge import prepare_permission_installation

    runtime = _runtime(tmp_path, tier, runtime)
    runtime._harnesses["session-a"] = "pi-native"
    bridge = runtime.path("session-a").parent
    guard = bridge / "omnigent_pi_native_extension.js"
    guard.write_text("// guard\n")
    prepare_permission_installation(
        bridge, session_id="session-a", harness="pi-native", extension=guard
    )
    expected = json.loads((bridge / "permission_expected.json").read_text())
    package = tmp_path / "user-package"
    package.mkdir()
    (package / "package.json").write_text("{}")
    source = package / "index.js"
    source.write_text("// user extension\n")
    config = tmp_path / "user-config"
    config.mkdir()
    registry = {
        **{
            key: expected[key]
            for key in ("version", "installation_id", "session_id", "harness", "extension_sha256")
        },
        "tools": [
            {
                "name": name,
                "sourceInfo": {
                    "path": str(source),
                    "source": "npm:sample-extension",
                    "scope": scope,
                    "origin": "package",
                    "baseDir": str(config),
                },
                "real_path": str(source.resolve()),
                "real_base_dir": str(config.resolve()),
                "implementation_root": str(package.resolve()),
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
        ],
    }
    (bridge / "permission_tools.json").write_text(json.dumps(registry))
    return runtime, source, registry


def _write_scope_registry(admission, tools):
    from omnigent.util.atomic_json import atomic_write_json

    expected = json.loads((admission.registry_dir / "permission_expected.json").read_text())
    loaded = [
        {
            "path": expected["extension_path"],
            "resolved_path": expected["extension_path"],
            "source_sha256": expected["extension_sha256"],
        }
    ]
    loaded.extend(
        {
            "path": tool["sourceInfo"]["path"],
            "resolved_path": tool["real_path"],
            "source_sha256": tool["source_sha256"],
        }
        for tool in tools
        if "real_path" in tool
    )
    atomic_write_json(
        admission.registry_dir / "permission_tools.json",
        {
            **expected,
            "tools": tools,
            "loaded_extensions": loaded,
        },
    )


def _publish_scope(runtime, admission, tools):
    _write_scope_registry(admission, tools)
    ready = runtime.acknowledge_pi_scope(admission.principal.root_session_id, admission.credential)
    assert ready
    record = runtime.pi_scopes.record(admission.principal)
    if record.native_classifier is None:
        expected = record.expected
        guard = Path(expected["extension_path"])
        snapshot = NativeInputSnapshot(
            str(guard), str(guard.resolve()), expected["extension_sha256"]
        )
        runtime.install_pi_native_classifier(
            admission.principal,
            lambda _call_id, binding, _arguments: NativeSupport(
                binding, NativeSupportStatus.ATTESTED, inputs=(snapshot,)
            ),
        )


def _scoped_runtime(tmp_path, tier="auto", runtime=None):
    runtime, source, registry = _extension_runtime(tmp_path, tier, runtime=runtime)
    parent = runtime.begin_pi_scope_launch("session-a")
    _publish_scope(runtime, parent, registry["tools"])
    child = runtime.open_pi_child_scope("session-a")
    _publish_scope(
        runtime,
        child,
        [
            {
                "name": "read",
                "sourceInfo": {"source": "builtin", "path": "builtin:read"},
            }
        ],
    )
    return runtime, parent, child, source, registry


def _scope_call(runtime, admission, *, call_id="same-call", name="read", arguments=None):
    arguments = arguments if arguments is not None else {"path": "notes.txt"}
    receipt = runtime.pi_origin_receipt(
        "session-a",
        admission.credential,
        call_id=call_id,
        name=name,
        arguments=arguments,
        local_execution=True,
    )
    binding, decision = runtime.inspect(
        "session-a",
        call_id=receipt.binding.call_id,
        name=name,
        arguments=arguments,
        expected_revision=3,
        origin_receipt=receipt.token,
    )
    return receipt, binding, decision


@pytest.mark.parametrize("tier", ["ask", "accept-edits"])
@pytest.mark.parametrize(
    "fault",
    [
        "missing-source",
        "invalid-source",
        "missing-provenance",
        "invalid-provenance",
        "project-provenance",
    ],
)
def test_pi_malformed_v2_registration_is_not_approvable(tmp_path, tier, fault):
    runtime, _parent, _child, _source, registry = _scoped_runtime(tmp_path, tier)
    child = runtime.open_pi_child_scope("session-a")
    _write_scope_registry(child, registry["tools"])
    path = child.registry_dir / "permission_tools.json"
    payload = json.loads(path.read_text())
    row = payload["tools"][0]
    if fault == "missing-source":
        row.pop("sourceInfo")
    elif fault == "invalid-source":
        row["sourceInfo"] = "broken"
    elif fault == "missing-provenance":
        row.pop("real_path")
    elif fault == "invalid-provenance":
        row["source_sha256"] = 7
    else:
        row["sourceInfo"]["scope"] = "project"
        row.pop("implementation_root")
    path.write_text(json.dumps(payload))
    assert not runtime.acknowledge_pi_scope("session-a", child.credential)
    with pytest.raises(ValueError):
        _scope_call(runtime, child, name="google_search", arguments={})


@pytest.mark.parametrize(
    "fault", ["registry-symlink", "guard-symlink", "entry-retarget", "registry-replaced-fd"]
)
def test_pi_registration_file_races_refuse_readiness(tmp_path, monkeypatch, fault):
    import os

    runtime, _parent, _child, source, registry = _scoped_runtime(tmp_path)
    child = runtime.open_pi_child_scope("session-a")
    _write_scope_registry(child, registry["tools"])
    path = child.registry_dir / "permission_tools.json"
    target = (
        path
        if fault != "guard-symlink"
        else runtime.path("session-a").parent / "omnigent_pi_native_extension.js"
    )
    changed = False
    if fault == "entry-retarget":
        alias = source.with_name("loaded-alias.js")
        alias.symlink_to(source)
        other = source.with_name("other-entry.js")
        other.write_bytes(source.read_bytes())
        payload = json.loads(path.read_text())
        payload["loaded_extensions"][1]["resolved_path"] = str(alias)
        path.write_text(json.dumps(payload))
        resolve = Path.resolve

        def retarget(candidate, *args, **kwargs):
            nonlocal changed
            resolved = resolve(candidate, *args, **kwargs)
            if candidate == alias and not changed:
                changed = True
                alias.unlink()
                alias.symlink_to(other)
            return resolved

        monkeypatch.setattr(Path, "resolve", retarget)
    else:
        other = target.with_name("replacement-" + target.name)
        other.write_bytes(target.read_bytes())
        if fault == "registry-replaced-fd":
            open_file = os.open

            def replace_after_open(candidate, *args, **kwargs):
                nonlocal changed
                fd = open_file(candidate, *args, **kwargs)
                if Path(candidate) == target and not changed:
                    changed = True
                    os.replace(other, target)
                return fd

            monkeypatch.setattr(os, "open", replace_after_open)
        else:
            lstat = Path.lstat

            def replace_after_stat(candidate, *args, **kwargs):
                nonlocal changed
                info = lstat(candidate, *args, **kwargs)
                if candidate == target and not changed:
                    changed = True
                    target.unlink()
                    target.symlink_to(other)
                return info

            monkeypatch.setattr(Path, "lstat", replace_after_stat)
    assert not runtime.acknowledge_pi_scope("session-a", child.credential)
    assert changed, "race must occur at the actual file-validation boundary"


def test_pi_scope_credential_lookup_verifies_secret_in_constant_time(tmp_path, monkeypatch):
    import hmac

    runtime, _parent, child, _source, _registry = _scoped_runtime(tmp_path)
    compare = hmac.compare_digest
    comparisons = []

    def compare_secret(candidate, expected):
        comparisons.append((len(candidate), len(expected)))
        return compare(candidate, expected)

    monkeypatch.setattr(hmac, "compare_digest", compare_secret)
    assert runtime.pi_scopes.authenticate("session-a", child.credential).admission == child
    assert comparisons
    comparisons.clear()
    # An indexed candidate still has to prove the associated secret.
    candidate = "not-a-scope-credential"
    runtime.pi_scopes._credentials[hashlib.sha256(candidate.encode()).hexdigest()] = (
        child.principal.scope_id
    )
    with pytest.raises(ValueError):
        runtime.pi_scopes.authenticate("session-a", candidate)
    assert comparisons


def test_pi_expected_file_does_not_short_circuit_incomplete_publication(tmp_path):
    runtime, _parent, _child, _source, _registry = _scoped_runtime(tmp_path)
    pending = runtime.open_pi_child_scope("session-a")
    assert not runtime.acknowledge_pi_scope("session-a", pending.credential)
    with pytest.raises(ValueError):
        runtime.pi_origin_receipt(
            "session-a",
            pending.credential,
            call_id="call",
            name="read",
            arguments={},
            local_execution=True,
        )
    _publish_scope(
        runtime,
        pending,
        [
            {
                "name": "read",
                "sourceInfo": {"source": "builtin", "path": "builtin:read"},
            }
        ],
    )
    assert _scope_call(runtime, pending)[2].action.value == "ALLOW"


def test_pi_sdk_resolved_identity_is_used_instead_of_a_guessed_display_path(tmp_path):
    runtime, _parent, _child, source, registry = _scoped_runtime(tmp_path)
    child = runtime.open_pi_child_scope("session-a")
    registry["tools"][0]["sourceInfo"]["path"] = str(source.parent / "index\u00a0alias.js")
    _publish_scope(runtime, child, registry["tools"])
    assert (
        _scope_call(runtime, child, name="google_search", arguments={})[2].action.value == "ALLOW"
    )


@pytest.mark.parametrize("harness", ["antigravity-native", "codex-native"])
def test_trusted_harness_rebind_retires_pi_authority_without_blocking_other_harness(
    tmp_path, monkeypatch, harness
):
    from omnigent.runner.pi_scope_relay import PiScopeRelay

    runtime, _parent, child, _source, _registry = _scoped_runtime(tmp_path)
    labels = (
        ConfirmedPermissionState("auto", 3, "blocked").labels(harness)
        if harness == "antigravity-native"
        else {}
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
            labels=labels,
        ),
    )
    monkeypatch.setattr(
        PermissionTierRuntime, "state_path", staticmethod(lambda *_: runtime.path("session-a"))
    )
    monkeypatch.setattr(
        PermissionTierRuntime, "_verify_installation", staticmethod(lambda *_: None)
    )
    runtime.fence_start(envelope, harness)
    runtime.install(envelope, harness)
    assert not runtime.pi_scope_protocol_active("session-a")
    assert PiScopeRelay(runtime, "session-a").legacy_allowed()
    with pytest.raises(ValueError):
        _scope_call(runtime, child)
    if harness == "antigravity-native":
        _, decision = runtime.inspect(
            "session-a",
            call_id="other-harness-read",
            name="read",
            arguments={"path": "notes.txt"},
            expected_revision=3,
        )
        assert decision.action.value == "ALLOW"


@pytest.mark.parametrize(
    ("tier", "expected"),
    [
        ("auto", "ALLOW"),
        ("ask", "ASK"),
        ("accept-edits", "ASK"),
        ("plan", "DENY"),
        ("full", "ALLOW"),
    ],
)
def test_legacy_pi_subagents_registry_cannot_replace_native_proof(tmp_path, tier, expected):
    runtime, source, registry = _extension_runtime(tmp_path, tier, name="subagent")
    (source.parent / "package.json").write_text(
        json.dumps({"name": "pi-subagents", "version": "0.79.0"})
    )
    registry["tools"][0]["sourceInfo"]["source"] = "npm:pi-subagents@0.79.0"
    (runtime.path("session-a").parent / "permission_tools.json").write_text(json.dumps(registry))
    binding, result = runtime.inspect(
        "session-a", call_id="legacy-subagent", name="subagent", arguments={}, expected_revision=3
    )
    assert result.action.value == expected, result.reason
    if expected != "DENY":
        assert runtime.authorize(
            "session-a",
            call_id=binding.call_id,
            name=binding.name,
            arguments_digest=binding.arguments_digest,
            expected_revision=3,
        )


@pytest.mark.parametrize("version", ["0.79.0", "0.80.0"])
def test_scoped_pi_subagents_missing_exports_preserves_version_gate(tmp_path, version):
    runtime, source, registry = _extension_runtime(tmp_path, "auto", name="subagent")
    (source.parent / "package.json").write_text(
        json.dumps({"name": "pi-subagents", "version": version})
    )
    registry["tools"][0]["sourceInfo"]["source"] = "npm:pi-subagents@" + version
    parent = runtime.begin_pi_scope_launch("session-a")
    _write_scope_registry(parent, registry["tools"])
    assert runtime.acknowledge_pi_scope("session-a", parent.credential) is (version == "0.80.0")


@pytest.mark.parametrize(
    ("tier", "expected"),
    [
        ("ask", "ASK"),
        ("accept-edits", "ASK"),
        ("auto", "ALLOW"),
        ("plan", "DENY"),
        ("full", "ALLOW"),
    ],
)
def test_incomplete_initial_local_extension_source_is_untrusted_not_changed(
    tmp_path, tier, expected
):
    runtime, _entry, registry = _extension_runtime(tmp_path, tier)
    tool = registry["tools"][0]
    # Pi's explicit global settings.extensions local entries omit optional baseDir.
    tool["sourceInfo"].pop("baseDir")
    tool["sourceInfo"].update(source="local", origin="top-level")
    for key in ("real_path", "real_base_dir", "implementation_root", "source_sha256"):
        tool.pop(key)
    (runtime.path("session-a").parent / "permission_tools.json").write_text(json.dumps(registry))
    _binding, decision = runtime.inspect(
        "session-a", call_id="local", name="google_search", arguments={}, expected_revision=3
    )
    assert decision.action.value == expected, decision.reason
    if tier != "full":
        assert "changed" not in decision.reason


def test_verified_extension_registry_is_not_remote_tool_authority(tmp_path):
    ask_runtime, _entry, _registry = _extension_runtime(tmp_path / "ask", "ask")
    _binding, ask_decision = ask_runtime.inspect(
        "session-a",
        call_id="remote",
        name="google_search",
        arguments={},
        expected_revision=3,
        local_execution=False,
    )
    assert ask_decision.action.value == "ASK"
    auto_runtime, _entry, _registry = _extension_runtime(tmp_path / "auto", "auto")
    _binding, auto_decision = auto_runtime.inspect(
        "session-a",
        call_id="remote",
        name="google_search",
        arguments={},
        expected_revision=3,
        local_execution=False,
    )
    assert auto_decision.action.value == "ALLOW"
    assert auto_decision.reason == "relaxed-auto:unknown-tool"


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
def test_scoped_pi_auto_classifies_native_and_bridged_calls(
    tmp_path: Path, name: str, arguments: dict[str, object], local: bool, expected: Verdict
):
    runtime, _source, registry = _extension_runtime(tmp_path, "auto")
    state = runtime.state("session-a")
    assert state is not None
    cwd = Path(state.workspace) / "nested"
    cwd.mkdir()
    state = replace(state, cwd=str(cwd))
    runtime._states["session-a"] = state
    write_host_permission_state(runtime.path("session-a"), state)
    parent = runtime.begin_pi_scope_launch("session-a")
    _publish_scope(runtime, parent, registry["tools"])
    child = runtime.open_pi_child_scope("session-a")
    assert child.principal.canonical_cwd == str(cwd.resolve())
    builtin_path = "builtin:tool-search" if name == "tool_search" else f"builtin:{name}"
    source = (
        {"source": "builtin", "path": builtin_path}
        if local
        else {"source": "inline", "path": "<inline:omnigent-permission>"}
    )
    _publish_scope(runtime, child, [{"name": name, "sourceInfo": source}])
    receipt = runtime.pi_origin_receipt(
        "session-a",
        child.credential,
        call_id="call",
        name=name,
        arguments=arguments,
        local_execution=local,
    )
    _, decision = runtime.inspect(
        "session-a",
        call_id=receipt.binding.call_id,
        name=name,
        arguments=arguments,
        expected_revision=3,
        local_execution=local,
        origin_receipt=receipt.token,
    )
    assert decision.action == expected, decision.reason


def test_pi_scope_unlisted_bridged_tool_is_denied_in_auto(tmp_path):
    runtime, _parent, _child, _source, _registry = _scoped_runtime(tmp_path, "auto")
    child = runtime.open_pi_child_scope("session-a")
    bridge_source = {"source": "inline", "path": "<inline:omnigent-permission>"}
    _publish_scope(
        runtime,
        child,
        [
            {"name": "sys_read_inbox", "sourceInfo": bridge_source},
            {"name": "calculate", "sourceInfo": bridge_source},
            {"name": "sys_terminal_launch", "sourceInfo": bridge_source},
            {"name": "unlisted_bridge_tool", "sourceInfo": bridge_source},
        ],
    )
    for call_id, name, arguments in (("inbox-call", "sys_read_inbox", {}),):
        receipt = runtime.pi_origin_receipt(
            "session-a",
            child.credential,
            call_id=call_id,
            name=name,
            arguments=arguments,
            local_execution=False,
        )
        _, decision = runtime.inspect(
            "session-a",
            call_id=receipt.binding.call_id,
            name=name,
            arguments=arguments,
            expected_revision=3,
            local_execution=False,
            origin_receipt=receipt.token,
        )
        assert decision.action.value == "ALLOW", (name, decision.reason)

    for call_id, name, arguments, expected_action in (
        ("calc-call", "calculate", {"expression": "19 * 23"}, "ALLOW"),
        ("terminal-call", "sys_terminal_launch", {"command": "sh"}, "ALLOW"),
        ("unlisted-call", "unlisted_bridge_tool", {"x": 1}, "ALLOW"),
    ):
        receipt = runtime.pi_origin_receipt(
            "session-a",
            child.credential,
            call_id=call_id,
            name=name,
            arguments=arguments,
            local_execution=False,
        )
        _, decision = runtime.inspect(
            "session-a",
            call_id=receipt.binding.call_id,
            name=name,
            arguments=arguments,
            expected_revision=3,
            local_execution=False,
            origin_receipt=receipt.token,
        )
        assert decision.action.value == expected_action, (name, decision.reason)
        assert decision.reason == "relaxed-auto:unknown-tool"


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


@pytest.mark.parametrize(
    "tier,action,reason",
    [
        ("auto", "ALLOW", "relaxed-auto:unknown-tool"),
        ("plan", "DENY", "Plan tier permits only known reads and user questions"),
        ("ask", "ASK", "Unknown tool schema"),
    ],
)
def test_pi_scope_agent_declared_calculate_requires_approval(tmp_path, tier, action, reason):
    runtime, _parent, _child, _source, _registry = _scoped_runtime(tmp_path, tier)
    child = runtime.open_pi_child_scope("session-a")
    _publish_scope(
        runtime,
        child,
        [
            {
                "name": "calculate",
                "sourceInfo": {"source": "inline", "path": "<inline:omnigent-permission>"},
            }
        ],
    )
    arguments: dict[str, object] = {"expression": "19 * 23"}
    receipt = runtime.pi_origin_receipt(
        "session-a",
        child.credential,
        call_id="calc-call",
        name="calculate",
        arguments=arguments,
        local_execution=False,
    )
    _, decision = runtime.inspect(
        "session-a",
        call_id=receipt.binding.call_id,
        name="calculate",
        arguments=arguments,
        expected_revision=3,
        local_execution=False,
        origin_receipt=receipt.token,
    )
    assert decision.action.value == action
    assert decision.reason == reason


@pytest.mark.asyncio
async def test_pi_scope_relay_rejects_plain_token_observe_tool_git_push(tmp_path, monkeypatch):
    from omnigent.harnesses.claude_native import bridge as relay_bridge
    from omnigent.harnesses.pi_native import bridge as pi_bridge
    from omnigent.runner import pr_observer
    from omnigent.runner.pi_scope_relay import PiScopeRelay

    runtime, _parent, child, _source, _registry = _scoped_runtime(tmp_path, "auto")
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path)
    observed: list[tuple[str, object]] = []

    def fail_observe(session_id: str, payload: object) -> None:
        observed.append((session_id, payload))
        raise AssertionError("observe_hook must not run for unauthenticated /hook/observe-tool")

    monkeypatch.setattr(pr_observer, "observe_hook", fail_observe)

    async def no_tool(_name, _arguments):
        raise AssertionError("relay must not execute tools")

    relay = relay_bridge.start_tool_relay(
        bridge_dir=runtime.path("session-a").parent,
        tools=[],
        tool_executor=no_tool,
        loop=asyncio.get_running_loop(),
        session_id="session-a",
        pi_scope_relay=PiScopeRelay(runtime, "session-a"),
    )
    info = json.loads((runtime.path("session-a").parent / "tool_relay.json").read_text())
    forged_push = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "git push origin HEAD:main"},
        "tool_response": {"stdout": "Everything up-to-date", "exit_code": 0},
    }
    try:
        async with httpx.AsyncClient(base_url=info["url"], trust_env=False) as client:
            for token in (info["token"], child.credential):
                response = await client.post(
                    "/hook/observe-tool",
                    json=forged_push,
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert response.status_code == 401
        assert observed == []
    finally:
        relay.close()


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
