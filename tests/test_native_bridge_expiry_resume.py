"""Proofs that 30-day bridge-dir expiry preserves resume from server history per harness.

Harnesses whose bridge dir expires at 30 days (``codex-native``, ``pi-native``,
``opencode-native``) rebuild or rehydrate from committed server history when
the local bridge directory is absent. ``antigravity-native`` has
``fork_history=NONE`` (no server-history rebuild) and therefore keeps the
70-day local bridge window.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.harness_capabilities import ForkHistory
from omnigent.harness_plugins import harness_capabilities
from omnigent.harnesses.antigravity_native import bridge as agy_bridge
from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.harnesses.codex_native.main import _ensure_local_codex_resume_rollout
from omnigent.harnesses.hermes_native import bridge as hermes_bridge
from omnigent.harnesses.opencode_native import bridge as opencode_bridge
from omnigent.harnesses.pi_native import bridge as pi_bridge
from omnigent.harnesses.pi_native.resume import ensure_local_pi_resume_session
from omnigent.native import native_bridge_common
from omnigent.runner.native import orchestration


def _mock_history_client(items: list[dict[str, object]]) -> httpx.AsyncClient:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/items"):
            return httpx.Response(200, json={"data": items, "has_more": False})
        if request.url.path.endswith("/resources/files"):
            return httpx.Response(200, json={"data": [], "has_more": False})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://omnigent.example.test",
    )


def _sample_items() -> list[dict[str, object]]:
    return [
        {
            "id": "item_u1",
            "type": "message",
            "status": "completed",
            "created_at": 1760000000,
            "role": "user",
            "content": [{"type": "input_text", "text": "hello before expiry"}],
        },
        {
            "id": "item_a1",
            "type": "message",
            "status": "completed",
            "created_at": 1760000005,
            "role": "assistant",
            "agent": "assistant",
            "content": [{"type": "output_text", "text": "reply preserved on server"}],
        },
    ]


async def test_codex_native_prunes_at_30d_and_rebuilds_rollout_from_server_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "codex-native"
    monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    session_id = "conv_" + "1" * 32
    thread_id = "019c1234-5678-7000-8000-000000000001"
    bridge_dir = codex_bridge.bridge_dir_for_bridge_id(session_id)
    bridge_dir.mkdir(parents=True)
    marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    marker.write_text("999999", encoding="utf-8")
    old_ts = time.time() - 31 * 24 * 60 * 60
    os.utime(marker, (old_ts, old_ts))

    assert codex_bridge.prune_orphaned_bridge_dirs() == 1
    assert not bridge_dir.exists()

    # Re-create a fresh bridge dir and prove cold resume rebuilds the rollout from server history.
    codex_home = bridge_dir / "codex-home"
    codex_home.mkdir(parents=True)
    async with _mock_history_client(_sample_items()) as client:
        rebuilt = await _ensure_local_codex_resume_rollout(
            client,
            session_id=session_id,
            external_session_id=thread_id,
            codex_home=codex_home,
            workspace=Path("/opt/work/omnigent/fork/wt"),
            model_provider="openai",
            codex_path=None,
        )
    assert rebuilt is not None and rebuilt.is_file()
    content = rebuilt.read_text(encoding="utf-8")
    assert "hello before expiry" in content
    assert "reply preserved on server" in content


async def test_pi_native_prunes_at_30d_and_rebuilds_session_from_server_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pi-native"
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    session_id = "conv_" + "2" * 32
    ext_id = "019efdb8-54c8-7c02-be27-875eb2620635"
    bridge_dir = pi_bridge.bridge_dir_for_session_id(session_id)
    bridge_dir.mkdir(parents=True)
    marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    marker.write_text("999999", encoding="utf-8")
    old_ts = time.time() - 31 * 24 * 60 * 60
    os.utime(marker, (old_ts, old_ts))

    assert pi_bridge.prune_orphaned_bridge_dirs() == 1
    assert not bridge_dir.exists()

    session_dir = bridge_dir / "sessions"
    session_dir.mkdir(parents=True)
    async with _mock_history_client(_sample_items()) as client:
        built = await ensure_local_pi_resume_session(
            client,
            session_id=session_id,
            external_session_id=ext_id,
            session_dir=session_dir,
            workspace=Path("/opt/work/omnigent/fork/wt"),
            model="test-model",
        )
    assert built is not None and built.is_file()
    lines = [json.loads(line) for line in built.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["type"] == "session" and lines[0]["id"] == ext_id
    serialized = json.dumps(lines)
    assert "hello before expiry" in serialized
    assert "reply preserved on server" in serialized


async def test_opencode_native_prunes_at_30d_and_rehydrates_from_server_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "opencode-native"
    monkeypatch.setattr(opencode_bridge, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    session_id = "conv_" + "3" * 32
    bridge_dir = opencode_bridge.bridge_dir_for_bridge_id(session_id)
    bridge_dir.mkdir(parents=True)
    marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    marker.write_text("999999", encoding="utf-8")
    old_ts = time.time() - 31 * 24 * 60 * 60
    os.utime(marker, (old_ts, old_ts))

    assert opencode_bridge.prune_orphaned_bridge_dirs() == 1
    assert not bridge_dir.exists()

    # When the local OpenCode DB is gone, get_session returns None -> fresh session + real
    # _rehydrate_opencode_session_from_transcript fetches server items and calls seed_context.
    seed_context = AsyncMock()
    fake_client = SimpleNamespace(
        get_session=AsyncMock(return_value=None),
        create_session=AsyncMock(return_value=SimpleNamespace(id="ses_rehydrated_1")),
        seed_context=seed_context,
    )
    launch_cfg = SimpleNamespace(
        external_session_id="ses_expired_old",
        fork_carry_history=False,
    )
    async with _mock_history_client(_sample_items()) as server_client:
        resolved = await orchestration._resolve_opencode_session(
            client=cast(Any, fake_client),
            launch_config=cast(Any, launch_cfg),
            omnigent_session_id=session_id,
            workspace="/opt/work/omnigent/fork/wt",
            server_client=server_client,
            fork_source_session_id=None,
            fresh=False,
        )
    assert resolved == "ses_rehydrated_1"
    seed_context.assert_awaited_once()
    assert seed_context.await_args is not None
    seeded_session_id, seeded_text = seed_context.await_args.args
    assert seeded_session_id == "ses_rehydrated_1"
    assert "hello before expiry" in seeded_text
    assert "reply preserved on server" in seeded_text


def test_antigravity_native_lacks_server_replay_and_keeps_70d_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caps = harness_capabilities().get("antigravity-native")
    assert caps is not None and caps.fork_history is ForkHistory.NONE
    assert agy_bridge._ORPHAN_RETENTION_SECONDS == 70 * 24 * 60 * 60

    root = tmp_path / "antigravity-native"
    monkeypatch.setattr(agy_bridge, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    bridge_40d = root / "bridge_40d"
    bridge_40d.mkdir(parents=True)
    m40 = bridge_40d / native_bridge_common.OWNER_PID_FILENAME
    m40.write_text("999999", encoding="utf-8")
    age_40d = time.time() - 40 * 24 * 60 * 60
    os.utime(m40, (age_40d, age_40d))

    bridge_71d = root / "bridge_71d"
    bridge_71d.mkdir(parents=True)
    m71 = bridge_71d / native_bridge_common.OWNER_PID_FILENAME
    m71.write_text("999999", encoding="utf-8")
    age_71d = time.time() - 71 * 24 * 60 * 60
    os.utime(m71, (age_71d, age_71d))

    assert agy_bridge.prune_orphaned_bridge_dirs() == 1
    assert bridge_40d.exists()
    assert not bridge_71d.exists()


def test_hermes_native_keeps_70d_window_without_server_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert hermes_bridge._ORPHAN_RETENTION_SECONDS == 70 * 24 * 60 * 60

    root = tmp_path / "hermes-native"
    monkeypatch.setattr(hermes_bridge, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    bridge_40d = root / "bridge_40d"
    bridge_40d.mkdir(parents=True)
    m40 = bridge_40d / native_bridge_common.OWNER_PID_FILENAME
    m40.write_text("999999", encoding="utf-8")
    age_40d = time.time() - 40 * 24 * 60 * 60
    os.utime(m40, (age_40d, age_40d))

    bridge_71d = root / "bridge_71d"
    bridge_71d.mkdir(parents=True)
    m71 = bridge_71d / native_bridge_common.OWNER_PID_FILENAME
    m71.write_text("999999", encoding="utf-8")
    age_71d = time.time() - 71 * 24 * 60 * 60
    os.utime(m71, (age_71d, age_71d))

    assert hermes_bridge.prune_orphaned_bridge_dirs() == 1
    assert bridge_40d.exists()
    assert not bridge_71d.exists()
