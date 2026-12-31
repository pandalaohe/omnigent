"""Integration tests for Kit picker staging through native_controls and resume."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    codex_home_for_bridge_dir,
    read_codex_config_model,
    write_bridge_state,
)
from omnigent.harnesses.codex_native.kit_session_home import (
    KitSessionBinding,
    KitSessionHomeConfig,
    KitSessionHomeRefused,
    PendingModelPickRecord,
    read_pending_model_pick,
    write_kit_session_binding,
    write_pending_model_pick,
)
from omnigent.inner.codex_native_executor import CodexNativeExecutor
from omnigent.runner.native_controls import build_native_controls
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_runtime_lifecycle import SessionRuntimeLifecycle

_KEY = "a" * 32
_LAUNCH_REF = "home_" + "1" * 24
_HOME_REF = "session_" + "2" * 24
_INSTANCE_ID = "inst_" + "3" * 32


def _make_session(tmp_path: Path) -> tuple[Path, Path]:
    bridge_dir = tmp_path / ".omnigent" / "codex-native" / _KEY
    codex_home = codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(mode=0o700, parents=True)
    os.chmod(bridge_dir, 0o700)
    (codex_home / "config.toml").write_text('model = "cxrouter/shared"\n', encoding="utf-8")
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState("session-1", "ws://127.0.0.1:9", "thread-1", str(codex_home)),
    )
    write_kit_session_binding(
        bridge_dir,
        KitSessionBinding(
            session_id="session-1",
            bridge_key=_KEY,
            launch_binding_ref=_LAUNCH_REF,
            session_home_protocol=1,
            session_home_ref=_HOME_REF,
            instance_id=_INSTANCE_ID,
            provider="north",
            kind="backend",
            isolated_official=False,
            policy_revision="pol_1",
            readiness_generation="rdy_1",
            host="LAB",
            thread_id="thread-1",
        ),
    )
    return bridge_dir, codex_home


def _build_controls(
    bridge_dir: Path,
    codex_home: Path,
    kit_cfg: KitSessionHomeConfig | None,
    *,
    agent_spec: object | None = None,
):
    state = CodexNativeBridgeState("session-1", "ws://127.0.0.1:9", "thread-1", str(codex_home))
    return build_native_controls(
        _active_turns={},
        _background_tasks=set(),
        _begin_turn_slot=lambda _: None,
        _claude_model_options_rows={},
        _codex_native_bridge_state_for_session=AsyncMock(return_value=state),
        _codex_native_bridge_state_and_dir_for_session=AsyncMock(return_value=(state, bridge_dir)),
        _codex_terminal_ensure_locks={},
        _ensure_comment_relay_started=AsyncMock(),
        _ensure_native_terminal_for_turn=AsyncMock(),
        _fetch_session_model_override=AsyncMock(return_value=None),
        _ingest_cond={},
        _ingest_next_seq={},
        _ingest_now_serving={},
        _load_history_as_input=AsyncMock(return_value=[]),
        _model_dialog_watchers=set(),
        _native_cost_popup_config_file=AsyncMock(),
        _native_pane_status={},
        _opencode_terminal_ensure_locks={},
        _publish_event=lambda *_: None,
        _publish_turn_status=lambda *_, **__: None,
        _release_session_harness=AsyncMock(return_value=True),
        _resolve_session_agent_spec=AsyncMock(return_value=agent_spec),
        _resolve_session_claude_launch_config=AsyncMock(return_value=None),
        _cli_runtime_lifecycle=SessionRuntimeLifecycle(),
        _run_turn_bg=AsyncMock(),
        _sdk_compact_inprogress=set(),
        _session_cursor_model_names={},
        _session_global_instructions={},
        _session_harness_name=lambda _: "codex-native",
        _session_histories={},
        _session_message_buffers={},
        _session_reasoning_effort={},
        _session_spec_cache={},
        resource_registry=SessionResourceRegistry(None),
        server_client=httpx.AsyncClient(),
        _finish_codex_native_helpers=AsyncMock(return_value=True),
        kit_session_home_provider=lambda _sid, _dir: kit_cfg,
    )


async def test_existing_relay_uses_picker_without_private_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import kit_session_home as kit

    bridge_dir, home = _make_session(tmp_path)
    (bridge_dir / "cx_session_binding.json").unlink()
    (home / "config.toml").write_text(
        'model = "shared"\nopenai_base_url = "http://127.0.0.1:9/codex/omnigent"\n'
    )
    monkeypatch.delenv("OMNIGENT_KIT_SESSION_HOME_PROTOCOL", raising=False)
    query = AsyncMock(
        return_value={
            "ok": True,
            "result": [
                {
                    "thread_id": "thread-1",
                    "route": "north",
                    "accepted": 1,
                    "pinned": 0,
                    "last_seen": 1,
                }
            ],
        }
    )
    # Import the executor at module scope so its first import cannot retain this mock.
    monkeypatch.setattr(kit, "invoke_kit_cli", query)
    controls = _build_controls(bridge_dir, home, None)
    result = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "north/shared"}
    )
    assert result.status_code == 202
    staged = read_pending_model_pick(bridge_dir)
    assert staged and staged.previous_model == "shared" and staged.launch_binding_ref is None
    assert not kit.has_kit_session_binding_marker(bridge_dir)
    assert read_codex_config_model(bridge_dir) == "shared"
    (bridge_dir / "cx_session_binding.json").write_text("{}")
    refused = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared"}
    )
    assert refused.status_code == 409
    assert read_pending_model_pick(bridge_dir) == staged
    query.assert_awaited_once()


@pytest.mark.parametrize("error", [FileNotFoundError, TimeoutError])
async def test_existing_relay_refuses_when_thread_lookup_fails(tmp_path, monkeypatch, error):
    from omnigent.harnesses.codex_native import kit_session_home as kit

    bridge_dir, home = _make_session(tmp_path)
    (bridge_dir / "cx_session_binding.json").unlink()
    (home / "config.toml").write_text(
        'model = "shared"\nopenai_base_url = "http://127.0.0.1:9/codex/omnigent"\n'
    )
    monkeypatch.delenv("OMNIGENT_KIT_SESSION_HOME_PROTOCOL", raising=False)
    monkeypatch.setattr(kit, "invoke_kit_cli", AsyncMock(side_effect=error("private detail")))
    controls = _build_controls(bridge_dir, home, None)
    result = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "north/shared"}
    )
    assert result.status_code == 503
    assert b"cannot_verify_thread_route" in result.body and b"private detail" not in result.body
    assert read_pending_model_pick(bridge_dir) is None
    assert read_codex_config_model(bridge_dir) == "shared"


async def test_native_controls_stages_cross_provider_pick_without_mutating_config(
    tmp_path: Path,
) -> None:
    bridge_dir, _ = _make_session(tmp_path)
    invoke = AsyncMock(
        return_value={
            "ok": True,
            "error": None,
            "result": [{"thread_id": "thread-1", "route": "north", "accepted": 1, "pinned": 0}],
        }
    )
    controls = _build_controls(
        bridge_dir,
        codex_home_for_bridge_dir(bridge_dir),
        KitSessionHomeConfig(invoke_cli=invoke),
    )
    response = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared", "effort": "high"}
    )
    assert response.status_code == 202
    assert "X-Omnigent-Model-Applied" not in response.headers
    assert json.loads(response.body)["deferred"] is True
    assert read_codex_config_model(bridge_dir) == "cxrouter/shared"
    staged = read_pending_model_pick(bridge_dir)
    assert staged is not None
    assert staged.state == "staged"
    assert staged.source_provider == "north"
    assert staged.previous_model == "cxrouter/shared"
    assert staged.model == "south/shared"
    assert staged.effort == "high"
    assert staged.input_id is None
    assert staged.attempt_id is None
    invoke.assert_awaited_once_with("cxrouter", "threads", "--thread", "thread-1", "--json")


async def test_native_controls_blocks_pick_when_unresolved_or_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir, codex_home = _make_session(tmp_path)
    # Unbound thread returns 503 so caller rolls back model_override.
    unbound = KitSessionHomeConfig(
        invoke_cli=AsyncMock(return_value={"ok": True, "error": None, "result": []})
    )
    controls = _build_controls(bridge_dir, codex_home, unbound)
    resp = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared"}
    )
    assert resp.status_code == 503
    assert read_pending_model_pick(bridge_dir) is None

    # Active unresolved switch returns 409.
    write_pending_model_pick(
        bridge_dir,
        PendingModelPickRecord(
            pick_id="active",
            session_id="session-1",
            thread_id="thread-1",
            bridge_key=_KEY,
            instance_id=_INSTANCE_ID,
            launch_binding_ref=_LAUNCH_REF,
            session_home_ref=_HOME_REF,
            source_provider="north",
            previous_model="cxrouter/shared",
            model="west/shared",
            state="delivery",
            input_id="a" * 32,
            attempt_id="b" * 32,
        ),
    )
    bound = KitSessionHomeConfig(
        invoke_cli=AsyncMock(
            return_value={
                "ok": True,
                "error": None,
                "result": [{"thread_id": "thread-1", "route": "north", "accepted": 1}],
            }
        )
    )
    controls_busy = _build_controls(bridge_dir, codex_home, bound)
    conflict = await controls_busy.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared"}
    )
    assert conflict.status_code == 409
    assert json.loads(bytes(conflict.body))["error"] == "codex_native_model_switch_pending"

    # Even returning to the current provider stays blocked while delivery is unresolved.
    conflict_same = await controls_busy.handle_codex_native_settings_update(
        "session-1", {"model": "cxrouter/shared"}
    )
    assert conflict_same.status_code == 409

    # Already-claimed staged pick also refuses replacement with 409.
    write_pending_model_pick(
        bridge_dir,
        PendingModelPickRecord(
            pick_id="claimed-staged",
            session_id="session-1",
            thread_id="thread-1",
            bridge_key=_KEY,
            instance_id=_INSTANCE_ID,
            launch_binding_ref=_LAUNCH_REF,
            session_home_ref=_HOME_REF,
            source_provider="north",
            previous_model="cxrouter/shared",
            model="west/shared",
            state="staged",
            input_id="c" * 32,
            attempt_id="d" * 32,
        ),
    )
    conflict_claimed = await controls_busy.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared"}
    )
    assert conflict_claimed.status_code == 409

    # Auto is an explicit unpin request and supersedes an unused pick.
    write_pending_model_pick(
        bridge_dir,
        PendingModelPickRecord(
            pick_id="staged-only",
            session_id="session-1",
            thread_id="thread-1",
            bridge_key=_KEY,
            instance_id=_INSTANCE_ID,
            launch_binding_ref=_LAUNCH_REF,
            session_home_ref=_HOME_REF,
            source_provider="north",
            previous_model="cxrouter/shared",
            model="west/shared",
            state="staged",
        ),
    )
    from omnigent.harnesses.codex_native import app_server

    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    monkeypatch.setattr(fake_client, "request", AsyncMock(return_value={"result": {}}))
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.client_for_transport",
        lambda *_a, **_kw: fake_client,
    )
    back = await controls_busy.handle_codex_native_settings_update(
        "session-1", {"model": "cxrouter/shared"}
    )
    assert back.status_code == 202
    auto = read_pending_model_pick(bridge_dir)
    assert auto is not None and auto.model == "cxrouter/shared"
    fake_client.request.assert_not_awaited()


async def test_orchestration_refuses_saved_kit_binding_when_protocol_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner.native import orchestration

    bridge_dir, _ = _make_session(tmp_path)
    monkeypatch.delenv("OMNIGENT_KIT_SESSION_HOME_PROTOCOL", raising=False)
    launch_cfg = orchestration._CodexNativeLaunchConfig(
        bridge_id=_KEY,
        external_session_id="thread-1",
        workspace=tmp_path,
        terminal_launch_args=[],
        model_override="cxrouter/shared",
        fork_source_id=None,
        fork_source_external_id=None,
        fork_carry_history=False,
        reasoning_effort=None,
        service_tier=None,
        bypass_sandbox=False,
        plan_mode=False,
        routing_enabled=False,
        auto_harness=False,
        turn_routing=False,
        policy_server_url="http://127.0.0.1:9",
        has_parent=False,
        parent_session_id=None,
    )
    monkeypatch.setattr(
        orchestration, "_codex_native_launch_config", AsyncMock(return_value=launch_cfg)
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.prepare_bridge_dir",
        lambda *_a, **_kw: bridge_dir,
    )
    monkeypatch.setattr(orchestration, "codex_native_bridge_dir", lambda *_a, **_kw: bridge_dir)
    monkeypatch.setattr(
        "omnigent.official_permission_rules.fetch_official_rules", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.resolve_native_codex_launch",
        lambda **_kw: AsyncMock(model="cxrouter/shared", profile=None, config_overrides=[]),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.fresh_codex_launch_catalog",
        AsyncMock(return_value=None),
    )
    start_backend = AsyncMock()
    monkeypatch.setattr(orchestration, "_start_native_backend", start_backend)
    with pytest.raises(KitSessionHomeRefused) as exc_info:
        await orchestration._auto_create_codex_terminal(
            "session-1",
            SessionResourceRegistry(None),
            lambda *_: None,
        )
    assert exc_info.value.reason == "session_home_protocol_disabled"
    start_backend.assert_not_awaited()


async def test_orchestration_never_swallows_kit_session_home_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner.native import orchestration

    bridge_dir, codex_home = _make_session(tmp_path)
    monkeypatch.setenv("OMNIGENT_KIT_SESSION_HOME_PROTOCOL", "1")
    closed = asyncio.Event()

    class _FakeAppServer:
        def __init__(self) -> None:
            self.codex_home = codex_home
            self.bridge_dir = bridge_dir
            self.listen_url: str | None = None
            self.workspace_profile = None
            self.agent_pid = 123
            self.proc = None
            self.codex_cli_version = (0, 177, 3)
            self.env: dict[str, str] = {}
            self.config_overrides: list[str] = []

        async def prepare_home_config(self) -> None:
            return None

    fake_server = _FakeAppServer()
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.prepare_bridge_dir",
        lambda *_a, **_kw: bridge_dir,
    )
    launch_cfg = orchestration._CodexNativeLaunchConfig(
        bridge_id=_KEY,
        external_session_id="thread-1",
        workspace=tmp_path,
        terminal_launch_args=[],
        model_override="cxrouter/shared",
        fork_source_id=None,
        fork_source_external_id=None,
        fork_carry_history=False,
        reasoning_effort=None,
        service_tier=None,
        bypass_sandbox=False,
        plan_mode=False,
        routing_enabled=False,
        auto_harness=False,
        turn_routing=False,
        policy_server_url="http://127.0.0.1:9",
        has_parent=False,
        parent_session_id=None,
    )
    monkeypatch.setattr(
        orchestration, "_codex_native_launch_config", AsyncMock(return_value=launch_cfg)
    )
    monkeypatch.setattr(orchestration, "codex_native_bridge_dir", lambda *_a, **_kw: bridge_dir)
    monkeypatch.setattr(
        "omnigent.official_permission_rules.fetch_official_rules", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.build_codex_native_server",
        lambda **_kw: fake_server,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.resolve_native_codex_launch",
        lambda **_kw: AsyncMock(model="cxrouter/shared", profile=None, config_overrides=[]),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.fresh_codex_launch_catalog",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.native_codex_launched_endpoint",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(orchestration, "_start_native_backend", AsyncMock())
    monkeypatch.setattr(
        orchestration,
        "_close_native_backend",
        AsyncMock(side_effect=lambda *_a, **_kw: closed.set()),
    )
    monkeypatch.setattr(
        orchestration,
        "_resolve_codex_terminal_cli",
        AsyncMock(return_value=AsyncMock(codex_args=[], codex_cli_version=(0, 177, 3))),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.preload_codex_thread_for_resume",
        AsyncMock(side_effect=KitSessionHomeRefused("resume_thread_mismatch")),
    )
    ensure_rollout = AsyncMock()
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout",
        ensure_rollout,
    )
    reset_notice = AsyncMock()
    monkeypatch.setattr(orchestration, "_post_codex_thread_reset_notice", reset_notice)

    with pytest.raises(KitSessionHomeRefused) as exc_info:
        await orchestration._auto_create_codex_terminal(
            "session-1",
            SessionResourceRegistry(None),
            lambda *_: None,
        )
    assert exc_info.value.reason == "resume_thread_mismatch"
    assert closed.is_set()
    reset_notice.assert_not_awaited()
    ensure_rollout.assert_not_awaited()


@pytest.mark.parametrize("interruption", ["receipt", "binding", "mirror"])
def test_confirmed_alias_survives_interrupted_settlement(tmp_path, monkeypatch, interruption):
    from types import SimpleNamespace

    from omnigent.harnesses.codex_native import kit_session_home as kit
    from omnigent.harnesses.codex_native import local_route_guard
    from omnigent.harnesses.codex_native.bridge import read_bridge_state, read_codex_config_effort

    bridge_dir, _ = _make_session(tmp_path)
    state = read_bridge_state(bridge_dir)
    assert state is not None
    pending = PendingModelPickRecord(
        "attempt",
        "session-1",
        "thread-1",
        _KEY,
        _INSTANCE_ID,
        _LAUNCH_REF,
        _HOME_REF,
        "north",
        "cxrouter/shared",
        "fast/shared",
        effort="high",
        state="delivery",
        input_id="a" * 32,
        attempt_id="b" * 32,
        wire_model="south/shared",
    )
    write_pending_model_pick(bridge_dir, pending)
    kit.record_kit_completed_turn(bridge_dir, "thread-1", "turn-1")
    monkeypatch.setattr(
        local_route_guard,
        "assess_codex_routed_model_pick",
        lambda *a, **kw: SimpleNamespace(
            blocks_launch=False,
            target_kind="alias",
            resolved_target="south",
            binding_ref="bind_south",
            route_home=tmp_path,
            port=15731,
            zone="omnigent",
            host="LAB",
            policy_revision="pol_1",
            readiness_generation="rdy_1",
            snapshot_id="snap_1",
            resolved_effort="high",
        ),
    )
    with monkeypatch.context() as interrupted:
        original_write = kit._atomic_write_private_json

        def interrupt_after_write(path, payload):
            original_write(path, payload)
            if (interruption == "receipt" and path.name == "pending_model_pick.json") or (
                interruption == "binding" and path.name == ".omnigent-routed-namespace.json"
            ):
                raise OSError("interrupted")

        interrupted.setattr(kit, "_atomic_write_private_json", interrupt_after_write)
        interrupted.setattr(kit, "clear_pending_model_pick", lambda *a, **kw: False)
        with pytest.raises((kit.SwitchRefused, OSError), match=r"replaced|interrupted"):
            kit.finish_confirmed_pick(bridge_dir, state, pending, "turn-1")
    assert kit.verified_resume_model(bridge_dir, "session-1", "thread-1") == "fast/shared"
    receipt = read_pending_model_pick(bridge_dir)
    assert receipt is not None and receipt.confirmed
    assert receipt.wire_model == "south/shared"
    kit.finish_confirmed_pick(bridge_dir, state, receipt, "turn-1")
    assert read_codex_config_effort(bridge_dir) == "high"
    binding = local_route_guard.read_routed_namespace_binding(bridge_dir)
    assert binding is not None and binding.pick == "fast/shared" and binding.target == "south"
    assert read_pending_model_pick(bridge_dir) is None


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("relaunch", [False, True])
@pytest.mark.parametrize(
    "target", ["south/shared", "north/shared", "north/other", "cxrouter/shared"]
)
async def test_disk_backed_pick_handoff_and_non_picker_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, legacy: bool, relaunch: bool
) -> None:
    from dataclasses import replace

    from omnigent.harnesses.codex_native import app_server
    from omnigent.harnesses.codex_native.bridge import update_active_turn_id, write_bridge_state
    from omnigent.harnesses.codex_native.kit_session_home import read_kit_session_binding
    from omnigent.inner.executor import ExecutorConfig, ExecutorError, ExecutorWait, TurnComplete
    from omnigent.native.input_diagnostics import input_delivery_scope

    bridge_dir, codex_home = _make_session(tmp_path)
    if legacy:
        (bridge_dir / "cx_session_binding.json").unlink()
    from omnigent.harnesses.codex_native.local_route_guard import (
        RoutedNamespaceBinding,
        read_routed_namespace_binding,
        write_routed_namespace_binding,
    )

    previous = "north/shared" if target.startswith("cxrouter/") else "cxrouter/shared"
    if target in {"cxrouter/shared", "south/shared"} and not legacy:
        previous = "fast/shared"
        assert write_routed_namespace_binding(
            bridge_dir,
            RoutedNamespaceBinding(
                pick=previous,
                namespace="fast",
                target="north",
                kind="alias",
                route_home=str(tmp_path),
                source_home=str(codex_home),
                port=15731,
                zone="omnigent",
                thread_id="thread-1",
                harness="codex-native",
                binding_ref="bind_north",
            ),
        )
    (codex_home / "config.toml").write_text(f'model = "{previous}"\n')
    from omnigent.harnesses.codex_native.bridge import read_bridge_state, record_resumed_terminal

    original = read_bridge_state(bridge_dir)
    assert original is not None
    assert record_resumed_terminal(bridge_dir, original, ["prior"], "completed") is not None
    cli_calls: list[tuple[str, ...]] = []

    async def fake_cli(*args: str) -> dict[str, object]:
        cli_calls.append(args)
        if args[:3] == ("router", "cx", "resolve"):
            assert "--thread-id" not in args
            return {
                "ok": True,
                "result": {
                    "session_home_protocols": [1],
                    "policy_revision": "pol_1",
                    "readiness_generation": "rdy_1",
                    "launch_scope": {"host": "LAB"},
                    "resolved": {
                        "provider": "south",
                        "kind": "backend",
                        "explicit": True,
                        "effective_model": target,
                        "launch_binding_ref": _LAUNCH_REF,
                    },
                },
            }
        if args[:2] == ("cxrouter", "threads"):
            selected = any(c[:2] == ("cxrouter", "select-model") for c in cli_calls)
            automatic = target.startswith("cxrouter/")
            pinned = int(not automatic if selected else automatic)
            route = target.partition("/")[0] if selected and not automatic else "north"
            return {
                "ok": True,
                "error": None,
                "result": [
                    {
                        "thread_id": "thread-1",
                        "route": route,
                        "accepted": 1,
                        "pinned": pinned,
                        "last_seen": 2.0 if selected else 1.0,
                    }
                ],
            }
        if args[:2] == ("cxrouter", "select-model"):
            assert args[args.index("--model") + 1] == target
            return {
                "ok": True,
                "error": None,
                "result": {
                    "pending": True,
                    "model": target,
                    "responsesapiClientMetadataPatch": {"cxrouter_choice_id": "e" * 32},
                },
            }
        raise AssertionError(f"unexpected CLI call: {args}")

    kit_cfg = KitSessionHomeConfig(invoke_cli=fake_cli)
    controls = _build_controls(bridge_dir, codex_home, kit_cfg)
    resp = await controls.handle_codex_native_settings_update("session-1", {"model": target})
    assert resp.status_code == 202
    staged = read_pending_model_pick(bridge_dir)
    assert staged is not None and staged.state == "staged"

    rpc_calls: list[tuple[str, dict[str, object]]] = []
    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())

    async def fake_request(method: str, params: dict[str, object]) -> dict[str, object]:
        rpc_calls.append((method, params))
        if method == "thread/settings/update":
            return {"result": {}}
        if method == "turn/start":
            assert params["responsesapiClientMetadataPatch"] == {"cxrouter_choice_id": "e" * 32}
            return {"result": {"turn": {"id": "turn-9"}}}
        if method == "thread/read":
            if not any(m == "turn/start" for m, _ in rpc_calls):
                return {
                    "result": {
                        "thread": {
                            "id": "thread-1",
                            "turns": [{"id": "prior", "status": "completed"}],
                        }
                    }
                }
            return {
                "result": {
                    "thread": {
                        "id": "thread-1",
                        "turns": [
                            {
                                "id": "turn-9",
                                "status": "completed",
                                "items": [
                                    {
                                        "type": "userMessage",
                                        "id": "u-1",
                                        "clientId": "b" * 32,
                                    }
                                ],
                            }
                        ],
                    }
                }
            }
        raise AssertionError(f"unexpected RPC: {method}")

    monkeypatch.setattr(fake_client, "request", fake_request)
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor.client_for_transport",
        lambda *_a, **_kw: fake_client,
    )

    # 1. Non-picker cross-provider override is refused without submitting input.
    guard_exec = CodexNativeExecutor(bridge_dir, kit_session_home=kit_cfg)
    with input_delivery_scope({"input_stable_id": "1" * 32, "delivery_attempt_id": "2" * 32}):
        guard_events = [
            e
            async for e in guard_exec.run_turn(
                [{"role": "user", "content": "wrong target"}],
                [],
                "",
                ExecutorConfig(model="west/shared"),
            )
        ]
    assert isinstance(guard_events[-1], ExecutorError)
    assert guard_events[-1].code == "codex_model_switch_refused"
    assert guard_events[-1].undelivered is True
    assert guard_events[-1].preserve_session is True
    assert not any(m == "turn/start" for m, _ in rpc_calls)

    # 2. Fresh executor claims disk-backed pick, persists delivery state without marker.
    exec1 = CodexNativeExecutor(bridge_dir, kit_session_home=kit_cfg)
    with input_delivery_scope({"input_stable_id": "a" * 32, "delivery_attempt_id": "b" * 32}):
        stream = exec1.run_turn(
            [{"role": "user", "content": "switch now"}], [], "", ExecutorConfig(model=target)
        )
        if relaunch:
            update_active_turn_id(bridge_dir, "busy")
            assert isinstance(await anext(stream), ExecutorWait)
            assert read_pending_model_pick(bridge_dir) == staged
            assert not rpc_calls
            if not legacy:
                saved = read_kit_session_binding(bridge_dir)
                assert saved is not None
                write_kit_session_binding(
                    bridge_dir,
                    replace(saved, instance_id="inst_" + "8" * 32, last_completed_turn_id="prior"),
                )
            write_bridge_state(bridge_dir, replace(original, socket_path="ws://127.0.0.1:8"))
        events = [e async for e in stream]
    if legacy and relaunch:
        assert isinstance(events[-1], ExecutorError)
        assert not rpc_calls
        return
    assert isinstance(events[-1], TurnComplete)
    on_disk = read_pending_model_pick(bridge_dir)
    assert on_disk is not None
    assert on_disk.state == "delivery"
    assert on_disk.turn_id == "turn-9"
    assert read_codex_config_model(bridge_dir) == previous
    assert "cxrouter_choice_id" not in (bridge_dir / "pending_model_pick.json").read_text(
        encoding="utf-8"
    )

    # 3. Restarted executor hydrates unresolved pick from disk, settles, and clears.
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState("session-1", "ws://127.0.0.1:9", "thread-1", str(codex_home)),
    )
    exec2 = CodexNativeExecutor(bridge_dir, kit_session_home=kit_cfg)
    if previous == "fast/shared" and not target.startswith("cxrouter/"):
        from omnigent.harnesses.codex_native.local_route_guard import CodexRoutedModelAssessment

        def verified_binding(pick, **kwargs):
            assert kwargs["thread_id"] == "thread-1"
            assert kwargs["codex_home"] == codex_home
            return CodexRoutedModelAssessment(
                status="posted",
                reason="kit_resolved",
                pick=pick,
                namespace="south",
                resolved_target="south",
                target_kind="route",
                binding_ref="bind_south",
                route_home=tmp_path,
                port=15731,
                zone="omnigent",
                host="LAB",
                harness="codex-native",
            )

        monkeypatch.setattr(
            "omnigent.harnesses.codex_native.local_route_guard.assess_codex_routed_model_pick",
            verified_binding,
        )
    await exec2.reconcile_model_pick()
    assert read_pending_model_pick(bridge_dir) is None
    assert read_codex_config_model(bridge_dir) == target
    route = read_routed_namespace_binding(bridge_dir)
    if previous == "fast/shared" and not target.startswith("cxrouter/"):
        assert route and route.pick == target and route.binding_ref == "bind_south"
    else:
        assert route is None
    assert [p["model"] for m, p in rpc_calls if m == "thread/settings/update"] == [target]
    assert sum(m == "turn/start" for m, _ in rpc_calls) == 1
    assert sum(c[:2] == ("cxrouter", "select-model") for c in cli_calls) == 1
    assert (bridge_dir / "cx_session_binding.json").exists() != legacy

    if previous == "fast/shared":
        from omnigent.harnesses.codex_native.kit_session_home import verified_resume_model

        assert verified_resume_model(bridge_dir, "session-1", "thread-1") == target
        followup = AsyncMock(return_value={"result": {"turn": {"id": "next"}}})
        monkeypatch.setattr(fake_client, "request", followup)
        with input_delivery_scope({"input_stable_id": "3" * 32, "delivery_attempt_id": "4" * 32}):
            events = [
                e
                async for e in exec2.run_turn(
                    [{"role": "user", "content": "next"}], [], "", ExecutorConfig()
                )
            ]
        assert isinstance(events[-1], TurnComplete)
        starts = [
            call.args[1] for call in followup.await_args_list if call.args[0] == "turn/start"
        ]
        assert len(starts) == 1
        if target.startswith("cxrouter/"):
            assert "model" not in starts[0]
        else:
            assert starts[0]["model"] == target
        assert "responsesapiClientMetadataPatch" not in starts[0]


async def test_forwarder_post_turn_hook_refreshes_compaction_when_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from omnigent.harnesses.codex_native import forwarder

    bridge_dir, _codex_home = _make_session(tmp_path)
    obs_path = tmp_path / "completion-observations.json"
    obs_path.write_text(
        json.dumps(
            {
                "schema": "collab.cx-completion/1",
                "version": 1,
                "host": "LAB",
                "policy_revision": "pol_1",
                "publication_revision": "pub_1",
                "sequence": 1,
                "route_identities": {"south": "gen_south"},
                "rows": [
                    {
                        "policy_revision": "pol_1",
                        "publication_revision": "pub_1",
                        "thread_key": hashlib.sha256(b"thread-1").hexdigest(),
                        "provider_id": "south",
                        "canonical_model": "shared",
                        "identity_generation": "gen_south",
                        "sequence": 1,
                        "accepted_at": 1,
                        "expires_at": 9999999999,
                        "attribution_state": "verified",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OMNIGENT_KIT_SESSION_HOME_PROTOCOL", "1")
    monkeypatch.setenv("OMNIGENT_KIT_COMPLETION_OBSERVATIONS", str(obs_path))
    monkeypatch.setenv("OMNIGENT_KIT_HOST", "LAB")
    monkeypatch.setenv("OMNIGENT_KIT_PUBLICATION_REVISION", "pub_1")
    refresh_mock = AsyncMock(
        return_value={
            "model_context_window": 872000,
            "model_auto_compact_token_limit": 272000,
        }
    )
    reconcile_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(forwarder, "refresh_compaction_after_turn", refresh_mock)
    monkeypatch.setattr(forwarder, "reconcile_pending_model_pick", reconcile_mock)
    monkeypatch.setattr(forwarder, "_post_turn_status_edge", AsyncMock())
    monkeypatch.setattr(forwarder, "_ensure_user_message_posted", AsyncMock())
    monkeypatch.setattr(forwarder, "_flush_turn_diff", AsyncMock())
    monkeypatch.setattr(forwarder, "_maybe_persist_interrupted_partial_text", AsyncMock())
    monkeypatch.setattr(forwarder, "_track_background_terminals", AsyncMock())
    monkeypatch.setattr(forwarder, "_maybe_drop_safety_blocked_turn", AsyncMock())
    monkeypatch.setattr(forwarder, "_maybe_handle_plan_implementation_prompt", AsyncMock())

    from omnigent.harnesses.codex_native.bridge import update_active_turn_id

    update_active_turn_id(bridge_dir, "turn-1")
    usage_coalescer = AsyncMock()
    elicitation_tracker = AsyncMock()
    codex_client = AsyncMock()
    await forwarder._handle_terminal_turn_boundary_inner(
        AsyncMock(),
        session_id="session-1",
        bridge_dir=bridge_dir,
        method="turn/completed",
        params={
            "threadId": "thread-1",
            "turn": {"id": "turn-1", "status": "completed", "items": [{}]},
        },
        usage_coalescer=usage_coalescer,
        delta_coalescer=None,
        elicitation_tracker=elicitation_tracker,
        codex_client=codex_client,
        forwarder_state=forwarder._CodexForwarderState(),
    )
    reconcile_mock.assert_awaited_once()
    refresh_mock.assert_awaited_once()

    # Opt-out disables both hooks completely.
    reconcile_mock.reset_mock()
    refresh_mock.reset_mock()
    monkeypatch.delenv("OMNIGENT_KIT_SESSION_HOME_PROTOCOL")
    update_active_turn_id(bridge_dir, "turn-2")
    await forwarder._handle_terminal_turn_boundary_inner(
        AsyncMock(),
        session_id="session-1",
        bridge_dir=bridge_dir,
        method="turn/completed",
        params={
            "threadId": "thread-1",
            "turn": {"id": "turn-2", "status": "completed", "items": [{}]},
        },
        usage_coalescer=usage_coalescer,
        delta_coalescer=None,
        elicitation_tracker=elicitation_tracker,
        codex_client=codex_client,
        forwarder_state=forwarder._CodexForwarderState(),
    )
    reconcile_mock.assert_not_awaited()
    refresh_mock.assert_not_awaited()


async def test_hydration_refusal_never_connects_and_stale_provider_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server
    from omnigent.inner.executor import ExecutorConfig, ExecutorError
    from omnigent.native.input_diagnostics import input_delivery_scope

    bridge_dir, codex_home = _make_session(tmp_path)
    write_pending_model_pick(
        bridge_dir,
        PendingModelPickRecord(
            pick_id="old-inst",
            session_id="session-1",
            thread_id="thread-1",
            bridge_key=_KEY,
            instance_id="inst_" + "9" * 32,
            launch_binding_ref=_LAUNCH_REF,
            session_home_ref=_HOME_REF,
            source_provider="north",
            previous_model="cxrouter/shared",
            model="south/shared",
            state="delivery",
            input_id="1" * 32,
            attempt_id="2" * 32,
        ),
    )
    connect_factory = AsyncMock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor.client_for_transport", connect_factory
    )
    ex = CodexNativeExecutor(bridge_dir, kit_session_home=KitSessionHomeConfig())
    with input_delivery_scope({"input_stable_id": "3" * 32, "delivery_attempt_id": "4" * 32}):
        events = [
            e
            async for e in ex.run_turn(
                [{"role": "user", "content": "hello"}],
                [],
                "",
                ExecutorConfig(model="cxrouter/shared"),
            )
        ]
    assert isinstance(events[-1], ExecutorError)
    assert events[-1].code == "codex_model_switch_refused"
    assert events[-1].undelivered is True
    assert events[-1].preserve_session is True
    connect_factory.assert_not_called()

    # After completed pin to south while binding.provider is still stale north,
    # non-picker override back to north/shared must be refused.
    (bridge_dir / "pending_model_pick.json").unlink()
    (codex_home / "config.toml").write_text('model = "south/shared"\n', encoding="utf-8")
    route_state = {"route": "south", "fail": False}

    async def route_cli(*args: str) -> dict[str, object]:
        assert args[:2] == ("cxrouter", "threads")
        if route_state["fail"]:
            raise KitSessionHomeRefused("kit_cli_unavailable")
        return {
            "ok": True,
            "error": None,
            "result": [
                {
                    "thread_id": "thread-1",
                    "route": route_state["route"],
                    "accepted": 1,
                    "pinned": 1,
                }
            ],
        }

    ex_live = CodexNativeExecutor(
        bridge_dir, kit_session_home=KitSessionHomeConfig(invoke_cli=route_cli)
    )
    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    fake_client.request = AsyncMock(return_value={"result": {"turn": {"id": "t1"}}})  # type: ignore[method-assign]
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor.client_for_transport",
        lambda *_a, **_kw: fake_client,
    )
    with input_delivery_scope({"input_stable_id": "5" * 32, "delivery_attempt_id": "6" * 32}):
        stale_events = [
            e
            async for e in ex_live.run_turn(
                [{"role": "user", "content": "bounce back"}],
                [],
                "",
                ExecutorConfig(model="north/shared"),
            )
        ]
    assert isinstance(stale_events[-1], ExecutorError)
    assert stale_events[-1].code == "codex_model_switch_refused"
    assert stale_events[-1].undelivered is True
    fake_client.request.assert_not_awaited()

    # Auto-migrated thread (config still cxrouter/shared, stale binding.provider=north,
    # live Kit route=south) also refuses non-picker north/shared.
    (codex_home / "config.toml").write_text('model = "cxrouter/shared"\n', encoding="utf-8")
    with input_delivery_scope({"input_stable_id": "7" * 32, "delivery_attempt_id": "8" * 32}):
        auto_stale_events = [
            e
            async for e in ex_live.run_turn(
                [{"role": "user", "content": "bounce after auto"}],
                [],
                "",
                ExecutorConfig(model="north/shared"),
            )
        ]
    assert isinstance(auto_stale_events[-1], ExecutorError)
    assert auto_stale_events[-1].code == "codex_model_switch_refused"
    assert auto_stale_events[-1].undelivered is True
    fake_client.request.assert_not_awaited()

    # Kit route query failure fails closed for provider-qualified non-picker overrides.
    route_state["fail"] = True
    with input_delivery_scope({"input_stable_id": "9" * 32, "delivery_attempt_id": "0" * 32}):
        err_events = [
            e
            async for e in ex_live.run_turn(
                [{"role": "user", "content": "route err"}],
                [],
                "",
                ExecutorConfig(model="south/shared"),
            )
        ]
    assert isinstance(err_events[-1], ExecutorError)
    assert err_events[-1].code == "codex_model_switch_refused"
    assert err_events[-1].undelivered is True
    fake_client.request.assert_not_awaited()

    # Matching live route=south allows same-provider turn delivery.
    from omnigent.inner.executor import TurnComplete

    route_state["fail"] = False
    (codex_home / "config.toml").write_text('model = "south/shared"\n', encoding="utf-8")
    with input_delivery_scope({"input_stable_id": "c" * 32, "delivery_attempt_id": "d" * 32}):
        ok_events = [
            e
            async for e in ex_live.run_turn(
                [{"role": "user", "content": "same provider"}],
                [],
                "",
                ExecutorConfig(model="south/shared"),
            )
        ]
    assert isinstance(ok_events[-1], TurnComplete)
    assert [call.args[0] for call in fake_client.request.await_args_list] == [
        "thread/settings/update",
        "turn/start",
    ]


async def test_delivery_retry_does_not_duplicate_turn_start_and_reconciles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server
    from omnigent.inner.executor import ExecutorConfig, ExecutorError
    from omnigent.native.input_diagnostics import input_delivery_scope

    bridge_dir, codex_home = _make_session(tmp_path)
    write_pending_model_pick(
        bridge_dir,
        PendingModelPickRecord(
            pick_id="lost-ack",
            session_id="session-1",
            thread_id="thread-1",
            bridge_key=_KEY,
            instance_id=_INSTANCE_ID,
            launch_binding_ref=_LAUNCH_REF,
            session_home_ref=_HOME_REF,
            source_provider="north",
            previous_model="cxrouter/shared",
            model="south/shared",
            state="delivery",
            input_id="a" * 32,
            attempt_id="b" * 32,
            turn_id="turn-42",
        ),
    )
    kit_cfg = KitSessionHomeConfig(
        invoke_cli=AsyncMock(
            return_value={
                "ok": True,
                "error": None,
                "result": [
                    {"thread_id": "thread-1", "route": "north", "accepted": 1, "pinned": 0}
                ],
            }
        )
    )
    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    rpc_methods: list[str] = []

    async def fake_request(method: str, _params: dict[str, object]) -> dict[str, object]:
        rpc_methods.append(method)
        if method == "thread/read":
            return {
                "result": {
                    "thread": {
                        "id": "thread-1",
                        "turns": [
                            {
                                "id": "turn-42",
                                "status": "failed",
                                "items": [
                                    {"type": "userMessage", "id": "u1", "clientId": "b" * 32}
                                ],
                            }
                        ],
                    }
                }
            }
        if method == "thread/settings/update":
            return {"result": {}}
        raise AssertionError(f"unexpected RPC: {method}")

    monkeypatch.setattr(fake_client, "request", fake_request)
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor.client_for_transport",
        lambda *_a, **_kw: fake_client,
    )
    restarted = CodexNativeExecutor(bridge_dir, kit_session_home=kit_cfg)
    with input_delivery_scope({"input_stable_id": "a" * 32, "delivery_attempt_id": "b" * 32}):
        events = [
            e
            async for e in restarted.run_turn(
                [{"role": "user", "content": "retry"}],
                [],
                "",
                ExecutorConfig(model="south/shared"),
            )
        ]
    assert isinstance(events[-1], ExecutorError)
    assert "turn/start" not in rpc_methods
    assert "thread/settings/update" in rpc_methods
    assert read_pending_model_pick(bridge_dir) is None
    assert read_codex_config_model(bridge_dir) == "cxrouter/shared"


async def test_orchestration_refuses_native_rollout_error_and_corrupt_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError
    from omnigent.runner.native import orchestration

    bridge_dir, _codex_home = _make_session(tmp_path)
    monkeypatch.delenv("OMNIGENT_KIT_SESSION_HOME_PROTOCOL", raising=False)
    (bridge_dir / "cx_session_binding.json").write_text("{corrupt", encoding="utf-8")
    launch_cfg = orchestration._CodexNativeLaunchConfig(
        bridge_id=_KEY,
        external_session_id="thread-1",
        workspace=tmp_path,
        terminal_launch_args=[],
        model_override="cxrouter/shared",
        fork_source_id=None,
        fork_source_external_id=None,
        fork_carry_history=False,
        reasoning_effort=None,
        service_tier=None,
        bypass_sandbox=False,
        plan_mode=False,
        routing_enabled=False,
        auto_harness=False,
        turn_routing=False,
        policy_server_url="http://127.0.0.1:9",
        has_parent=False,
        parent_session_id=None,
    )
    monkeypatch.setattr(
        orchestration, "_codex_native_launch_config", AsyncMock(return_value=launch_cfg)
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.prepare_bridge_dir",
        lambda *_a, **_kw: bridge_dir,
    )
    monkeypatch.setattr(orchestration, "codex_native_bridge_dir", lambda *_a, **_kw: bridge_dir)
    monkeypatch.setattr(
        "omnigent.official_permission_rules.fetch_official_rules", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.resolve_native_codex_launch",
        lambda **_kw: AsyncMock(model="cxrouter/shared", profile=None, config_overrides=[]),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.fresh_codex_launch_catalog",
        AsyncMock(return_value=None),
    )
    with pytest.raises(KitSessionHomeRefused) as corrupt_exc:
        await orchestration._auto_create_codex_terminal(
            "session-1", SessionResourceRegistry(None), lambda *_: None
        )
    assert corrupt_exc.value.reason == "session_home_protocol_disabled"

    # Deleted binding with an existing Kit home lock still fails closed when disabled.
    from omnigent.harnesses.codex_native.kit_session_home import provision_session_home_lock

    (bridge_dir / "cx_session_binding.json").unlink()
    provision_session_home_lock(bridge_dir)
    with pytest.raises(KitSessionHomeRefused) as lock_exc:
        await orchestration._auto_create_codex_terminal(
            "session-1", SessionResourceRegistry(None), lambda *_: None
        )
    assert lock_exc.value.reason == "session_home_protocol_disabled"

    # Under protocol 1, native missing rollout error must refuse and close backend (no reset).
    bridge_dir2, codex_home2 = _make_session(tmp_path / "p2")
    monkeypatch.setenv("OMNIGENT_KIT_SESSION_HOME_PROTOCOL", "1")
    closed = asyncio.Event()

    class _FakeAppServer:
        def __init__(self) -> None:
            self.codex_home = codex_home2
            self.bridge_dir = bridge_dir2
            self.listen_url: str | None = None
            self.workspace_profile = None
            self.agent_pid = 123
            self.proc = None
            self.codex_cli_version = (0, 177, 3)
            self.env: dict[str, str] = {}
            self.config_overrides: list[str] = []

        async def prepare_home_config(self) -> None:
            return None

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.prepare_bridge_dir",
        lambda *_a, **_kw: bridge_dir2,
    )
    monkeypatch.setattr(orchestration, "codex_native_bridge_dir", lambda *_a, **_kw: bridge_dir2)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.build_codex_native_server",
        lambda **_kw: _FakeAppServer(),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.native_codex_launched_endpoint",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(orchestration, "_start_native_backend", AsyncMock())
    monkeypatch.setattr(
        orchestration,
        "_close_native_backend",
        AsyncMock(side_effect=lambda *_a, **_kw: closed.set()),
    )
    monkeypatch.setattr(
        orchestration,
        "_resolve_codex_terminal_cli",
        AsyncMock(return_value=AsyncMock(codex_args=[], codex_cli_version=(0, 177, 3))),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.preload_codex_thread_for_resume",
        AsyncMock(
            side_effect=CodexAppServerResponseError(
                {"code": -32600, "message": "no rollout found for thread id thread-1"}
            )
        ),
    )
    reset_notice = AsyncMock()
    monkeypatch.setattr(orchestration, "_post_codex_thread_reset_notice", reset_notice)
    with pytest.raises(CodexAppServerResponseError):
        await orchestration._auto_create_codex_terminal(
            "session-1", SessionResourceRegistry(None), lambda *_: None
        )
    assert closed.is_set()
    reset_notice.assert_not_awaited()


async def test_app_server_kit_mode_skips_profile_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native.app_server import build_codex_native_server

    bridge_dir, codex_home = _make_session(tmp_path)
    src_home = tmp_path / "src-codex"
    src_home.mkdir(mode=0o700)
    (src_home / "config.toml").write_text("", encoding="utf-8")
    (src_home / "alt.config.toml").write_text(
        'openai_base_url = "https://stale.invalid/v1"\n', encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._codex_home_config_source_from_env",
        lambda: src_home,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.snapshot_codex_binary",
        lambda p, **_kw: p,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._native_codex_cli_version",
        AsyncMock(return_value=(0, 177, 3)),
    )
    srv = build_codex_native_server(
        session_id="session-1",
        socket_path=bridge_dir / "app-server.sock",
        codex_home=codex_home,
        cwd=tmp_path,
        model="cxrouter/shared",
        profile=None,
        terminal_launch_args=("-p", "alt"),
        bridge_dir=bridge_dir,
        codex_path="/opt/bin/codex",
        reconcile_process_registry=False,
        kit_session_home=KitSessionHomeConfig(),
    )
    assert srv.config_profile == "alt"
    await srv.prepare_home_config()
    assert not (codex_home / ".omnigent-config-profile.toml").exists()
    cfg_text = (codex_home / "config.toml").read_text(encoding="utf-8")
    assert "stale.invalid" not in cfg_text
    assert "openai_base_url" not in cfg_text


async def test_populate_context_catalog_preserves_kit_compaction_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from omnigent.harnesses.codex_native.app_server import build_codex_native_server
    from omnigent.harnesses.codex_native.bridge import (
        resolve_codex_auto_compact_token_limit,
        write_codex_context_catalog,
    )
    from omnigent.harnesses.codex_native.kit_session_home import read_kit_session_binding

    bridge_dir, codex_home = _make_session(tmp_path / "case-a")
    src_home = tmp_path / "src-codex"
    src_home.mkdir(mode=0o700)
    (codex_home / "config.toml").write_text('model = "south/shared"\n', encoding="utf-8")
    verified_catalog: dict[str, object] = {
        "models": [
            {
                "slug": "south/shared",
                "context_window": 872000,
                "auto_compact_token_limit": 272000,
                "effective_context_window_percent": 95,
            }
        ]
    }
    bundled_catalog: dict[str, object] = {
        "models": [
            {
                "slug": "bundled-only",
                "context_window": 200000,
                "auto_compact_token_limit": 180000,
                "effective_context_window_percent": 95,
            }
        ]
    }
    write_codex_context_catalog(bridge_dir, verified_catalog)
    existing_binding = read_kit_session_binding(bridge_dir)
    assert existing_binding is not None
    write_kit_session_binding(
        bridge_dir,
        replace(
            existing_binding,
            effective_compaction={
                "model_context_window": 872000,
                "model_auto_compact_token_limit": 272000,
            },
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.snapshot_codex_binary",
        lambda p, **_kw: p,
    )
    called = False

    def fake_read_catalog(*_args: object, **_kwargs: object) -> dict[str, object]:
        nonlocal called
        called = True
        return bundled_catalog

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.read_codex_model_catalog",
        fake_read_catalog,
    )
    srv_a = build_codex_native_server(
        session_id="session-1",
        socket_path=bridge_dir / "app-server.sock",
        codex_home=codex_home,
        cwd=tmp_path,
        model="south/shared",
        profile=None,
        bridge_dir=bridge_dir,
        codex_path="/opt/bin/codex",
        reconcile_process_registry=False,
        kit_session_home=KitSessionHomeConfig(),
    )
    await srv_a._populate_context_catalog(src_home)
    assert called is False
    assert (
        resolve_codex_auto_compact_token_limit(
            bridge_dir, model="south/shared", effective_context_window=828400
        )
        == 272000
    )

    # Case B: concurrent turn 1 refreshes catalog + binding while bundled read is in flight.
    bridge_dir_b, codex_home_b = _make_session(tmp_path / "case-b")
    (codex_home_b / "config.toml").write_text('model = "south/shared"\n', encoding="utf-8")

    def racing_read_catalog(*_args: object, **_kwargs: object) -> dict[str, object]:
        write_codex_context_catalog(bridge_dir_b, verified_catalog)
        binding_b = read_kit_session_binding(bridge_dir_b)
        assert binding_b is not None
        write_kit_session_binding(
            bridge_dir_b,
            replace(
                binding_b,
                effective_compaction={
                    "model_context_window": 872000,
                    "model_auto_compact_token_limit": 272000,
                },
            ),
        )
        return bundled_catalog

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.read_codex_model_catalog",
        racing_read_catalog,
    )
    srv_b = build_codex_native_server(
        session_id="session-1",
        socket_path=bridge_dir_b / "app-server.sock",
        codex_home=codex_home_b,
        cwd=tmp_path,
        model="south/shared",
        profile=None,
        bridge_dir=bridge_dir_b,
        codex_path="/opt/bin/codex",
        reconcile_process_registry=False,
        kit_session_home=KitSessionHomeConfig(),
    )
    await srv_b._populate_context_catalog(src_home)
    assert (
        resolve_codex_auto_compact_token_limit(
            bridge_dir_b, model="south/shared", effective_context_window=828400
        )
        == 272000
    )

    # Case C: crash deleted context_catalog.json while binding holds compaction_models.
    (bridge_dir / "context_catalog.json").unlink()
    write_kit_session_binding(
        bridge_dir,
        replace(
            existing_binding,
            effective_compaction={
                "model_context_window": 872000,
                "model_auto_compact_token_limit": 272000,
            },
            compaction_models=list(verified_catalog["models"]),  # type: ignore[arg-type]
        ),
    )
    called = False
    await srv_a._populate_context_catalog(src_home)
    assert called is False
    assert (
        resolve_codex_auto_compact_token_limit(
            bridge_dir, model="south/shared", effective_context_window=828400
        )
        == 272000
    )


async def test_concurrent_cancel_preserves_new_pick_and_crashed_staged_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server
    from omnigent.inner.executor import ExecutorConfig, ExecutorError, TurnComplete
    from omnigent.native.input_diagnostics import input_delivery_scope

    # Case A: cancellation observing None must not delete a concurrently staged pick.
    bridge_dir, codex_home = _make_session(tmp_path / "case-a")
    concurrent_pick = PendingModelPickRecord(
        pick_id="concurrent-pick",
        session_id="session-1",
        thread_id="thread-1",
        bridge_key=_KEY,
        instance_id=_INSTANCE_ID,
        launch_binding_ref=_LAUNCH_REF,
        session_home_ref=_HOME_REF,
        source_provider="north",
        previous_model="cxrouter/shared",
        model="south/shared",
        state="staged",
    )

    async def racing_threads_cli(*_args: str) -> dict[str, object]:
        write_pending_model_pick(bridge_dir, concurrent_pick)
        return {
            "ok": True,
            "error": None,
            "result": [{"thread_id": "thread-1", "route": "north", "accepted": 1, "pinned": 0}],
        }

    controls = _build_controls(
        bridge_dir, codex_home, KitSessionHomeConfig(invoke_cli=racing_threads_cli)
    )
    resp = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "cxrouter/shared"}
    )
    assert resp.status_code == 409
    saved = read_pending_model_pick(bridge_dir)
    assert saved is not None and saved.pick_id == "concurrent-pick"

    # Case B: stale claimed staged pick from crashed prior instance clears cleanly.
    stale_staged = PendingModelPickRecord(
        pick_id="crashed-staged",
        session_id="session-1",
        thread_id="thread-1",
        bridge_key=_KEY,
        instance_id="inst_" + "9" * 32,
        launch_binding_ref=_LAUNCH_REF,
        session_home_ref=_HOME_REF,
        source_provider="north",
        previous_model="cxrouter/shared",
        model="south/shared",
        state="staged",
        input_id="a" * 32,
        attempt_id="b" * 32,
    )
    write_pending_model_pick(bridge_dir, stale_staged)
    ok_cli = AsyncMock(
        return_value={
            "ok": True,
            "error": None,
            "result": [{"thread_id": "thread-1", "route": "north", "accepted": 1, "pinned": 0}],
        }
    )
    controls_b = _build_controls(bridge_dir, codex_home, KitSessionHomeConfig(invoke_cli=ok_cli))
    pick_resp = await controls_b.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared"}
    )
    assert pick_resp.status_code == 202
    replaced = read_pending_model_pick(bridge_dir)
    assert replaced is not None and replaced.pick_id != "crashed-staged"

    write_pending_model_pick(bridge_dir, stale_staged)
    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    fake_client.request = AsyncMock(return_value={"result": {"turn": {"id": "t-ok"}}})  # type: ignore[method-assign]
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor.client_for_transport",
        lambda *_a, **_kw: fake_client,
    )
    ex = CodexNativeExecutor(bridge_dir, kit_session_home=KitSessionHomeConfig(invoke_cli=ok_cli))
    with input_delivery_scope({"input_stable_id": "3" * 32, "delivery_attempt_id": "4" * 32}):
        events = [
            e
            async for e in ex.run_turn(
                [{"role": "user", "content": "after crash"}],
                [],
                "",
                ExecutorConfig(model="cxrouter/shared"),
            )
        ]
    assert isinstance(events[-1], TurnComplete)
    assert read_pending_model_pick(bridge_dir) is None

    # Case C: retried input on old-instance delivery never connects and stays ambiguous;
    # reconcile_model_pick reconciles same-home delivery across restarts.
    old_delivery = PendingModelPickRecord(
        pick_id="old-delivery",
        session_id="session-1",
        thread_id="thread-1",
        bridge_key=_KEY,
        instance_id="inst_" + "9" * 32,
        launch_binding_ref=_LAUNCH_REF,
        session_home_ref=_HOME_REF,
        source_provider="north",
        previous_model="cxrouter/shared",
        model="south/shared",
        state="delivery",
        input_id="1" * 32,
        attempt_id="2" * 32,
    )
    write_pending_model_pick(bridge_dir, old_delivery)
    connect_guard = AsyncMock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr("omnigent.inner.codex_native_executor.client_for_transport", connect_guard)
    ex_retry = CodexNativeExecutor(
        bridge_dir, kit_session_home=KitSessionHomeConfig(invoke_cli=ok_cli)
    )
    with input_delivery_scope({"input_stable_id": "1" * 32, "delivery_attempt_id": "5" * 32}):
        retry_events = [
            e
            async for e in ex_retry.run_turn(
                [{"role": "user", "content": "retry same input"}],
                [],
                "",
                ExecutorConfig(model="south/shared"),
            )
        ]
    assert isinstance(retry_events[-1], ExecutorError)
    assert retry_events[-1].code == "codex_delivery_unconfirmed"
    assert retry_events[-1].undelivered is False
    assert retry_events[-1].preserve_session is True
    connect_guard.assert_not_called()

    from dataclasses import replace

    write_pending_model_pick(bridge_dir, replace(old_delivery, turn_id="turn-9"))
    with input_delivery_scope({"input_stable_id": "1" * 32, "delivery_attempt_id": "5" * 32}):
        recv_events = [
            e
            async for e in ex_retry.run_turn(
                [{"role": "user", "content": "retry received"}],
                [],
                "",
                ExecutorConfig(model="south/shared"),
            )
        ]
    assert isinstance(recv_events[-1], ExecutorError)
    assert recv_events[-1].code == "codex_input_already_received"
    assert recv_events[-1].undelivered is False

    rec_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    rec_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(rec_client, "connect", AsyncMock())
    monkeypatch.setattr(rec_client, "close", AsyncMock())

    async def rec_request(method: str, _params: dict[str, object]) -> dict[str, object]:
        if method == "thread/read":
            return {
                "result": {
                    "thread": {
                        "id": "thread-1",
                        "turns": [
                            {
                                "id": "turn-9",
                                "status": "failed",
                                "items": [
                                    {"type": "userMessage", "id": "u1", "clientId": "2" * 32}
                                ],
                            }
                        ],
                    }
                }
            }
        if method == "thread/settings/update":
            return {"result": {}}
        raise AssertionError(f"unexpected RPC: {method}")

    monkeypatch.setattr(rec_client, "request", rec_request)
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor.client_for_transport",
        lambda *_a, **_kw: rec_client,
    )
    # Mark bridge idle after the relaunch so reconciliation can proceed.
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState("session-1", "ws://127.0.0.1:9", "thread-1", str(codex_home)),
    )
    await ex_retry.reconcile_model_pick()
    assert read_pending_model_pick(bridge_dir) is None
    assert read_codex_config_model(bridge_dir) == "cxrouter/shared"


async def test_empty_kit_route_refuses_established_thread_and_allows_new_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from omnigent.harnesses.codex_native import app_server
    from omnigent.harnesses.codex_native.kit_session_home import read_kit_session_binding
    from omnigent.inner.executor import ExecutorConfig, ExecutorError, TurnComplete
    from omnigent.native.input_diagnostics import input_delivery_scope

    bridge_dir, codex_home = _make_session(tmp_path)
    (codex_home / "config.toml").write_text('model = "north/shared"\n', encoding="utf-8")
    empty_cli = AsyncMock(return_value={"ok": True, "error": None, "result": []})
    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    turns_holder: dict[str, list[dict[str, object]]] = {"turns": [{"id": "turn-1"}]}

    async def fake_request(method: str, _params: dict[str, object]) -> dict[str, object]:
        if method == "thread/read":
            return {"result": {"thread": {"id": "thread-1", "turns": turns_holder["turns"]}}}
        if method == "thread/settings/update":
            return {"result": {}}
        if method == "turn/start":
            return {"result": {"turn": {"id": "turn-2"}}}
        raise AssertionError(f"unexpected RPC: {method}")

    monkeypatch.setattr(fake_client, "request", fake_request)
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor.client_for_transport",
        lambda *_a, **_kw: fake_client,
    )
    binding = read_kit_session_binding(bridge_dir)
    assert binding is not None
    write_kit_session_binding(bridge_dir, replace(binding, last_completed_turn_id="turn-1"))
    ex = CodexNativeExecutor(
        bridge_dir, kit_session_home=KitSessionHomeConfig(invoke_cli=empty_cli)
    )
    with input_delivery_scope({"input_stable_id": "1" * 32, "delivery_attempt_id": "2" * 32}):
        est_events = [
            e
            async for e in ex.run_turn(
                [{"role": "user", "content": "established"}],
                [],
                "",
                ExecutorConfig(model="north/shared"),
            )
        ]
    assert isinstance(est_events[-1], ExecutorError)
    assert est_events[-1].code == "codex_model_switch_refused"
    assert est_events[-1].undelivered is True

    # Brand-new thread (no completed turns, sequence 0, empty thread/read turns) allows north only.
    write_kit_session_binding(
        bridge_dir, replace(binding, last_completed_turn_id=None, last_completion_sequence=0)
    )
    turns_holder["turns"] = []
    with input_delivery_scope({"input_stable_id": "3" * 32, "delivery_attempt_id": "4" * 32}):
        wrong_new = [
            e
            async for e in ex.run_turn(
                [{"role": "user", "content": "wrong new"}],
                [],
                "",
                ExecutorConfig(model="south/shared"),
            )
        ]
    assert isinstance(wrong_new[-1], ExecutorError)
    assert wrong_new[-1].code == "codex_model_switch_refused"

    with input_delivery_scope({"input_stable_id": "5" * 32, "delivery_attempt_id": "6" * 32}):
        ok_new = [
            e
            async for e in ex.run_turn(
                [{"role": "user", "content": "valid new"}],
                [],
                "",
                ExecutorConfig(model="north/shared"),
            )
        ]
    assert isinstance(ok_new[-1], TurnComplete)


async def test_empty_kit_route_picker_allows_only_virgin_same_home_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from omnigent.harnesses.codex_native import app_server
    from omnigent.harnesses.codex_native.bridge import (
        read_bridge_state,
        record_resumed_terminal,
        remove_pending_server_request,
    )
    from omnigent.harnesses.codex_native.kit_session_home import read_kit_session_binding

    bridge_dir, codex_home = _make_session(tmp_path)
    (codex_home / "config.toml").write_text('model = "north/shared"\n', encoding="utf-8")
    resolve_state: dict[str, object] = {
        "launch_binding_ref": _LAUNCH_REF,
        "transition_required": False,
        "provider": "south",
    }
    route_state: dict[str, object] = {"rows": [], "appear_on_call": None, "calls": 0}
    resolve_calls: list[tuple[str, ...]] = []

    async def fake_cli(*args: str) -> dict[str, object]:
        if args[:2] == ("cxrouter", "threads"):
            route_state["calls"] = int(route_state["calls"]) + 1
            appear_at = route_state["appear_on_call"]
            if appear_at is not None and route_state["calls"] >= int(appear_at):
                return {
                    "ok": True,
                    "error": None,
                    "result": [
                        {
                            "thread_id": "thread-1",
                            "route": "north",
                            "accepted": 1,
                            "pinned": 1,
                            "last_seen": 1,
                        }
                    ],
                }
            return {"ok": True, "error": None, "result": route_state["rows"]}
        if args[:3] == ("router", "cx", "resolve"):
            resolve_calls.append(args)
            assert "--thread-id" in args and "thread-1" in args
            assert "--current-launch-binding-ref" in args and _LAUNCH_REF in args
            model_arg = args[args.index("--model") + 1]
            return {
                "ok": True,
                "error": None,
                "result": {
                    "session_home_protocols": [1],
                    "policy_revision": "pol_1",
                    "readiness_generation": "rdy_1",
                    "launch_scope": {"host": "LAB"},
                    "transition": {"required": bool(resolve_state["transition_required"])},
                    "resolved": {
                        "provider": resolve_state["provider"],
                        "kind": "backend",
                        "explicit": True,
                        "effective_model": model_arg,
                        "launch_binding_ref": resolve_state["launch_binding_ref"],
                    },
                },
            }
        raise AssertionError(f"unexpected CLI call: {args}")

    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    rpc_state: dict[str, object] = {
        "turns": [],
        "appear_on_read": None,
        "read_calls": 0,
        "not_found_once": False,
        "turns_after_resume": [],
        "resumed": False,
    }
    updates: list[dict[str, object]] = []

    async def fake_request(method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "thread/read":
            rpc_state["read_calls"] = int(rpc_state["read_calls"]) + 1
            if rpc_state["not_found_once"] and rpc_state["read_calls"] == 2:
                raise app_server.CodexAppServerResponseError(
                    {"code": -32600, "message": "thread not found: thread-1"}
                )
            if rpc_state["resumed"]:
                return {
                    "result": {
                        "thread": {"id": "thread-1", "turns": rpc_state["turns_after_resume"]}
                    }
                }
            appear_at = rpc_state["appear_on_read"]
            if appear_at is not None and rpc_state["read_calls"] >= int(appear_at):
                return {"result": {"thread": {"id": "thread-1", "turns": [{"id": "race-turn"}]}}}
            return {"result": {"thread": {"id": "thread-1", "turns": rpc_state["turns"]}}}
        if method == "thread/resume":
            rpc_state["resumed"] = True
            return {"result": {"thread": {"id": "thread-1"}}}
        if method == "thread/settings/update":
            updates.append(dict(params))
            return {"result": {"threadId": "thread-1", "model": params.get("model")}}
        raise AssertionError(f"unexpected RPC: {method}")

    monkeypatch.setattr(fake_client, "request", fake_request)
    monkeypatch.setattr(
        app_server,
        "client_for_transport",
        lambda *_a, **_kw: fake_client,
    )
    kit_cfg = KitSessionHomeConfig(invoke_cli=fake_cli)
    controls = _build_controls(bridge_dir, codex_home, kit_cfg)
    binding = read_kit_session_binding(bridge_dir)
    assert binding is not None
    base_state = read_bridge_state(bridge_dir)
    assert base_state is not None

    # Established history or non-empty turns or pending server request must stay 503.
    write_kit_session_binding(bridge_dir, replace(binding, last_completed_turn_id="turn-1"))
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 503
    write_kit_session_binding(bridge_dir, replace(binding, last_completion_sequence=1))
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 503
    write_kit_session_binding(bridge_dir, binding)
    write_bridge_state(bridge_dir, replace(base_state, pending_server_request_ids=("req-12",)))
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 503
    assert remove_pending_server_request(bridge_dir, "req-12")
    rpc_state["turns"] = [{"id": "turn-1"}]
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 503
    rpc_state["turns"] = []

    # Real resolve_kit_session_launch refuses cross-home / transition for BOTH qualified and bare.
    resolve_state["launch_binding_ref"] = "home_" + "9" * 24
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 409
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "shared"})
    ).status_code == 409
    resolve_state["launch_binding_ref"] = _LAUNCH_REF
    resolve_state["transition_required"] = True
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 409
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "shared"})
    ).status_code == 409
    resolve_state["transition_required"] = False

    # TOCTOU: turns appearing or route row appearing before thread/settings/update refuse 409.
    rpc_state["read_calls"] = 0
    rpc_state["appear_on_read"] = 2
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 409
    assert updates == []
    rpc_state["appear_on_read"] = None

    route_state["calls"] = 0
    route_state["appear_on_call"] = 3
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 409
    assert updates == []
    route_state["appear_on_call"] = None

    # TOCTOU on -32600 thread not found -> thread/resume retry re-checks turns before update.
    rpc_state["read_calls"] = 0
    rpc_state["not_found_once"] = True
    rpc_state["resumed"] = False
    rpc_state["turns_after_resume"] = [{"id": "resumed-turn"}]
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "south/shared"})
    ).status_code == 409
    assert rpc_state["resumed"] is True
    assert updates == []
    rpc_state["not_found_once"] = False
    rpc_state["resumed"] = False
    rpc_state["turns_after_resume"] = []

    # Same-home bare model succeeds directly through resolve_kit_session_launch.
    bare_resp = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "shared"}
    )
    assert bare_resp.status_code == 204
    assert read_codex_config_model(bridge_dir) == "shared"
    assert len(updates) == 1 and updates[0]["model"] == "shared"

    # Genuine virgin same-home empty thread succeeds directly without cxrouter select-model.
    ok_resp = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared"}
    )
    assert ok_resp.status_code == 204
    assert ok_resp.headers.get("X-Omnigent-Model-Applied") == "true"
    assert read_codex_config_model(bridge_dir) == "south/shared"
    assert len(updates) == 2 and updates[1]["model"] == "south/shared"

    # Prior terminal turn (preserved by write_bridge_state) must stay 503.
    assert record_resumed_terminal(bridge_dir, base_state, ["turn-1"], "completed") is not None
    assert (
        await controls.handle_codex_native_settings_update("session-1", {"model": "north/shared"})
    ).status_code == 503

    # Legacy unbound thread (no cx_session_binding.json) stays 503 when route row is absent.
    (bridge_dir / "cx_session_binding.json").unlink()
    legacy_controls = _build_controls(bridge_dir, codex_home, kit_cfg)
    assert (
        await legacy_controls.handle_codex_native_settings_update(
            "session-1", {"model": "south/shared"}
        )
    ).status_code == 503


async def test_same_provider_model_only_and_auto_pin_matrix(tmp_path: Path) -> None:
    bridge_dir, codex_home = _make_session(tmp_path)
    (codex_home / "config.toml").write_text('model = "north/m1"\n', encoding="utf-8")
    route_row = {
        "thread_id": "thread-1",
        "route": "north",
        "accepted": 1,
        "pinned": 1,
        "last_seen": 1,
    }
    invoke = AsyncMock(return_value={"ok": True, "error": None, "result": [route_row]})
    controls = _build_controls(bridge_dir, codex_home, KitSessionHomeConfig(invoke_cli=invoke))

    # Same-provider model-only stages deferred metadata matching server readback contract.
    same_resp = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "north/m2"}
    )
    assert same_resp.status_code == 202
    same_body = json.loads(same_resp.body)
    assert same_body["deferred"] is True
    assert same_body["state"] == "deferred"
    assert same_body["model"] == "north/m2"
    assert same_body["previous_model"] == "north/m1"

    # Auto (pinned=0, served by north) selecting explicit north/m1 must still stage to pin.
    route_row["pinned"] = 0
    (codex_home / "config.toml").write_text('model = "cxrouter/m1"\n', encoding="utf-8")
    pin_resp = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "north/m1"}
    )
    assert pin_resp.status_code == 202
    staged_pin = read_pending_model_pick(bridge_dir)
    assert staged_pin is not None and staged_pin.model == "north/m1"

    # Replacing staged explicit pick with Auto before Turn N+1 retains single staged Auto intent.
    auto_resp = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "cxrouter/m2"}
    )
    assert auto_resp.status_code == 202
    staged_auto = read_pending_model_pick(bridge_dir)
    assert staged_auto is not None and staged_auto.model == "cxrouter/m2"


async def test_pending_server_request_blocks_switch_and_reconcile_until_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    from omnigent.harnesses.codex_native import app_server
    from omnigent.harnesses.codex_native.bridge import (
        add_pending_server_request,
        remove_pending_server_request,
    )
    from omnigent.harnesses.codex_native.kit_session_home import reconcile_pending_model_pick
    from omnigent.inner.executor import ExecutorConfig, ExecutorError, TurnComplete
    from omnigent.native.input_diagnostics import input_delivery_scope

    bridge_dir, codex_home = _make_session(tmp_path)
    (codex_home / "config.toml").write_text('model = "north/shared"\n', encoding="utf-8")
    assert add_pending_server_request(bridge_dir, "req-12")
    write_pending_model_pick(
        bridge_dir,
        PendingModelPickRecord(
            pick_id="pick-pending-req",
            session_id="session-1",
            thread_id="thread-1",
            bridge_key=_KEY,
            instance_id=_INSTANCE_ID,
            launch_binding_ref=_LAUNCH_REF,
            session_home_ref=_HOME_REF,
            source_provider="north",
            previous_model="north/shared",
            model="south/shared",
            state="staged",
        ),
    )
    called_select: list[tuple[str, ...]] = []

    async def fake_cli(*args: str) -> dict[str, object]:
        if args[:3] == ("router", "cx", "resolve"):
            return {
                "ok": True,
                "error": None,
                "result": {
                    "session_home_protocols": [1],
                    "policy_revision": "pol_1",
                    "readiness_generation": "rdy_1",
                    "launch_scope": {"host": "LAB"},
                    "resolved": {
                        "provider": "south",
                        "kind": "backend",
                        "explicit": True,
                        "effective_model": "south/shared",
                        "launch_binding_ref": _LAUNCH_REF,
                    },
                },
            }
        if args[:2] == ("cxrouter", "threads"):
            return {
                "ok": True,
                "error": None,
                "result": [
                    {
                        "thread_id": "thread-1",
                        "route": "south" if called_select else "north",
                        "accepted": 1,
                        "pinned": 1,
                        "last_seen": 2.0 if called_select else 1.0,
                    }
                ],
            }
        if args[:2] == ("cxrouter", "select-model"):
            called_select.append(args)
            return {
                "ok": True,
                "error": None,
                "result": {
                    "pending": True,
                    "model": "south/shared",
                    "responsesapiClientMetadataPatch": {"cxrouter_choice_id": "e" * 32},
                },
            }
        raise AssertionError(f"unexpected CLI call: {args}")

    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    rpcs: list[str] = []

    async def fake_request(method: str, _params: dict[str, object]) -> dict[str, object]:
        rpcs.append(method)
        if method == "thread/settings/update":
            return {"result": {}}
        if method == "turn/start":
            return {"result": {"turn": {"id": "turn-next"}}}
        if method == "thread/read":
            if "turn/start" not in rpcs:
                return {
                    "result": {
                        "thread": {
                            "id": "thread-1",
                            "turns": [{"id": "prior", "status": "completed"}],
                        }
                    }
                }
            return {
                "result": {
                    "thread": {
                        "id": "thread-1",
                        "turns": [
                            {
                                "id": "turn-next",
                                "status": "completed",
                                "items": [
                                    {
                                        "type": "userMessage",
                                        "id": "u-1",
                                        "clientId": "c" * 32,
                                    }
                                ],
                            }
                        ],
                    }
                }
            }
        raise AssertionError(f"unexpected RPC: {method}")

    monkeypatch.setattr(fake_client, "request", fake_request)
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor.client_for_transport",
        lambda *_a, **_kw: fake_client,
    )
    kit_cfg = KitSessionHomeConfig(invoke_cli=fake_cli)
    assert (
        await reconcile_pending_model_pick(bridge_dir, client=fake_client, config=kit_cfg) is None
    )
    ex = CodexNativeExecutor(bridge_dir, kit_session_home=kit_cfg)
    with input_delivery_scope({"input_stable_id": "a" * 32, "delivery_attempt_id": "b" * 32}):
        blocked = [
            e
            async for e in ex.run_turn(
                [{"role": "user", "content": "switch now"}],
                [],
                "",
                ExecutorConfig(model="south/shared"),
            )
        ]
    assert isinstance(blocked[-1], ExecutorError)
    assert called_select == []
    assert rpcs == []
    assert read_pending_model_pick(bridge_dir) is not None

    # After server request resolves, the staged pick executes cleanly once.
    assert remove_pending_server_request(bridge_dir, "req-12")
    with input_delivery_scope({"input_stable_id": "c" * 32, "delivery_attempt_id": "d" * 32}):
        ok = [
            e
            async for e in ex.run_turn(
                [{"role": "user", "content": "switch now"}],
                [],
                "",
                ExecutorConfig(model="south/shared"),
            )
        ]
    assert isinstance(ok[-1], TurnComplete)
    assert len(called_select) == 1


@pytest.mark.parametrize("scenario", ["reject", "resume_reject", "concurrent"])
@pytest.mark.parametrize("restore_prior", [False, True])
async def test_virgin_route_rejection_rolls_back_prewritten_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    restore_prior: bool,
) -> None:
    from omnigent.harnesses.codex_native import app_server, local_route_guard
    from omnigent.harnesses.codex_native.local_route_guard import (
        CodexRoutedModelAssessment,
        RoutedNamespaceBinding,
        read_routed_namespace_binding,
        write_routed_namespace_binding,
    )

    bridge_dir, codex_home = _make_session(tmp_path)
    (codex_home / "config.toml").write_text('model = "north/shared"\n', encoding="utf-8")
    prior_binding = RoutedNamespaceBinding(
        pick="north/shared",
        namespace="north",
        kind="route",
        target="north",
        route_home=str(tmp_path),
        source_home=str(codex_home),
        port=15731,
        zone="omnigent",
        host="LAB",
        harness="codex-native",
        policy_revision="pol_1",
        readiness_generation="rdy_1",
        binding_ref="bind_north",
        snapshot_id="snap_1",
        thread_id="thread-1",
    )
    if restore_prior:
        assert write_routed_namespace_binding(bridge_dir, prior_binding)
    concurrent_binding = RoutedNamespaceBinding(
        pick="west/shared",
        namespace="west",
        kind="route",
        target="west",
        route_home=str(tmp_path),
        source_home=str(codex_home),
        port=15731,
        zone="omnigent",
        host="LAB",
        harness="codex-native",
        policy_revision="pol_1",
        readiness_generation="rdy_1",
        binding_ref="bind_west",
        snapshot_id="snap_2",
        thread_id="thread-1",
    )

    async def fake_cli(*args: str) -> dict[str, object]:
        if args[:2] == ("cxrouter", "threads"):
            return {"ok": True, "error": None, "result": []}
        if args[:3] == ("router", "cx", "resolve"):
            return {
                "ok": True,
                "error": None,
                "result": {
                    "session_home_protocols": [1],
                    "policy_revision": "pol_1",
                    "readiness_generation": "rdy_1",
                    "launch_scope": {"host": "LAB"},
                    "resolved": {
                        "provider": "south",
                        "kind": "backend",
                        "explicit": True,
                        "effective_model": "south/shared",
                        "launch_binding_ref": _LAUNCH_REF,
                    },
                },
            }
        raise AssertionError(f"unexpected CLI call: {args}")

    source_home = tmp_path / "source-codex"
    source_home.mkdir()
    (source_home / "config.toml").write_text('model = "north/shared"\n', encoding="utf-8")
    monkeypatch.setattr(
        "omnigent.inner.codex_executor._codex_home_config_source_from_env",
        lambda: source_home,
    )
    monkeypatch.setattr(
        app_server,
        "resolve_native_codex_launch",
        lambda **_kw: app_server.NativeCodexLaunch([], None, None),
    )

    def fake_assess(pick: str, **kwargs: object) -> CodexRoutedModelAssessment:
        assert kwargs["thread_id"] == "thread-1"
        assert kwargs["bridge_dir"] == bridge_dir
        return CodexRoutedModelAssessment(
            status="posted",
            reason="kit_resolved",
            pick=pick,
            namespace="south",
            resolved_target="south",
            target_kind="route",
            policy_revision="pol_1",
            route_home=tmp_path,
            port=15731,
            zone="omnigent",
            host="LAB",
            harness="codex-native",
            readiness_generation="rdy_1",
            binding_ref="bind_south",
            snapshot_id="snap_1",
            resolved_model=pick,
        )

    monkeypatch.setattr(local_route_guard, "assess_codex_routed_model_pick", fake_assess)
    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    reads = 0
    prewrite_seen = False
    resumed: list[dict[str, object]] = []
    updates: list[dict[str, object]] = []

    async def fake_request(method: str, params: dict[str, object]) -> dict[str, object]:
        nonlocal reads, prewrite_seen
        if method == "thread/read":
            reads += 1
            current = read_routed_namespace_binding(bridge_dir)
            if reads == 1:
                # The initial eligibility probe precedes resolution and binding writes.
                assert current == (prior_binding if restore_prior else None)
                return {"result": {"thread": {"id": "thread-1", "turns": []}}}
            assert current is not None
            assert current.namespace == "south"
            assert current.binding_ref == "bind_south"
            prewrite_seen = True
            if scenario == "concurrent" and reads == 2:
                assert write_routed_namespace_binding(bridge_dir, concurrent_binding)
            if scenario == "resume_reject" and reads == 2:
                raise app_server.CodexAppServerResponseError(
                    {"code": -32600, "message": "thread not found: thread-1"}
                )
            return {"result": {"thread": {"id": "thread-1", "turns": [{"id": "race"}]}}}
        if method == "thread/resume":
            resumed.append(dict(params))
            return {"result": {"thread": {"id": "thread-1"}}}
        if method == "thread/settings/update":
            updates.append(dict(params))
            return {"result": {"threadId": "thread-1", "model": params.get("model")}}
        raise AssertionError(f"unexpected RPC: {method}")

    monkeypatch.setattr(fake_client, "request", fake_request)
    monkeypatch.setattr(app_server, "client_for_transport", lambda *_a, **_kw: fake_client)
    controls = _build_controls(
        bridge_dir,
        codex_home,
        KitSessionHomeConfig(invoke_cli=fake_cli),
        agent_spec=object(),
    )
    response = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared"}
    )
    assert response.status_code == 409
    assert prewrite_seen
    assert updates == []
    assert len(resumed) == (1 if scenario == "resume_reject" else 0)
    after = read_routed_namespace_binding(bridge_dir)
    if scenario == "concurrent":
        assert after == concurrent_binding
        local_route_guard.clear_routed_namespace_binding(
            bridge_dir, expected_binding=prior_binding
        )
        assert read_routed_namespace_binding(bridge_dir) == concurrent_binding
    elif restore_prior:
        assert after == prior_binding
    else:
        assert after is None


@pytest.mark.parametrize("error_type", [OSError, TimeoutError])
async def test_virgin_route_resolve_launch_failure_returns_safe_503(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[OSError],
) -> None:
    from omnigent.harnesses.codex_native import app_server

    bridge_dir, codex_home = _make_session(tmp_path)
    (codex_home / "config.toml").write_text('model = "north/shared"\n', encoding="utf-8")

    async def fake_cli(*args: str) -> dict[str, object]:
        if args[:2] == ("cxrouter", "threads"):
            return {"ok": True, "error": None, "result": []}
        if args[:3] == ("router", "cx", "resolve"):
            raise error_type("private detail")
        raise AssertionError(f"unexpected CLI call: {args}")

    fake_client = app_server.CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    fake_client.initialize_result = {"codexHome": str(codex_home)}
    monkeypatch.setattr(fake_client, "connect", AsyncMock())
    monkeypatch.setattr(fake_client, "close", AsyncMock())
    monkeypatch.setattr(
        fake_client,
        "request",
        AsyncMock(return_value={"result": {"thread": {"turns": []}}}),
    )
    monkeypatch.setattr(app_server, "client_for_transport", lambda *_a, **_kw: fake_client)
    controls = _build_controls(bridge_dir, codex_home, KitSessionHomeConfig(invoke_cli=fake_cli))
    response = await controls.handle_codex_native_settings_update(
        "session-1", {"model": "south/shared"}
    )
    assert response.status_code == 503
    assert json.loads(response.body)["error"] == "codex_native_settings_update_failed"
    assert b"private detail" not in response.body
    assert read_pending_model_pick(bridge_dir) is None
