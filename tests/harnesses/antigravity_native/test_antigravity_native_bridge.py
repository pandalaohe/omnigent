"""Tests for native Antigravity bridge state helpers."""

from __future__ import annotations

import json
import logging
import os
import shlex
import stat
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import omnigent.harnesses.antigravity_native.bridge as _mod
from omnigent.harnesses.antigravity_native.bridge import (
    ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR,
    ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR,
    AntigravityNativeBridgeState,
    agy_gemini_dir,
    agy_home_dir,
    build_antigravity_native_spawn_env,
    build_mcp_config,
    clear_bridge_state,
    ensure_agy_feedback_survey_disabled,
    ensure_agy_onboarding_complete,
    inject_user_message_via_tui,
    prepare_bridge_dir,
    read_bridge_state,
    read_tmux_info,
    seed_isolated_agy_home,
    send_interaction_keys_via_tui,
    update_conversation_id,
    write_agent_instructions,
    write_bridge_state,
    write_mcp_bridge_config,
    write_mcp_config,
    write_tmux_target,
)
from omnigent.harnesses.antigravity_native.steps import PendingInteraction
from omnigent.process_logging import data_dir

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_active_turn(bridge_dir: Path, active_turn_id: str | None) -> None:
    """
    Write bridge state with a given active turn id.

    :param bridge_dir: Native Antigravity bridge directory.
    :param active_turn_id: Active turn id to seed, e.g. ``"turn_1"``,
        or ``None`` for no running turn.
    :returns: None.
    """
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(
            session_id="conv_test",
            conversation_id="conv_agy_test",
            active_turn_id=active_turn_id,
        ),
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Create an isolated bridge directory rooted under ``tmp_path``.

    :param tmp_path: pytest temp directory.
    :param monkeypatch: pytest monkeypatch fixture.
    :returns: Prepared bridge directory.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    return prepare_bridge_dir("bridge_test")


# ---------------------------------------------------------------------------
# State roundtrip
# ---------------------------------------------------------------------------


def test_state_roundtrip_full(bridge_dir: Path) -> None:
    """
    Written state reads back equal, including active_turn_id when set.

    Guards the full field set: a dropped or renamed field would cause the
    harness or forwarder to read stale/None values and lose track of the
    conversation.
    """
    state = AntigravityNativeBridgeState(
        session_id="conv_abc123",
        conversation_id="agy_conv_xyz",
        active_turn_id="turn_abc123",
    )
    write_bridge_state(bridge_dir, state)
    read_back = read_bridge_state(bridge_dir)
    assert read_back == state


def test_state_roundtrip_active_turn_none(bridge_dir: Path) -> None:
    """
    Written state with active_turn_id=None reads back with active_turn_id=None.

    Guards the idle state: the default field value must survive the JSON
    roundtrip so the forwarder does not wrongly report a running turn.
    """
    state = AntigravityNativeBridgeState(
        session_id="conv_abc123",
        conversation_id="agy_conv_xyz",
        active_turn_id=None,
    )
    write_bridge_state(bridge_dir, state)
    read_back = read_bridge_state(bridge_dir)
    assert read_back == state
    assert read_back is not None
    assert read_back.active_turn_id is None


def test_state_roundtrip_conversation_id(bridge_dir: Path) -> None:
    """
    The conversation_id field roundtrips verbatim.

    The forwarder discovers agy's real UUID and writes it here; a dropped or
    mangled value would break resume (which reads this id back to pass to
    ``agy --conversation``).
    """
    state = AntigravityNativeBridgeState(
        session_id="conv_abc",
        conversation_id="68caaeac-2eaf-4e2c-9b95-721b022f4903",
    )
    write_bridge_state(bridge_dir, state)
    read_back = read_bridge_state(bridge_dir)
    assert read_back is not None
    assert read_back.conversation_id == "68caaeac-2eaf-4e2c-9b95-721b022f4903"


# ---------------------------------------------------------------------------
# legacy agy_pid key (removed field)
# ---------------------------------------------------------------------------


def test_read_bridge_state_ignores_legacy_agy_pid_key(bridge_dir: Path) -> None:
    """
    A legacy state.json carrying the removed ``agy_pid`` key reads back fine.

    The ``agy_pid`` field was removed (agy is launched under
    ``tmux_start_on_attach`` so no pid exists at launch; the executor always
    discovers the connect-RPC port at injection time). A state file written by
    an older build must not crash the reader; the obsolete key is ignored and
    the remaining fields parse normally.

    :param bridge_dir: Isolated bridge directory fixture.
    :returns: None.
    """
    (bridge_dir / "state.json").write_text(
        json.dumps(
            {
                "session_id": "conv_abc",
                "conversation_id": "agy_conv",
                "active_turn_id": "turn_1",
                "agy_pid": 72753,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.session_id == "conv_abc"
    assert state.conversation_id == "agy_conv"
    assert state.active_turn_id == "turn_1"
    assert not hasattr(state, "agy_pid")


def test_write_bridge_state_omits_agy_pid_key(bridge_dir: Path) -> None:
    """
    Written state.json never contains an ``agy_pid`` key.

    The field was removed, so a fresh write must not re-introduce it (a stray
    key would mislead any tooling that still inspects the file).

    :param bridge_dir: Isolated bridge directory fixture.
    :returns: None.
    """
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="conv_abc", conversation_id="agy_conv"),
    )
    raw = json.loads((bridge_dir / "state.json").read_text(encoding="utf-8"))
    assert "agy_pid" not in raw


# ---------------------------------------------------------------------------
# read_bridge_state — None branches
# ---------------------------------------------------------------------------


def test_read_bridge_state_missing_dir_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Reading from a non-existent bridge directory returns None.

    Guards startup safety: if the harness starts before the wrapper has
    written state, the caller must gracefully wait rather than crash.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    missing = prepare_bridge_dir("never_written")
    # Don't write any state — the directory exists but state.json does not.
    assert read_bridge_state(missing) is None


def test_read_bridge_state_corrupt_json_returns_none(bridge_dir: Path) -> None:
    """
    Corrupt JSON in state.json returns None, not an exception.

    Guards partial-write resilience: if the file is truncated mid-write
    the reader must degrade gracefully rather than crash the harness.
    """
    (bridge_dir / "state.json").write_text("{not valid json", encoding="utf-8")
    assert read_bridge_state(bridge_dir) is None


def test_read_bridge_state_missing_required_fields_returns_none(bridge_dir: Path) -> None:
    """
    JSON missing required fields returns None.

    Guards schema enforcement: an incomplete state (e.g. old format) must
    not be returned as a partially-valid object that causes attribute errors.
    """
    (bridge_dir / "state.json").write_text('{"session_id": "conv_abc"}\n', encoding="utf-8")
    assert read_bridge_state(bridge_dir) is None


def test_read_bridge_state_missing_conversation_id_returns_none(bridge_dir: Path) -> None:
    """
    JSON missing conversation_id returns None.

    conversation_id is required (the forwarder/resume both depend on it); a
    state lacking it must be rejected rather than returned with an empty id.
    """
    (bridge_dir / "state.json").write_text(
        json.dumps({"session_id": "conv_abc", "active_turn_id": None}) + "\n",
        encoding="utf-8",
    )
    assert read_bridge_state(bridge_dir) is None


def test_read_bridge_state_empty_conversation_id_returns_none(bridge_dir: Path) -> None:
    """
    An empty-string conversation_id returns None.

    Guards the non-empty contract: an empty id never names a real agy brain
    dir, so it must be rejected rather than handed to resume.
    """
    (bridge_dir / "state.json").write_text(
        json.dumps(
            {
                "session_id": "conv_abc",
                "conversation_id": "",
                "active_turn_id": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert read_bridge_state(bridge_dir) is None


def test_read_bridge_state_ignores_legacy_sidecar_fields(bridge_dir: Path) -> None:
    """
    Legacy state.json carrying removed fields still reads back via the current
    (reduced) schema.

    Guards forward-compat across the Task 12 cutover: a state file written by a
    prior build must not crash the reader. This covers the removed sidecar_port /
    data_dir fields AND the durable read cursor (forwarded_step_index /
    forwarded_steps) the transcript forwarder persisted before the RPC reader
    superseded it — all obsolete keys are simply ignored.
    """
    (bridge_dir / "state.json").write_text(
        json.dumps(
            {
                "session_id": "conv_abc",
                "sidecar_port": 9000,
                "conversation_id": "agy_conv",
                "data_dir": "/tmp/data",
                "active_turn_id": None,
                # Retired durable cursor keys (Task 12 cutover): a forwarder-era
                # state.json carries these; the reader must tolerate + drop them.
                "forwarded_step_index": 14,
                "forwarded_steps": [0, 2, 14],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.session_id == "conv_abc"
    assert state.conversation_id == "agy_conv"
    assert state.active_turn_id is None
    # The retired cursor fields are gone from the dataclass entirely.
    assert not hasattr(state, "forwarded_step_index")
    assert not hasattr(state, "forwarded_steps")


# ---------------------------------------------------------------------------
# build_antigravity_native_spawn_env
# ---------------------------------------------------------------------------


def test_build_spawn_env_sets_both_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    build_antigravity_native_spawn_env sets both required env vars.

    The harness executor depends on both env vars being present to locate the
    bridge directory and correlate the request session. A missing var would
    leave the executor unable to read state or match the session.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    env = build_antigravity_native_spawn_env("conv_abc123")
    assert ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR in env
    assert ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR in env
    assert env[ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR] == "conv_abc123"


def test_build_spawn_env_bridge_id_defaults_to_conversation_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    When bridge_id is None, the conversation_id is used as the bridge_id.

    Guards the default behaviour: the bridge dir must be deterministic even
    when no explicit bridge_id label is attached to the conversation.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    env_default = build_antigravity_native_spawn_env("conv_abc123")
    env_explicit = build_antigravity_native_spawn_env("conv_abc123", bridge_id="conv_abc123")
    assert (
        env_default[ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR]
        == env_explicit[ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR]
    )


def test_build_spawn_env_explicit_bridge_id_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An explicit bridge_id produces a different bridge dir than the conversation_id.

    Guards bridge isolation: two conversations sharing a bridge_id (label-based
    routing) must resolve to the same directory, while distinct ids must not
    collide.
    """
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    env_conv = build_antigravity_native_spawn_env("conv_abc123")
    env_bridge = build_antigravity_native_spawn_env("conv_abc123", bridge_id="bridge_xyz")
    assert (
        env_conv[ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR]
        != env_bridge[ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR]
    )


# ---------------------------------------------------------------------------
# prepare_bridge_dir permissions
# ---------------------------------------------------------------------------


def test_prepare_bridge_dir_creates_0o700_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    prepare_bridge_dir creates the directory with mode 0o700.

    Guards filesystem privacy: bridge dirs contain auth tokens and session
    ids. A wider mode (e.g. 0o755) would expose those to other local users.
    """
    import stat

    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    bd = prepare_bridge_dir("bridge_perms_test")
    assert bd.is_dir()
    mode = stat.S_IMODE(bd.stat().st_mode)
    assert mode == 0o700


# ---------------------------------------------------------------------------
# update_conversation_id
# ---------------------------------------------------------------------------


def test_update_conversation_id_mutates_correctly(bridge_dir: Path) -> None:
    """
    update_conversation_id updates the conversation_id and active_turn_id.

    Guards conversation rotation: when agy creates a fresh conversation while
    the Omnigent session stays the same, the bridge must reflect the new id.
    """
    _seed_active_turn(bridge_dir, "turn_old")
    assert update_conversation_id(bridge_dir, "agy_conv_new", active_turn_id="turn_fresh") is True
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == "agy_conv_new"
    assert state.active_turn_id == "turn_fresh"


def test_update_conversation_id_clears_active_turn_by_default(bridge_dir: Path) -> None:
    """
    update_conversation_id with no active_turn_id clears the active turn.

    Guards the default: a new conversation starts with no active turn unless
    the caller explicitly supplies one.
    """
    _seed_active_turn(bridge_dir, "turn_old")
    assert update_conversation_id(bridge_dir, "agy_conv_new") is True
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == "agy_conv_new"
    assert state.active_turn_id is None


def test_update_conversation_id_returns_false_and_warns_when_no_state(
    bridge_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    update_conversation_id returns False and WARNs when there is no state.

    Guards observability (Fix C): on a missing/invalid state file the real
    cascade id must NOT be silently dropped — the function returns ``False`` and
    logs a WARNING naming the dropped id so the cold-start caller can report that
    the reader will stay bound to the ``agy_conv_*`` placeholder.
    """
    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.antigravity_native.bridge"):
        result = update_conversation_id(bridge_dir, "agy_conv_new")  # empty bridge dir
    assert result is False
    assert read_bridge_state(bridge_dir) is None
    # The WARNING names the dropped conversation id.
    assert any(
        record.levelno == logging.WARNING and "agy_conv_new" in record.getMessage()
        for record in caplog.records
    )


def test_update_conversation_id_expect_placeholder_replaces_a_placeholder(
    bridge_dir: Path,
) -> None:
    """With ``expect_placeholder`` an ``agy_conv_*`` placeholder is still replaced."""
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="conv_test", conversation_id="agy_conv_seed"),
    )
    assert update_conversation_id(bridge_dir, "conv_agy_real", expect_placeholder=True) is True
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == "conv_agy_real"


def test_update_conversation_id_expect_placeholder_keeps_a_real_id(bridge_dir: Path) -> None:
    """
    With ``expect_placeholder`` a real id already in state is never replaced.

    Guards the race between a cold-start and the reader's placeholder recovery:
    the writer that loses must not clobber the other's live binding.
    """
    _seed_active_turn(bridge_dir, "turn_live")
    assert update_conversation_id(bridge_dir, "conv_agy_other", expect_placeholder=True) is False
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == "conv_agy_test"
    assert state.active_turn_id == "turn_live"


@pytest.mark.parametrize(
    ("second_writer", "expected_results", "expected_conversation_id"),
    [
        pytest.param(
            "update", {"first": True, "second": False}, "conv_agy_first", id="racing-update"
        ),
        pytest.param("recreate", {"first": True}, "agy_conv_relaunch", id="terminal-recreation"),
    ],
)
def test_update_conversation_id_expect_placeholder_serializes_racing_writers(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    second_writer: str,
    expected_results: dict[str, bool],
    expected_conversation_id: str,
) -> None:
    """
    A guarded update paused before its write holds off other bridge-state writers.
    A second update waits and keeps the first's id; a terminal recreation waits,
    then clears and reseeds, so its new placeholder survives.

    Guards cold-start vs reader recovery, and a recovery worker that outlives its
    cancelled reader: all are threads of one process.
    """
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="conv_test", conversation_id="agy_conv_seed"),
    )
    first_is_writing = threading.Event()
    release_first = threading.Event()
    original_write = _mod._write_bridge_state_unlocked

    def paused_write(path: Path, state: AntigravityNativeBridgeState) -> None:
        if state.conversation_id == "conv_agy_first":
            first_is_writing.set()
            assert release_first.wait(5), "the first writer was never released"
        original_write(path, state)

    monkeypatch.setattr(_mod, "_write_bridge_state_unlocked", paused_write)
    results: dict[str, bool] = {}

    def write(name: str) -> None:
        results[name] = update_conversation_id(
            bridge_dir, f"conv_agy_{name}", expect_placeholder=True
        )

    def recreate_terminal() -> None:
        clear_bridge_state(bridge_dir)
        write_bridge_state(
            bridge_dir,
            AntigravityNativeBridgeState(
                session_id="conv_test", conversation_id="agy_conv_relaunch"
            ),
        )

    first = threading.Thread(target=write, args=("first",))
    if second_writer == "update":
        second = threading.Thread(target=write, args=("second",))
    else:
        second = threading.Thread(target=recreate_terminal)
    try:
        first.start()
        assert first_is_writing.wait(5)
        second.start()
        second.join(0.3)
        assert second.is_alive(), "the second writer must wait for the first to finish"
    finally:
        release_first.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)

    assert results == expected_results
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == expected_conversation_id


# ---------------------------------------------------------------------------
# clear_bridge_state
# ---------------------------------------------------------------------------


def test_clear_bridge_state_removes_state(bridge_dir: Path) -> None:
    """
    clear_bridge_state removes state.json so read_bridge_state returns None.

    Guards stale-state cleanup: before a new agy launch the old state must
    be removed so the harness waits for the new state instead of reading
    stale sidecar coordinates.
    """
    _seed_active_turn(bridge_dir, None)
    assert read_bridge_state(bridge_dir) is not None
    clear_bridge_state(bridge_dir)
    assert read_bridge_state(bridge_dir) is None


def test_clear_bridge_state_noop_when_absent(bridge_dir: Path) -> None:
    """
    clear_bridge_state is a no-op when state.json does not exist.

    Guards idempotency: calling clear before the first write must not raise.
    """
    clear_bridge_state(bridge_dir)  # must not raise


# ---------------------------------------------------------------------------
# Onboarding marker (ensure_agy_onboarding_complete)
# ---------------------------------------------------------------------------

_COMPLETE_STATE = {
    "consumerOnboardingComplete": True,
    "enterpriseOnboardingComplete": False,
    "onboardingComplete": True,
}


@pytest.fixture
def agy_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Redirect the agy onboarding marker into an isolated temp HOME.

    :param tmp_path: pytest temp directory.
    :param monkeypatch: pytest monkeypatch fixture.
    :returns: The (not-yet-created) marker path under ``tmp_path``.
    """
    marker = tmp_path / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json"
    monkeypatch.setattr(_mod, "_AGY_ONBOARDING_MARKER", marker)
    return marker


def test_ensure_onboarding_writes_marker_and_parents_when_absent(agy_marker: Path) -> None:
    """
    A fresh host (no marker, no cache dir) gets the complete-state file written.

    Guards the core wizard-suppression: agy reads ``onboardingComplete: true`` and
    skips the first-run TUI, and the nested ``cache/`` parents are created.
    """
    assert not agy_marker.exists()
    ensure_agy_onboarding_complete()
    assert agy_marker.is_file()
    assert json.loads(agy_marker.read_text(encoding="utf-8")) == _COMPLETE_STATE


def test_ensure_onboarding_is_idempotent_no_rewrite(agy_marker: Path) -> None:
    """
    When all three keys are already complete the file is left byte-for-byte intact.

    Pre-write a non-canonical encoding (custom key order, no trailing newline); a
    returning user's agy state must not be churned, so an early return — not a
    re-serialize — is required.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    original = '{"onboardingComplete": true, "consumerOnboardingComplete": true, "enterpriseOnboardingComplete": false}'  # noqa: E501
    agy_marker.write_text(original, encoding="utf-8")
    ensure_agy_onboarding_complete()
    assert agy_marker.read_text(encoding="utf-8") == original


def test_ensure_onboarding_preserves_unknown_keys_and_completes(agy_marker: Path) -> None:
    """
    A partial/older marker is upgraded: unknown keys survive, the gate flips True.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_text(json.dumps({"custom": 7, "onboardingComplete": False}), encoding="utf-8")
    ensure_agy_onboarding_complete()
    result = json.loads(agy_marker.read_text(encoding="utf-8"))
    assert result["custom"] == 7
    assert result["onboardingComplete"] is True
    assert result["consumerOnboardingComplete"] is True
    assert result["enterpriseOnboardingComplete"] is False


def test_ensure_onboarding_overwrites_corrupt_file(agy_marker: Path) -> None:
    """
    A non-JSON marker (regenerable, non-secret cache) is overwritten, not raised on.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_text("not json {{{", encoding="utf-8")
    ensure_agy_onboarding_complete()
    assert json.loads(agy_marker.read_text(encoding="utf-8")) == _COMPLETE_STATE


def test_ensure_onboarding_overwrites_non_object_json(agy_marker: Path) -> None:
    """
    Valid-but-non-object JSON (e.g. a list) is treated as absent and replaced.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_text("[1, 2, 3]", encoding="utf-8")
    ensure_agy_onboarding_complete()
    assert json.loads(agy_marker.read_text(encoding="utf-8")) == _COMPLETE_STATE


def test_ensure_onboarding_normalises_numeric_truthy_values(agy_marker: Path) -> None:
    """
    A marker storing numeric 1/0 (which ``==`` True/False in Python) is rewritten
    to real JSON booleans — the early-return uses identity, not equality, so a
    numeric file is not mistaken for the boolean complete-state.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_text(
        json.dumps(
            {
                "consumerOnboardingComplete": 1,
                "enterpriseOnboardingComplete": 0,
                "onboardingComplete": 1,
            }
        ),
        encoding="utf-8",
    )
    ensure_agy_onboarding_complete()
    result = json.loads(agy_marker.read_text(encoding="utf-8"))
    assert result["onboardingComplete"] is True
    assert result["consumerOnboardingComplete"] is True
    assert result["enterpriseOnboardingComplete"] is False


def test_ensure_onboarding_raises_when_marker_dir_unwritable(agy_marker: Path) -> None:
    """
    An un-creatable marker directory surfaces OSError (fail-loud), not a silent
    skip — a missing marker would otherwise hang agy on the wizard.
    """
    # Put a regular FILE where the ``cache`` directory must be so mkdir() fails.
    agy_marker.parent.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.parent.write_text("not a dir", encoding="utf-8")
    with pytest.raises(OSError):
        ensure_agy_onboarding_complete()


def test_ensure_onboarding_overwrites_non_utf8_file(agy_marker: Path) -> None:
    """
    A non-UTF-8 marker is treated as corrupt and regenerated, not raised on —
    UnicodeDecodeError is a ValueError, caught alongside JSONDecodeError.
    """
    agy_marker.parent.mkdir(parents=True, exist_ok=True)
    agy_marker.write_bytes(b"\xff\xfe\x00 not utf-8 \x80\x81")
    ensure_agy_onboarding_complete()
    assert json.loads(agy_marker.read_text(encoding="utf-8")) == _COMPLETE_STATE


# ---------------------------------------------------------------------------
# tmux target advertisement (write_tmux_target / read_tmux_info)
# ---------------------------------------------------------------------------


def test_write_read_tmux_target_roundtrip(tmp_path: Path) -> None:
    """A written tmux target reads back with its socket path and pane target."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/omnigent-x/tmux.sock"),
        tmux_target="main",
    )
    info = read_tmux_info(bridge_dir)
    assert info == {"socket_path": "/tmp/omnigent-x/tmux.sock", "tmux_target": "main"}


def test_read_tmux_info_missing_returns_none(tmp_path: Path) -> None:
    """A bridge dir with no ``tmux.json`` yields ``None`` (not an error)."""
    assert read_tmux_info(tmp_path / "bridge") is None


def test_read_tmux_info_rejects_malformed_json(tmp_path: Path) -> None:
    """A corrupt ``tmux.json`` is treated as absent rather than raising."""
    bridge_dir = prepare_bridge_dir("bridge_malformed")
    (bridge_dir / "tmux.json").write_text("{not json", encoding="utf-8")
    assert read_tmux_info(bridge_dir) is None


def test_read_tmux_info_rejects_missing_fields(tmp_path: Path) -> None:
    """A ``tmux.json`` lacking a non-empty target/socket is rejected."""
    bridge_dir = prepare_bridge_dir("bridge_partial")
    (bridge_dir / "tmux.json").write_text(json.dumps({"socket_path": "/s"}), encoding="utf-8")
    assert read_tmux_info(bridge_dir) is None
    (bridge_dir / "tmux.json").write_text(
        json.dumps({"socket_path": "", "tmux_target": "main"}), encoding="utf-8"
    )
    assert read_tmux_info(bridge_dir) is None


def test_clear_bridge_state_removes_tmux_json(tmp_path: Path) -> None:
    """
    Clearing runtime state also drops the advertised tmux pane.

    A relaunch opens a new pane (and, after a host restart, a new socket), so a
    surviving ``tmux.json`` would let the executor bootstrap the first turn
    against the prior run's pane.
    """
    bridge_dir = prepare_bridge_dir("bridge_clear")
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(session_id="conv_1", conversation_id="cid-1"),
    )
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/a/tmux.sock"), tmux_target="main")
    assert read_tmux_info(bridge_dir) is not None
    clear_bridge_state(bridge_dir)
    assert read_bridge_state(bridge_dir) is None
    assert read_tmux_info(bridge_dir) is None


# ---------------------------------------------------------------------------
# Paste payload encoding + submit needle
# ---------------------------------------------------------------------------


def test_paste_payload_bytes_maps_newlines_to_cr_and_strips_controls() -> None:
    """
    Newlines become CR (so the TUI keeps multi-line input as data under
    bracketed paste), tabs are kept, and other control bytes are dropped (a
    stray ESC would close the bracketed paste early).
    """
    payload = _mod._paste_payload_bytes("a\nb\r\nc\td\x1b\x00e")
    # \n and \r\n both collapse to a single CR; \t kept; ESC + NUL dropped.
    assert payload == b"a\rb\rc\tde"


def test_submit_needle_uses_first_substantial_line() -> None:
    """The needle is the first line with >=4 non-space chars, capped at 24."""
    needle = _mod._submit_needle("  \nHello there, this is a long first line")
    assert needle == "Hello there, this is a l"
    assert _mod._submit_needle("hi") == ""


def test_submit_needle_uses_suffix_for_collapsed_draft() -> None:
    content = "<omnigent_agent_instructions>\nbe terse\nReply with exactly PONG_FINAL\nhi\n"
    assert _mod._submit_needle(content) == "<omnigent_agent_instruct"
    assert _mod._submit_needle(content, from_tail=True) == "ywithexactlyPONG_FINALhi"
    assert _mod._submit_needle("hi", from_tail=True) == ""


@pytest.mark.parametrize(
    "content", ["archived notes " * 60, "archived notes\n" * 22], ids=["single", "multi"]
)
def test_submit_needle_uses_content_suffix_for_wrapped_draft(content: str) -> None:
    content += "the final observation is recorded."
    assert _mod._submit_needle(content, from_tail=True) == "alobservationisrecorded."


# ---------------------------------------------------------------------------
# First-turn TUI delivery (inject_user_message_via_tui)
# ---------------------------------------------------------------------------


@pytest.fixture
def _fast_tmux_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the TUI delivery polls/timeouts so subprocess tests run fast."""
    monkeypatch.setattr(_mod, "_TMUX_POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(_mod, "_PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr(_mod, "_IDLE_CLEAR_TIMEOUT_S", 0.1)
    monkeypatch.setattr(_mod, "_BASELINE_CAPTURE_TIMEOUT_S", 0.1)
    monkeypatch.setattr(_mod, "_PASTE_COMMIT_TIMEOUT_S", 0.3)
    monkeypatch.setattr(_mod, "_SUBMIT_VERIFY_TIMEOUT_S", 0.1)
    monkeypatch.setattr(_mod, "_VERIFY_PROBE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(_mod, "_VERIFY_RETRY_INTERVAL_S", 0.0)
    monkeypatch.setattr(_mod, "_VERIFY_RETRY_TIMEOUT_S", 5.0)


@pytest.mark.parametrize("fence_submission", [False, True])
def test_inject_user_message_via_tui_happy_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    fence_submission: bool,
) -> None:
    """
    The delivery clears, pastes via buffer, and submits with a verified Enter.

    The fake models agy's TUI: idle (``? for shortcuts``) before the paste, the
    draft visible after the paste, and a running turn (``esc to cancel``) once
    Enter submits — exercising the readiness, paste-commit, and submit-verify
    gates that a static pane would stall.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "Reply with exactly WORKING"
    captured: list[list[str]] = []
    loaded: list[bytes] = []
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Record delivery calls; drive the simulated agy input box."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "load-buffer" in cmd:
            loaded.append(Path(cmd[-1]).read_bytes())
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = "> \nesc to cancel"
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    fenced: list[bool] = []

    def fence() -> None:
        assert not any(cmd[-1] == "Enter" for cmd in captured)
        fenced.append(True)

    inject_user_message_via_tui(
        bridge_dir,
        content=content,
        timeout_s=0.5,
        before_submit=fence if fence_submission else None,
    )
    assert fenced == ([True] if fence_submission else [])

    # C-a, C-k (clear), load-buffer, paste-buffer, Enter.
    assert len(captured) == 5, f"expected 5 delivery calls, got {captured}"
    clear_home, clear_kill, load, paste, submit = captured
    assert clear_home[-1] == "C-a"
    assert clear_kill[-1] == "C-k"
    assert loaded == [b"Reply with exactly WORKING\r"]
    assert load == [
        "tmux",
        "-S",
        "/tmp/ex/tmux.sock",
        "load-buffer",
        "-b",
        "omnigent-agy-paste",
        load[-1],  # the temp paste file path (unlinked after the paste)
    ]
    assert paste == [
        "tmux",
        "-S",
        "/tmp/ex/tmux.sock",
        "paste-buffer",
        "-p",
        "-d",
        "-b",
        "omnigent-agy-paste",
        "-t",
        "main",
    ]
    assert submit == ["tmux", "-S", "/tmp/ex/tmux.sock", "send-keys", "-t", "main", "Enter"]


def test_inject_user_message_via_tui_dismisses_startup_notice_banner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """An agy startup notice banner ('esc to dismiss') is auto-dismissed with Escape."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "Reply with exactly WORKING"
    captured: list[list[str]] = []
    tui = {
        "pane": (
            "┃ Verbosity is now medium by default, so tool calls and thoughts roll up into\n"
            "┃ summaries. You can change your preferred verbosity anytime in /config >\n"
            "┃ Verbosity.\n"
            "┃ esc to dismiss"
        )
    }

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Escape":
            tui["pane"] = "> \n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = "> \nesc to cancel"
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert any(cmd[-1] == "Escape" for cmd in captured), (
        "expected Escape key to dismiss notice banner"
    )


def test_inject_user_message_via_tui_ignores_reply_text_mentioning_dismiss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """Ordinary reply text mentioning the dismiss phrase is not a notice footer."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "Reply with exactly WORKING"
    captured: list[list[str]] = []
    tui = {"pane": "Assistant: Press esc to dismiss the dialog.\n> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = "> \nesc to cancel"
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert not any(cmd[-1] == "Escape" for cmd in captured), "reply text must not send Escape"
    assert any(cmd[-1] == "Enter" for cmd in captured), "the turn must still be submitted"


def test_inject_user_message_via_tui_ignores_history_notice_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A notice footer kept in transcript history above the composer is not dismissed."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "Reply with exactly WORKING"
    captured: list[list[str]] = []
    rule = "─" * 40
    tui = {
        "pane": (
            "┃ Verbosity is now medium by default.\n"
            "┃ esc to dismiss\n"
            f"{rule}\n> \n{rule}\n? for shortcuts"
        )
    }

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = "> \nesc to cancel"
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert not any(cmd[-1] == "Escape" for cmd in captured), "history must not send Escape"
    assert any(cmd[-1] == "Enter" for cmd in captured), "the turn must still be submitted"


def test_wait_for_agy_prompt_ready_ignores_reply_text_with_active_footer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running turn is never cancelled because reply text mentions the dismiss phrase."""
    commands: list[tuple[str, ...]] = []
    pane = "Assistant: press esc to dismiss the banner when you are done.\n> \nesc to cancel"
    monkeypatch.setattr(_mod, "_capture_pane", lambda *_args: pane)
    monkeypatch.setattr(_mod, "_run_tmux", lambda *args: commands.append(args))

    _mod._wait_for_agy_prompt_ready("/tmp/ex/tmux.sock", "main", timeout_s=0.5)

    assert commands == [], "an active footer must not receive an Escape key"


def test_inject_user_message_via_tui_resends_enter_when_coalesced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A first Enter folded into the paste burst is re-sent until the turn starts.

    The fake leaves the pane idle after the first Enter (the submit was
    swallowed) and starts the turn only on the second — the delivery must not
    give up after one Enter.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    enters = {"n": 0}
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Activate the turn only on the second Enter."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> hi there\n? for shortcuts"
        if cmd[-1] == "Enter":
            enters["n"] += 1
            if enters["n"] >= 2:
                tui["pane"] = "> \nesc to cancel"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content="hi there", timeout_s=0.5)
    assert enters["n"] == 2, "expected the submit Enter to be re-sent once"


def test_inject_user_message_via_tui_accepts_changed_active_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    The submit is confirmed when the draft leaves the composer, even if the
    running footer text differs from the known marker.

    A future agy build could rename the running footer or a narrow pane could
    truncate it; delivery must key off draft disappearance instead.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "hello there"
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Idle until Enter; then a non-idle footer that is NOT the known marker."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = "> \n(generating response, press the cancel key to stop)"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)


def test_inject_user_message_via_tui_mid_turn_sends_one_enter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A steer delivered while agy is mid-turn sends exactly one Enter, no re-send.

    The footer is already ``esc to cancel`` (a turn is running), so the
    idle->running verification is unavailable and a second Enter could queue a
    spurious empty turn. The delivery must still pass readiness (active footer
    accepted, not waiting for an idle footer that will not appear), paste, and
    submit a single best-effort Enter without spinning the retry budget or
    raising.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    enters = {"n": 0}
    tui = {"pane": "> \nesc to cancel"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """agy stays mid-turn, but the draft clears after Enter."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> steer me\nesc to cancel"
        if cmd[-1] == "Enter":
            enters["n"] += 1
            tui["pane"] = "> \nesc to cancel"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content="steer me", timeout_s=0.5)
    assert enters["n"] == 1, "mid-turn submit must send exactly one Enter (no re-send)"


def test_inject_user_message_via_tui_ignores_transcript_echo_after_submit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    The submitted prompt remaining in transcript history is not a stuck draft.

    Claude/Kiro-style verification must scope matching to agy's live composer.
    After Enter, agy echoes the prompt above a fresh empty composer; matching the
    whole pane would falsely retry Enter and could submit an empty follow-up.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "Reply exactly: transcript echo ok"
    enters = {"n": 0}
    separator = "────────────────────────────────────────────────────────────────────────────────"
    tui = {"pane": f"{separator}\n>\n{separator}\n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """After Enter, keep the prompt only in transcript history."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"{separator}\n> {content}\n{separator}\n? for shortcuts"
        if cmd[-1] == "Enter":
            enters["n"] += 1
            tui["pane"] = (
                f"{separator}\n> {content}\n⣾  Generating...\n{separator}\n"
                f">\n{separator}\nesc to cancel"
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)
    assert enters["n"] == 1


def test_inject_user_message_via_tui_raises_when_target_never_advertised(
    tmp_path: Path,
) -> None:
    """No ``tmux.json`` → a loud RuntimeError (the turn must not silently vanish)."""
    with pytest.raises(RuntimeError, match="tmux target was not advertised"):
        inject_user_message_via_tui(tmp_path / "bridge", content="hi", timeout_s=0.0)


def test_inject_user_message_via_tui_raises_when_session_dead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A dead tmux pane (agy TUI exited) fails fast with a restart hint."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """has-session reports the pane is gone."""
        del kwargs
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="no longer running"):
        inject_user_message_via_tui(bridge_dir, content="hi", timeout_s=0.5)


def test_inject_user_message_via_tui_raises_when_session_dies_before_submit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A TUI that exits between the readiness check and the submit fails fast.

    The entry liveness check passes, but ``_submit_and_verify`` re-checks before
    each Enter — so a pane that dies after the paste raises the specific
    "exited before the message could be submitted" error instead of spinning the
    full submit budget and then blaming paste-coalescing.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    has_session_calls = {"n": 0}
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Alive at the entry check; dead by the time the submit re-checks."""
        del kwargs
        if "has-session" in cmd:
            has_session_calls["n"] += 1
            # 1st call = entry gate (alive); later calls = per-submit re-check (dead).
            return SimpleNamespace(returncode=0 if has_session_calls["n"] == 1 else 1, stdout="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> draft message\n? for shortcuts"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="exited before the message could be submitted"):
        inject_user_message_via_tui(bridge_dir, content="draft message", timeout_s=0.5)


@pytest.mark.parametrize("background_widget", [False, True])
def test_inject_user_message_via_tui_raises_when_paste_never_renders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    background_widget: bool,
) -> None:
    """A successful tmux paste command is not enough; the draft must render."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")

    sep = "─" * 60
    pane = f"draft message\n{sep}\n> \n{sep}"
    if background_widget:
        pane += f"\n  ● pytest running\n{sep}"
    pane += "\n? for shortcuts"
    enters: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Pane stays empty even after paste-buffer returns successfully."""
        del kwargs
        if cmd[-1] == "Enter":
            enters.append("Enter")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="did not render the pasted message"):
        inject_user_message_via_tui(bridge_dir, content="draft message", timeout_s=0.5)
    assert not enters


@pytest.mark.parametrize("wrapped_tail", [False, True])
def test_inject_user_message_via_tui_raises_when_turn_never_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    wrapped_tail: bool,
) -> None:
    """
    If no turn ever starts after the submit attempts, the delivery raises.

    The pasted draft stays visible forever (Enter never takes), so after the
    bounded re-send budget the executor gets a clear error rather than a false
    success.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    sep = "─" * 60
    footer = (
        f"\n{sep}\n  ● pytest running\n{sep}\n? for shortcuts"
        if wrapped_tail
        else "\n? for shortcuts"
    )
    content = (
        "Inspect these observations "
        + "compare temperature and humidity " * 12
        + "then summarize the final observations."
        if wrapped_tail
        else "draft message"
    )
    tui = {"pane": f"{sep}\n> {footer}"}
    enters: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Pane never leaves idle — the submit never starts a turn."""
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            draft = (
                "> then summarize the final\n  observations."
                if wrapped_tail
                else "> draft message"
            )
            tui["pane"] = f"{sep}\n{draft}{footer}"
        if cmd[-1] == "Enter":
            enters.append("Enter")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="draft is still visible"):
        inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)
    assert enters


def test_inject_user_message_via_tui_rejects_empty_content(tmp_path: Path) -> None:
    """Empty content is a programming error, not something to type into the TUI."""
    with pytest.raises(RuntimeError, match="non-empty content"):
        inject_user_message_via_tui(tmp_path / "bridge", content="")


# ---------------------------------------------------------------------------
# Collapsed-paste draft detection
# ---------------------------------------------------------------------------


@pytest.fixture
def agy134_paste_captures() -> dict[str, str]:
    return {
        "mode_hint": """\
────────────────────────────────────────────────────────────────────────────────
> Accept-edits mode: file edits auto-approved (shift+tab to cycle)
────────────────────────────────────────────────────────────────────────────────
? for shortcuts                         accept-edits · Gemini 3.8 Flash · medium
""",
        "idle_empty": """\
────────────────────────────────────────────────────────────────────────────────
>
────────────────────────────────────────────────────────────────────────────────
? for shortcuts                         accept-edits · Gemini 3.8 Flash · medium
""",
        "placeholder": """\
────────────────────────────────────────────────────────────────────────────────
> [Pasted text #1 +15 lines]
────────────────────────────────────────────────────────────────────────────────
                                        accept-edits · Gemini 3.8 Flash · medium
""",
        "collapsed": """\
────────────────────────────────────────────────────────────────────────────────
> ↑ 9 more lines

  Paragraph 4: the quick brown fox jumps over the lazy dog while the runtime
  posts routine status messages into this session; treat them as status.

  Paragraph 5: the quick brown fox jumps over the lazy dog while the runtime
  posts routine status messages into this session; treat them as status.

  Paragraph 6: the quick brown fox jumps over the lazy dog while the runtime
  posts routine status messages into this session; treat them as status.

  </omnigent_agent_instructions>
  Reply with exactly PONG_FINAL
────────────────────────────────────────────────────────────────────────────────
                                        accept-edits · Gemini 3.8 Flash · medium
""",
    }


def test_agy_draft_candidate_lines_ignore_mode_hint(agy134_paste_captures: dict[str, str]) -> None:
    pane = agy134_paste_captures["mode_hint"]
    assert _mod._agy_draft_candidate_lines(_mod._agy_input_region(pane)) == []


def test_agy_draft_candidate_lines_keep_shortcut_suffix() -> None:
    pane = "> Explain the shortcut (shift+tab to cycle)\n? for shortcuts"
    assert _mod._agy_draft_candidate_lines(_mod._agy_input_region(pane)) == [
        "Explain the shortcut (shift+tab to cycle)"
    ]


def test_inject_user_message_via_tui_submits_shortcut_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    agy134_paste_captures: dict[str, str],
) -> None:
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    pane = agy134_paste_captures["mode_hint"]
    actions: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "Enter":
                assert pane == "> Explain the shortcut (shift+tab to cycle)\n? for shortcuts"
                pane = agy134_paste_captures["idle_empty"]
        elif "paste-buffer" in cmd:
            actions.append("paste")
            pane = "> Explain the shortcut (shift+tab to cycle)\n? for shortcuts"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    inject_user_message_via_tui(
        tmp_path, content="Explain the shortcut (shift+tab to cycle)", timeout_s=2.0
    )
    assert actions == ["C-a", "C-k", "paste", "Enter"]
    assert pane == agy134_paste_captures["idle_empty"]


@pytest.mark.parametrize(
    "initial,submitted,expected_batches",
    [
        ("mode_hint", "mode_hint", 0),
        ("mode_hint", "idle_empty", 0),
        ("read_only_hint", "idle_empty", 1),
    ],
)
def test_inject_user_message_via_tui_replaces_idle_hints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    agy134_paste_captures: dict[str, str],
    initial: str,
    submitted: str,
    expected_batches: int,
) -> None:
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    pane = (
        agy134_paste_captures["idle_empty"].replace(">\n", "> Some read-only hint\n")
        if initial == "read_only_hint"
        else agy134_paste_captures[initial]
    )
    actions: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "C-w":
                assert cmd[3:] == ["send-keys", "-t", "main", "-N", "300", "C-w"]
            elif cmd[-1] == "Enter":
                pane = agy134_paste_captures[submitted]
        elif "paste-buffer" in cmd:
            actions.append("paste")
            pane = agy134_paste_captures["collapsed"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    inject_user_message_via_tui(
        tmp_path,
        content="<omnigent_agent_instructions>\nbe terse\nReply with exactly PONG_FINAL",
        timeout_s=2.0,
    )
    assert actions == ["C-a", "C-k", *(["C-w"] * expected_batches), "paste", "Enter"]
    assert pane == agy134_paste_captures[submitted]


@pytest.mark.parametrize(
    "initial",
    [
        "> first line\n  second line\n? for shortcuts",
        "collapsed",
        "placeholder",
        "> ↑ 9 more lines\n? for shortcuts",
        "> ↑ 1 more line\n? for shortcuts",
    ],
)
def test_paste_and_submit_rejects_unchanged_idle_drafts_before_paste(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    agy134_paste_captures: dict[str, str],
    initial: str,
) -> None:
    pane = agy134_paste_captures.get(initial, initial)
    actions: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        assert "load-buffer" not in cmd and "paste-buffer" not in cmd
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "C-w":
                assert cmd[3:] == ["send-keys", "-t", "main", "-N", "300", "C-w"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="idle composer did not clear"):
        _mod._paste_and_submit(tmp_path, "/tmp/ex/tmux.sock", "main", content="New message")
    assert actions == ["C-a", "C-k", "C-w"]


@pytest.mark.parametrize(
    "shape,tail_needle,expected",
    [
        ("collapsed", "Reply with exactly PONG_", True),
        ("collapsed", "", False),
        ("unrelated", "Reply with exactly PONG_", False),
        ("placeholder", "Reply with exactly PONG_", True),
        ("idle_empty", "Reply with exactly PONG_", False),
        ("plain", "Reply with exactly PONG_", True),
        ("singular", "Reply with exactly PONG_", True),
        ("no_marker", "Reply with exactly PONG_", False),
    ],
)
def test_draft_in_input_region_agy134_shapes(
    agy134_paste_captures: dict[str, str], shape: str, tail_needle: str, expected: bool
) -> None:
    panes = {
        **agy134_paste_captures,
        "plain": (
            "────────\n> <omnigent_agent_instructions>\n  be terse\n"
            "  </omnigent_agent_instructions>\n  Reply with exactly PONG_FINAL\n"
            "────────\n? for shortcuts\n"
        ),
        "singular": agy134_paste_captures["collapsed"].replace("↑ 9 more lines", "↑ 1 more line"),
        "no_marker": agy134_paste_captures["collapsed"].replace("> ↑ 9 more lines", ">"),
        "unrelated": agy134_paste_captures["collapsed"].replace(
            "Reply with exactly PONG_FINAL", "unrelated visible tail"
        ),
    }
    assert (
        _mod._draft_in_input_region(
            panes[shape], "<omnigent_agent_instructi", ">", tail_needle=tail_needle
        )
        is expected
    )


_AGY_RULE = "─" * 80
_AGY_TASK_ROWS = {
    "one_task": "  ● [12:45:28] sleep 600 && echo done... running",
    "two_tasks": (
        "  ● [12:45:28] sleep 600 && echo done... running\n"
        "  ● [12:46:02] tail -f build.log... running"
    ),
    "overflow": (
        "  ● [12:46:02] tail -f build.log... running\n"
        "  ● [12:45:28] sleep 600 && echo done... running\n"
        "  ↓ 1 more"
    ),
}


_AGY_TASK_STATUS = "accept-edits · Gemini 4 Argon · high · 1 task(s) · /tasks"
_AGY_TASK_DRAFT_FOOTER = f"{' ' * 25}{_AGY_TASK_STATUS}"


def _agy_task_panel_pane(composer: str, footer: str, rows: str) -> str:
    """agy with background commands: composer, task panel, footer, each ruled."""
    ruled = f"{_AGY_RULE}\n{composer}\n{_AGY_RULE}\n{rows}\n{_AGY_RULE}\n{footer}\n"
    return f"  earlier reply\n{ruled}"


@pytest.fixture(params=["wrapped_single", "wrapped_multi", "char_placeholder", "line_placeholder"])
def agy_long_draft(request: pytest.FixtureRequest) -> tuple[str, str]:
    """Neutral text in captured 80-column collapsed/placeholder composer shapes."""
    rows = [
        "The archive contains the weekly records and the meeting notes.",
        "Each record carries a date and the name of the corresponding folder.",
        "The first section lists the entries collected during the morning.",
        "The second section records observations from the afternoon review.",
        "A separate index describes the available documents in date order.",
        "The catalog includes both complete records and short summaries.",
        "Entries with matching dates appear together in the same section.",
        "The final section contains references to the supporting material.",
        "Every reference includes the document title and its revision date.",
        "The supporting pages preserve the order used by the main catalog.",
        "The closing paragraph records the result of the archive review.",
        "The final entry is identified by archive-evidence-mar",
        "ker.",
    ]
    body = " ".join(rows).replace("mar ker.", "marker.")
    content = "Archive summary for the current reporting period. " + body
    if request.param == "wrapped_multi":
        content = content.replace("period. ", "period.\n")
    composer = "> ↑ 1 more lines\n" + "\n".join(f"  {row}" for row in rows)
    if request.param == "char_placeholder":
        content = "archived observations " * 47
        composer = "> [Pasted text #3 1034 chars]"
    elif request.param == "line_placeholder":
        content = "\n".join(
            f"Archive record {index}: observations retained." for index in range(22)
        )
        composer = "> [Pasted text #4 +22 lines]"
    footer = "                                            accept-edits · Gemini 4 Argon · high"
    pane = f"  earlier reply\n{_AGY_RULE}\n{composer}\n{_AGY_RULE}\n{footer}"
    return content, pane


def test_draft_in_input_region_matches_wrapped_suffix(agy_long_draft: tuple[str, str]) -> None:
    content, pane = agy_long_draft
    needle = _mod._submit_needle(content)
    tail_needle = _mod._submit_needle(content, from_tail=True)
    assert _mod._draft_in_input_region(pane, needle, ">", tail_needle=tail_needle)
    assert not _mod._draft_in_input_region(
        pane, needle, _mod._agy_input_region(pane), tail_needle=tail_needle
    )
    submitted = f"{content}\n{_AGY_RULE}\n>\n{_AGY_RULE}\n? for shortcuts"
    assert not _mod._draft_in_input_region(submitted, needle, ">", tail_needle=tail_needle)


@pytest.mark.parametrize("submit_clears", [True, False], ids=["accepted", "unchanged"])
def test_inject_user_message_via_tui_delivers_long_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    agy_long_draft: tuple[str, str],
    submit_clears: bool,
) -> None:
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content, draft = agy_long_draft
    empty = f"{_AGY_RULE}\n>\n{_AGY_RULE}\n? for shortcuts"
    pane = empty
    actions: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "Enter" and submit_clears:
                pane = f"{content}\n{empty}"
            elif cmd[-1] == "C-w":
                pane = empty
        elif "paste-buffer" in cmd:
            actions.append("paste")
            pane = draft
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    if submit_clears:
        inject_user_message_via_tui(tmp_path, content=content, timeout_s=2.0)
        assert actions == ["C-a", "C-k", "paste", "Enter"]
    else:
        with pytest.raises(RuntimeError, match="did not accept the submitted message"):
            inject_user_message_via_tui(tmp_path, content=content, timeout_s=2.0)
        assert actions == ["C-a", "C-k", "paste", *(["Enter"] * _mod._MAX_SUBMIT_ATTEMPTS)]


@pytest.mark.parametrize("rows", sorted(_AGY_TASK_ROWS))
def test_agy_input_region_skips_background_task_panel(rows: str) -> None:
    empty = _agy_task_panel_pane(">", _AGY_TASK_DRAFT_FOOTER, _AGY_TASK_ROWS[rows])
    draft = _agy_task_panel_pane(
        "> Reply with exactly PONG", _AGY_TASK_DRAFT_FOOTER, _AGY_TASK_ROWS[rows]
    )
    assert _mod._agy_input_region(empty) == ">"
    assert _mod._agy_draft_candidate_lines(_mod._agy_input_region(empty)) == []
    assert _mod._draft_in_input_region(draft, "Reply with exactly PONG", ">")


def test_agy_background_count_reads_live_panel_only() -> None:
    active = _AGY_TASK_ROWS["one_task"]
    rows = "\n".join([active, active, active.replace("running", "completed")])
    pane = _agy_task_panel_pane(">", _AGY_TASK_DRAFT_FOOTER, rows)
    assert _mod.agy_pane_background_task_count(pane) == 2
    foreground = _agy_task_panel_pane(">", "esc to cancel", rows)
    assert _mod.agy_pane_background_task_count(foreground) == 2
    stopped = pane.replace("running", "completed")
    assert _mod.agy_pane_background_task_count(f"{active}\n{stopped}") == 0


_AGY_TASK_SHAPED_DRAFT = "> [12:45:28] sleep 600 && echo done... running"


@pytest.mark.parametrize(
    "composer",
    [
        _AGY_TASK_SHAPED_DRAFT,
        f"{_AGY_TASK_SHAPED_DRAFT}\n{_AGY_TASK_ROWS['two_tasks'].splitlines()[1]}",
        "> Reply with exactly PONG\n  second line of the draft",
    ],
)
@pytest.mark.parametrize("panel", [False, True])
def test_agy_input_region_keeps_task_shaped_draft(composer: str, panel: bool) -> None:
    """The composer region is checked as a panel candidate and kept."""
    below = f"{_AGY_TASK_ROWS['one_task']}\n{_AGY_RULE}\n" if panel else ""
    pane = (
        f"{_AGY_RULE}\n  earlier reply\n{_AGY_RULE}\n{composer}\n{_AGY_RULE}\n"
        f"{below}? for shortcuts"
    )
    assert _mod._agy_input_region(pane) == composer


@pytest.mark.parametrize("rows", sorted(_AGY_TASK_ROWS))
def test_inject_user_message_via_tui_delivers_beside_background_task_panel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    rows: str,
) -> None:
    """An idle agy running a background command takes the turn at once."""
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "Reply with exactly PONG"
    pane = _agy_task_panel_pane(
        ">", f"? for shortcuts          {_AGY_TASK_STATUS}", _AGY_TASK_ROWS[rows]
    )
    actions: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "Enter":
                pane = _agy_task_panel_pane(">", "esc to cancel", _AGY_TASK_ROWS[rows])
        elif "paste-buffer" in cmd:
            actions.append("paste")
            pane = _agy_task_panel_pane(
                f"> {content}", _AGY_TASK_DRAFT_FOOTER, _AGY_TASK_ROWS[rows]
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    inject_user_message_via_tui(tmp_path, content=content, timeout_s=2.0)
    assert actions == ["C-a", "C-k", "paste", "Enter"]


def test_draft_in_input_region_rejects_unchanged_captured_baseline(
    agy134_paste_captures: dict[str, str],
) -> None:
    pane = agy134_paste_captures["collapsed"]
    baseline = pane.split("\n", 1)[1].rsplit("\n────────", 1)[0]
    assert not _mod._draft_in_input_region(
        pane, "<omnigent_agent_instructi", baseline, tail_needle="Reply with exactly PONG_"
    )


@pytest.mark.parametrize(
    "pane,expected",
    [
        ("esc to cancel\n────────\n>\n────────\n? for shortcuts", False),
        ("────────\n> esc to cancel\n────────\n? for shortcuts", False),
        (
            "────────\n>\n────────\nesc to cancel                    "
            "accept-edits · Gemini 3.8 Flash · high",
            True,
        ),
        ("────────\n>\n────────\nstatus\nesc to cancel", True),
        ("> \nesc to cancel", True),
        ("> esc to cancel\n? for shortcuts", True),
        ("> \n? for shortcuts", False),
    ],
)
def test_agy_turn_running_uses_footer_when_separators_exist(pane: str, expected: bool) -> None:
    assert _mod._agy_turn_running(pane) is expected


@pytest.mark.parametrize("location", ["draft", "transcript"])
@pytest.mark.parametrize("footer,expected", [("? for shortcuts", False), ("esc to cancel", True)])
def test_agy_turn_running_ignores_embedded_separator(
    location: str, footer: str, expected: bool
) -> None:
    text = "esc to cancel\n────────\nmore text"
    pane = (
        f"────────\n> {text}\n────────\n{footer}"
        if location == "draft"
        else f"{text}\n────────\n>\n────────\n{footer}"
    )
    assert _mod._agy_turn_running(pane) is expected


@pytest.mark.parametrize("initial", ["draft_marker", "history_marker", "active", "capture_retry"])
def test_inject_user_message_via_tui_distinguishes_footer_and_retries_baseline_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    agy134_paste_captures: dict[str, str],
    initial: str,
) -> None:
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    idle = agy134_paste_captures["idle_empty"]
    draft = agy134_paste_captures["collapsed"].replace(
        "Paragraph 4:", "Paragraph 4: esc to cancel"
    )
    draft += "? for shortcuts\n"
    history = "Earlier text: esc to cancel\n" if initial == "history_marker" else ""
    active = initial == "active"
    pane = (
        idle.replace("? for shortcuts", "esc to cancel")
        if active
        else history
        + (agy134_paste_captures["collapsed"] + "? for shortcuts\n" if history else draft)
    )
    actions: list[str] = []
    baseline_pending = False
    failed_captures = 0
    enters = 0

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane, baseline_pending, failed_captures, enters
        if "capture-pane" in cmd:
            if baseline_pending and initial == "capture_retry" and failed_captures == 0:
                failed_captures += 1
                return SimpleNamespace(returncode=1, stdout="", stderr="capture failed")
            baseline_pending = False
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "C-k":
                baseline_pending = True
            elif cmd[-1] == "C-w":
                assert cmd[3:] == ["send-keys", "-t", "main", "-N", "300", "C-w"]
                pane = history + idle
            elif cmd[-1] == "Enter":
                enters += 1
                if active or enters == 2:
                    pane = history + idle.replace("? for shortcuts", "esc to cancel")
        elif "paste-buffer" in cmd:
            actions.append("paste")
            if not active:
                assert pane == history + idle, "leftover draft must clear before paste"
            pane = history + draft
            if active:
                pane = pane.replace("? for shortcuts", "esc to cancel")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    inject_user_message_via_tui(
        tmp_path,
        content="<omnigent_agent_instructions>\nesc to cancel\nReply with exactly PONG_FINAL",
        timeout_s=2.0,
    )
    assert actions == (
        ["C-a", "C-k", "paste", "Enter"]
        if active
        else ["C-a", "C-k", "C-w", "paste", "Enter", "Enter"]
    )
    assert failed_captures == (1 if initial == "capture_retry" else 0)


@pytest.mark.parametrize("marker_location", ["draft", "history"])
def test_submit_and_verify_rejects_draft_with_marker_outside_footer(
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    marker_location: str,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        _mod.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    pane = "────────\n> Keep this draft\n────────\n? for shortcuts"
    if marker_location == "draft":
        pane = pane.replace("Keep this draft", "Keep this draft esc to cancel")
    else:
        pane = "Earlier text: esc to cancel\n" + pane
    enters: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        if "send-keys" in cmd:
            enters.append(cmd[-1])
        return SimpleNamespace(returncode=0, stdout=pane, stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="draft_visible=True"):
        _mod._submit_and_verify(
            "/tmp/ex/tmux.sock",
            "main",
            needle="Keep this draft",
            baseline_region=">",
            draft_seen=True,
        )
    assert enters == ["Enter", "Enter", "Enter"]


def test_paste_and_submit_rejects_failed_baseline_capture_before_paste(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast_tmux_timeouts: None
) -> None:
    captures = 0
    actions: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal captures
        assert "load-buffer" not in cmd and "paste-buffer" not in cmd
        if "capture-pane" in cmd:
            captures += 1
            return SimpleNamespace(returncode=1, stdout="", stderr="capture failed")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="baseline capture-pane failed before paste"):
        _mod._paste_and_submit(tmp_path, "/tmp/ex/tmux.sock", "main", content="New message")
    assert captures >= 2, "failed capture must be retried within the budget"
    assert actions == ["C-a", "C-k"]


def test_clear_idle_composer_rejects_empty_capture() -> None:
    with pytest.raises(RuntimeError, match="capture-pane failed; captured_pane_empty=True"):
        _mod._clear_idle_composer("/tmp/ex/tmux.sock", "main", "")


def test_paste_and_submit_rejects_failed_capture_after_idle_clear_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fast_tmux_timeouts: None
) -> None:
    pane = "────────\n> [Pasted text #1 +17 lines]\n────────\n? for shortcuts"
    failed_captures = 0
    actions: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane, failed_captures
        assert "load-buffer" not in cmd and "paste-buffer" not in cmd
        if "capture-pane" in cmd:
            if not pane:
                failed_captures += 1
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "C-w":
                assert cmd[3:] == ["send-keys", "-t", "main", "-N", "300", "C-w"]
                pane = ""
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="capture-pane failed; captured_pane_empty=True"):
        _mod._paste_and_submit(tmp_path, "/tmp/ex/tmux.sock", "main", content="New message")
    assert failed_captures >= 2, "failed capture must be retried within the batch window"
    assert actions == ["C-a", "C-k", "C-w"]


@pytest.mark.parametrize("marker_location", ["draft", "history"])
def test_paste_and_submit_does_not_treat_idle_marker_text_as_mid_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    marker_location: str,
) -> None:
    monkeypatch.setattr(_mod, "_PASTE_COMMIT_TIMEOUT_S", 0.01)
    idle = "────────\n>\n────────\n? for shortcuts"
    pane = idle
    actions: list[str] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "paste-buffer" in cmd:
            actions.append("paste")
            pane = idle.replace(">", "> unrelated tail")
            if marker_location == "draft":
                pane = pane.replace("> unrelated tail", "> unrelated tail esc to cancel")
            else:
                pane = "Earlier text: esc to cancel\n" + pane
        elif "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "C-w":
                pane = idle
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="did not render the pasted message"):
        _mod._paste_and_submit(tmp_path, "/tmp/ex/tmux.sock", "main", content="New message")
    assert actions == ["C-a", "C-k", "paste", "C-w"]
    assert pane == idle


@pytest.mark.parametrize("marker_location", ["draft", "history"])
def test_account_verification_rejected_ignores_marker_outside_footer(
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    marker_location: str,
) -> None:
    pane = _VERIFYING_PANE
    if marker_location == "draft":
        pane = pane.replace("> ", "> esc to cancel")
    else:
        pane = "Earlier text: esc to cancel\n" + pane
    monkeypatch.setattr(_mod, "_capture_pane", lambda *_: pane)
    assert _mod._account_verification_rejected("/tmp/ex/tmux.sock", "main")


@pytest.mark.parametrize(
    "initial,expected_batches,submit_attempts,clear_delay",
    [
        ("leftover", 1, 1, 0),
        ("leftover", 1, 1, 2),
        ("placeholder", 1, 1, 0),
        ("active", 0, 1, 0),
        ("empty", 0, 1, 0),
        ("empty", 0, 2, 0),
    ],
)
def test_inject_user_message_via_tui_clears_idle_leftovers_and_submits_visible_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    agy134_paste_captures: dict[str, str],
    initial: str,
    expected_batches: int,
    submit_attempts: int,
    clear_delay: int,
) -> None:
    # These cropped composer fixtures start after the readiness gate.
    monkeypatch.setattr(_mod, "_wait_for_agy_prompt_ready", lambda *args, **kwargs: None)
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    active = initial == "active"
    shape = (
        "idle_empty"
        if initial == "empty"
        else "placeholder"
        if initial == "placeholder"
        else "collapsed"
    )
    pane = agy134_paste_captures[shape]
    if active:
        pane += "esc to cancel\n"
    actions: list[str] = []
    enters = 0
    clearing = False

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane, enters, clearing, clear_delay
        assert "Escape" not in cmd and "C-c" not in cmd
        if "capture-pane" in cmd:
            if clearing:
                if clear_delay:
                    clear_delay -= 1
                else:
                    pane = agy134_paste_captures["idle_empty"]
                    clearing = False
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "C-w":
                assert cmd[3:] == ["send-keys", "-t", "main", "-N", "300", "C-w"]
                clearing = True
            elif cmd[-1] == "Enter":
                enters += 1
                if enters == submit_attempts:
                    pane = agy134_paste_captures["idle_empty"]
        elif "paste-buffer" in cmd:
            actions.append("paste")
            if not active:
                assert pane == agy134_paste_captures["idle_empty"]
            pane = agy134_paste_captures["collapsed"] + ("esc to cancel\n" if active else "")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    content = "<omnigent_agent_instructions>\nbe terse\nReply with exactly PONG_FINAL"
    inject_user_message_via_tui(tmp_path, content=content, timeout_s=2.0)
    assert actions == [
        "C-a",
        "C-k",
        *(["C-w"] * expected_batches),
        "paste",
        *(["Enter"] * submit_attempts),
    ]


def test_inject_user_message_via_tui_rejects_uncleared_idle_composer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    agy134_paste_captures: dict[str, str],
) -> None:
    # These cropped composer fixtures start after the readiness gate.
    monkeypatch.setattr(_mod, "_wait_for_agy_prompt_ready", lambda *args, **kwargs: None)
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    actions: list[str] = []
    pane = agy134_paste_captures["collapsed"]

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane
        assert "Escape" not in cmd and "C-c" not in cmd
        assert "load-buffer" not in cmd and "paste-buffer" not in cmd
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "C-w":
                assert cmd[3:] == ["send-keys", "-t", "main", "-N", "300", "C-w"]
                pane = pane.replace("Paragraph 4:", "Paragraph 4: remaining")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="draft_candidates_empty=False") as exc:
        inject_user_message_via_tui(
            tmp_path, content="Reply with exactly PONG_FINAL", timeout_s=2.0
        )
    assert actions == ["C-a", "C-k", "C-w", "C-w", "C-w", "C-w"]
    assert "composer_tail:" in str(exc.value)
    assert "Reply with exactly PONG_FINAL" in str(exc.value)


@pytest.mark.parametrize(
    "after_wait,expected_batches",
    [
        ("draft", 1),
        ("stuck", 4),
        ("clear_error", 1),
        ("active", 0),
        ("empty", 0),
        ("empty_capture", 0),
    ],
)
def test_inject_user_message_via_tui_cleans_failed_idle_render(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    agy134_paste_captures: dict[str, str],
    after_wait: str,
    expected_batches: int,
) -> None:
    write_tmux_target(tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    monkeypatch.setattr(_mod, "_PASTE_COMMIT_TIMEOUT_S", 0.01)
    pane = agy134_paste_captures["idle_empty"]
    actions: list[str] = []
    checks = 0
    recognize_draft = _mod._draft_in_input_region

    def recognize_and_advance(
        captured_pane: str,
        needle: str,
        baseline_region: str,
        extra_needles: tuple[str, ...] = (),
        *,
        tail_needle: str = "",
    ) -> bool:
        nonlocal checks, pane
        checks += 1
        if after_wait == "active":
            pane += "esc to cancel\n"
        elif after_wait == "empty_capture":
            pane = ""
        return recognize_draft(
            captured_pane, needle, baseline_region, extra_needles, tail_needle=tail_needle
        )

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal pane
        assert "Escape" not in cmd and "C-c" not in cmd
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "send-keys" in cmd:
            actions.append(cmd[-1])
            if cmd[-1] == "C-w":
                assert cmd[3:] == ["send-keys", "-t", "main", "-N", "300", "C-w"]
                assert checks > 0, "cleanup must follow the failed render wait"
                if after_wait == "clear_error":
                    return SimpleNamespace(returncode=1, stdout="", stderr="word deletion failed")
                if after_wait == "draft":
                    pane = agy134_paste_captures["idle_empty"]
                elif after_wait == "stuck":
                    pane = pane.replace(
                        "unrelated visible tail", "unrelated visible tail shrinking"
                    )
        elif "paste-buffer" in cmd:
            actions.append("paste")
            if after_wait != "empty":
                pane = agy134_paste_captures["collapsed"].replace(
                    "Reply with exactly PONG_FINAL", "unrelated visible tail"
                )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr(_mod, "_draft_in_input_region", recognize_and_advance)
    with pytest.raises(RuntimeError, match="did not render the pasted message"):
        inject_user_message_via_tui(
            tmp_path,
            content="<omnigent_agent_instructions>\nReply with exactly PONG_FINAL",
            timeout_s=2.0,
        )
    assert actions == ["C-a", "C-k", "paste", *(["C-w"] * expected_batches)]
    if after_wait == "draft":
        assert pane == agy134_paste_captures["idle_empty"]


def test_draft_in_input_region_detects_collapsed_paste_placeholder() -> None:
    """
    agy's collapsed-paste placeholder counts as a rendered draft.

    Past ~13 line breaks agy replaces the pasted text with a single
    ``[Pasted text #N +M lines]`` row instead of echoing it, so the needle is
    never visible in the composer. Without this the render gate reads a
    correctly pasted multi-line prompt as "never rendered".
    """
    baseline = "> "
    pane = "> [Pasted text #1 +17 lines]\n? for shortcuts"
    assert _mod._draft_in_input_region(pane, "Find the current weather", baseline)
    # Once the placeholder leaves the composer the draft is gone (submit verified).
    submitted = "> \n? for shortcuts"
    assert not _mod._draft_in_input_region(submitted, "Find the current weather", baseline)


_LONG_PASTE_CONTENT = "\n".join(
    ["Find the current weather and inspect these observations"]
    + [f"Observation {index}: compare temperature and humidity" for index in range(16)]
    + ["Summarize the observations and finish the report"]
)
_LONG_PASTE_TAIL = _LONG_PASTE_CONTENT.splitlines()[-1]
_PASTE_COMPOSERS = {
    "ordinary": f"> {_LONG_PASTE_CONTENT.splitlines()[0]}",
    "collapsed": "  [Pasted text #1 +18 lines]",
    "scrolled": f"> ↑ 17 more lines\n  {_LONG_PASTE_TAIL}",
    "wrapped-tail": f"> {_LONG_PASTE_TAIL[:14]}\n  {_LONG_PASTE_TAIL[14:]}",
}


def _paste_pane(composer: str, *, background_widget: bool, footer: str = "? for shortcuts") -> str:
    """Render a composer below transcript history and above an optional task widget."""
    sep = "─" * 60
    pane = f"{sep}\n> previous prompt\n{sep}\n{composer}\n{sep}"
    if background_widget:
        pane += f"\n  ● pytest running\n{sep}"
    return pane + "\n" + footer


@pytest.mark.parametrize("draft_style", list(_PASTE_COMPOSERS))
@pytest.mark.parametrize("background_widget", [False, True])
def test_draft_in_input_region_detects_hidden_and_wrapped_pastes(
    draft_style: str, background_widget: bool
) -> None:
    """Layout variants recognize a changed draft and reject unchanged or cleared regions."""
    empty = _paste_pane("> ", background_widget=background_widget)
    baseline = _mod._agy_input_region(empty)
    rendered = _PASTE_COMPOSERS[draft_style]
    pane = _paste_pane(rendered, background_widget=background_widget)
    assert _mod._agy_input_region(pane) == rendered
    needles = _mod._submit_needles(_LONG_PASTE_CONTENT)
    extra_needles = tuple(needles[1:])
    assert _mod._draft_in_input_region(pane, needles[0], baseline, extra_needles)
    assert not _mod._draft_in_input_region(pane, needles[0], rendered, extra_needles)
    assert not _mod._draft_in_input_region(empty, needles[0], baseline, extra_needles)
    if draft_style == "wrapped-tail":
        assert not _mod._draft_in_input_region(pane, needles[0], baseline)
    elif draft_style == "ordinary":
        assert _mod._draft_in_input_region(pane, needles[0], baseline)


@pytest.mark.parametrize(("needle", "matches"), [("temperature", True), ("temperament", False)])
def test_needle_matches_candidates_across_a_mid_word_wrap(needle: str, matches: bool) -> None:
    assert _mod._needle_matches_candidates(needle, ["The tempe", "rature is stable"]) is matches


@pytest.mark.parametrize(
    ("draft_style", "background_widget"),
    [
        pytest.param("collapsed", True, id="collapsed-widget"),
        pytest.param("wrapped-tail", False, id="wrapped-tail"),
    ],
)
def test_inject_user_message_via_tui_submits_a_collapsed_paste(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
    draft_style: str,
    background_widget: bool,
) -> None:
    """Hidden or wrapped draft text submits once even above a background widget."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    rendered = _paste_pane(_PASTE_COMPOSERS[draft_style], background_widget=background_widget)
    submitted = _paste_pane("> ", background_widget=background_widget, footer="esc to cancel")
    tui = {"pane": _paste_pane("> ", background_widget=background_widget)}
    captures: list[str] = []
    enters = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """agy collapses the paste, then starts a turn on Enter."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            captures.append(tui["pane"])
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = rendered
        if cmd[-1] == "Enter":
            assert rendered in captures, "observe the rendered draft before Enter"
            enters["n"] += 1
            tui["pane"] = submitted
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=_LONG_PASTE_CONTENT, timeout_s=0.5)

    assert enters["n"] == 1, "the rendered draft should submit on the first Enter"
    assert captures[-1] == submitted, "observe the consumed draft after Enter"


# ---------------------------------------------------------------------------
# Account-verification re-delivery
# ---------------------------------------------------------------------------


_VERIFYING_PANE = (
    "⚠ Verifying your account...\n"
    "  ⎿  We're finishing verifying your account eligibility.\n"
    "     This usually takes a moment. Please try again shortly.\n"
    "────────\n> \n────────\n? for shortcuts"
)


def test_inject_user_message_via_tui_redelivers_while_account_verifying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A turn agy answers with its account-verification notice is re-delivered.

    agy consumes a turn submitted before its startup eligibility check settles —
    the draft leaves the composer, so the submit verifies — and renders the
    notice instead of starting a cascade. Without a re-delivery the turn is lost
    and the terminal sits idle, which is what a programmatically dispatched
    sub-agent hits on every launch.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    tui = {"pane": "> \n? for shortcuts"}
    pastes = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Reject the first submit with the notice; start a turn on the second."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            pastes["n"] += 1
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = _VERIFYING_PANE if pastes["n"] == 1 else "> \nesc to cancel"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert pastes["n"] == 2, "expected the rejected turn to be re-delivered once"


def test_inject_user_message_via_tui_raises_when_account_verification_never_clears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    Re-delivery is bounded: a never-clearing notice surfaces a clear error.

    Retrying forever would hang the turn; the executor needs a failure it can
    surface so the user learns the account is not usable yet.
    """
    monkeypatch.setattr(_mod, "_VERIFY_RETRY_TIMEOUT_S", 0.0)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Every submit is answered with the verification notice."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = _VERIFYING_PANE
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="still verifying the Antigravity account"):
        inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)


def test_inject_user_message_via_tui_does_not_redeliver_an_accepted_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """
    A stale notice left on screen from a prior attempt never causes a duplicate.

    agy clears the notice only when a turn actually starts, so the running-turn
    marker must win over notice text still visible in the same capture.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    tui = {"pane": "> \n? for shortcuts"}
    pastes = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Start a turn while the previous attempt's notice is still rendered."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            pastes["n"] += 1
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = _VERIFYING_PANE.replace("? for shortcuts", "esc to cancel")
        return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert pastes["n"] == 1, "a running turn must not be re-delivered"


def test_inject_user_message_via_tui_ignores_stale_notice_with_changed_active_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A renamed active footer still prevents a stale-notice duplicate."""
    monkeypatch.setattr(_mod, "_VERIFY_RETRY_TIMEOUT_S", 0.2)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    content = "do the thing"
    tui = {"pane": "> \n? for shortcuts"}
    pastes = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Reject once, then accept while the stale notice remains visible."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            pastes["n"] += 1
            tui["pane"] = f"> {content}\n? for shortcuts"
        if cmd[-1] == "Enter":
            tui["pane"] = (
                _VERIFYING_PANE
                if pastes["n"] == 1
                else _VERIFYING_PANE.replace(
                    "? for shortcuts", "(generating response, press the cancel key to stop)"
                )
            )
        return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content=content, timeout_s=0.5)

    assert pastes["n"] == 2, "the accepted retry must not be delivered again"


# ---------------------------------------------------------------------------
# Composer-region detection robustness (#1598 review follow-ups)
# ---------------------------------------------------------------------------


def test_agy_separator_line_accepts_pure_and_decorated_rules() -> None:
    """Separator detection accepts a pure ─ rule and corner/join-decorated rules.

    agy 1.0.14 renders a pure ``─`` composer rule, but a future build could frame
    it with box-drawing corners; detection must tolerate that without matching
    ordinary text or a short dash run.
    """
    assert _mod._agy_separator_line("─" * 60)
    assert _mod._agy_separator_line("╭" + "─" * 40 + "╮")
    assert _mod._agy_separator_line("├" + "─" * 20 + "┤")
    # Not separators: ordinary text, ASCII dashes, and < 8 rule chars.
    assert not _mod._agy_separator_line("> Generating the answer now")
    assert not _mod._agy_separator_line("--- short ---")
    assert not _mod._agy_separator_line("─────")


def test_draft_candidate_lines_keep_prompt_text_with_status_words() -> None:
    """A draft line carrying the ``>`` prompt is kept even if it contains a status word.

    The chrome filters (``Generating``/idle/active markers) must apply only to
    non-prompt rows; otherwise a legitimate message whose first line contains such
    a word is filtered out and the turn is misread as "never rendered".
    """
    region = "> Generating a fix for the esc to cancel bug\n? for shortcuts"
    candidates = _mod._agy_draft_candidate_lines(region)
    assert "Generating a fix for the esc to cancel bug" in candidates
    # The non-prompt idle footer row is still filtered.
    assert "? for shortcuts" not in candidates


def test_draft_in_input_region_keeps_prompt_text_with_status_words() -> None:
    """A draft whose first line contains 'Generating' is detected, not hard-failed."""
    sep = "─" * 60
    baseline = _mod._agy_input_region(f"{sep}\n>\n{sep}\n? for shortcuts")
    content = "Generating the migration is slow, please fix it"
    needle = _mod._submit_needle(content)
    pane = f"{sep}\n> {content}\n{sep}\n? for shortcuts"
    assert _mod._draft_in_input_region(pane, needle, baseline)


def test_draft_in_input_region_matches_short_message_by_composer_change() -> None:
    """An empty needle (short message) is detected by a changed composer, not text.

    A draft in a composer that differs from the pre-paste baseline counts as
    present; the unchanged baseline (or a fresh empty composer after submit) does
    not — so short messages are render/submit-verified instead of submitted blind.
    """
    sep = "─" * 60
    baseline = _mod._agy_input_region(f"{sep}\n>\n{sep}\n? for shortcuts")
    pane_with_draft = f"{sep}\n> ok\n{sep}\n? for shortcuts"
    pane_after_submit = f"{sep}\n> ok\n{sep}\n>\n{sep}\nesc to cancel"
    assert _mod._draft_in_input_region(pane_with_draft, "", baseline)
    assert not _mod._draft_in_input_region(pane_after_submit, "", baseline)


def test_format_pane_debug_tail_redacts_email_and_secrets() -> None:
    """The diagnostic pane tail redacts emails and common secret shapes (#1598)."""
    pane = (
        "signed in as alice@example.com\n"
        "key sk-ABCDEF0123456789ABCDEF\n"
        "export GH=ghp_ABCDEFGHIJ0123456789ABCDEFGHIJ\n"
        "Authorization: Bearer abcdef123456\n"
        "> draft text"
    )
    out = _mod._format_pane_debug_tail(pane)
    assert "alice@example.com" not in out
    assert "sk-ABCDEF0123456789ABCDEF" not in out
    assert "ghp_ABCDEFGHIJ0123456789ABCDEFGHIJ" not in out
    assert "[REDACTED_EMAIL]" in out
    assert "[REDACTED_SECRET]" in out
    assert "> draft text" in out  # non-secret context is preserved
    assert _mod._format_pane_debug_tail("") == "<empty pane>"


def test_inject_user_message_via_tui_delivers_short_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A short message with no stable needle ('ok') is render- and submit-verified.

    The empty-needle path must not submit blind: the draft is confirmed to render
    by composer change, and submission is confirmed by the draft clearing — so a
    legitimate short turn is delivered with exactly one verified Enter.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    enters = {"n": 0}
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Idle, draft after paste, composer clears after Enter."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> ok\n? for shortcuts"
        if cmd[-1] == "Enter":
            enters["n"] += 1
            tui["pane"] = "> \n? for shortcuts"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message_via_tui(bridge_dir, content="ok", timeout_s=0.5)
    assert enters["n"] == 1


def test_inject_user_message_via_tui_short_message_raises_when_not_submitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _fast_tmux_timeouts: None,
) -> None:
    """A short message whose draft never clears fails loudly, not silently.

    Regression guard for the empty-needle path: previously a no-needle message was
    submitted with a single unverified Enter, so a folded Enter left it stuck in
    the composer and the turn was silently lost. It must now raise.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    tui = {"pane": "> \n? for shortcuts"}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """Draft renders but never clears (Enter folded into the paste burst)."""
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = "> ok\n? for shortcuts"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="draft is still visible"):
        inject_user_message_via_tui(bridge_dir, content="ok", timeout_s=0.5)


# ---------------------------------------------------------------------------
# Omnigent MCP relay wiring (sys_* tools) — #1194
# ---------------------------------------------------------------------------


def test_write_agent_instructions_refreshes_only_the_owned_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Always-on startup text is private and coexists with the user's rules."""
    bridge_dir = tmp_path / "bridge"
    rules_dir = agy_gemini_dir(bridge_dir) / "config" / "rules"
    rules_dir.mkdir(parents=True)
    user_rule = rules_dir / "user-rule.md"
    user_rule.write_text("Keep the user's rule.", encoding="utf-8")
    instructions = "  Authored instructions.  \n\nFramework guidance."

    path = write_agent_instructions(bridge_dir, instructions)

    assert path == rules_dir / "omnigent_instructions.md"
    assert path.read_text(encoding="utf-8") == (
        "---\ntrigger: always_on\n---\n\n" + instructions + "\n"
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert write_agent_instructions(bridge_dir, "Updated on resume.") == path
    assert "Updated on resume." in path.read_text(encoding="utf-8")
    assert "Authored instructions." not in path.read_text(encoding="utf-8")
    previous = path.read_bytes()

    def fail_replace(*_args: object) -> None:
        raise PermissionError("read-only startup rule")

    with monkeypatch.context() as patch:
        patch.setattr("omnigent.harnesses.antigravity_native.bridge.os.replace", fail_replace)
        with pytest.raises(PermissionError, match="read-only startup rule"):
            write_agent_instructions(bridge_dir, "Replacement must not be visible.")
    assert path.read_bytes() == previous
    assert {entry.name for entry in rules_dir.iterdir()} == {path.name, user_rule.name}
    assert write_agent_instructions(bridge_dir, None) is None
    assert not path.exists()
    assert user_rule.read_text(encoding="utf-8") == "Keep the user's rule."


@pytest.mark.parametrize("linked_dir", ["gemini", "rules", "cyclic-rules"])
def test_write_agent_instructions_never_follows_rules_outside_the_bridge(
    tmp_path: Path, linked_dir: str
) -> None:
    """A linked user configuration must not receive a generated startup rule."""
    bridge_dir = tmp_path / "bridge"
    gemini_dir = agy_gemini_dir(bridge_dir)
    real_rules = tmp_path / "real-rules"
    real_rules.mkdir()
    link = gemini_dir if linked_dir == "gemini" else gemini_dir / "config" / "rules"
    link.parent.mkdir(parents=True)
    link.symlink_to(
        link.name if linked_dir == "cyclic-rules" else real_rules, target_is_directory=True
    )

    expected_errors = (ValueError, OSError) if linked_dir == "cyclic-rules" else (ValueError,)
    with pytest.raises(expected_errors) as raised:
        write_agent_instructions(bridge_dir, "Startup text.")
    if isinstance(raised.value, ValueError):
        assert "isolated Gemini dir" in str(raised.value)

    assert list(real_rules.iterdir()) == []


def test_build_mcp_config_registers_omnigent_relay(tmp_path: Path) -> None:
    """build_mcp_config emits the shared serve-mcp relay command without enabledTools."""
    config = build_mcp_config(tmp_path, python_executable="python-test")
    server = config["mcpServers"]["omnigent"]
    assert server["command"] == "python-test"
    assert server["args"] == [
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.bridge",
        "serve-mcp",
        "--bridge-dir",
        str(tmp_path),
    ]
    # enabledTools is a visibility allowlist in agy and must stay omitted so
    # dynamically advertised relay tools (browser, memory, automations) stay visible.
    assert "enabledTools" not in server
    assert server["env"]["TMPDIR"]
    # The relay's HOME and data dir are pinned to the runner's so its bridge-root
    # validation matches where the bridge dir lives, even if a future agy launch
    # path customizes process environment.
    assert server["env"]["HOME"] == str(Path.home())
    assert server["env"]["OMNIGENT_DATA_DIR"] == str(data_dir())


def test_build_mcp_config_defaults_python_to_current_interpreter(tmp_path: Path) -> None:
    """Omitting python_executable uses sys.executable so the relay runs in our venv."""
    import sys

    server = build_mcp_config(tmp_path)["mcpServers"]["omnigent"]
    assert server["command"] == sys.executable


def test_write_mcp_config_targets_isolated_agy_gemini_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Without a user config, the relay alone lands in the isolated agy Gemini dir, silently."""
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    with caplog.at_level(logging.WARNING, logger=_mod.__name__):
        path = write_mcp_config(bridge_dir, python_executable="python-test")

    assert path == agy_gemini_dir(bridge_dir) / "config" / "mcp_config.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == build_mcp_config(bridge_dir, python_executable="python-test")
    assert payload["mcpServers"]["omnigent"]["command"] == "python-test"
    # The bridge token the shared relay requires is written into the bridge dir.
    assert json.loads((bridge_dir / "bridge.json").read_text(encoding="utf-8"))["token"]
    assert not [record for record in caplog.records if record.name == _mod.__name__]


def _write_user_mcp_config(fake_home: Path, payload: str) -> Path:
    real_config = fake_home / ".gemini" / "config" / "mcp_config.json"
    real_config.parent.mkdir(parents=True, exist_ok=True)
    real_config.write_text(payload, encoding="utf-8")
    return real_config


def test_write_mcp_config_inherits_user_mcp_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User ~/.gemini MCP servers are seeded beside the relay; the real file is untouched."""
    fake_home = tmp_path / "real-home"
    graft = {"command": "/usr/local/bin/graft", "args": ["mcp"], "env": {"GRAFT_INDEX": ".graft"}}
    user_payload = json.dumps(
        {"mcpServers": {"graft": graft, "graphify": {"command": "/usr/local/bin/graphify"}}}
    )
    real_config = _write_user_mcp_config(fake_home, user_payload)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    path = write_mcp_config(bridge_dir, python_executable="python-test")

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert set(servers) == {"graft", "graphify", "omnigent"}
    assert servers["graft"] == graft
    assert servers["omnigent"]["command"] == "python-test"
    assert real_config.read_text(encoding="utf-8") == user_payload


def test_write_mcp_config_relay_wins_user_name_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user server named ``omnigent`` never displaces the session relay."""
    fake_home = tmp_path / "real-home"
    _write_user_mcp_config(
        fake_home, json.dumps({"mcpServers": {"omnigent": {"command": "/usr/local/bin/other"}}})
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    path = write_mcp_config(bridge_dir, python_executable="python-test")

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    relay = build_mcp_config(bridge_dir, python_executable="python-test")["mcpServers"]
    assert servers == relay


@pytest.mark.parametrize(
    "payload",
    ["{not json", '{"mcpServers": "graft"}', None],
    ids=["not-json", "servers-string", "directory"],
)
def test_write_mcp_config_tolerates_malformed_user_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    payload: str | None,
) -> None:
    """A malformed or unreadable user config degrades to the relay alone, with a warning."""
    fake_home = tmp_path / "real-home"
    if payload is None:
        (fake_home / ".gemini" / "config" / "mcp_config.json").mkdir(parents=True)
    else:
        _write_user_mcp_config(fake_home, payload)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    with caplog.at_level(logging.WARNING, logger=_mod.__name__):
        path = write_mcp_config(bridge_dir, python_executable="python-test")

    written = json.loads(path.read_text(encoding="utf-8"))
    assert written == build_mcp_config(bridge_dir, python_executable="python-test")
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == _mod.__name__ and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1 and "seeding only the Omnigent relay" in warnings[0]


@pytest.mark.posix_only
def test_write_mcp_config_restricts_isolated_config_to_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inherited server env blocks can hold tokens, so only the owner may read the file."""
    fake_home = tmp_path / "real-home"
    _write_user_mcp_config(
        fake_home,
        json.dumps({"mcpServers": {"graft": {"command": "graft", "env": {"GRAFT_TOKEN": "s"}}}}),
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    # A looser file left by an earlier write must not keep its mode.
    stale = agy_gemini_dir(bridge_dir) / "config" / "mcp_config.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("{}", encoding="utf-8")
    stale.chmod(0o644)
    path = write_mcp_config(bridge_dir, python_executable="python-test")

    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["graft"]["env"] == {
        "GRAFT_TOKEN": "s"
    }


def test_write_mcp_bridge_config_is_idempotent(tmp_path: Path) -> None:
    """A second write keeps the existing token so a live relay is not re-tokened."""
    write_mcp_bridge_config(tmp_path)
    first = (tmp_path / "bridge.json").read_text(encoding="utf-8")
    write_mcp_bridge_config(tmp_path)
    assert (tmp_path / "bridge.json").read_text(encoding="utf-8") == first


def test_seed_isolated_agy_home_links_global_instructions_and_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Global instructions and both rule trees remain visible under --gemini_dir."""
    fake_home = tmp_path / "real-home"
    real_gemini = fake_home / ".gemini"
    contents = {
        Path("AGENTS.md"): "# global agents",
        Path("GEMINI.md"): "# global gemini",
        Path("config/rules/a.md"): "# global rule a",
        Path("antigravity-cli/rules/b.md"): "# global rule b",
    }
    for rel, content in contents.items():
        source = real_gemini / rel
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(content, encoding="utf-8")
    real_listing = sorted(p.relative_to(real_gemini) for p in real_gemini.rglob("*"))
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    iso_gemini = agy_gemini_dir(bridge_dir)
    for _ in range(2):
        seed_isolated_agy_home(bridge_dir)
        for rel in (
            Path("AGENTS.md"),
            Path("GEMINI.md"),
            Path("config/rules"),
            Path("antigravity-cli/rules"),
        ):
            link = iso_gemini / rel
            assert link.is_symlink()
            assert link.resolve() == real_gemini / rel
        for rel, content in contents.items():
            assert (iso_gemini / rel).read_text(encoding="utf-8") == content
            assert (real_gemini / rel).read_text(encoding="utf-8") == content
        assert sorted(p.relative_to(real_gemini) for p in real_gemini.rglob("*")) == real_listing

    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: empty_home))
    empty_bridge = tmp_path / "empty-bridge"
    seed_isolated_agy_home(empty_bridge)
    missing = agy_gemini_dir(empty_bridge) / "AGENTS.md"
    assert not missing.exists()
    assert not missing.is_symlink()


def test_seed_isolated_agy_home_links_symlinked_global_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    real_gemini = fake_home / ".gemini"
    real_gemini.mkdir(parents=True)
    generation = tmp_path / "generation.md"
    generation.write_text("# published global agents", encoding="utf-8")
    (real_gemini / "AGENTS.md").symlink_to(generation)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    seed_isolated_agy_home(bridge_dir)

    isolated_agents = agy_gemini_dir(bridge_dir) / "AGENTS.md"
    assert isolated_agents.is_symlink()
    assert isolated_agents.read_text(encoding="utf-8") == "# published global agents"


@pytest.mark.parametrize("existing", ["missing", "file", "symlink"])
def test_seed_isolated_agy_home_keeps_startup_instructions_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: str
) -> None:
    fake_home = tmp_path / "real-home"
    real_gemini = fake_home / ".gemini"
    real_gemini.mkdir(parents=True)
    source = real_gemini / "AGENTS.md"
    if existing == "file":
        source.write_text("USER-RULES", encoding="utf-8")
    elif existing == "symlink":
        target = tmp_path / "published.md"
        target.write_text("USER-RULES", encoding="utf-8")
        source.symlink_to(target)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    bridge = tmp_path / "bridge"
    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "AGENTS.md"
    for marker in ("GI-FIRST", "GI-SECOND"):
        seed_isolated_agy_home(bridge, startup_instructions=marker)
        assert not isolated.is_symlink()
        assert isolated.read_text() == (
            marker if existing == "missing" else f"USER-RULES\n\n{marker}"
        )
        assert isolated.stat().st_mode & 0o777 == 0o600
        if existing != "missing":
            assert source.read_text() == "USER-RULES"
        else:
            assert not source.exists()
    seed_isolated_agy_home(bridge, startup_instructions=None)
    assert "GI-SECOND" not in (isolated.read_text() if isolated.exists() else "")


def test_seed_isolated_agy_home_seeds_markers_but_never_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Account, installation and onboarding markers seed without copying tokens."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (fake_home / ".gemini" / "oauth_creds.json").write_text(
        '{"access_token":"mac-token"}', encoding="utf-8"
    )
    (fake_home / ".gemini" / "installation_id").write_text("root-install-id", encoding="utf-8")
    (fake_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        "linux-token", encoding="utf-8"
    )
    (fake_home / ".gemini" / "antigravity-cli" / "installation_id").write_text(
        "cli-install-id", encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    env = seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    assert env == {}
    macos_token = iso_gemini / "oauth_creds.json"
    linux_token = iso_gemini / "antigravity-cli" / "antigravity-oauth-token"
    assert not macos_token.exists()
    assert not linux_token.exists()
    assert (iso_gemini / "installation_id").read_text(encoding="utf-8") == "root-install-id"
    assert (iso_gemini / "antigravity-cli" / "installation_id").read_text(
        encoding="utf-8"
    ) == "cli-install-id"
    # The real credential files are left in place.
    assert (fake_home / ".gemini" / "oauth_creds.json").read_text(encoding="utf-8") == (
        '{"access_token":"mac-token"}'
    )
    assert (fake_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").read_text(
        encoding="utf-8"
    ) == "linux-token"
    # Onboarding + migration markers seeded so a headless launch never blocks.
    onboarding = iso_gemini / "antigravity-cli" / "cache" / "onboarding.json"
    assert json.loads(onboarding.read_text(encoding="utf-8"))["onboardingComplete"] is True
    assert (iso_gemini / "config" / ".migrated").is_file()


def test_seed_isolated_agy_home_trusts_workspace_in_isolated_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workspace trust is seeded under isolated --gemini_dir, not real ~/.gemini."""
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(
        json.dumps({"colorScheme": "dark", "trustedWorkspaces": ["/real/repo"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    workspace = tmp_path / "worktrees" / "feature-x"
    workspace.mkdir(parents=True)
    iso_gemini = agy_gemini_dir(bridge_dir)
    isolated_settings = iso_gemini / "antigravity-cli" / "settings.json"
    isolated_settings.parent.mkdir(parents=True)
    isolated_settings.write_text(
        json.dumps({"colorScheme": "solarized dark", "trustedWorkspaces": ["/existing"]}),
        encoding="utf-8",
    )

    seed_isolated_agy_home(bridge_dir, trusted_workspace=workspace)

    isolated = json.loads(isolated_settings.read_text(encoding="utf-8"))
    assert isolated["colorScheme"] == "solarized dark"
    assert isolated["trustedWorkspaces"] == ["/existing", str(workspace.resolve())]
    # The user's real agy settings are never modified by this bridge-scoped seed.
    assert json.loads(real_settings.read_text(encoding="utf-8")) == {
        "colorScheme": "dark",
        "trustedWorkspaces": ["/real/repo"],
    }


def test_seed_isolated_agy_home_copies_real_settings_as_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh seed copies the user's real settings.json into the isolated dir.

    The real settings carry backend config agy needs at turn time — notably the
    ``gcp`` project/location block for GCP/enterprise logins, without which every
    turn fails server-side with ``invalid location: ""`` while the session still
    looks logged in.
    """
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(
        json.dumps(
            {
                "gcp": {"project": "acme-prod", "location": "global"},
                "theme": "dark",
                "trustedWorkspaces": ["/real/repo"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    seed_isolated_agy_home(bridge_dir, trusted_workspace=workspace)

    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    isolated = json.loads(iso_settings.read_text(encoding="utf-8"))
    # Backend config survives the copy; the trust seeder merged on top of it.
    assert isolated["gcp"] == {"project": "acme-prod", "location": "global"}
    assert isolated["theme"] == "dark"
    assert isolated["trustedWorkspaces"] == ["/real/repo", str(workspace.resolve())]
    # The real settings file is never modified.
    assert json.loads(real_settings.read_text(encoding="utf-8"))["trustedWorkspaces"] == [
        "/real/repo"
    ]


def test_seed_isolated_agy_home_never_clobbers_existing_isolated_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-seed keeps the isolated settings file — per-session edits survive."""
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    iso_settings.parent.mkdir(parents=True)
    iso_settings.write_text(json.dumps({"model": "session-pick"}), encoding="utf-8")

    seed_isolated_agy_home(bridge_dir)

    isolated = json.loads(iso_settings.read_text(encoding="utf-8"))
    assert isolated["model"] == "session-pick"
    assert "theme" not in isolated
    assert isolated["permissions"]["allow"] == ["mcp(omnigent/*)"]


def test_seed_isolated_agy_home_merges_omnigent_mcp_allow_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP allow-rule merges into permissions.allow idempotently without mutating real home."""
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_payload = {
        "theme": "dark",
        "permissions": {
            "allow": ["mcp(other/*)"],
            "ask": ["shell(git push *)", "mcp(omnigent/*)"],
            "deny": ["shell(rm -rf *)", "mcp(omnigent/memory_search)"],
        },
    }
    real_settings.write_text(json.dumps(real_payload), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    seed_isolated_agy_home(bridge_dir)

    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    isolated = json.loads(iso_settings.read_text(encoding="utf-8"))
    assert isolated["theme"] == "dark"
    assert isolated["permissions"] == {
        "allow": ["mcp(other/*)", "mcp(omnigent/*)"],
        "ask": ["shell(git push *)", "mcp(omnigent/*)"],
        "deny": ["shell(rm -rf *)", "mcp(omnigent/memory_search)"],
    }
    assert json.loads(real_settings.read_text(encoding="utf-8")) == real_payload


@pytest.mark.parametrize("fault", ["read", "replace"])
def test_relay_permissions_preserve_settings_and_remove_temporary_files_after_io_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    bridge_dir = tmp_path / "bridge"
    settings = agy_gemini_dir(bridge_dir) / "antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    original = b'{"theme":"dark","permissions":{"deny":["mcp(other/write)"]}}'
    settings.write_bytes(original)
    read_text = Path.read_text

    def read(path: Path, *args: object, **kwargs: object) -> str:
        if path == settings:
            raise PermissionError("settings are unreadable")
        return read_text(path, *args, **kwargs)

    def replace(*_args: object) -> None:
        raise OSError("replacement failed")

    if fault == "read":
        monkeypatch.setattr(Path, "read_text", read)
    else:
        monkeypatch.setattr(_mod.os, "replace", replace)

    _mod._seed_isolated_agy_mcp_permissions(bridge_dir)

    assert settings.read_bytes() == original
    assert list(settings.parent.iterdir()) == [settings]


@pytest.mark.parametrize("escaped_parent", ["gemini", "cli"])
def test_relay_permissions_leave_settings_outside_the_bridge_unchanged(
    tmp_path: Path, escaped_parent: str
) -> None:
    bridge_dir = tmp_path / "bridge"
    gemini_dir = agy_gemini_dir(bridge_dir)
    outside = tmp_path / "outside"
    settings = outside / (
        "antigravity-cli/settings.json" if escaped_parent == "gemini" else "settings.json"
    )
    settings.parent.mkdir(parents=True)
    original = b'{"theme":"dark","permissions":{"allow":["mcp(other/read)"]}}'
    settings.write_bytes(original)
    linked = gemini_dir if escaped_parent == "gemini" else gemini_dir / "antigravity-cli"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(outside, target_is_directory=True)

    _mod._seed_isolated_agy_mcp_permissions(bridge_dir)

    assert settings.read_bytes() == original
    assert list(settings.parent.iterdir()) == [settings]


def test_seed_isolated_agy_home_populates_empty_settings_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty or whitespace-only settings.json still receives the Omnigent allow-rule."""
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    iso_settings.parent.mkdir(parents=True)
    iso_settings.write_text("  \n", encoding="utf-8")

    seed_isolated_agy_home(bridge_dir)

    isolated = json.loads(iso_settings.read_text(encoding="utf-8"))
    assert isolated["permissions"] == {"allow": ["mcp(omnigent/*)"]}


@pytest.mark.parametrize(
    "raw_content",
    [
        "{not valid json",
        "[]",
        json.dumps({"permissions": "not-an-object"}),
        json.dumps({"permissions": {"allow": "not-a-list"}}),
    ],
    ids=["invalid-json", "non-object-root", "non-object-permissions", "non-list-allow"],
)
def test_seed_isolated_agy_home_leaves_malformed_settings_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_content: str
) -> None:
    """Malformed or unexpected-shape isolated settings.json is left untouched."""
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    iso_settings.parent.mkdir(parents=True)
    iso_settings.write_text(raw_content, encoding="utf-8")

    seed_isolated_agy_home(bridge_dir)

    assert iso_settings.read_text(encoding="utf-8") == raw_content


def test_seed_isolated_agy_home_prefers_real_onboarding_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's real onboarding marker is copied over the synthetic default.

    The real marker carries auth-flow state the synthetic one lacks
    (``enterpriseOnboardingComplete``, ``previousAuthMethod``); without it an
    enterprise/GCP login re-enters the first-run wizard, which blocks TUI
    injection.
    """
    fake_home = tmp_path / "real-home"
    real_marker = fake_home / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json"
    real_marker.parent.mkdir(parents=True)
    real_state = {
        "consumerOnboardingComplete": True,
        "enterpriseOnboardingComplete": True,
        "onboardingComplete": True,
        "previousAuthMethod": "gcp",
    }
    real_marker.write_text(json.dumps(real_state), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_marker = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "cache" / "onboarding.json"
    assert json.loads(iso_marker.read_text(encoding="utf-8")) == real_state


def test_seed_isolated_agy_home_tolerates_absent_real_settings_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user with no settings.json seeds cleanly — no spurious gcp block appears.

    Non-GCP (consumer subscription) users have no settings.json; seeding must
    not fail or inject a gcp key the user never configured.
    """
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    # Absent, or created by the trust/survey seeders without a gcp key.
    if iso_settings.exists():
        assert "gcp" not in json.loads(iso_settings.read_text(encoding="utf-8"))


def test_seed_isolated_agy_home_synthetic_onboarding_does_not_downgrade_enterprise_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The synthetic onboarding marker never hard-wires enterpriseOnboardingComplete=false.

    When the real onboarding.json is absent (e.g. a cleared agy cache on a
    GCP-authenticated host), a synthetic marker with
    ``enterpriseOnboardingComplete: false`` re-triggers the first-run wizard
    for enterprise accounts, which blocks TUI injection. If the seeder writes
    the key at all, it must be True.
    """
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    # No real onboarding.json.
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    onboarding_path = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "cache" / "onboarding.json"
    onboarding = json.loads(onboarding_path.read_text(encoding="utf-8"))
    assert onboarding.get("onboardingComplete") is True
    if "enterpriseOnboardingComplete" in onboarding:
        assert onboarding["enterpriseOnboardingComplete"] is True


def test_seed_isolated_agy_home_copies_real_nux_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's real nux_state.json is copied into the isolated Gemini dir."""
    fake_home = tmp_path / "real-home"
    real_nux = fake_home / ".gemini" / "antigravity-cli" / "cache" / "nux_state.json"
    real_nux.parent.mkdir(parents=True)
    real_state = {"dismissed": [12, 51]}
    real_nux.write_text(json.dumps(real_state), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    nux_path = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "cache" / "nux_state.json"
    assert nux_path.is_file()
    assert json.loads(nux_path.read_text(encoding="utf-8")) == real_state


def test_seed_isolated_agy_home_tolerates_absent_real_nux_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing real nux_state.json seeds cleanly without raising or creating a file."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    nux_path = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "cache" / "nux_state.json"
    assert not nux_path.exists()


def test_seed_isolated_agy_home_never_clobbers_existing_isolated_nux_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-seeding an existing bridge dir never overwrites per-session nux_state.json."""
    fake_home = tmp_path / "real-home"
    real_nux = fake_home / ".gemini" / "antigravity-cli" / "cache" / "nux_state.json"
    real_nux.parent.mkdir(parents=True)
    real_nux.write_text(json.dumps({"dismissed": [1]}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    iso_nux = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "cache" / "nux_state.json"
    iso_nux.parent.mkdir(parents=True)
    iso_nux.write_text(json.dumps({"dismissed": [2]}), encoding="utf-8")

    seed_isolated_agy_home(bridge_dir)
    assert json.loads(iso_nux.read_text(encoding="utf-8")) == {"dismissed": [2]}


def test_seed_isolated_agy_home_tolerates_missing_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing OAuth token only means agy re-auths — never a hard failure."""
    fake_home = tmp_path / "real-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    env = seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    assert env == {}
    # Missing tokens do not prevent the isolated Gemini dir and markers from seeding.
    assert not (iso_gemini / "antigravity-cli" / "antigravity-oauth-token").exists()
    assert (iso_gemini / "antigravity-cli" / "cache" / "onboarding.json").is_file()


def test_seed_isolated_agy_home_exposes_user_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's imported plugins (skills + hooks) are visible under --gemini_dir."""
    fake_home = tmp_path / "real-home"
    real_config = fake_home / ".gemini" / "config"
    (real_config / "plugins" / "superpowers" / "skills").mkdir(parents=True)
    (real_config / "plugins" / "superpowers" / "skills" / "brainstorming.md").write_text(
        "# brainstorming", encoding="utf-8"
    )
    manifest = json.dumps(
        {"imports": [{"name": "superpowers", "components": ["skills", "hooks"]}]}
    )
    (real_config / "import_manifest.json").write_text(manifest, encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_config = agy_gemini_dir(bridge_dir) / "config"
    # agy resolves plugins relative to --gemini_dir, so both the manifest and the
    # plugin payload must be reachable there or the session lists zero skills.
    assert json.loads((iso_config / "import_manifest.json").read_text(encoding="utf-8")) == (
        json.loads(manifest)
    )
    seeded_skill = iso_config / "plugins" / "superpowers" / "skills" / "brainstorming.md"
    assert seeded_skill.read_text(encoding="utf-8") == "# brainstorming"


def test_seed_isolated_agy_home_does_not_copy_plugin_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plugins are linked, not copied, so plugin updates are picked up live."""
    fake_home = tmp_path / "real-home"
    real_plugins = fake_home / ".gemini" / "config" / "plugins"
    (real_plugins / "superpowers").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_plugins = agy_gemini_dir(bridge_dir) / "config" / "plugins"
    assert iso_plugins.is_symlink()
    assert iso_plugins.resolve() == real_plugins.resolve()
    # A plugin installed/updated after the session started is still visible.
    (real_plugins / "later").mkdir()
    assert (iso_plugins / "later").is_dir()


def test_seed_isolated_agy_home_plugin_seed_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-seeding an existing bridge dir does not fail on the existing link."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "config" / "plugins").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    seed_isolated_agy_home(bridge_dir)

    iso_plugins = agy_gemini_dir(bridge_dir) / "config" / "plugins"
    assert iso_plugins.is_symlink()


def test_seed_isolated_agy_home_tolerates_absent_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user with no imported plugins seeds cleanly — no link, no manifest."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_config = agy_gemini_dir(bridge_dir) / "config"
    assert not (iso_config / "plugins").exists()
    assert not (iso_config / "import_manifest.json").exists()
    # The rest of the seed still landed.
    assert (iso_config / ".migrated").is_file()


def test_seed_isolated_agy_home_seeds_user_global_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    real_config = fake_home / ".gemini" / "config"
    real_config.mkdir(parents=True)
    hooks_payload = json.dumps(
        {"no-verify-gate": {"PreToolUse": [{"matcher": "run_command", "hooks": []}]}}
    )
    (real_config / "hooks.json").write_text(hooks_payload, encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_hooks = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert json.loads(iso_hooks.read_text(encoding="utf-8")) == json.loads(hooks_payload)
    assert (real_config / "hooks.json").read_text(encoding="utf-8") == hooks_payload


def test_seed_isolated_agy_home_reseed_refreshes_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    real_hooks = fake_home / ".gemini" / "config" / "hooks.json"
    real_hooks.parent.mkdir(parents=True)
    real_hooks.write_text('{"old-gate": {}}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    real_hooks.write_text('{"new-gate": {}}', encoding="utf-8")
    seed_isolated_agy_home(bridge_dir)

    iso_hooks = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert json.loads(iso_hooks.read_text(encoding="utf-8")) == {"new-gate": {}}


def test_seed_isolated_agy_home_hooks_are_copied_not_linked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    real_hooks = fake_home / ".gemini" / "config" / "hooks.json"
    real_hooks.parent.mkdir(parents=True)
    real_hooks.write_text('{"gate": {}}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_hooks = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert not iso_hooks.is_symlink()
    other_bridge = tmp_path / "other-bridge"
    seed_isolated_agy_home(other_bridge)
    iso_hooks.write_text('{"session-edit": {}}', encoding="utf-8")
    assert real_hooks.read_text(encoding="utf-8") == '{"gate": {}}'
    other_hooks = agy_gemini_dir(other_bridge) / "config" / "hooks.json"
    assert json.loads(other_hooks.read_text()) == {"gate": {}}


def test_seed_isolated_agy_home_tolerates_absent_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_config = agy_gemini_dir(bridge_dir) / "config"
    assert not (iso_config / "hooks.json").exists()
    assert (iso_config / ".migrated").is_file()


@pytest.fixture
def global_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home with spaces ' $HOME"
    hooks = home / ".gemini" / "config" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_text('{"example": {}}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    return hooks


@pytest.mark.posix_only
@pytest.mark.parametrize("event", ["PreToolUse", "PreInvocation"])
@pytest.mark.parametrize("script_path", ["../hooks/check.sh", "./scripts/check.sh", "absolute"])
def test_seed_isolated_agy_hooks_preserves_command_behavior(
    tmp_path: Path, global_hooks: Path, event: str, script_path: str
) -> None:
    script = global_hooks.parent / ("check.sh" if script_path == "absolute" else script_path)
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "#!/bin/sh\ncat message.txt\ncat\nprintf 'diagnostic' >&2\nexit 23\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    (global_hooks.parent / "message.txt").write_text("relative data\n", encoding="utf-8")
    script_command = str(script) if script_path == "absolute" else script_path
    command = f"printf 'prefix: '; {shlex.quote(script_command)}"
    handler = {"command": command, "timeout": 10}
    handlers = (
        [handler] if event == "PreInvocation" else [{"matcher": "run_command", "hooks": [handler]}]
    )
    source = json.dumps({"example": {"enabled": True, event: handlers}})
    global_hooks.write_text(source, encoding="utf-8")
    bridge = tmp_path / "bridge"

    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "config" / "hooks.json"
    copied = json.loads(isolated.read_text())
    seeded_handler = copied["example"][event][0]
    if event == "PreToolUse":
        seeded_handler = seeded_handler["hooks"][0]
    for cwd, shell_command in (
        (global_hooks.parent, command),
        (isolated.parent, seeded_handler["command"]),
    ):
        result = subprocess.run(
            ["sh", "-c", shell_command],
            cwd=cwd,
            input="stdin payload",
            text=True,
            capture_output=True,
        )
        assert (result.returncode, result.stdout, result.stderr) == (
            23,
            "prefix: relative data\nstdin payload",
            "diagnostic",
        )
    assert global_hooks.read_text() == source
    original_copy = isolated.read_text()
    seed_isolated_agy_home(bridge)
    assert isolated.read_text() == original_copy
    seeded_handler["command"] = command
    assert copied == json.loads(source)


def test_seed_isolated_agy_hooks_removes_deleted_source(
    tmp_path: Path, global_hooks: Path
) -> None:
    bridge = tmp_path / "bridge"
    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "config" / "hooks.json"
    assert isolated.is_file()

    global_hooks.unlink()
    seed_isolated_agy_home(bridge)

    assert not isolated.exists()


@pytest.mark.posix_only
@pytest.mark.parametrize("source_exists", [True, False])
def test_seed_isolated_agy_hooks_does_not_follow_destination_symlink(
    tmp_path: Path, global_hooks: Path, source_exists: bool
) -> None:
    bridge = tmp_path / "bridge"
    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "config" / "hooks.json"
    target = tmp_path / "unrelated-file"
    target.write_text("keep this content", encoding="utf-8")
    target.chmod(0o640)
    isolated.unlink()
    isolated.symlink_to(target)
    if not source_exists:
        global_hooks.unlink()

    seed_isolated_agy_home(bridge)

    assert target.read_text() == "keep this content"
    assert target.stat().st_mode & 0o777 == 0o640
    assert not isolated.is_symlink()
    assert isolated.exists() == source_exists
    if source_exists:
        assert isolated.stat().st_mode & 0o777 == 0o600
        assert json.loads(isolated.read_text()) == {"example": {}}


@pytest.mark.parametrize("failure", ["read", "parse", "write", "replace"])
def test_seed_isolated_agy_hooks_keeps_previous_copy_on_refresh_error(
    tmp_path: Path,
    global_hooks: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    bridge = tmp_path / "bridge"
    seed_isolated_agy_home(bridge)
    isolated = agy_gemini_dir(bridge) / "config" / "hooks.json"
    previous = isolated.read_bytes()
    global_hooks.write_text('{"updated": {}}', encoding="utf-8")
    if failure == "read":
        read_text = Path.read_text

        def unreadable(path: Path, *args, **kwargs):
            if path == global_hooks:
                raise PermissionError("source unreadable")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", unreadable)
    elif failure == "parse":
        global_hooks.write_text("{invalid json", encoding="utf-8")
    elif failure == "write":

        def interrupted_write(payload, stream, **kwargs):
            stream.write('{"partial":')
            raise OSError("write interrupted")

        monkeypatch.setattr(_mod.json, "dump", interrupted_write)
    else:
        replace = os.replace

        def failed_replace(src, dst):
            if dst == isolated:
                raise OSError("replace failed")
            return replace(src, dst)

        monkeypatch.setattr(_mod.os, "replace", failed_replace)

    seed_isolated_agy_home(bridge)

    assert isolated.read_bytes() == previous
    assert not list(isolated.parent.glob("hooks.json.*"))
    assert "Could not refresh Antigravity hooks" in caplog.text


def test_seed_isolated_agy_home_exposes_user_skill_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agy's Global and Shared skill trees resolve under ``--gemini_dir``.

    The ``/skills`` menu enumerates these from the REAL home, so a session that
    cannot resolve them there would offer a skill agy then fails to expand.
    """
    fake_home = tmp_path / "real-home"
    real_global = fake_home / ".gemini" / "antigravity-cli" / "skills"
    real_shared = fake_home / ".gemini" / "skills"
    (real_global / "global-skill").mkdir(parents=True)
    (real_global / "global-skill" / "SKILL.md").write_text("# global", encoding="utf-8")
    (real_shared / "shared-skill").mkdir(parents=True)
    (real_shared / "shared-skill" / "SKILL.md").write_text("# shared", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    iso_global = iso_gemini / "antigravity-cli" / "skills"
    iso_shared = iso_gemini / "skills"
    # Linked, not copied: a skill authored mid-session is visible immediately.
    assert iso_global.is_symlink() and iso_shared.is_symlink()
    assert (iso_global / "global-skill" / "SKILL.md").read_text(encoding="utf-8") == "# global"
    assert (iso_shared / "shared-skill" / "SKILL.md").read_text(encoding="utf-8") == "# shared"
    (real_shared / "later").mkdir()
    assert (iso_shared / "later").is_dir()


def test_seed_isolated_agy_home_skill_dir_seed_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-seeding an existing bridge dir does not fail on the existing links."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini" / "antigravity-cli" / "skills").mkdir(parents=True)
    (fake_home / ".gemini" / "skills").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    assert (iso_gemini / "antigravity-cli" / "skills").is_symlink()
    assert (iso_gemini / "skills").is_symlink()


def test_seed_isolated_agy_home_tolerates_absent_skill_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user with no Global/Shared skills seeds cleanly — no links, no failure."""
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    iso_gemini = agy_gemini_dir(bridge_dir)
    assert not (iso_gemini / "skills").exists()
    assert not (iso_gemini / "antigravity-cli" / "skills").exists()
    # agy owns ``antigravity-cli`` itself; seeding must not have clobbered it.
    assert (iso_gemini / "antigravity-cli" / "cache" / "onboarding.json").is_file()


def test_seed_isolated_agy_home_skill_links_never_mutate_real_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeding links INTO the real skill trees; it never writes through them."""
    fake_home = tmp_path / "real-home"
    real_shared = fake_home / ".gemini" / "skills"
    real_shared.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)

    assert sorted(p.name for p in real_shared.iterdir()) == []


def test_agy_home_dir_is_under_bridge_dir(tmp_path: Path) -> None:
    """The isolated state parent is a child of the per-session bridge dir."""
    bridge_dir = tmp_path / "bridge"
    assert agy_home_dir(bridge_dir).parent == bridge_dir


def test_agy_gemini_dir_is_under_agy_home_dir(tmp_path: Path) -> None:
    """The isolated Gemini dir is passed to agy via --gemini_dir."""
    bridge_dir = tmp_path / "bridge"
    assert agy_gemini_dir(bridge_dir) == agy_home_dir(bridge_dir) / ".gemini"


def test_seeding_and_mcp_config_never_mutate_real_gemini_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux non-regression: the user's real ``~/.gemini`` is read-only to setup.

    This is the central promise of the ``--gemini_dir`` design: keeping the real
    ``HOME`` must NOT reintroduce the clobber/concurrency footgun the prior
    isolated-HOME design avoided. Both setup steps that touch the real
    ``~/.gemini`` — ``seed_isolated_agy_home`` (copies account/installation markers out) and
    ``write_mcp_config`` (writes the relay config) — must leave a fully populated
    real ``~/.gemini`` (interactive-agy user with their own MCP config) byte-for-byte
    untouched, writing only under the per-session isolated Gemini dir.
    """
    fake_home = tmp_path / "real-home"
    real_gemini = fake_home / ".gemini"
    (real_gemini / "antigravity-cli").mkdir(parents=True)
    (real_gemini / "config").mkdir(parents=True)
    # Populate the real tree as a logged-in interactive-agy user would have it,
    # including their OWN mcp_config.json the design must never clobber.
    seeded_files = {
        real_gemini / "oauth_creds.json": '{"access_token":"mac-token"}',
        real_gemini / "installation_id": "root-install-id",
        real_gemini / "antigravity-cli" / "antigravity-oauth-token": "linux-token",
        real_gemini / "antigravity-cli" / "installation_id": "cli-install-id",
        real_gemini / "config" / "mcp_config.json": '{"mcpServers":{"user_own":{}}}',
    }
    for path, body in seeded_files.items():
        path.write_text(body, encoding="utf-8")
    before = {path: path.read_text(encoding="utf-8") for path in seeded_files}
    real_listing_before = sorted(
        p.relative_to(real_gemini).as_posix() for p in real_gemini.rglob("*")
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    seed_isolated_agy_home(bridge_dir)
    write_mcp_config(bridge_dir, python_executable="python-test")

    # Every real file is byte-for-byte unchanged: nothing copied OUT was mutated,
    # and the user's own mcp_config.json was NOT overwritten by the relay config.
    for path, original in before.items():
        assert path.read_text(encoding="utf-8") == original
    # No new files leaked into the real tree (e.g. a relay config under real config/).
    real_listing_after = sorted(
        p.relative_to(real_gemini).as_posix() for p in real_gemini.rglob("*")
    )
    assert real_listing_after == real_listing_before
    # The relay config DID land in the isolated tree (positive control).
    assert (agy_gemini_dir(bridge_dir) / "config" / "mcp_config.json").is_file()


# ---------------------------------------------------------------------------
# Interaction-prompt TUI delivery (send_interaction_keys_via_tui) — #1200
# ---------------------------------------------------------------------------


def test_send_interaction_keys_via_tui_sends_one_send_keys_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verdict keys go out as ONE ``send-keys`` so digit + Enter stay together."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    send_interaction_keys_via_tui(bridge_dir, "1", "Enter")

    assert captured == [
        ["tmux", "-S", "/tmp/ex/tmux.sock", "send-keys", "-t", "main", "1", "Enter"]
    ]


def test_send_interaction_keys_via_tui_reject_sequence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reject verdict's ``4`` + Enter sequence is forwarded verbatim."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "has-session" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    send_interaction_keys_via_tui(bridge_dir, "4", "Enter")

    assert captured == [
        ["tmux", "-S", "/tmp/ex/tmux.sock", "send-keys", "-t", "main", "4", "Enter"]
    ]


def test_send_interaction_keys_via_tui_raises_without_target(tmp_path: Path) -> None:
    """No advertised tmux target → a clear RuntimeError (no silent drop)."""
    with pytest.raises(RuntimeError, match="tmux target not advertised"):
        send_interaction_keys_via_tui(tmp_path / "bridge", "1", "Enter")


def test_send_interaction_keys_via_tui_raises_when_pane_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exited agy pane → RuntimeError so the bridge logs the best-effort miss."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        # has-session reports the pane is gone (non-zero exit).
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="no longer running"):
        send_interaction_keys_via_tui(bridge_dir, "1", "Enter")


def test_send_interaction_keys_via_tui_rejects_empty_keys(tmp_path: Path) -> None:
    """No keys is a programming error, not an empty send-keys call."""
    with pytest.raises(RuntimeError, match="at least one key"):
        send_interaction_keys_via_tui(tmp_path / "bridge")


_PERMISSION_A = PendingInteraction(
    kind="permission",
    trajectory_id="trajectory-a",
    step_index=2,
    spec={"resource": {"action": "command", "target": "printf 'READY\\n'"}},
)
_QUESTION_A = PendingInteraction(
    kind="ask_question",
    trajectory_id="trajectory-a",
    step_index=2,
    spec={
        "questions": [
            {
                "question": "Which color?",
                "options": [{"id": "1", "text": "Red"}, {"id": "2", "text": "Blue"}],
            }
        ]
    },
)
_PERMISSION_A_PANE = (
    "Command\n────────────────────────\nRequesting permission for:\n"
    "   printf 'READY\\n'\n\nRun this command?\n> 1. Yes, run command\n"
    "  4. No, cancel\n↑/↓ Navigate · tab Amend · ctrl+g edit/expand command\n"
    "esc to cancel    Gemini · medium"
)
_PERMISSION_B_PANE = _PERMISSION_A_PANE.replace("READY", "DIFFERENT")
_SPACE_PERMISSION = PendingInteraction(
    kind="permission",
    trajectory_id="trajectory-a",
    step_index=2,
    spec={"resource": {"action": "command", "target": "printf 'a b'"}},
)
_SPACE_PERMISSION_PANE = _PERMISSION_A_PANE.replace("READY\\n", "a b")
_NO_SPACE_PERMISSION_PANE = _PERMISSION_A_PANE.replace("READY\\n", "ab")
_QUESTION_A_PANE = (
    "Question\n────────────────────────\nQuestion 1/1: Which color?\n"
    "  1. Red\n> 2. Blue\n  3. Write-in...\n"
    "↑/↓ Navigate · enter Select · esc Skip\nesc to cancel    Gemini · medium"
)
_QUESTION_B_PANE = _QUESTION_A_PANE.replace("Which color?", "Which shape?")


@pytest.mark.parametrize(
    "panes,expected,keys,expected_sends",
    [
        ([_PERMISSION_A_PANE] * 6, _PERMISSION_A, ("1", "Enter"), [("1", "Enter")]),
        ([_QUESTION_A_PANE] * 6, _QUESTION_A, ("2", "Enter"), [("2", "Enter")]),
        ([_QUESTION_A_PANE] * 6, _QUESTION_A, ("Escape",), [("Escape",)]),
        ([_QUESTION_A_PANE, _QUESTION_B_PANE], _QUESTION_A, ("Escape",), []),
        ([_QUESTION_B_PANE] * 6, _QUESTION_A, ("Escape",), []),
        ([_SPACE_PERMISSION_PANE] * 6, _SPACE_PERMISSION, ("1", "Enter"), [("1", "Enter")]),
        ([_NO_SPACE_PERMISSION_PANE] * 6, _SPACE_PERMISSION, ("1", "Enter"), []),
        (
            [_SPACE_PERMISSION_PANE.replace("a b", "a\n b")] * 6,
            PendingInteraction(
                kind="permission",
                trajectory_id="trajectory-a",
                step_index=2,
                spec={"resource": {"action": "command", "target": "printf 'ab'"}},
            ),
            ("1", "Enter"),
            [],
        ),
        (
            [_PERMISSION_A_PANE.replace("READY", "REA\nDY")] * 6,
            _PERMISSION_A,
            ("1", "Enter"),
            [("1", "Enter")],
        ),
        (
            [_QUESTION_A_PANE.replace("Blue", "Bl\nue")] * 6,
            _QUESTION_A,
            ("2", "Enter"),
            [("2", "Enter")],
        ),
        ([_PERMISSION_A_PANE, *([_PERMISSION_B_PANE] * 5)], _PERMISSION_A, ("1", "Enter"), []),
        ([_PERMISSION_B_PANE] * 6, _PERMISSION_A, ("1", "Enter"), []),
        ([_QUESTION_A_PANE, *([_QUESTION_B_PANE] * 5)], _QUESTION_A, ("2", "Enter"), []),
        ([_QUESTION_B_PANE] * 6, _QUESTION_A, ("2", "Enter"), []),
        (
            [_PERMISSION_A_PANE] * 6,
            PendingInteraction(
                kind="permission",
                trajectory_id="trajectory-a",
                step_index=2,
                spec={"resource": {"action": "command"}},
            ),
            ("1", "Enter"),
            [],
        ),
        (
            [_PERMISSION_A_PANE + "\n────────────\n>\n────────────\n? for shortcuts"],
            _PERMISSION_A,
            ("1", "Enter"),
            [],
        ),
        (
            [_PERMISSION_A_PANE + "\n────────────\n>\n────────────\nesc to cancel"],
            _PERMISSION_A,
            ("1", "Enter"),
            [],
        ),
        ([""], _PERMISSION_A, ("1", "Enter"), []),
    ],
)
def test_interaction_dismissal_only_targets_persistent_live_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    panes: list[str],
    expected: PendingInteraction,
    keys: tuple[str, ...],
    expected_sends: list[tuple[str, ...]],
) -> None:
    from omnigent.harnesses.antigravity_native.bridge import dismiss_interaction_prompt_via_tui

    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main")
    sends: list[tuple[str, ...]] = []
    captures = iter(panes)

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=next(captures), stderr="")
        if "send-keys" in cmd:
            sends.append(tuple(cmd[cmd.index("main") + 1 :]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("time.sleep", lambda _: None)
    dismiss_interaction_prompt_via_tui(bridge_dir, *keys, expected=expected)
    assert sends == expected_sends


def _agy_settings_path(home: Path) -> Path:
    return home / ".gemini" / "antigravity-cli" / "settings.json"


def test_ensure_agy_feedback_survey_disabled_creates_missing_settings(tmp_path: Path) -> None:
    """A home with no settings.json gets one carrying just the disable key."""
    ensure_agy_feedback_survey_disabled(tmp_path)
    assert json.loads(_agy_settings_path(tmp_path).read_text(encoding="utf-8")) == {
        "showFeedbackSurvey": False
    }


def test_ensure_agy_settings_selects_gemini_for_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The isolated settings activate agy's direct Gemini API-key provider."""
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    ensure_agy_feedback_survey_disabled(tmp_path)
    assert json.loads(_agy_settings_path(tmp_path).read_text(encoding="utf-8")) == {
        "modelProvider": "gemini",
        "showFeedbackSurvey": False,
    }


def test_ensure_agy_settings_clears_gemini_provider_when_api_key_disappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resumed OAuth session is not trapped on stale API-key configuration."""
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    ensure_agy_feedback_survey_disabled(tmp_path)
    monkeypatch.delenv("GEMINI_API_KEY")

    ensure_agy_feedback_survey_disabled(tmp_path)

    assert json.loads(_agy_settings_path(tmp_path).read_text(encoding="utf-8")) == {
        "showFeedbackSurvey": False
    }


def test_ensure_agy_settings_preserves_non_gemini_provider_without_api_key(
    tmp_path: Path,
) -> None:
    """Provider cleanup does not overwrite another explicitly selected backend."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"modelProvider": "vertex", "showFeedbackSurvey": False}),
        encoding="utf-8",
    )

    ensure_agy_feedback_survey_disabled(tmp_path)

    assert json.loads(settings.read_text(encoding="utf-8")) == {
        "modelProvider": "vertex",
        "showFeedbackSurvey": False,
    }


def test_ensure_agy_feedback_survey_disabled_merges_preserving_keys(tmp_path: Path) -> None:
    """The user's other settings (model/trustedWorkspaces/…) survive the merge."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "enableTelemetry": False,
                "model": "Gemini 3.5 Flash (High)",
                "trustedWorkspaces": ["/work/a"],
            }
        ),
        encoding="utf-8",
    )
    ensure_agy_feedback_survey_disabled(tmp_path)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["showFeedbackSurvey"] is False
    assert data["model"] == "Gemini 3.5 Flash (High)"
    assert data["trustedWorkspaces"] == ["/work/a"]
    assert data["enableTelemetry"] is False


def test_ensure_agy_feedback_survey_disabled_idempotent_no_rewrite(tmp_path: Path) -> None:
    """Already-false short-circuits before any (reformatting) rewrite."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    original = '{"showFeedbackSurvey": false, "model": "x"}'  # compact + unsorted
    settings.write_text(original, encoding="utf-8")
    ensure_agy_feedback_survey_disabled(tmp_path)
    # Untouched byte-for-byte: the function returned at the already-disabled guard
    # rather than rewriting (which would indent + sort the keys).
    assert settings.read_text(encoding="utf-8") == original


def test_ensure_agy_feedback_survey_disabled_skips_malformed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A malformed settings.json is left untouched (never clobbered)."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text("{ not valid json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        ensure_agy_feedback_survey_disabled(tmp_path)
    assert settings.read_text(encoding="utf-8") == "{ not valid json"
    assert "not valid JSON" in caplog.text


def test_ensure_agy_feedback_survey_disabled_skips_non_dict(tmp_path: Path) -> None:
    """A JSON file that isn't an object is left untouched."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text('["a", "b"]', encoding="utf-8")
    ensure_agy_feedback_survey_disabled(tmp_path)
    assert settings.read_text(encoding="utf-8") == '["a", "b"]'


def test_ensure_agy_feedback_survey_disabled_leaves_non_utf8_untouched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Non-UTF-8 bytes must not crash the launch nor clobber the file (#1494 review)."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_bytes(b"\xff\xfe not valid utf-8 \x00")
    with caplog.at_level(logging.WARNING):
        ensure_agy_feedback_survey_disabled(tmp_path)  # must NOT raise
    assert settings.read_bytes() == b"\xff\xfe not valid utf-8 \x00"
    assert "not valid UTF-8" in caplog.text


def test_ensure_agy_feedback_survey_disabled_skips_unreadable_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An existing-but-unreadable file (OSError != FileNotFoundError) is not clobbered."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text('{"model": "x"}', encoding="utf-8")

    def _boom(self: Path, *args: object, **kwargs: object) -> str:
        raise PermissionError("unreadable")

    monkeypatch.setattr(Path, "read_text", _boom)
    with caplog.at_level(logging.WARNING):
        ensure_agy_feedback_survey_disabled(tmp_path)
    # Path.read_text is patched, so read back via the builtin open.
    with open(settings, encoding="utf-8") as handle:
        assert handle.read() == '{"model": "x"}'
    assert "could not read" in caplog.text


def test_ensure_agy_feedback_survey_disabled_on_empty_file(tmp_path: Path) -> None:
    """An empty settings.json is treated as create-fresh."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text("", encoding="utf-8")
    ensure_agy_feedback_survey_disabled(tmp_path)
    assert json.loads(settings.read_text(encoding="utf-8")) == {"showFeedbackSurvey": False}


def test_ensure_agy_feedback_survey_disabled_flips_true_to_false(tmp_path: Path) -> None:
    """An explicit ``true`` is flipped to ``false`` (other keys preserved)."""
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"showFeedbackSurvey": True, "model": "x"}), encoding="utf-8")
    ensure_agy_feedback_survey_disabled(tmp_path)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data == {"showFeedbackSurvey": False, "model": "x"}


def test_ensure_agy_feedback_survey_disabled_follows_symlink(tmp_path: Path) -> None:
    """A symlinked settings.json (dotfiles) is followed, not replaced (agy review)."""
    real = tmp_path / "dotfiles" / "agy-settings.json"
    real.parent.mkdir(parents=True)
    real.write_text(json.dumps({"model": "x"}), encoding="utf-8")
    link = _agy_settings_path(tmp_path)
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    ensure_agy_feedback_survey_disabled(tmp_path)
    # The symlink is preserved (not clobbered into a regular file) and the real
    # target gained the key.
    assert link.is_symlink()
    assert json.loads(real.read_text(encoding="utf-8")) == {
        "model": "x",
        "showFeedbackSurvey": False,
    }


def test_ensure_agy_feedback_survey_disabled_write_failure_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A write-side OSError is swallowed + logged so the launch is never broken (#1494 review).

    The read of an existing-but-unreadable file is already covered; this exercises
    the WRITE phase guarantee — a failing atomic replace must not propagate out of
    a best-effort helper called inline on the launch path.
    """
    settings = _agy_settings_path(tmp_path)
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"model": "x"}), encoding="utf-8")

    def _boom(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    # os.replace is the last step of the atomic write; failing it stresses the
    # finally-cleanup + outer best-effort guard together.
    monkeypatch.setattr(_mod.os, "replace", _boom)
    with caplog.at_level(logging.WARNING):
        ensure_agy_feedback_survey_disabled(tmp_path)  # must NOT raise
    # The original file is untouched (the failed write never landed) and no stray
    # temp file is left behind in the settings dir.
    assert json.loads(settings.read_text(encoding="utf-8")) == {"model": "x"}
    leftover = [p.name for p in settings.parent.iterdir() if p.name != settings.name]
    assert leftover == []
    assert "could not write" in caplog.text


# ── owner-pid marker + orphan prune (bridge-dir reaping) ────────────────────


def test_prepare_bridge_dir_writes_owner_pid_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_bridge_dir records the creating pid so the periodic sweep can
    prune the dir only when its owner is provably dead."""
    import os

    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")

    bridge_dir = _mod.prepare_bridge_dir("bridge_owner")

    assert (bridge_dir / "owner.pid").read_text(encoding="utf-8").strip() == str(os.getpid())


_RETENTION_NOW = 2_000_000_000.0


def _conversations_dir(bridge_dir: Path) -> Path:
    """agy's conversation store under the bridge's isolated ``--gemini_dir``."""
    return agy_gemini_dir(bridge_dir) / "antigravity-cli" / "conversations"


def _dead_owner_bridge(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner_marker_age_s: float,
) -> Path:
    """Create a dead-owner bridge under *root* with the sweep's clock frozen."""
    monkeypatch.setattr(_mod, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    monkeypatch.setattr(_mod.time, "time", lambda: _RETENTION_NOW)
    bridge_dir = root / "deadowner"
    bridge_dir.mkdir(parents=True)
    owner_marker = bridge_dir / "owner.pid"
    owner_marker.write_text("999999", encoding="utf-8")
    marked_at = _RETENTION_NOW - owner_marker_age_s
    os.utime(owner_marker, (marked_at, marked_at))
    return bridge_dir


def test_prune_orphaned_bridge_dirs_retains_recent_dead_owner_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recently prepared bridge survives whole, even before agy minted a conversation."""
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native", monkeypatch, owner_marker_age_s=60
    )
    (dead_dir / "state.json").write_text("{}", encoding="utf-8")
    (dead_dir / "bridge.json").write_text("secret", encoding="utf-8")

    assert _mod.prune_orphaned_bridge_dirs() == 0
    assert (dead_dir / "owner.pid").read_text(encoding="utf-8") == "999999"
    assert (dead_dir / "bridge.json").read_text(encoding="utf-8") == "secret"


def test_prune_orphaned_bridge_dirs_removes_expired_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead-owner bridge inactive for 70 days is removed with its conversation store."""
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native",
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS,
    )
    conversations = _conversations_dir(dead_dir)
    conversations.mkdir(parents=True)
    expired_at = _RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS
    for name in ("7d5e1c2a.db", "7d5e1c2a.db-wal", "7d5e1c2a.db-shm"):
        (conversations / name).write_bytes(b"history")
        os.utime(conversations / name, (expired_at, expired_at))
    unrelated = conversations / "index.json"
    unrelated.write_text("{}", encoding="utf-8")
    os.utime(unrelated, (expired_at, expired_at))
    # Every resumable bridge file participates in the recursive retention window.
    backup = conversations / "7d5e1c2a.db.backup"
    backup.write_bytes(b"stale copy")
    os.utime(backup, (expired_at, expired_at))

    assert _mod.prune_orphaned_bridge_dirs() == 1
    assert not dead_dir.exists()


def test_prune_orphaned_bridge_dirs_removes_bridge_with_non_directory_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired bridge whose conversation path is not a directory is reclaimed."""
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native",
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS,
    )
    conversations = _conversations_dir(dead_dir)
    conversations.parent.mkdir(parents=True)
    conversations.write_bytes(b"not a directory")
    expired_at = _RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS
    os.utime(conversations, (expired_at, expired_at))

    assert _mod.prune_orphaned_bridge_dirs() == 1
    assert not dead_dir.exists()


@pytest.mark.parametrize("recent_suffix", [".db", ".db-wal", ".db-shm"])
def test_prune_orphaned_bridge_dirs_uses_latest_conversation_activity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recent_suffix: str,
) -> None:
    """A recent database or SQLite sidecar keeps a bridge whose marker and other files are old."""
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native",
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS + 1,
    )
    conversations = _conversations_dir(dead_dir)
    conversations.mkdir(parents=True)
    expired_at = _RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS - 1
    conversation_files = []
    for suffix in (".db", ".db-wal", ".db-shm"):
        conversation_file = conversations / f"7d5e1c2a{suffix}"
        conversation_file.write_bytes(b"history")
        modified_at = _RETENTION_NOW - 60 if suffix == recent_suffix else expired_at
        os.utime(conversation_file, (modified_at, modified_at))
        conversation_files.append(conversation_file)

    assert _mod.prune_orphaned_bridge_dirs() == 0
    assert all(
        conversation_file.read_bytes() == b"history" for conversation_file in conversation_files
    )


def _fail_conversation_listing(monkeypatch: pytest.MonkeyPatch, conversations: Path) -> None:
    """Make listing the conversations directory raise."""
    real_scandir = os.scandir

    def _failing_scandir(path: object = ".") -> Any:
        if isinstance(path, (str, os.PathLike)) and Path(path) == conversations:
            raise PermissionError("conversation store unreadable")
        return real_scandir(path)

    monkeypatch.setattr(_mod.os, "scandir", _failing_scandir)


def _fail_path_stat(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """Make the recursive scanner's file activity probe fail closed."""
    real_lstat = os.lstat

    def _failing_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path) == target:
            raise PermissionError(f"{target} is unreadable")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(_mod.os, "lstat", _failing_lstat)


@pytest.mark.parametrize(
    "install_failure",
    [
        pytest.param(
            lambda mp, convs, db: _fail_conversation_listing(mp, convs),
            id="directory-listing",
        ),
        pytest.param(lambda mp, convs, db: _fail_path_stat(mp, db), id="database-stat"),
    ],
)
def test_prune_orphaned_bridge_dirs_retains_bridge_when_conversation_scan_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    install_failure: Callable[[pytest.MonkeyPatch, Path, Path], None],
) -> None:
    """An unreadable conversation store fails closed instead of deleting the bridge.

    Covers recursive directory listing and per-file activity lookup errors.
    """
    dead_dir = _dead_owner_bridge(
        tmp_path / "antigravity-native",
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS + 1,
    )
    conversations = _conversations_dir(dead_dir)
    conversations.mkdir(parents=True)
    database = conversations / "7d5e1c2a.db"
    database.write_bytes(b"history")
    os.utime(database, (_RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS - 1,) * 2)

    install_failure(monkeypatch, conversations, database)

    assert _mod.prune_orphaned_bridge_dirs() == 0
    assert dead_dir.exists()
    assert database.read_bytes() == b"history"


def test_prune_orphaned_bridge_dirs_keeps_live_and_unmarked_bridges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired dead-owner bridges go; live owners and recently active unmarked bridges remain."""
    root = tmp_path / "antigravity-native"
    dead_dir = _dead_owner_bridge(
        root,
        monkeypatch,
        owner_marker_age_s=_mod._ORPHAN_RETENTION_SECONDS + 1,
    )
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda pid: pid == os.getpid())
    expired_at = _RETENTION_NOW - _mod._ORPHAN_RETENTION_SECONDS - 1
    held_dir = root / "heldowner"
    held_dir.mkdir()
    held_marker = held_dir / "owner.pid"
    held_marker.write_text("999999", encoding="utf-8")
    os.utime(held_marker, (_RETENTION_NOW - 8 * 24 * 60 * 60,) * 2)

    live_dir = root / "liveowner"
    live_dir.mkdir()
    live_marker = live_dir / "owner.pid"
    live_marker.write_text(str(os.getpid()), encoding="utf-8")
    os.utime(live_marker, (expired_at, expired_at))

    unmarked_dir = root / "unmarked"
    unmarked_dir.mkdir()
    os.utime(unmarked_dir, (_RETENTION_NOW, _RETENTION_NOW))

    assert _mod.prune_orphaned_bridge_dirs() == 1
    assert not dead_dir.exists()
    assert held_dir.exists()
    assert live_dir.exists()
    assert unmarked_dir.exists()


@pytest.mark.parametrize(
    "label,args,expected",
    [
        (None, [], "ask"),
        (None, ["--dangerously-skip-permissions"], "full"),
        ("ask", ["--dangerously-skip-permissions"], "ask"),
        ("plan", [], "plan"),
        ("accept-edits", [], "accept-edits"),
        ("auto-strict", [], "auto"),
        ("auto-standard", [], "auto"),
        ("auto-relaxed", [], "auto"),
        ("auto", [], "auto"),
        ("full", [], "full"),
    ],
)
def test_permission_tier_resolution(label: str | None, args: list[str], expected: str) -> None:
    labels = {_mod.AGY_PERMISSION_TIER_LABEL_KEY: label} if label is not None else None
    assert _mod.resolve_agy_permission_tier(labels, args) == expected


@pytest.mark.parametrize("args", [[], ["--dangerously-skip-permissions"]])
def test_invalid_tier_never_falls_back_to_bypass(args):
    with pytest.raises(ValueError):
        _mod.resolve_agy_permission_tier({_mod.AGY_PERMISSION_TIER_LABEL_KEY: "invalid"}, args)


@pytest.mark.parametrize(
    "tier,expected",
    [
        ("ask", []),
        ("plan", ["--mode", "plan"]),
        ("accept-edits", ["--mode", "accept-edits"]),
        ("auto", ["--mode", "auto"]),
        ("full", ["--dangerously-skip-permissions"]),
    ],
)
def test_tier_launch_args(tier: str, expected: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    assert _mod.agy_tier_launch_args(tier) == expected


def test_tier_launch_args_auto_fallback_when_unsupported() -> None:
    assert _mod.agy_tier_launch_args("auto", supports_auto=False) == ["--mode", "accept-edits"]
    assert _mod.agy_tier_launch_args("auto", supports_auto=True) == ["--mode", "auto"]
    assert _mod.agy_tier_launch_args("plan", supports_auto=False) == ["--mode", "plan"]
    assert _mod.agy_tier_launch_args("full", supports_auto=False) == [
        "--dangerously-skip-permissions"
    ]


@pytest.mark.parametrize(
    "is_win,is_darwin,is_linux,win_build,expected",
    [
        (False, True, False, None, True),
        (False, False, True, None, True),
        (True, False, False, 19045, False),
        (True, False, False, 22631, False),
        (True, False, False, 26100, True),
        (True, False, False, 26300, True),
        (False, False, False, None, False),
    ],
)
def test_agy_supports_auto_mode_by_platform(
    monkeypatch: pytest.MonkeyPatch,
    is_win: bool,
    is_darwin: bool,
    is_linux: bool,
    win_build: int | None,
    expected: bool,
) -> None:
    monkeypatch.setattr(_mod, "IS_WINDOWS", is_win)
    monkeypatch.setattr(_mod, "IS_DARWIN", is_darwin)
    monkeypatch.setattr(_mod, "IS_LINUX", is_linux)
    if win_build is not None:
        monkeypatch.setattr(
            _mod.sys,
            "getwindowsversion",
            lambda: SimpleNamespace(build=win_build),
            raising=False,
        )
    assert _mod.agy_supports_auto_mode() is expected


@pytest.mark.parametrize(
    "returncode,help_text,expected",
    [
        (0, "  --mode   Set mode (accept-edits, auto, plan)\n", True),
        (0, "  --mode   Set mode (accept-edits, plan)\n", False),
        (0, "Usage of agy: no mode line\n", False),
        (1, "  --mode   Set mode (accept-edits, auto, plan)\n", False),
    ],
)
def test_agy_supports_auto_mode_probes_cli_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    help_text: str,
    expected: bool,
) -> None:
    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(_mod, "_platform_supports_agy_auto_mode", lambda: True)
    monkeypatch.setattr(_mod, "_AGY_AUTO_MODE_CLI_CACHE", {})
    monkeypatch.setattr(
        _mod.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=returncode, stdout=help_text, stderr=""),
    )
    assert _mod.agy_supports_auto_mode(str(fake_agy)) is expected


def test_agy_supports_auto_mode_timeout_falls_back_and_does_not_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(_mod, "_platform_supports_agy_auto_mode", lambda: True)
    cache: dict[tuple[str, int, int], bool] = {}
    monkeypatch.setattr(_mod, "_AGY_AUTO_MODE_CLI_CACHE", cache)

    def _timeout(*a: object, **kw: object) -> object:
        raise _mod.subprocess.TimeoutExpired(cmd="agy", timeout=5.0)

    monkeypatch.setattr(_mod.subprocess, "run", _timeout)
    assert _mod.agy_supports_auto_mode(str(fake_agy)) is False
    assert _mod.agy_supports_auto_mode("") is False
    assert cache == {}


def test_agy_supports_auto_mode_handles_non_utf8_help_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_agy = tmp_path / "agy-non-utf8"
    fake_agy.write_text("placeholder\n", encoding="utf-8")
    monkeypatch.setattr(_mod, "_platform_supports_agy_auto_mode", lambda: True)
    monkeypatch.setattr(_mod, "_AGY_AUTO_MODE_CLI_CACHE", {})
    payload = (
        "import sys; sys.stdout.buffer.write(b'\\xff\\xfe  --mode (accept-edits, auto, plan)\\n')"
    )
    monkeypatch.setattr(
        _mod,
        "windows_launch_spec",
        lambda command, **kw: ([_mod.sys.executable, "-c", payload], None),
    )
    assert _mod.agy_supports_auto_mode(str(fake_agy)) is True


def test_replace_agy_tier_launch_args_respect_option_boundaries() -> None:
    from omnigent.server.permission_tiers import legacy_permission_tier

    assert _mod.replace_agy_tier_launch_args(
        (
            "--dangerously-skip-permissions",
            "--mode",
            "auto",
            "--mode",
            "--add-dir",
            "/opt/work/extra",
            "--mode=plan",
            "--log-file",
            "--mode",
            "--",
            "--mode",
            "keep",
        ),
        (),
    ) == ("--add-dir", "/opt/work/extra", "--log-file", "--mode", "--", "--mode", "keep")
    assert _mod.replace_agy_tier_launch_args(
        ("--mode", "auto", "--add-dir", "/opt/work/extra", "--", "positional"),
        ("--mode", "plan"),
    ) == ("--add-dir", "/opt/work/extra", "--mode", "plan", "--", "positional")
    for args in (
        ("--", "--dangerously-skip-permissions"),
        ("--log-file", "--dangerously-skip-permissions"),
    ):
        assert _mod.resolve_agy_permission_tier({}, args) == "ask"
        assert (
            legacy_permission_tier(harness="antigravity-native", labels={}, launch_args=args)
            == "ask"
        )


@pytest.mark.parametrize("original", [None, False, True])
def test_permission_settings_snapshot_restore_and_hooks_merge(
    bridge_dir: Path, original: bool | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session permission selector configures AG's own settings and never installs a guard hook."""
    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    user = {
        "custom": {"keep": 1},
        "agentMode": "plan",
        "toolPermission": "strict",
        "permissions": {
            "allow": ["command(echo safe)"],
            "ask": ["mcp(omnigent/sys_os_shell)"],
            "deny": ["mcp(omnigent/sys_os_write)"],
            "custom": True,
        },
    }
    if original is not None:
        user["allowNonWorkspaceAccess"] = original
    settings.write_text(json.dumps(user))
    hooks = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    user_hook = {
        "enabled": True,
        "SessionStart": [
            {"matcher": ".*", "hooks": [{"type": "command", "command": "echo hello"}]}
        ],
    }
    hooks.write_text(json.dumps({"user": user_hook, "omnigent-guard": {"enabled": True}}))

    # Full maps to AG's always-proceed + non-workspace access, stripping stale guard hook.
    _mod.apply_agy_permission_tier(bridge_dir, "full")
    merged = json.loads(settings.read_text())
    assert merged["toolPermission"] == "always-proceed"
    assert merged["allowNonWorkspaceAccess"] is True
    assert "agentMode" not in merged
    assert merged["custom"] == {"keep": 1}
    assert merged["permissions"] == {
        "allow": ["command(echo safe)", "mcp(omnigent/*)"],
        "ask": ["mcp(omnigent/sys_os_shell)"],
        "deny": ["mcp(omnigent/sys_os_write)"],
        "custom": True,
    }
    snapshot = bridge_dir / "agy_user_settings.json"
    saved = snapshot.read_bytes()
    assert json.loads(saved) == {
        "allowNonWorkspaceAccess": {"present": original is not None, "value": original}
    }
    merged_hooks = json.loads(hooks.read_text())
    assert merged_hooks == {"user": user_hook}
    assert "omnigent-guard" not in merged_hooks

    # Idempotent re-application leaves files byte-identical.
    files = [settings, hooks, snapshot]
    contents = [path.read_bytes() for path in files]
    _mod.apply_agy_permission_tier(bridge_dir, "full")
    assert [path.read_bytes() for path in files] == contents

    # Official auto removes toolPermission overrides (strict/always-proceed), sets
    # agentMode="auto", restores allowNonWorkspaceAccess, and keeps user ask/deny rules.
    _mod.apply_agy_permission_tier(bridge_dir, "auto")
    merged = json.loads(settings.read_text())
    assert "toolPermission" not in merged
    assert merged["agentMode"] == "auto"
    assert ("allowNonWorkspaceAccess" in merged) == (original is not None)
    if original is not None:
        assert merged["allowNonWorkspaceAccess"] is original
    assert merged["permissions"] == {
        "allow": ["command(echo safe)", "mcp(omnigent/*)"],
        "ask": ["mcp(omnigent/sys_os_shell)"],
        "deny": ["mcp(omnigent/sys_os_write)"],
        "custom": True,
    }
    auto_contents = [path.read_bytes() for path in files]
    _mod.apply_agy_permission_tier(bridge_dir, "auto")
    assert [path.read_bytes() for path in files] == auto_contents

    # Fallback auto on platforms without Auto matches today's review mapping.
    _mod.apply_agy_permission_tier(bridge_dir, "auto", supports_auto=False)
    merged = json.loads(settings.read_text())
    assert merged["toolPermission"] == "request-review"
    assert "agentMode" not in merged
    assert ("allowNonWorkspaceAccess" in merged) == (original is not None)

    # ask, plan, and accept-edits keep AG's request-review mode and pop agentMode.
    for tier in ["ask", "plan", "accept-edits"]:
        _mod.apply_agy_permission_tier(bridge_dir, tier)
        merged = json.loads(settings.read_text())
        assert merged["toolPermission"] == "request-review"
        assert "agentMode" not in merged
        assert ("allowNonWorkspaceAccess" in merged) == (original is not None)
        if original is not None:
            assert merged["allowNonWorkspaceAccess"] is original
        assert snapshot.read_bytes() == saved
        assert json.loads(hooks.read_text()) == {"user": user_hook}


@pytest.mark.parametrize(
    "relative",
    [
        "agy-home/.gemini/antigravity-cli/settings.json",
        "agy-home/.gemini/config/hooks.json",
        "agy_user_settings.json",
    ],
)
def test_apply_tier_refuses_symlink_destination(
    bridge_dir: Path, tmp_path: Path, relative: str
) -> None:
    target = tmp_path / "user.json"
    target.write_text('{"omnigent-guard": {"enabled": true}}')
    destination = bridge_dir / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        _mod.apply_agy_permission_tier(bridge_dir, "auto")
    assert destination.is_symlink()
    assert target.read_text() == '{"omnigent-guard": {"enabled": true}}'
    assert (
        not (bridge_dir / "agy_user_settings.json").exists()
        or relative == "agy_user_settings.json"
    )


def test_apply_does_not_create_guard_hooks(bridge_dir: Path) -> None:
    _mod.apply_agy_permission_tier(bridge_dir, "ask")
    hooks = agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert not hooks.exists()


def test_invalid_tier_and_malformed_settings_refused(bridge_dir: Path) -> None:
    with pytest.raises(ValueError, match="Unknown agy permission tier"):
        _mod.apply_agy_permission_tier(bridge_dir, "invalid")
    with pytest.raises(ValueError, match="Unknown agy permission tier"):
        _mod.agy_tier_launch_args("invalid")
    settings = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("[]")
    with pytest.raises(ValueError, match="Expected JSON object"):
        _mod.apply_agy_permission_tier(bridge_dir, "auto")
    assert settings.read_text() == "[]"


@pytest.fixture
def agy_controls_captures():
    return json.loads(
        (
            Path(__file__).resolve().parents[2] / "fixtures" / "antigravity" / "agy_controls.json"
        ).read_text()
    )


def test_agy_config_and_footer_captured_screens(agy_controls_captures):
    assert _mod.parse_agy_config_row(agy_controls_captures["settings"], "Agent Mode") == "default"
    assert (
        _mod.parse_agy_config_row(agy_controls_captures["tool-search"], "Tool Permission")
        == "request-review"
    )
    assert (
        _mod.parse_agy_config_row(agy_controls_captures["non-workspace"], "Non-Workspace Access")
        == "off"
    )
    modes = agy_controls_captures["modes"].split("--press ")[1:]
    assert [_mod.parse_agy_agent_mode(pane) for pane in modes] == [
        "accept-edits",
        "plan",
        "default",
    ]
    assert _mod.parse_agy_agent_mode("? for shortcuts    auto · Gemini 4 Neon · high") == "auto"
    assert _mod.parse_agy_agent_mode("? for shortcuts    auto") == "auto"
    assert _mod.parse_agy_agent_mode("? for shortcuts    accept-edits") == "accept-edits"
    assert _mod.parse_agy_agent_mode("? for shortcuts    plan") == "plan"
    assert (
        _mod.parse_agy_footer_model("? for shortcuts    auto · Gemini 4 Neon · high")
        == "Gemini 4 Neon"
    )
    assert _mod.parse_agy_footer_model("? for shortcuts    auto") is None
    assert _mod.parse_agy_agent_mode("") is None


@pytest.mark.parametrize(
    "previous,tier,expected",
    [
        (
            "auto",
            "full",
            [
                ("Tool Permission", "always-proceed"),
                ("Non-Workspace Access", "on"),
                ("mode", "accept-edits"),
            ],
        ),
        (
            "full",
            "auto",
            [
                ("Tool Permission", "request-review"),
                ("Non-Workspace Access", "off"),
                ("mode", "auto"),
            ],
        ),
        (
            "auto",
            "accept-edits",
            [
                ("mode", "accept-edits"),
            ],
        ),
        (
            "accept-edits",
            "auto",
            [
                ("mode", "auto"),
            ],
        ),
        (
            "full",
            "ask",
            [
                ("Tool Permission", "request-review"),
                ("Non-Workspace Access", "off"),
                ("mode", "default"),
            ],
        ),
        (
            "ask",
            "auto",
            [
                ("mode", "auto"),
            ],
        ),
        (
            "auto",
            "plan",
            [
                ("mode", "plan"),
            ],
        ),
        ("auto", "auto", [("mode", "auto")]),
        ("ask", "plan", [("mode", "plan")]),
    ],
)
def test_agy_live_switch_order(tmp_path, monkeypatch, previous, tier, expected):
    calls = []
    (tmp_path / "agy_user_settings.json").write_text(
        '{"allowNonWorkspaceAccess": {"present": false, "value": null}}'
    )
    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    monkeypatch.setattr(_mod, "_require_agy_idle", lambda _: "? for shortcuts    Gemini · high")
    monkeypatch.setattr(
        _mod, "_set_agy_config_row", lambda _, row, target, **kw: calls.append((row, target))
    )
    monkeypatch.setattr(
        _mod, "_set_agy_agent_mode", lambda _, target, **kw: calls.append(("mode", target))
    )
    monkeypatch.setattr(
        _mod, "apply_agy_permission_tier", lambda _, value, **kw: calls.append(("settings", value))
    )
    assert (
        _mod.switch_agy_permission_tier(tmp_path, tier=tier, previous=previous, timeout_s=0.1)
        == tier
    )
    assert calls == [*expected, ("settings", tier)]


@pytest.mark.parametrize("undo_fails", [False, True])
def test_agy_live_switch_reverse_undo(tmp_path, monkeypatch, undo_fails):
    calls = []
    (tmp_path / "agy_user_settings.json").write_text(
        '{"allowNonWorkspaceAccess": {"present": false, "value": null}}'
    )
    monkeypatch.setattr(_mod, "_require_agy_idle", lambda _: "? for shortcuts    Gemini · high")
    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: "settings verification failed")

    def config(_, row, value, **kw):
        calls.append((row, value))
        if row == "Non-Workspace Access" and value == "off":
            raise RuntimeError("Non-Workspace Access: expected off, observed on")
        if undo_fails and row == "Tool Permission" and value == "always-proceed":
            raise RuntimeError("Tool Permission: expected always-proceed, observed request-review")

    monkeypatch.setattr(_mod, "_set_agy_config_row", config)
    monkeypatch.setattr(
        _mod, "apply_agy_permission_tier", lambda _, tier, **kw: calls.append(("settings", tier))
    )
    with pytest.raises(_mod.AgyPermissionRollbackError if undo_fails else RuntimeError):
        _mod.switch_agy_permission_tier(tmp_path, tier="ask", previous="full", timeout_s=0.1)
    assert calls[:4] == [
        ("Tool Permission", "request-review"),
        ("Non-Workspace Access", "off"),
        ("Non-Workspace Access", "on"),
        ("Tool Permission", "always-proceed"),
    ]
    if not undo_fails:
        assert calls[-1] == ("settings", "full")


def test_agy_busy_refuses_before_mutation_while_full_to_auto_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: "esc to cancel")
    with pytest.raises(RuntimeError, match="busy"):
        _mod.switch_agy_permission_tier(tmp_path, tier="auto", previous="ask", timeout_s=0.1)
    calls = []
    monkeypatch.setattr(_mod, "_require_agy_idle", lambda _: "? for shortcuts    Gemini · high")
    monkeypatch.setattr(
        _mod, "_set_agy_config_row", lambda _, row, target, **kw: calls.append((row, target))
    )
    monkeypatch.setattr(
        _mod, "_set_agy_agent_mode", lambda _, target, **kw: calls.append(("mode", target))
    )
    monkeypatch.setattr(
        _mod, "apply_agy_permission_tier", lambda _, value, **kw: calls.append(("settings", value))
    )
    assert (
        _mod.switch_agy_permission_tier(tmp_path, tier="auto", previous="full", timeout_s=0.1)
        == "auto"
    )
    assert calls == [
        ("Tool Permission", "request-review"),
        ("Non-Workspace Access", "off"),
        ("mode", "auto"),
        ("settings", "auto"),
    ]


def test_agy_live_switch_succeeds_without_user_settings_snapshot(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    monkeypatch.setattr(_mod, "_require_agy_idle", lambda _: "? for shortcuts    Gemini · high")
    monkeypatch.setattr(
        _mod, "_set_agy_config_row", lambda _, row, target, **kw: calls.append((row, target))
    )
    monkeypatch.setattr(
        _mod, "_set_agy_agent_mode", lambda _, target, **kw: calls.append(("mode", target))
    )
    monkeypatch.setattr(
        _mod, "apply_agy_permission_tier", lambda _, value, **kw: calls.append(("settings", value))
    )
    assert (
        _mod.switch_agy_permission_tier(tmp_path, tier="auto", previous="ask", timeout_s=0.1)
        == "auto"
    )
    assert calls == [("mode", "auto"), ("settings", "auto")]


def test_agy_live_switch_falls_back_when_auto_absent_from_cycle(tmp_path, monkeypatch):
    panes = [
        "? for shortcuts    Gemini 4 Neon · high",
        "? for shortcuts    accept-edits · Gemini 4 Neon · high",
        "? for shortcuts    plan · Gemini 4 Neon · high",
    ]
    state = {"index": 0}
    applied: list[tuple[str, bool | None]] = []

    def keys(_, *sent):
        assert sent == ("BTab",)
        state["index"] = (state["index"] + 1) % len(panes)

    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: panes[state["index"]])
    monkeypatch.setattr(_mod, "send_interaction_keys_via_tui", keys)
    monkeypatch.setattr(
        _mod,
        "apply_agy_permission_tier",
        lambda _, value, **kw: applied.append((value, kw.get("supports_auto"))),
    )
    assert (
        _mod.switch_agy_permission_tier(tmp_path, tier="auto", previous="ask", timeout_s=0.1)
        == "auto"
    )
    assert _mod.parse_agy_agent_mode(panes[state["index"]]) == "accept-edits"
    assert applied == [("auto", False)]


def test_agy_agent_mode_cycles_four_modes_including_auto(tmp_path, monkeypatch):
    panes = [
        "? for shortcuts    Gemini 4 Neon · high",
        "? for shortcuts    accept-edits · Gemini 4 Neon · high",
        "? for shortcuts    auto · Gemini 4 Neon · high",
        "? for shortcuts    plan · Gemini 4 Neon · high",
    ]
    state = {"index": 2}
    calls = []

    def keys(_, *sent):
        assert sent == ("BTab",)
        calls.append(sent)
        state["index"] = (state["index"] + 1) % len(panes)

    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: panes[state["index"]])
    monkeypatch.setattr(_mod, "send_interaction_keys_via_tui", keys)
    _mod._set_agy_agent_mode(tmp_path, "accept-edits", timeout_s=0.1)
    assert state["index"] == 1
    assert len(calls) == 3
    _mod._set_agy_agent_mode(tmp_path, "auto", timeout_s=0.1)
    assert state["index"] == 2
    assert len(calls) == 4


def test_agy_live_switch_rollback_preserves_pre_upgrade_accept_edits_state(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed tightening from a pre-upgrade auto session restores exact bytes and pane mode."""
    settings_path = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    prior_bytes = (
        b'{"permissions": {"allow": ["mcp(omnigent/*)"]}, "toolPermission": "request-review"}\r\n'
    )
    settings_path.write_bytes(prior_bytes)

    panes = [
        "? for shortcuts    Gemini 4 Neon · high",
        "? for shortcuts    accept-edits · Gemini 4 Neon · high",
        "? for shortcuts    auto · Gemini 4 Neon · high",
        "? for shortcuts    plan · Gemini 4 Neon · high",
    ]
    state = {"index": 1}  # Pre-upgrade session: label is auto, pane runs accept-edits.

    def keys(_, *sent: str) -> None:
        assert sent == ("BTab",)
        state["index"] = (state["index"] + 1) % len(panes)

    def mutate_then_fail(*a: object, **kw: object) -> None:
        settings_path.write_bytes(b'{"agentMode": "plan"}\n')
        raise OSError("disk full")

    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: panes[state["index"]])
    monkeypatch.setattr(_mod, "send_interaction_keys_via_tui", keys)
    monkeypatch.setattr(_mod, "apply_agy_permission_tier", mutate_then_fail)

    with pytest.raises(RuntimeError, match="restored auto"):
        _mod.switch_agy_permission_tier(bridge_dir, tier="plan", previous="auto", timeout_s=0.5)

    assert _mod.parse_agy_agent_mode(panes[state["index"]]) == "accept-edits"
    assert settings_path.read_bytes() == prior_bytes


def test_agy_live_switch_refuses_symlink_settings_and_absent_settings_rollback_never_escalates(
    bridge_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symlinked settings fail before pane mutation; absent rollback stays accept-edits."""
    settings_path = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": true}\n', encoding="utf-8")
    settings_path.symlink_to(outside)

    key_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    monkeypatch.setattr(
        _mod,
        "_agy_control_pane",
        lambda _: "? for shortcuts    accept-edits · Gemini 4 Neon · high",
    )
    monkeypatch.setattr(
        _mod, "send_interaction_keys_via_tui", lambda _, *sent: key_calls.append(sent)
    )

    with pytest.raises(ValueError, match="Refusing symlink"):
        _mod.switch_agy_permission_tier(bridge_dir, tier="plan", previous="auto", timeout_s=0.5)
    assert key_calls == []

    # With settings.json absent, failed tightening must not pass supports_auto=True.
    settings_path.unlink()
    applied: list[tuple[str, bool | None]] = []

    def fail_plan(_, tier: str, *, supports_auto: bool | None = None) -> None:
        applied.append((tier, supports_auto))
        if tier == "plan":
            raise OSError("write failed")

    monkeypatch.setattr(_mod, "_set_agy_agent_mode", lambda *a, **kw: None)
    monkeypatch.setattr(_mod, "apply_agy_permission_tier", fail_plan)
    with pytest.raises(RuntimeError, match="restored auto"):
        _mod.switch_agy_permission_tier(bridge_dir, tier="plan", previous="auto", timeout_s=0.5)
    assert applied == [("plan", True), ("auto", False)]


def test_agy_live_switch_rollback_completes_remaining_steps_when_mode_undo_fails(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unavailable mode during rollback still undoes config rows and restores settings bytes."""
    settings_path = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    prior_bytes = b'{"agentMode": "auto"}\r\n'
    settings_path.write_bytes(prior_bytes)
    (bridge_dir / "agy_user_settings.json").write_text(
        '{"allowNonWorkspaceAccess": {"present": false, "value": null}}', encoding="utf-8"
    )
    calls: list[tuple[str, str]] = []

    def set_mode(_, target: str, **kw: object) -> None:
        calls.append(("mode", target))
        if target == "auto":
            raise _mod._AgyAgentModeUnavailableError("auto absent")

    def mutate_then_fail(*a: object, **kw: object) -> None:
        settings_path.write_bytes(b'{"toolPermission": "always-proceed"}\n')
        raise OSError("settings write failed")

    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    monkeypatch.setattr(
        _mod, "_agy_control_pane", lambda _: "? for shortcuts    auto · Gemini 4 Neon · high"
    )
    monkeypatch.setattr(
        _mod, "_set_agy_config_row", lambda _, row, target, **kw: calls.append((row, target))
    )
    monkeypatch.setattr(_mod, "_set_agy_agent_mode", set_mode)
    monkeypatch.setattr(_mod, "apply_agy_permission_tier", mutate_then_fail)

    with pytest.raises(_mod.AgyPermissionRollbackError, match="auto absent"):
        _mod.switch_agy_permission_tier(bridge_dir, tier="full", previous="auto", timeout_s=0.5)

    assert calls == [
        ("Tool Permission", "always-proceed"),
        ("Non-Workspace Access", "on"),
        ("mode", "accept-edits"),
        ("mode", "auto"),
        ("Non-Workspace Access", "off"),
        ("Tool Permission", "request-review"),
    ]
    assert settings_path.read_bytes() == prior_bytes


def test_agy_live_switch_refuses_invalid_utf8_settings_before_pane_mutation(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_path = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_bytes(b"\xff\xfe")
    key_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(_mod, "agy_supports_auto_mode", lambda command=None: True)
    monkeypatch.setattr(
        _mod, "_agy_control_pane", lambda _: "? for shortcuts    auto · Gemini 4 Neon · high"
    )
    monkeypatch.setattr(
        _mod, "send_interaction_keys_via_tui", lambda _, *sent: key_calls.append(sent)
    )
    with pytest.raises(UnicodeDecodeError):
        _mod.switch_agy_permission_tier(bridge_dir, tier="plan", previous="auto", timeout_s=0.5)
    assert key_calls == []


def test_agy_config_driver_verifies_reopen(tmp_path, monkeypatch, agy_controls_captures):
    calls = []
    state = {"opened": False, "filter": False, "value": "request-review"}

    def slash(_, command, **kw):
        calls.append(command)
        state["opened"] = True
        return "Settings"

    def keys(_, *keys):
        calls.extend(keys)
        if keys == ("Right",):
            state["value"] = {
                "request-review": "proceed-in-sandbox",
                "proceed-in-sandbox": "always-proceed",
            }[state["value"]]
        elif keys == ("Escape",):
            if state["filter"]:
                state["filter"] = False
            else:
                state["opened"] = False

    def run(_, *args):
        assert args[-2:] == ("-l", "tool perm")
        calls.append("tool perm")
        state["filter"] = True

    monkeypatch.setattr(_mod, "run_agy_slash_command", slash)
    monkeypatch.setattr(_mod, "send_interaction_keys_via_tui", keys)
    monkeypatch.setattr(
        _mod, "read_tmux_info", lambda _: {"socket_path": "socket", "tmux_target": "main"}
    )
    monkeypatch.setattr(_mod, "_run_tmux", run)
    monkeypatch.setattr(_mod.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        _mod,
        "_agy_control_pane",
        lambda _: (
            agy_controls_captures["tool-search"].replace("request-review", state["value"])
            if state["opened"]
            else "? for shortcuts    Gemini · high"
        ),
    )
    _mod._set_agy_config_row(tmp_path, "Tool Permission", "always-proceed", timeout_s=0.1)
    assert calls == [
        "/config",
        "tool perm",
        "Right",
        "Right",
        "Escape",
        "Escape",
        "/config",
        "tool perm",
        "Escape",
        "Escape",
    ]


def test_agy_slash_command_requires_fresh_confirmation(
    tmp_path, monkeypatch, agy_controls_captures
):
    baseline = "? for shortcuts    Gemini · high"
    panes = iter([baseline, agy_controls_captures["model-effort"]])
    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: next(panes))
    monkeypatch.setattr(
        _mod, "read_tmux_info", lambda _: {"socket_path": "socket", "tmux_target": "main"}
    )
    commands = []
    monkeypatch.setattr(_mod, "_paste_and_submit", lambda *a, **kw: commands.append(kw["content"]))
    assert (
        _mod.run_agy_slash_command(
            tmp_path, "/model claude-sonnet-5-5-medium", expect="Model set to", timeout_s=0.1
        )
        == "⎿  Model set to Claude Sonnet 5.5 (Medium)"
    )
    assert commands == ["/model claude-sonnet-5-5-medium"]
    assert (
        _mod.parse_agy_footer_model(agy_controls_captures["model-effort"]) == "Claude Sonnet 5.5"
    )


def test_agy_slash_command_validates_same_capture_within_timeout_budget(
    tmp_path, monkeypatch, _fast_tmux_timeouts
):
    """P1/P2: validation reuses captures inside timeout_s and blocks Hydrogen -> Opus."""
    clock = [0.0]
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        _mod.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    write_tmux_target(tmp_path, socket_path=Path("/tmp/example/tmux.sock"), tmux_target="main")
    panes = [
        "> \n? for shortcuts    Gemini 4 Hydrogen · high\n",
        "> \n? for shortcuts    Claude Opus 5.5 · high\n",
    ]
    capture_index = [0]
    calls: list[tuple[list[str], float]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        timeout = kwargs["timeout"]
        assert isinstance(timeout, (int, float))
        calls.append((cmd, float(timeout)))
        if "capture-pane" in cmd:
            pane = panes[min(capture_index[0], len(panes) - 1)]
            capture_index[0] += 1
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(_mod.subprocess, "run", fake_run)

    def require_hydrogen(pane: str) -> None:
        if _mod.parse_agy_footer_model(pane) != "Gemini 4 Hydrogen":
            raise ValueError("unsupported model")

    with pytest.raises(ValueError, match="unsupported model"):
        _mod.run_agy_slash_command(
            tmp_path,
            "/effort xhigh",
            expect="Effort set to xhigh",
            timeout_s=3.0,
            validate_baseline=require_hydrogen,
        )

    assert calls
    assert all(timeout <= 3.0 for _, timeout in calls)
    assert not any(
        "load-buffer" in cmd or "paste-buffer" in cmd or cmd[-1] == "Enter" for cmd, _ in calls
    )


def test_agy_agent_mode_cycles_captured_footers(tmp_path, monkeypatch, agy_controls_captures):
    panes = agy_controls_captures["modes"].split("--press ")[1:]
    state = {"index": 2}
    calls = []

    def keys(_, *keys):
        assert keys == ("BTab",)
        calls.append(keys)
        state["index"] = (state["index"] + 1) % 3

    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: panes[state["index"]])
    monkeypatch.setattr(_mod, "send_interaction_keys_via_tui", keys)
    _mod._set_agy_agent_mode(tmp_path, "plan", timeout_s=0.1)
    assert calls == [("BTab",), ("BTab",)]


def test_agy_controls_do_not_treat_old_footer_as_idle(
    tmp_path, monkeypatch, agy_controls_captures
):
    pane = "? for shortcuts    Gemini · high\n" + agy_controls_captures["tool-search"]
    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: pane)
    assert _mod.parse_agy_agent_mode(pane) is None
    with pytest.raises(RuntimeError, match="input is not idle"):
        _mod.run_agy_slash_command(
            tmp_path, "/effort low", expect="Effort set to low", timeout_s=0.1
        )


def test_agy_unverified_rollback_raises_rollback_error(tmp_path, monkeypatch):
    (tmp_path / "agy_user_settings.json").write_text(
        '{"allowNonWorkspaceAccess": {"present": false, "value": null}}'
    )
    monkeypatch.setattr(_mod, "_require_agy_idle", lambda _: "? for shortcuts    Gemini · high")

    def fail(*args, **kwargs):
        raise RuntimeError("Tool Permission verification failed")

    monkeypatch.setattr(_mod, "_set_agy_config_row", fail)
    monkeypatch.setattr(_mod, "_agy_control_pane", fail)
    with pytest.raises(_mod.AgyPermissionRollbackError, match="rollback unverified"):
        _mod.switch_agy_permission_tier(tmp_path, tier="ask", previous="full", timeout_s=0.1)


def test_agy_old_active_marker_does_not_block_idle_footer(tmp_path, monkeypatch):
    pane = "Old tool output: esc to cancel\n? for shortcuts    Gemini · high"
    monkeypatch.setattr(_mod, "_agy_control_pane", lambda _: pane)
    assert _mod._require_agy_idle(tmp_path) == pane


@pytest.mark.parametrize("slow_phase", ["ready", "baseline", "clear", "paste", "submit"])
def test_delivery_survives_slow_pane_phases(tmp_path, monkeypatch, slow_phase):
    clock = [0.0]
    phase = ["ready"]
    started = [0.0]
    enters = []
    write_tmux_target(tmp_path, socket_path=Path("/tmp/example/tmux.sock"), tmux_target="main")
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        _mod.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    def run(cmd, **kwargs):
        pane = ">\n? for shortcuts"
        elapsed = clock[0] - started[0]
        delayed = phase[0] == slow_phase and elapsed < (31 if slow_phase == "ready" else 6)
        if "capture-pane" in cmd:
            if phase[0] == "ready" and delayed:
                pane = "Starting"
            elif phase[0] == "baseline" and delayed:
                pane = ""
            elif (
                slow_phase == "clear"
                and phase[0] in ("baseline", "clear")
                and (phase[0] == "baseline" or delayed)
            ):
                pane = "> old draft\nsecond line\n? for shortcuts"
            elif phase[0] == "paste" and not delayed:
                pane = "> hello\n? for shortcuts"
            elif phase[0] == "submit":
                pane = "> hello\n? for shortcuts" if delayed else ">\nesc to cancel"
        elif cmd[-1] in ("C-k", "C-w", "Enter") or "paste-buffer" in cmd:
            phase[0] = (
                "paste"
                if "paste-buffer" in cmd
                else {"C-k": "baseline", "C-w": "clear", "Enter": "submit"}[cmd[-1]]
            )
            started[0] = clock[0]
            if cmd[-1] == "Enter":
                enters.append(clock[0])
        return SimpleNamespace(returncode=0, stdout=pane, stderr="")

    monkeypatch.setattr(_mod.subprocess, "run", run)
    inject_user_message_via_tui(tmp_path, content="hello")
    assert len(enters) == 1
    assert clock[0] >= (31 if slow_phase == "ready" else 6)
    assert clock[0] < 180


def test_agent_mode_survives_old_step_timeout(tmp_path, monkeypatch):
    clock = [0.0]
    keys = []
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        _mod.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    monkeypatch.setattr(_mod, "send_interaction_keys_via_tui", lambda _, *sent: keys.extend(sent))
    monkeypatch.setattr(
        _mod,
        "_agy_control_pane",
        lambda _: "? for shortcuts " + ("plan · model" if clock[0] >= 4 else "model"),
    )
    _mod._set_agy_agent_mode(tmp_path, "plan", timeout_s=_mod.AGY_SWITCH_STEP_TIMEOUT_S)
    assert keys == ["BTab"]
    assert clock[0] >= 4


def test_nested_pane_operations_share_deadline_and_stop_late_keys(monkeypatch):
    clock = [0.0]
    commands = []
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        _mod.subprocess,
        "run",
        lambda command, **kwargs: (
            commands.append((command, kwargs["timeout"]))
            or SimpleNamespace(returncode=0, stdout="", stderr="")
        ),
    )

    @_mod._bounded_control(60)
    def inner():
        _mod._run_tmux("/tmp/example/tmux.sock", "send-keys", "Enter")
        clock[0] = 180
        _mod._run_tmux("/tmp/example/tmux.sock", "send-keys", "Enter")

    @_mod._bounded_control(180)
    def outer():
        clock[0] = 175
        inner()

    with pytest.raises(RuntimeError, match="deadline expired"):
        outer()
    assert len(commands) == 1
    assert commands[0][1] == 5
    assert _mod._CONTROL_DEADLINE.get() == float("inf")


@pytest.mark.parametrize("expired_before_enter", [False, True])
def test_submit_fence_runs_only_when_tmux_can_start(monkeypatch, expired_before_enter):
    clock = [0.0]
    commands = []
    submitted = []
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock[0])

    def tmux_times_out(command, *, timeout, **_kwargs):
        commands.append(command)
        raise _mod.subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(_mod.subprocess, "run", tmux_times_out)
    with _mod.agy_control_deadline(0.5):
        if expired_before_enter:
            clock[0] = 0.5
        with pytest.raises(_mod.AgyControlDeadlineExpired, match="deadline expired"):
            _mod._run_tmux(
                "/tmp/example/tmux.sock",
                "send-keys",
                "Enter",
                before_run=lambda: submitted.append(True),
            )
    if expired_before_enter:
        assert commands == [] and submitted == []
    else:
        assert len(commands) == 1 and commands[0][-1] == "Enter"
        assert submitted == [True]


@pytest.mark.parametrize(
    ("pane", "ready"),
    [
        ("", False),
        (">\nesc to cancel", False),
        ("? for shortcuts\npermission required", False),
        (">\n? for shortcuts", True),
    ],
)
def test_agy_busy_retry_requires_a_fresh_idle_footer(tmp_path, monkeypatch, pane, ready):
    write_tmux_target(tmp_path, socket_path=Path("/tmp/example/tmux.sock"), tmux_target="main")
    monkeypatch.setattr(_mod, "_capture_pane", lambda *_args: pane)
    assert _mod.agy_idle_prompt_ready(tmp_path) is ready


def test_submit_reserves_time_for_coalesced_enter_retry(monkeypatch):
    clock = [0.0]
    enters = []
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        _mod.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    def run(command, **kwargs):
        if command[-1] == "Enter":
            enters.append(clock[0])
        pane = "> hello\n? for shortcuts" if len(enters) < 2 else ">\nesc to cancel"
        return SimpleNamespace(returncode=0, stdout=pane, stderr="")

    monkeypatch.setattr(_mod.subprocess, "run", run)
    _mod._submit_and_verify("/tmp/example/tmux.sock", "main", needle="hello", draft_seen=True)
    assert len(enters) == 2
    assert 19 <= enters[1] <= 21
    assert clock[0] < 60


@pytest.mark.parametrize("rollback_delay", [10, 60])
def test_permission_switch_charges_preflight_and_diagnostics_to_deadline(
    tmp_path, monkeypatch, rollback_delay
):
    clock = [0.0]
    captures = []
    changes = []
    (tmp_path / "agy_user_settings.json").write_text(
        '{"allowNonWorkspaceAccess": {"present": false, "value": null}}'
    )
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        _mod,
        "read_tmux_info",
        lambda _: {"socket_path": "/tmp/example/tmux.sock", "tmux_target": "main"},
    )

    def run(command, **kwargs):
        captures.append(kwargs["timeout"])
        clock[0] += min(30 if len(captures) == 1 else 10, kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout="? for shortcuts model", stderr="")

    def config(*args, **kwargs):
        changes.append(kwargs["timeout_s"])
        clock[0] += 20 if len(changes) == 1 else rollback_delay
        raise RuntimeError("control stalled")

    monkeypatch.setattr(_mod.subprocess, "run", run)
    monkeypatch.setattr(_mod, "_set_agy_config_row", config)
    deadline = 60.0
    with _mod.agy_control_deadline(deadline):
        _mod._require_agy_idle(tmp_path)
    with pytest.raises(_mod.AgyPermissionRollbackError, match="rollback unverified"):
        _mod.switch_agy_permission_tier(
            tmp_path, tier="ask", previous="full", timeout_s=60, deadline=deadline
        )
    assert changes == [20, 60]
    assert captures == ([60, 30] if rollback_delay == 60 else [60, 30, 50])
    assert clock[0] == (120 if rollback_delay == 60 else 80)
    assert clock[0] < 125
    assert _mod._CONTROL_DEADLINE.get() == float("inf")


def test_submit_needles_for_long_single_paragraph() -> None:
    """A long single-line paragraph yields both head and tail needles."""
    content = (
        "Here is a long prompt that tests how agy handles text when a single "
        "long paragraph overflows the composer viewport and scrolls. "
        "Some technical parameters and instructions are included to ensure "
        "multiple chunks can be sampled across the entire prompt body."
    )
    needles = _mod._submit_needles(content)
    assert len(needles) >= 2
    assert needles[0] == "Here is a long prompt th"
    assert needles[-1] == "the entire prompt body."
    assert _mod._submit_needle(content) == needles[0]


def test_draft_detected_when_single_long_paragraph_scrolled_with_more_lines() -> None:
    """A single long paragraph whose start scrolled out behind '↑ 2 more lines' is detected."""
    sep = "─" * 60
    baseline = _mod._agy_input_region(f"{sep}\n>\n{sep}\n? for shortcuts")
    content = (
        "Here is a long prompt that tests how agy handles text when a single "
        "long paragraph overflows the composer viewport and scrolls. "
        "Some technical parameters and instructions are included to ensure "
        "multiple chunks can be sampled across the entire prompt body."
    )
    needles = _mod._submit_needles(content)
    sample = needles[1]
    split = next(
        index for index in range(8, len(sample) - 4) if sample[index - 1 : index + 1].isalpha()
    )
    pane = (
        f"{sep}\n"
        f"> ↑ 2 more lines\n"
        f"  {sample[:split]}\n"
        f"  {sample[split:]}\n"
        f"{sep}\n"
        f"Gemini 3.8 Flash · high"
    )
    region = _mod._agy_input_region(pane)
    assert all(needle not in region for needle in needles)
    assert _mod._draft_in_input_region(pane, needles[0], baseline, tuple(needles[1:]))
    assert not _mod._draft_in_input_region(pane, needles[0], region, tuple(needles[1:]))
    unrelated = pane.replace(sample[:split], "other visible text")
    assert not _mod._draft_in_input_region(unrelated, needles[0], baseline, tuple(needles[1:]))
