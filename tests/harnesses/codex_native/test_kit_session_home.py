"""Unit tests for protocol 1 private session homes and redacted Kit bindings."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerResponseError,
    preload_codex_thread_for_resume,
)
from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    codex_home_for_bridge_dir,
    resolve_codex_auto_compact_token_limit,
    write_bridge_state,
)
from omnigent.harnesses.codex_native.kit_session_home import (
    KitLaunchPlan,
    KitSessionBinding,
    KitSessionHomeConfig,
    KitSessionHomeRefused,
    PendingModelPickRecord,
    claim_pending_model_pick,
    clear_pending_model_pick,
    has_kit_session_binding_marker,
    kit_session_home_config_from_env,
    provision_session_home_lock,
    publish_verified_resume,
    read_kit_session_binding,
    read_pending_model_pick,
    record_kit_completed_turn,
    refresh_compaction_after_turn,
    resolve_kit_session_launch,
    sanitize_private_launch_config_overrides,
    sanitize_private_launch_extra_args,
    sanitize_private_session_config,
    session_home_preparation_lease,
    stage_pending_model_pick,
    transition_pending_model_pick,
    validate_cross_provider_target,
    verified_resume_model,
    write_kit_session_binding,
    write_pending_model_pick,
)
from omnigent.harnesses.codex_native.session_switch import CompletionScope

_BRIDGE_KEY = "a" * 32
_LAUNCH_REF = "home_" + "1" * 24
_OTHER_LAUNCH_REF = "home_" + "2" * 24
_HOME_REF = "session_" + "3" * 24
_INSTANCE_ID = "inst_" + "4" * 32


def _make_bridge(tmp_path: Path, key: str = _BRIDGE_KEY) -> tuple[Path, Path]:
    bridge_dir = tmp_path / ".omnigent" / "codex-native" / key
    codex_home = codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(mode=0o700, parents=True)
    os.chmod(bridge_dir, 0o700)
    os.chmod(codex_home, 0o700)
    return bridge_dir, codex_home


def _binding(
    *,
    thread_id: str | None = "thread-1",
    last_completed_turn_id: str | None = "turn-1",
    last_completion_sequence: int = 3,
) -> KitSessionBinding:
    return KitSessionBinding(
        session_id="session-1",
        bridge_key=_BRIDGE_KEY,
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
        publication_revision="pub_1",
        thread_id=thread_id,
        last_completed_turn_id=last_completed_turn_id,
        last_completion_sequence=last_completion_sequence,
    )


def _resolve_envelope(
    *,
    protocols: list[int] | None = None,
    launch_binding_ref: str = _LAUNCH_REF,
    transition_required: bool = False,
) -> dict[str, object]:
    result: dict[str, object] = {
        "policy_revision": "pol_1",
        "readiness_generation": "rdy_1",
        "launch_scope": {"host": "LAB", "zone": "omnigent", "harness": "codex-native"},
        "resolved": {
            "provider": "north",
            "kind": "backend",
            "explicit": False,
            "effective_model": "cxrouter/shared",
            "launch_binding_ref": launch_binding_ref,
            "effective_limits": {"auto_compact_token_limit": 550000},
        },
        "transition": {
            "required": transition_required,
            "kind": "explicit_switch" if transition_required else "same_instance",
        },
    }
    if protocols is not None:
        result["session_home_protocols"] = protocols
    return {"ok": True, "error": None, "result": result}


def test_provision_lock_and_busy_lease(tmp_path: Path) -> None:
    bridge_dir, _ = _make_bridge(tmp_path)
    lock_path = provision_session_home_lock(bridge_dir)
    info = lock_path.lstat()
    assert stat.S_ISREG(info.st_mode)
    assert info.st_size == 0
    assert (info.st_mode & 0o077) == 0

    with session_home_preparation_lease(bridge_dir) as held:
        assert held == lock_path
        with pytest.raises(KitSessionHomeRefused) as exc_info:
            with session_home_preparation_lease(bridge_dir):
                pass
        assert exc_info.value.reason == "session_home_busy"
    # Lock persists after lease release and can be acquired again.
    assert lock_path.exists()
    with session_home_preparation_lease(bridge_dir):
        pass


def test_sanitize_private_config_strips_forbidden_keys_and_returns_digest(tmp_path: Path) -> None:
    _, codex_home = _make_bridge(tmp_path)
    config_path = codex_home / "config.toml"
    config_path.write_text(
        "\n".join(
            [
                'model_reasoning_effort = "high"',
                'profile = "legacy"',
                'openai_base_url = "https://other.invalid/v1"',
                'sqlite_home = "/opt/shared"',
                'model_provider = "custom"',
                'cli_auth_credentials_store = "keychain"',
                'chatgpt_base_url = "https://chat.invalid"',
                'codex_home = "/opt/shared"',
                "[model_providers.custom]",
                'base_url = "https://other.invalid/v1"',
                "[mcp_servers.omnigent]",
                'command = "omnigent"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    os.chmod(config_path, 0o644)
    digest = sanitize_private_session_config(codex_home)
    raw = config_path.read_bytes()
    assert digest == hashlib.sha256(raw).hexdigest()
    assert (config_path.lstat().st_mode & 0o077) == 0
    text = raw.decode("utf-8")
    assert 'model_reasoning_effort = "high"' in text
    assert "[mcp_servers.omnigent]" in text
    for forbidden in (
        "profile",
        "openai_base_url",
        "sqlite_home",
        "model_provider",
        "cli_auth_credentials_store",
        "chatgpt_base_url",
        "codex_home",
        "model_providers",
    ):
        assert forbidden not in text


def test_sanitize_private_config_refuses_symlink(tmp_path: Path) -> None:
    _, codex_home = _make_bridge(tmp_path)
    target = tmp_path / "other.toml"
    target.write_text('model_reasoning_effort = "low"\n', encoding="utf-8")
    (codex_home / "config.toml").symlink_to(target)
    with pytest.raises(KitSessionHomeRefused) as exc_info:
        sanitize_private_session_config(codex_home)
    assert exc_info.value.reason == "session_config_mismatch"


def test_sanitize_launch_args_and_overrides() -> None:
    raw_args = [
        "-m",
        "other/model",
        "--profile=work",
        "-pfast",
        "-c",
        "sqlite_home='/opt/shared'",
        "--config=MODEL_PROVIDER='other'",
        "-c",
        'model_reasoning_effort="low"',
        "-c",
        'developer_instructions="keep"',
        "--listen",
        "ws://127.0.0.1:1234",
    ]
    assert sanitize_private_launch_extra_args(raw_args) == [
        "-c",
        'developer_instructions="keep"',
        "--listen",
        "ws://127.0.0.1:1234",
    ]
    assert sanitize_private_launch_config_overrides(
        [
            'openai_base_url="https://x.invalid"',
            'model="north/shared"',
            'profiles.a="x"',
            'developer_instructions="keep"',
        ]
    ) == ['developer_instructions="keep"']


def test_binding_and_pending_pick_redaction_and_turn_tracking(tmp_path: Path) -> None:
    bridge_dir, _ = _make_bridge(tmp_path)
    binding = _binding()
    write_kit_session_binding(bridge_dir, binding)
    loaded = read_kit_session_binding(bridge_dir)
    assert loaded == binding
    raw_binding = (bridge_dir / "cx_session_binding.json").read_text(encoding="utf-8")
    assert "codex_home" not in raw_binding and "account_id" not in raw_binding
    assert ((bridge_dir / "cx_session_binding.json").lstat().st_mode & 0o077) == 0

    record_kit_completed_turn(bridge_dir, "thread-1", "turn-2")
    updated = read_kit_session_binding(bridge_dir)
    assert updated is not None and updated.last_completed_turn_id == "turn-2"

    # Mismatched bridge directory name refuses read.
    other_dir, _ = _make_bridge(tmp_path, key="b" * 32)
    write_kit_session_binding(other_dir, binding)
    assert read_kit_session_binding(other_dir) is None

    # Choice marker must never hit disk.
    bad_pick = PendingModelPickRecord(
        pick_id="p1",
        session_id="session-1",
        thread_id="thread-1",
        bridge_key=_BRIDGE_KEY,
        instance_id=_INSTANCE_ID,
        launch_binding_ref=_LAUNCH_REF,
        session_home_ref=_HOME_REF,
        source_provider="north",
        previous_model="cxrouter/shared",
        model="south/shared",
        metadata={"cxrouter_choice_id": "0" * 32},
    )
    with pytest.raises(KitSessionHomeRefused) as exc_info:
        write_pending_model_pick(bridge_dir, bad_pick)
    assert exc_info.value.reason == "choice_marker_persistence_forbidden"

    good_pick = PendingModelPickRecord(
        pick_id="p2",
        session_id="session-1",
        thread_id="thread-1",
        bridge_key=_BRIDGE_KEY,
        instance_id=_INSTANCE_ID,
        launch_binding_ref=_LAUNCH_REF,
        session_home_ref=_HOME_REF,
        source_provider="north",
        previous_model="cxrouter/shared",
        model="south/shared",
    )
    write_pending_model_pick(bridge_dir, good_pick)
    assert read_pending_model_pick(bridge_dir) == good_pick
    clear_pending_model_pick(bridge_dir, pick_id="other")
    assert read_pending_model_pick(bridge_dir) == good_pick
    clear_pending_model_pick(bridge_dir, pick_id="p2")
    assert read_pending_model_pick(bridge_dir) is None


def test_validate_cross_provider_target() -> None:
    assert validate_cross_provider_target(
        source_provider="north",
        previous_model="cxrouter/shared",
        target_model="south/shared",
    )
    assert validate_cross_provider_target(
        source_provider="north",
        previous_model="cxrouter/shared",
        target_model="north/shared",
    )
    assert validate_cross_provider_target(
        source_provider="north",
        previous_model="cxrouter/shared",
        target_model="cxrouter/shared",
    )
    assert not validate_cross_provider_target(
        source_provider="north",
        previous_model="west/shared",
        target_model="south/shared",
    )


def test_resume_requires_same_origin_and_matching_history(tmp_path: Path) -> None:
    bridge_dir, home = _make_bridge(tmp_path)
    previous = _binding()
    write_kit_session_binding(bridge_dir, previous)
    (home / "config.toml").write_text('model = "cxrouter/shared"\n')
    assert verified_resume_model(bridge_dir, "session-1", "thread-1") == "cxrouter/shared"
    with pytest.raises(KitSessionHomeRefused, match="resume_thread_mismatch"):
        verified_resume_model(bridge_dir, "session-1", "foreign")
    candidate = replace(previous, instance_id="inst_" + "9" * 32)
    for invalid in (
        previous,
        replace(candidate, last_completed_turn_id="another"),
        replace(candidate, session_home_ref="session_" + "5" * 24),
        replace(candidate, launch_binding_ref="home_" + "6" * 24),
        replace(candidate, thread_id="another"),
    ):
        with pytest.raises(KitSessionHomeRefused, match="resume_binding_changed"):
            publish_verified_resume(bridge_dir, previous, invalid)
        assert read_kit_session_binding(bridge_dir) == previous
    publish_verified_resume(bridge_dir, previous, candidate)
    assert read_kit_session_binding(bridge_dir) == candidate
    with pytest.raises(KitSessionHomeRefused, match="resume_binding_changed"):
        publish_verified_resume(
            bridge_dir, previous, replace(candidate, instance_id="inst_" + "7" * 32)
        )


async def test_resolve_kit_session_launch_fail_closed(tmp_path: Path) -> None:
    bridge_dir, _ = _make_bridge(tmp_path)

    # Missing saved binding on resume refuses immediately.
    cfg = KitSessionHomeConfig(invoke_cli=AsyncMock(return_value=_resolve_envelope(protocols=[1])))
    with pytest.raises(KitSessionHomeRefused) as missing:
        await resolve_kit_session_launch(
            cfg, model="cxrouter/shared", bridge_dir=bridge_dir, thread_id="thread-1"
        )
    assert missing.value.reason == "session_binding_missing"

    # Missing protocol 1 refuses without shared fallback.
    no_proto = KitSessionHomeConfig(
        invoke_cli=AsyncMock(return_value=_resolve_envelope(protocols=[]))
    )
    with pytest.raises(KitSessionHomeRefused) as unsupported:
        await resolve_kit_session_launch(no_proto, model="cxrouter/shared", bridge_dir=bridge_dir)
    assert unsupported.value.reason == "unsupported_session_home_protocol"

    # Cross-identity resume refuses and preserves original thread.
    cross = KitSessionHomeConfig(
        invoke_cli=AsyncMock(
            return_value=_resolve_envelope(
                protocols=[1],
                launch_binding_ref=_OTHER_LAUNCH_REF,
                transition_required=True,
            )
        )
    )
    with pytest.raises(KitSessionHomeRefused) as mismatch:
        await resolve_kit_session_launch(
            cross,
            model="south/shared",
            bridge_dir=bridge_dir,
            thread_id="thread-1",
            saved_binding=_binding(),
        )
    assert mismatch.value.reason == "cross_identity_resume_refused"

    # Matching resolve parses launch_scope.host and resolved.effective_model.
    plan = await resolve_kit_session_launch(
        cfg,
        model="cxrouter/shared",
        bridge_dir=bridge_dir,
        thread_id="thread-1",
        saved_binding=_binding(),
    )
    assert isinstance(plan, KitLaunchPlan)
    assert plan.host == "LAB"
    assert plan.model == "cxrouter/shared"
    assert plan.session_home_protocols == (1,)


async def test_refresh_compaction_after_turn_updates_catalog_and_binding(tmp_path: Path) -> None:
    bridge_dir, codex_home = _make_bridge(tmp_path)
    (codex_home / "config.toml").write_text("", encoding="utf-8")
    write_kit_session_binding(bridge_dir, _binding())
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState("session-1", "ws://127.0.0.1:9", "thread-1", str(codex_home)),
    )
    obs_path = tmp_path / "completion-observations.json"
    row = {
        "policy_revision": "pol_1",
        "publication_revision": "pub_1",
        "thread_key": hashlib.sha256(b"thread-1").hexdigest(),
        "provider_id": "south",
        "canonical_model": "shared",
        "identity_generation": "gen_south",
        "sequence": 4,
        "accepted_at": 98,
        "expires_at": 120,
        "attribution_state": "verified",
        "pool_id": "pool-south",
    }
    obs_path.write_text(
        json.dumps(
            {
                "schema": "collab.cx-completion/1",
                "version": 1,
                "host": "LAB",
                "policy_revision": "pol_1",
                "publication_revision": "pub_1",
                "sequence": 4,
                "route_identities": {"south": "gen_south"},
                "rows": [row],
            }
        ),
        encoding="utf-8",
    )
    fetch = AsyncMock(
        return_value={
            "models": [
                {
                    "slug": "cxrouter/shared",
                    "context_window": 872000,
                    "effective_context_window_percent": 95,
                    "auto_compact_token_limit": 550000,
                },
                {
                    "slug": "south/shared",
                    "context_window": 872000,
                    "effective_context_window_percent": 95,
                    "auto_compact_token_limit": 272000,
                },
            ]
        }
    )
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    client.initialize_result = {"codexHome": str(codex_home)}
    request = AsyncMock(
        return_value={
            "result": {
                "thread": {
                    "id": "thread-1",
                    "modelProvider": "openai",
                    "turns": [{"id": "turn-1", "status": "completed"}],
                }
            }
        }
    )
    client.request = request  # type: ignore[method-assign]
    cfg = KitSessionHomeConfig(
        completion_observations_path=obs_path,
        registered_pools={"south": "pool-south"},
        fetch_models=fetch,
    )
    # Wrong pool fails closed.
    bad_pool = KitSessionHomeConfig(
        completion_observations_path=obs_path,
        registered_pools={"south": "pool-other"},
        fetch_models=fetch,
    )
    assert (
        await refresh_compaction_after_turn(
            bridge_dir,
            client=client,
            config=bad_pool,
            status="completed",
            model="cxrouter/shared",
            now=100,
        )
        is None
    )
    fetch.assert_not_awaited()

    # Failed turn never borrows prior completion.
    assert (
        await refresh_compaction_after_turn(
            bridge_dir,
            client=client,
            config=cfg,
            status="failed",
            model="cxrouter/shared",
            now=100,
        )
        is None
    )

    refreshed = await refresh_compaction_after_turn(
        bridge_dir, client=client, config=cfg, status="completed", model="cxrouter/shared", now=100
    )
    assert refreshed == {
        "model_context_window": 872000,
        "model_auto_compact_token_limit": 272000,
    }
    request.assert_awaited_once_with(
        "thread/resume",
        {
            "threadId": "thread-1",
            "config": {"model_context_window": 872000, "model_auto_compact_token_limit": 272000},
        },
    )
    assert (
        resolve_codex_auto_compact_token_limit(
            bridge_dir, model="cxrouter/shared", effective_context_window=828400
        )
        == 272000
    )
    assert (
        resolve_codex_auto_compact_token_limit(
            bridge_dir, model="south/shared", effective_context_window=828400
        )
        == 272000
    )
    saved = read_kit_session_binding(bridge_dir)
    assert saved is not None
    assert saved.provider == "south"
    assert saved.last_completion_sequence == 4
    assert saved.effective_compaction == refreshed


async def test_preload_strict_identity_and_turn_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    monkeypatch.setattr(client, "connect", AsyncMock())
    monkeypatch.setattr(client, "close", AsyncMock())

    async def fake_request(method: str, params: dict[str, object]) -> dict[str, object]:
        calls.append((method, params))
        if method == "config/read":
            return {"result": {"config": {}}}
        return {
            "result": {
                "thread": {
                    "id": "thread-1",
                    "turns": [{"id": "turn-wrong", "status": "completed"}],
                }
            }
        }

    monkeypatch.setattr(client, "request", fake_request)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.client_for_transport",
        lambda *args, **kwargs: client,
    )
    with pytest.raises(KitSessionHomeRefused) as exc_info:
        await preload_codex_thread_for_resume(
            "ws://127.0.0.1:9",
            "thread-1",
            cwd=tmp_path,
            compaction_overrides={
                "model_context_window": 872000,
                "model_auto_compact_token_limit": 272000,
            },
            expected_last_turn_id="turn-1",
            strict_identity=True,
        )
    assert exc_info.value.reason == "resume_thread_mismatch"
    resume_calls = [(m, p) for m, p in calls if m == "thread/resume"]
    assert len(resume_calls) == 1
    assert "excludeTurns" not in resume_calls[0][1]
    assert resume_calls[0][1]["config"] == {
        "model_context_window": 872000,
        "model_auto_compact_token_limit": 272000,
    }

    # Provider error under strict_identity raises without restamping.
    async def refuse_provider(method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "config/read":
            return {"result": {"config": {}}}
        raise CodexAppServerResponseError(
            {"code": -32600, "message": "model_provider mismatch; expected 'other'"}
        )

    monkeypatch.setattr(client, "request", refuse_provider)
    with pytest.raises(CodexAppServerResponseError):
        await preload_codex_thread_for_resume(
            "ws://127.0.0.1:9",
            "thread-1",
            cwd=tmp_path,
            rollout_path=Path("/opt/work/never-touched.jsonl"),
            strict_identity=True,
        )
    assert asyncio.iscoroutinefunction(preload_codex_thread_for_resume)


def test_kit_session_home_config_from_env() -> None:
    assert kit_session_home_config_from_env({}) is None
    assert kit_session_home_config_from_env({"OMNIGENT_KIT_SESSION_HOME_PROTOCOL": "2"}) is None
    cfg = kit_session_home_config_from_env(
        {
            "OMNIGENT_KIT_SESSION_HOME_PROTOCOL": "1",
            "OMNIGENT_KIT_COMMAND_JSON": json.dumps(
                ["/opt/kit/python", "-m", "example_kit", "roundtrip"]
            ),
            "OMNIGENT_KIT_ENV_JSON": json.dumps({"XDG_STATE_HOME": "/opt/kit/state"}),
            "OMNIGENT_KIT_ROUTE_HOME": "/opt/kit/cxrouter",
            "OMNIGENT_KIT_RELAY_MODELS_URL": "http://127.0.0.1:4321/codex/omnigent",
            "OMNIGENT_KIT_HOST": "LAB",
            "OMNIGENT_KIT_PUBLICATION_REVISION": "pub_9",
            "OMNIGENT_KIT_REGISTERED_POOLS_JSON": json.dumps({"south": "pool-south"}),
            "OMNIGENT_KIT_CODEX_BIN": "/opt/kit/codex",
        }
    )
    assert cfg is not None
    assert cfg.kit_command == ("/opt/kit/python", "-m", "example_kit", "roundtrip")
    assert cfg.env == {"XDG_STATE_HOME": "/opt/kit/state"}
    assert cfg.route_home == Path("/opt/kit/cxrouter")
    assert cfg.completion_observations_path == Path(
        "/opt/kit/cxrouter/completion-observations.json"
    )
    assert cfg.registered_pools == {"south": "pool-south"}
    assert cfg.expected_host == "LAB"
    assert cfg.expected_publication_revision == "pub_9"
    assert cfg.codex_bin == "/opt/kit/codex"

    for bad_env in (
        {"OMNIGENT_KIT_SESSION_HOME_PROTOCOL": "1", "OMNIGENT_KIT_COMMAND_JSON": "[]"},
        {"OMNIGENT_KIT_SESSION_HOME_PROTOCOL": "1", "OMNIGENT_KIT_ENV_JSON": "{bad"},
        {
            "OMNIGENT_KIT_SESSION_HOME_PROTOCOL": "1",
            "OMNIGENT_KIT_REGISTERED_POOLS_JSON": '{"south": 123}',
        },
    ):
        with pytest.raises(KitSessionHomeRefused) as exc_info:
            kit_session_home_config_from_env(bad_env)
        assert exc_info.value.reason == "invalid_kit_session_home_config"


def test_completion_scope_registered_pools() -> None:
    row = {
        "policy_revision": "pol_1",
        "publication_revision": "pub_1",
        "thread_key": hashlib.sha256(b"thread-1").hexdigest(),
        "provider_id": "south",
        "canonical_model": "shared",
        "identity_generation": "gen_south",
        "sequence": 2,
        "accepted_at": 10,
        "expires_at": 100,
        "attribution_state": "verified",
        "pool_id": "pool-south",
    }
    snap: dict[str, object] = {
        "schema": "collab.cx-completion/1",
        "version": 1,
        "host": "LAB",
        "policy_revision": "pol_1",
        "publication_revision": "pub_1",
        "sequence": 2,
        "route_identities": {"south": "gen_south"},
        "rows": [row],
    }
    matching = CompletionScope(
        host="LAB",
        policy_revision="pol_1",
        publication_revision="pub_1",
        sequence=1,
        thread_id="thread-1",
        model="cxrouter/shared",
        identities={"south": "gen_south"},
        registered_pools={"south": "pool-south"},
    )
    assert matching.completed_provider(snap, now=50, status="completed") == "south"
    mismatched = CompletionScope(
        host="LAB",
        policy_revision="pol_1",
        publication_revision="pub_1",
        sequence=1,
        thread_id="thread-1",
        model="cxrouter/shared",
        identities={"south": "gen_south"},
        registered_pools={"south": "pool-other"},
    )
    assert mismatched.completed_provider(snap, now=50, status="completed") is None


def test_isolated_official_auth_symlink_preserved_and_default_never_copied(tmp_path: Path) -> None:
    from omnigent.inner.codex_executor import _populate_codex_home_config

    source_home = tmp_path / "default-codex"
    source_home.mkdir(mode=0o700)
    (source_home / "config.toml").write_text('model = "alpha/demo"\n', encoding="utf-8")
    (source_home / "auth.json").write_text('{"token":"default-unused"}\n', encoding="utf-8")

    # 1. Credential-free private home never copies default auth.json.
    _, backend_home = _make_bridge(tmp_path, "b" * 32)
    _populate_codex_home_config(
        backend_home,
        source_home,
        minimal_config=True,
        include_credentials=False,
    )
    assert not (backend_home / "auth.json").exists()
    assert not (backend_home / "auth.json").is_symlink()

    # 2. Named isolated Official profile direct symlink stays intact untouched.
    official_profile = tmp_path / "official-profile"
    official_profile.mkdir(mode=0o700)
    official_auth = official_profile / "auth.json"
    official_auth.write_text('{"token":"profile-fixture"}\n', encoding="utf-8")
    os.chmod(official_auth, 0o600)

    _, official_home = _make_bridge(tmp_path, "c" * 32)
    link_path = official_home / "auth.json"
    link_path.symlink_to(official_auth)
    _populate_codex_home_config(
        official_home,
        source_home,
        minimal_config=True,
        include_credentials=False,
    )
    assert link_path.is_symlink()
    assert os.readlink(link_path) == str(official_auth)
    sanitize_private_session_config(official_home)
    assert link_path.is_symlink()
    assert os.readlink(link_path) == str(official_auth)


async def test_launch_expected_binding_ref_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native.kit_session_home import KitManagedAppServerLaunch

    bridge_dir, _ = _make_bridge(tmp_path)
    config_sha = "f" * 64
    captured_args: list[tuple[str, ...]] = []

    class _FakeProc:
        def __init__(self, args: tuple[str, ...], ready_ref: str) -> None:
            captured_args.append(args)
            self.returncode: int | None = None
            control_idx = args.index("--control-file") + 1
            control_path = Path(args[control_idx])
            control_path.write_text(
                json.dumps(
                    {
                        "schema": "collab.cx-launch-event/1",
                        "event": "ready",
                        "session_home_protocol": 1,
                        "session_home_ref": _HOME_REF,
                        "instance_id": "inst_" + "9" * 32,
                        "launch_binding_ref": ready_ref,
                        "handshake": {"account_verified": True},
                        "policy_revision": "pol_1",
                        "readiness_generation": "rdy_1",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

        def send_signal(self, _sig: int) -> None:
            self.returncode = 0

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    ready_ref_holder = [_LAUNCH_REF]

    async def fake_spawn(*args: str, **_kwargs: object) -> _FakeProc:
        return _FakeProc(tuple(args), ready_ref_holder[0])

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_spawn)
    cfg = KitSessionHomeConfig(kit_command=("example_kit",))

    # 1. Fresh non-isolated backend omits --expected-launch-binding-ref but validates ready event.
    backend_plan = KitLaunchPlan(
        host="LAB",
        policy_revision="pol_1",
        readiness_generation="rdy_1",
        launch_binding_ref=_LAUNCH_REF,
        provider="north",
        kind="backend",
        isolated_official=False,
        model="cxrouter/shared",
        explicit=False,
        effective_limits={},
        session_home_protocols=(1,),
        transition_required=False,
        transition_kind=None,
    )
    launch1 = KitManagedAppServerLaunch(
        config=cfg,
        bridge_dir=bridge_dir,
        plan=backend_plan,
        config_sha256=config_sha,
        listen_url="ws://127.0.0.1:9",
        codex_path="/opt/bin/codex",
    )
    await launch1.start()
    await launch1.close()
    assert "--expected-launch-binding-ref" not in captured_args[-1]

    # 2. Fresh isolated Official launch includes --expected-launch-binding-ref.
    official_env = _resolve_envelope(protocols=[1])
    official_env["result"]["resolved"]["kind"] = "official"  # type: ignore[index]
    official_env["result"]["resolved"]["binding_ref"] = "bind_official"  # type: ignore[index]
    official_plan = await resolve_kit_session_launch(
        KitSessionHomeConfig(invoke_cli=AsyncMock(return_value=official_env)),
        model="official/shared",
        bridge_dir=bridge_dir,
    )
    assert official_plan.isolated_official is True
    launch2 = KitManagedAppServerLaunch(
        config=cfg,
        bridge_dir=bridge_dir,
        plan=official_plan,
        config_sha256=config_sha,
        listen_url="ws://127.0.0.1:9",
        codex_path="/opt/bin/codex",
    )
    await launch2.start()
    assert launch2.ready_event is not None
    for mismatch in (
        {"handshake": {"account_verified": False}},
        {"readiness_generation": "other"},
        {"policy_revision": "other"},
    ):
        with pytest.raises(KitSessionHomeRefused, match="session_profile_unverified"):
            launch2._validate_ready_event({**launch2.ready_event, **mismatch}, _LAUNCH_REF)
    await launch2.close()
    assert "--expected-launch-binding-ref" in captured_args[-1]

    # 3. Resume launch (including backend) includes --expected-launch-binding-ref.
    launch3 = KitManagedAppServerLaunch(
        config=cfg,
        bridge_dir=bridge_dir,
        plan=backend_plan,
        config_sha256=config_sha,
        listen_url="ws://127.0.0.1:9",
        codex_path="/opt/bin/codex",
        thread_id="thread-1",
        saved_binding=_binding(),
    )
    await launch3.start()
    await launch3.close()
    assert "--expected-launch-binding-ref" in captured_args[-1]


async def test_fetch_loopback_models_resolves_origin_and_prefixed_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.harnesses.codex_native.kit_session_home import _fetch_loopback_models

    seen: list[str] = []

    class _FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"models": []}

    class _FakeClient:
        def __init__(self, *, timeout: float) -> None:
            del timeout

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, url: str, *, headers: dict[str, str]) -> _FakeResponse:
            del headers
            seen.append(url)
            return _FakeResponse()

    monkeypatch.setattr("httpx.AsyncClient", _FakeClient)
    await _fetch_loopback_models("http://127.0.0.1:4321", "/codex/omnigent/models", {})
    await _fetch_loopback_models(
        "http://127.0.0.1:4321/codex/omnigent", "/codex/omnigent/models", {}
    )
    assert seen == [
        "http://127.0.0.1:4321/codex/omnigent/models",
        "http://127.0.0.1:4321/codex/omnigent/models",
    ]
    with pytest.raises(KitSessionHomeRefused):
        await _fetch_loopback_models("https://example.invalid/codex/omnigent", "/models", {})


async def test_refresh_compaction_rejects_missing_provider_wrong_turn_and_post_rpc_state_change(
    tmp_path: Path,
) -> None:
    from omnigent.harnesses.codex_native.bridge import update_active_turn_id

    bridge_dir, codex_home = _make_bridge(tmp_path)
    (codex_home / "config.toml").write_text("", encoding="utf-8")
    write_kit_session_binding(bridge_dir, _binding())
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState("session-1", "ws://127.0.0.1:9", "thread-1", str(codex_home)),
    )
    obs_path = tmp_path / "completion-observations.json"
    obs_path.write_text(
        json.dumps(
            {
                "schema": "collab.cx-completion/1",
                "version": 1,
                "host": "LAB",
                "policy_revision": "pol_1",
                "publication_revision": "pub_1",
                "sequence": 4,
                "route_identities": {"south": "gen_south"},
                "rows": [
                    {
                        "policy_revision": "pol_1",
                        "publication_revision": "pub_1",
                        "thread_key": hashlib.sha256(b"thread-1").hexdigest(),
                        "provider_id": "south",
                        "canonical_model": "shared",
                        "identity_generation": "gen_south",
                        "sequence": 4,
                        "accepted_at": 98,
                        "expires_at": 120,
                        "attribution_state": "verified",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    fetch = AsyncMock(
        return_value={
            "models": [
                {
                    "slug": "south/shared",
                    "context_window": 872000,
                    "effective_context_window_percent": 95,
                    "auto_compact_token_limit": 272000,
                }
            ]
        }
    )
    cfg = KitSessionHomeConfig(completion_observations_path=obs_path, fetch_models=fetch)

    # 1. Missing modelProvider fails closed without updating binding.
    c_missing_provider = CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    c_missing_provider.initialize_result = {"codexHome": str(codex_home)}
    c_missing_provider.request = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "result": {
                "thread": {"id": "thread-1", "turns": [{"id": "turn-1", "status": "completed"}]}
            }
        }
    )
    assert (
        await refresh_compaction_after_turn(
            bridge_dir,
            client=c_missing_provider,
            config=cfg,
            status="completed",
            model="cxrouter/shared",
            now=100,
        )
        is None
    )

    # 2. Empty turns list fails closed when last_completed_turn_id is expected.
    c_empty_turns = CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    c_empty_turns.initialize_result = {"codexHome": str(codex_home)}
    c_empty_turns.request = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "result": {"thread": {"id": "thread-1", "modelProvider": "openai", "turns": []}}
        }
    )
    assert (
        await refresh_compaction_after_turn(
            bridge_dir,
            client=c_empty_turns,
            config=cfg,
            status="completed",
            model="cxrouter/shared",
            now=100,
        )
        is None
    )

    # 3. Concurrent turn starting during thread/resume suppresses publishing stale limits.
    c_race = CodexAppServerClient(ws_url="ws://127.0.0.1:9")
    c_race.initialize_result = {"codexHome": str(codex_home)}

    async def start_turn_during_resume(
        _method: str, _params: dict[str, object]
    ) -> dict[str, object]:
        update_active_turn_id(bridge_dir, "turn-new")
        return {
            "result": {
                "thread": {
                    "id": "thread-1",
                    "modelProvider": "openai",
                    "turns": [{"id": "turn-1", "status": "completed"}],
                }
            }
        }

    c_race.request = start_turn_during_resume  # type: ignore[method-assign]
    assert (
        await refresh_compaction_after_turn(
            bridge_dir,
            client=c_race,
            config=cfg,
            status="completed",
            model="cxrouter/shared",
            now=100,
        )
        is None
    )
    saved = read_kit_session_binding(bridge_dir)
    assert saved is not None and saved.last_completion_sequence == 3
    assert saved.effective_compaction is None


def test_atomic_pick_cas_marker_and_profile_journal_cleanup(tmp_path: Path) -> None:
    bridge_dir, codex_home = _make_bridge(tmp_path)
    journal = codex_home / ".omnigent-config-profile.toml"
    journal.write_text('openai_base_url = "https://stale.invalid/v1"\n', encoding="utf-8")
    (codex_home / "config.toml").write_text('model = "cxrouter/shared"\n', encoding="utf-8")
    sanitize_private_session_config(codex_home)
    assert not journal.exists()

    # Corrupt binding and deleted-binding-with-lock both retain the Kit marker.
    assert has_kit_session_binding_marker(bridge_dir) is False
    binding_file = bridge_dir / "cx_session_binding.json"
    binding_file.write_text("{corrupt", encoding="utf-8")
    assert has_kit_session_binding_marker(bridge_dir) is True
    binding_file.unlink()
    assert has_kit_session_binding_marker(bridge_dir) is False
    provision_session_home_lock(bridge_dir)
    assert has_kit_session_binding_marker(bridge_dir) is True

    # Atomic stage/claim/transition/clear reject conflicting concurrent updates.
    base_pick = PendingModelPickRecord(
        pick_id="pick-1",
        session_id="session-1",
        thread_id="thread-1",
        bridge_key=_BRIDGE_KEY,
        instance_id=_INSTANCE_ID,
        launch_binding_ref=_LAUNCH_REF,
        session_home_ref=_HOME_REF,
        source_provider="north",
        previous_model="cxrouter/shared",
        model="south/shared",
        state="staged",
    )
    assert stage_pending_model_pick(bridge_dir, base_pick) is True
    claimed = claim_pending_model_pick(
        bridge_dir, pick_id="pick-1", input_id="a" * 32, attempt_id="b" * 32
    )
    assert claimed is not None and claimed.input_id == "a" * 32
    assert (
        claim_pending_model_pick(
            bridge_dir, pick_id="pick-1", input_id="c" * 32, attempt_id="d" * 32
        )
        is None
    )
    other_pick = PendingModelPickRecord(
        pick_id="pick-2",
        session_id="session-1",
        thread_id="thread-1",
        bridge_key=_BRIDGE_KEY,
        instance_id=_INSTANCE_ID,
        launch_binding_ref=_LAUNCH_REF,
        session_home_ref=_HOME_REF,
        source_provider="north",
        previous_model="cxrouter/shared",
        model="west/shared",
        state="staged",
    )
    assert stage_pending_model_pick(bridge_dir, other_pick) is False
    assert (
        clear_pending_model_pick(bridge_dir, pick_id="pick-1", only_if_unclaimed_staged=True)
        is False
    )
    from dataclasses import replace

    settings_pick = replace(claimed, state="settings")
    assert (
        transition_pending_model_pick(
            bridge_dir,
            settings_pick,
            expected_states=("delivery",),
            expected_input_id="a" * 32,
        )
        is False
    )
    assert (
        transition_pending_model_pick(
            bridge_dir,
            settings_pick,
            expected_states=("staged", "settings"),
            expected_input_id="a" * 32,
        )
        is True
    )
    assert (
        transition_pending_model_pick(
            bridge_dir,
            replace(other_pick, state="delivery"),
            expected_states=("settings",),
        )
        is False
    )
    assert clear_pending_model_pick(bridge_dir, pick_id="pick-1") is True
    assert read_pending_model_pick(bridge_dir) is None


async def test_kit_env_allowlist_strips_arbitrary_custom_provider_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from omnigent.harnesses.codex_native.kit_session_home import _merged_kit_env, invoke_kit_cli

    monkeypatch.setenv("SYNTHETIC_CUSTOM_PROVIDER_KEY", "synth-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "synth-openai")
    merged = _merged_kit_env(KitSessionHomeConfig())
    assert "SYNTHETIC_CUSTOM_PROVIDER_KEY" not in merged
    assert "OPENAI_API_KEY" not in merged

    script = (
        "import json, os; print(json.dumps({'ok': True, 'error': None, 'result': {"
        "'has_custom': 'SYNTHETIC_CUSTOM_PROVIDER_KEY' in os.environ, "
        "'has_openai': 'OPENAI_API_KEY' in os.environ}}))"
    )
    reply = await invoke_kit_cli(KitSessionHomeConfig(kit_command=(sys.executable, "-c", script)))
    assert reply["result"] == {"has_custom": False, "has_openai": False}


def test_pick_attempt_ownership_and_observed_cancel_cas(tmp_path: Path) -> None:
    from dataclasses import replace

    from omnigent.harnesses.codex_native.kit_session_home import (
        cancel_observed_pending_model_pick,
    )

    bridge_dir, _codex_home = _make_bridge(tmp_path)
    p1 = PendingModelPickRecord(
        pick_id="p1",
        session_id="session-1",
        thread_id="thread-1",
        bridge_key=_BRIDGE_KEY,
        instance_id=_INSTANCE_ID,
        launch_binding_ref=_LAUNCH_REF,
        session_home_ref=_HOME_REF,
        source_provider="north",
        previous_model="cxrouter/shared",
        model="south/shared",
        state="staged",
    )
    assert stage_pending_model_pick(bridge_dir, p1) is True
    claimed = claim_pending_model_pick(
        bridge_dir, pick_id="p1", input_id="i" * 32, attempt_id="1" * 32
    )
    assert claimed is not None and claimed.attempt_id == "1" * 32
    # Second attempt for the same input cannot hijack ownership.
    assert (
        claim_pending_model_pick(bridge_dir, pick_id="p1", input_id="i" * 32, attempt_id="2" * 32)
        is None
    )
    assert (
        transition_pending_model_pick(
            bridge_dir,
            replace(claimed, state="settings", attempt_id="2" * 32),
            expected_states=("staged", "settings"),
            expected_input_id="i" * 32,
            expected_attempt_id="2" * 32,
        )
        is False
    )
    assert (
        transition_pending_model_pick(
            bridge_dir,
            replace(claimed, state="settings"),
            expected_states=("staged", "settings"),
            expected_input_id="i" * 32,
            expected_attempt_id="1" * 32,
        )
        is True
    )
    assert (
        clear_pending_model_pick(
            bridge_dir,
            pick_id="p1",
            expected_input_id="i" * 32,
            expected_attempt_id="2" * 32,
        )
        is False
    )
    assert read_pending_model_pick(bridge_dir) is not None
    assert (
        clear_pending_model_pick(
            bridge_dir,
            pick_id="p1",
            expected_input_id="i" * 32,
            expected_attempt_id="1" * 32,
        )
        is True
    )

    p2 = replace(p1, pick_id="p2")
    assert stage_pending_model_pick(bridge_dir, p2) is True
    assert cancel_observed_pending_model_pick(bridge_dir, expected_pick_id=None) is False
    saved = read_pending_model_pick(bridge_dir)
    assert saved is not None and saved.pick_id == "p2"
    assert cancel_observed_pending_model_pick(bridge_dir, expected_pick_id="p2") is True
    assert read_pending_model_pick(bridge_dir) is None


def test_compaction_monotonic_sequence_atomic_catalog_and_restart_restore(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from omnigent.harnesses.codex_native.kit_session_home import (
        _publish_verified_compaction_if_idle,
        restore_verified_kit_context_catalog,
    )

    bridge_dir, codex_home = _make_bridge(tmp_path)
    (codex_home / "config.toml").write_text('model = "south/shared"\n', encoding="utf-8")
    catalog_models: list[dict[str, object]] = [
        {
            "slug": "south/shared",
            "context_window": 872000,
            "auto_compact_token_limit": 272000,
            "effective_context_window_percent": 95,
        }
    ]
    current = replace(
        _binding(last_completion_sequence=3),
        effective_compaction={
            "model_context_window": 872000,
            "model_auto_compact_token_limit": 272000,
        },
        compaction_models=catalog_models,
    )
    state = CodexNativeBridgeState("session-1", "ws://127.0.0.1:9", "thread-1", str(codex_home))
    write_kit_session_binding(bridge_dir, current)
    write_bridge_state(bridge_dir, state)

    older = replace(current, last_completion_sequence=2)
    assert (
        _publish_verified_compaction_if_idle(bridge_dir, current, state, older, catalog_models)
        is False
    )
    saved = read_kit_session_binding(bridge_dir)
    assert saved is not None and saved.last_completion_sequence == 3
    assert not (bridge_dir / "context_catalog.json").exists()

    assert restore_verified_kit_context_catalog(bridge_dir) is True
    assert (
        resolve_codex_auto_compact_token_limit(
            bridge_dir, model="south/shared", effective_context_window=828400
        )
        == 272000
    )
