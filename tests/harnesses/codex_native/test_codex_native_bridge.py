"""Tests for native Codex bridge state helpers."""

from __future__ import annotations

import errno
import json
import logging
import os
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.codex_egress import CertificateFailure
from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
from omnigent.harnesses.codex_native.bridge import (
    CODEX_APP_SERVER_STOPPED,
    CodexNativeBridgeState,
    cancel_pending_mcp_startup,
    clear_active_turn_id_if_matches,
    clear_bridge_state,
    codex_home_for_bridge_dir,
    codex_mcp_config_overrides,
    codex_terminal_interactive,
    fail_pending_mcp_startup,
    mcp_startup_waiting_detail,
    pending_mcp_servers,
    prepare_bridge_dir,
    read_bridge_startup_error,
    read_bridge_startup_failure,
    read_bridge_startup_timeout,
    read_bridge_state,
    read_certificate_failure,
    read_child_usage_baselines,
    read_codex_config_effort,
    read_codex_config_model,
    read_codex_home_config_effort,
    read_codex_home_config_model,
    read_mcp_startup,
    read_policy_hook_config,
    record_acknowledged_turn_id,
    record_app_server_stopped,
    record_certificate_failure,
    record_child_usage_baseline,
    record_failed_turn,
    settle_pending_mcp_startup,
    update_active_turn_id,
    update_mcp_server_startup,
    write_bridge_startup_error,
    write_bridge_startup_timeout,
    write_bridge_state,
    write_codex_config_effort,
    write_codex_config_model,
    write_policy_hook_config,
)
from omnigent.native.native_terminal_generation import (
    NATIVE_TERMINAL_GENERATION_LABEL,
    NativeTerminalGeneration,
    persisted_terminal_generation,
)
from omnigent.process_logging import DATA_DIR_ENV_VAR, data_dir
from tests.harnesses.codex_native.forwarder._support import _RecordingClient


def test_codex_terminal_interactive_requires_thread_and_enabled_composer(
    bridge_dir: Path, tmp_path: Path
) -> None:
    """The KPI endpoint excludes pre-thread and disabled-composer frames."""
    ready_pane = "Codex\n\n› Ask Codex to do anything\n  ? for shortcuts"

    assert codex_terminal_interactive(bridge_dir, ready_pane) is False

    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id="conv_interactive",
            socket_path="ws://127.0.0.1:1234",
            thread_id="thread_interactive",
            codex_home=str(tmp_path / "codex-home"),
        ),
    )

    assert codex_terminal_interactive(bridge_dir, ready_pane) is True
    assert codex_terminal_interactive(bridge_dir, "› Input disabled.") is False
    assert codex_terminal_interactive(bridge_dir, "› Shutting down...") is False
    assert codex_terminal_interactive(bridge_dir, "Codex is starting") is False


def test_retry_input_identity_survives_restart_and_later_inputs(bridge_dir, tmp_path):
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id="child",
            socket_path="/opt/work/app.sock",
            thread_id="thread",
            codex_home=str(tmp_path / "home"),
        ),
    )
    for input_id, turn_id in (("a" * 32, "turn-1"), ("b" * 32, "turn-2")):
        codex_native_bridge.record_retry_input(
            bridge_dir,
            session_id="child",
            thread_id="thread",
            input_id=input_id,
        )
        assert read_bridge_state(bridge_dir).retry_inputs[input_id] is None
        codex_native_bridge.record_retry_input(
            bridge_dir,
            session_id="child",
            thread_id="thread",
            input_id=input_id,
            turn_id=turn_id,
        )
        source = f"thread:{turn_id}:vendor-{input_id}"
        assert (
            codex_native_bridge.record_retry_source(
                bridge_dir,
                session_id="child",
                thread_id="thread",
                input_id=input_id,
                turn_id=turn_id,
                source_id=source,
            )
            == source
        )
        assert (
            codex_native_bridge.record_retry_source(
                bridge_dir,
                session_id="child",
                thread_id="thread",
                input_id=input_id,
                turn_id=turn_id,
                source_id=f"thread:{turn_id}:item-1",
            )
            == source
        )
    update_active_turn_id(bridge_dir, "human-turn", input_id="human")
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id="child",
            socket_path="/opt/work/app.sock",
            thread_id="thread",
            codex_home=str(tmp_path / "home"),
        ),
    )
    assert read_bridge_state(bridge_dir).retry_inputs == {"a" * 32: "turn-1", "b" * 32: "turn-2"}
    assert read_bridge_state(bridge_dir).retry_sources == {
        "a" * 32: "thread:turn-1:vendor-" + "a" * 32,
        "b" * 32: "thread:turn-2:vendor-" + "b" * 32,
    }
    for session_id, thread_id, turn_id in (
        ("other", "thread", "turn-1"),
        ("child", "other", "turn-1"),
        ("child", "thread", "other"),
    ):
        with pytest.raises(ValueError):
            codex_native_bridge.record_retry_input(
                bridge_dir,
                session_id=session_id,
                thread_id=thread_id,
                input_id="a" * 32,
                turn_id=turn_id,
            )
    assert read_bridge_state(bridge_dir).retry_inputs["a" * 32] == "turn-1"
    codex_native_bridge.update_thread_id(bridge_dir, "replacement-thread")
    assert read_bridge_state(bridge_dir).retry_inputs == {}
    assert read_bridge_state(bridge_dir).retry_sources == {}


def test_codex_mcp_config_overrides_isolate_the_bridge_relay(tmp_path: Path) -> None:
    """codex launches serve-mcp with ``-I`` and the runner's data dir.

    The MCP server starts in the session workspace, and without ``-I`` python puts
    that cwd on ``sys.path``, so a workspace that is an omnigent checkout supplies
    the bridge's own package. Every other native bridge passes ``-I`` here. codex
    also drops ``OMNIGENT_DATA_DIR`` from an MCP server's env, so the relay gets it
    pinned to find the bridge root that holds its bridge dir.

    :param tmp_path: Stands in for the per-session bridge dir.
    """
    overrides = codex_mcp_config_overrides(tmp_path)

    prefix = "mcp_servers.omnigent.args="
    raw = next(o[len(prefix) :] for o in overrides if o.startswith(prefix))
    assert json.loads(raw)[:4] == [
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.bridge",
        "serve-mcp",
    ]
    env_prefix = "mcp_servers.omnigent.env.OMNIGENT_DATA_DIR="
    raw_data_dir = next(o[len(env_prefix) :] for o in overrides if o.startswith(env_prefix))
    assert json.loads(raw_data_dir) == str(data_dir())


def test_codex_gives_omnigent_tools_longer_than_the_runner_waits_for_a_person(
    tmp_path: Path,
) -> None:
    """A tool waiting on a person, such as a workflow question, outlives Codex's 60 s default.

    :param tmp_path: Stands in for the per-session bridge dir.
    """
    from omnigent.runner import pending_approvals

    overrides = codex_mcp_config_overrides(tmp_path)

    prefix = "mcp_servers.omnigent.tool_timeout_sec="
    timeout = next(int(o[len(prefix) :]) for o in overrides if o.startswith(prefix))
    assert timeout > pending_approvals._DEFAULT_WAIT_SECONDS


def test_codex_mcp_config_overrides_pin_a_relative_data_dir_as_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relay starts in the session workspace, so it must get an absolute data dir.

    :param tmp_path: Stands in for the host's launch directory.
    :param monkeypatch: Sets a relative ``OMNIGENT_DATA_DIR`` and the cwd.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", "state")

    overrides = codex_mcp_config_overrides(tmp_path / "bridge")

    env_prefix = "mcp_servers.omnigent.env.OMNIGENT_DATA_DIR="
    raw_data_dir = next(o[len(env_prefix) :] for o in overrides if o.startswith(env_prefix))
    pinned = Path(json.loads(raw_data_dir))
    assert pinned.is_absolute()
    assert pinned == Path.cwd() / "state"


def _seed_active_turn(bridge_dir: Path, active_turn_id: str | None) -> None:
    """
    Write bridge state with a given active turn id.

    :param bridge_dir: Native Codex bridge directory.
    :param active_turn_id: Active turn id to seed, e.g. ``"turn_1"``,
        or ``None`` for no running turn.
    :returns: None.
    """
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id="conv_test",
            socket_path=str(bridge_dir / "app-server.sock"),
            thread_id="thread_test",
            codex_home=str(bridge_dir / "codex-home"),
            active_turn_id=active_turn_id,
            cwd=str(bridge_dir),
        ),
    )


def test_bridge_state_preserves_native_working_directory(tmp_path: Path) -> None:
    """Bridge state retains the cwd used for web-driven Codex turns."""
    _seed_active_turn(tmp_path, "turn_1")

    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.cwd == str(tmp_path)
    observation = codex_native_bridge.read_bridge_state_result(tmp_path)
    assert observation.state == state
    assert observation.status == "ready"
    assert observation.os_errno is None

    clear_active_turn_id_if_matches(tmp_path, "turn_1")

    updated = read_bridge_state(tmp_path)
    assert updated is not None
    assert updated.cwd == str(tmp_path)


@pytest.mark.parametrize("native_turn", [None, "turn_agent", "turn_shell"])
def test_shell_reconciliation_requires_idle_or_the_original_parent(
    tmp_path: Path, native_turn: str | None
) -> None:
    """Only authoritative idle or the original model turn makes steering safe."""
    _seed_active_turn(tmp_path, "turn_agent")
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert codex_native_bridge.mark_shell_command_pending(tmp_path, state, "shell_request")
    pending = read_bridge_state(tmp_path)
    assert pending is not None
    for _ in range(2):
        codex_native_bridge.reconcile_shell_command_state(tmp_path, pending, native_turn)
        updated = read_bridge_state(tmp_path)
        assert updated is not None
        assert updated.active_turn_id == "turn_agent"
        assert (updated.pending_shell_command_id is None) == (native_turn != "turn_shell")
        assert updated.active_shell_turn_id is None


@pytest.mark.parametrize(
    "changed_field", ["pending_shell_command_id", "session_id", "thread_id", "socket_path"]
)
def test_shell_reconciliation_does_not_clear_a_newer_submission_or_session(
    tmp_path: Path, changed_field: str
) -> None:
    """A delayed fence response cannot change state that replaced its captured submission."""
    from dataclasses import replace

    _seed_active_turn(tmp_path, None)
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert codex_native_bridge.mark_shell_command_pending(tmp_path, state, "older_request")
    observed = read_bridge_state(tmp_path)
    assert observed is not None
    newer = replace(observed, **{changed_field: "newer_value"})
    write_bridge_state(tmp_path, newer)
    if changed_field == "thread_id":
        newer = replace(newer, active_turn_revision=observed.active_turn_revision + 1)

    codex_native_bridge.reconcile_shell_command_state(tmp_path, observed, None)

    assert read_bridge_state(tmp_path) == newer


def test_shell_reconciliation_never_restores_a_completed_turn(tmp_path: Path) -> None:
    """Completion during the probe must not create a stale standalone-shell latch."""
    from dataclasses import replace

    _seed_active_turn(tmp_path, "turn_shell")
    state = read_bridge_state(tmp_path)
    assert state is not None
    observed = replace(state, pending_shell_command_id="submission")
    write_bridge_state(tmp_path, observed)
    clear_active_turn_id_if_matches(tmp_path, "turn_shell")

    codex_native_bridge.reconcile_shell_command_state(tmp_path, observed, "turn_shell")

    current = read_bridge_state(tmp_path)
    assert current is not None
    assert current.active_turn_id is None
    assert current.active_shell_turn_id is None
    assert current.pending_shell_command_id == "submission"
    codex_native_bridge.reconcile_shell_command_state(tmp_path, current, None)
    settled = read_bridge_state(tmp_path)
    assert settled is not None and settled.pending_shell_command_id is None


@pytest.mark.parametrize(
    ("contents", "status"),
    [
        pytest.param(None, "missing", id="missing"),
        pytest.param(b"\xff", "invalid_encoding", id="invalid-utf8"),
        pytest.param(b"{", "invalid_json", id="invalid-json"),
        pytest.param(b"[]", "invalid_state", id="invalid-shape"),
        pytest.param(
            b'{"session_id":"private-state-content"}', "invalid_state", id="missing-fields"
        ),
    ],
)
def test_invalid_bridge_state_is_unavailable_with_content_free_status(
    tmp_path: Path, contents: bytes | None, status: str
) -> None:
    if contents is not None:
        (tmp_path / "state.json").write_bytes(contents)

    assert read_bridge_state(tmp_path) is None
    observation = codex_native_bridge.read_bridge_state_result(tmp_path)
    assert observation.state is None
    assert observation.status == status
    assert observation.os_errno == (errno.ENOENT if contents is None else None)
    assert "private-state-content" not in str(observation)


def test_bridge_state_rejects_non_file_without_reading_it(tmp_path: Path) -> None:
    (tmp_path / "state.json").mkdir()

    assert read_bridge_state(tmp_path) is None
    observation = codex_native_bridge.read_bridge_state_result(tmp_path)
    assert observation.state is None
    assert observation.status == "not_file"
    assert observation.os_errno is None
    assert str(tmp_path) not in str(observation)


@pytest.fixture
def bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Create an isolated bridge directory rooted under ``tmp_path``.

    :param tmp_path: pytest temp directory.
    :param monkeypatch: pytest monkeypatch fixture.
    :returns: Prepared bridge directory.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", tmp_path / "codex-native"
    )
    return prepare_bridge_dir("bridge_test")


def _write_config(bridge_dir: Path, body: str) -> None:
    """
    Write a ``config.toml`` into the bridge's per-session ``CODEX_HOME``.

    :param bridge_dir: Bridge dir whose ``codex-home/config.toml`` is written.
    :param body: Raw TOML body, e.g. ``'model = "gpt-5.4"\\n'``.
    """
    home = codex_home_for_bridge_dir(bridge_dir)
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(body)


def test_read_codex_config_model_returns_top_level_model(bridge_dir: Path) -> None:
    """The top-level ``model`` key (what /model writes) is returned.

    This is the cost gate's source of truth read at evaluation time; if it
    returned the wrong key or None, a ``/model`` downgrade would never take
    effect on the next tool call.
    """
    _write_config(bridge_dir, 'model_provider = "databricks"\nmodel = "gpt-5.4"\n')

    assert read_codex_config_model(bridge_dir) == "gpt-5.4"


def test_read_codex_home_config_model_reads_a_codex_home_directly(bridge_dir: Path) -> None:
    """A ``CODEX_HOME`` path yields the same model as the bridge-dir reader.

    The runner's model-options endpoint holds the live bridge state's
    ``codex_home``, not the bridge dir, and needs the session's model to
    mark which catalog row this session actually launched on.
    """
    _write_config(bridge_dir, 'model = "gpt-5.6-luna"\n')

    assert read_codex_home_config_model(codex_home_for_bridge_dir(bridge_dir)) == "gpt-5.6-luna"


def test_read_codex_config_model_none_when_missing(bridge_dir: Path) -> None:
    """No ``config.toml`` → ``None`` (fail-safe), so the caller falls back."""
    assert read_codex_config_model(bridge_dir) is None


def test_read_codex_config_model_none_when_no_model_key(bridge_dir: Path) -> None:
    """A config without a top-level ``model`` key → ``None`` (no invented value)."""
    _write_config(bridge_dir, 'model_reasoning_effort = "medium"\n')

    assert read_codex_config_model(bridge_dir) is None


def test_read_codex_config_model_none_when_unparsable(bridge_dir: Path) -> None:
    """Malformed TOML → ``None``, not a crash (guards a partial write)."""
    _write_config(bridge_dir, 'model = "gpt-5.4\n[broken')

    assert read_codex_config_model(bridge_dir) is None


def test_read_codex_config_effort_returns_top_level_effort(bridge_dir: Path) -> None:
    """The top-level ``model_reasoning_effort`` key (what /model writes) is returned.

    This is the forwarder's source of truth for the effort the terminal runs
    at; if it returned the wrong key or ``None``, an in-TUI effort change
    would never mirror to the chat composer.
    """
    _write_config(bridge_dir, 'model = "gpt-5.4"\nmodel_reasoning_effort = "high"\n')

    assert read_codex_config_effort(bridge_dir) == "high"


def test_read_codex_home_config_effort_reads_a_codex_home_directly(bridge_dir: Path) -> None:
    """A ``CODEX_HOME`` path yields the same effort as the bridge-dir reader."""
    _write_config(bridge_dir, 'model_reasoning_effort = "low"\n')

    assert read_codex_home_config_effort(codex_home_for_bridge_dir(bridge_dir)) == "low"


def test_read_codex_config_effort_none_when_missing_or_absent(bridge_dir: Path) -> None:
    """No file, no key, or a non-string value → ``None`` (no invented effort)."""
    assert read_codex_config_effort(bridge_dir) is None

    _write_config(bridge_dir, 'model = "gpt-5.4"\n')
    assert read_codex_config_effort(bridge_dir) is None

    _write_config(bridge_dir, "model_reasoning_effort = 3\n")
    assert read_codex_config_effort(bridge_dir) is None


def test_read_codex_config_effort_none_when_unparsable(bridge_dir: Path) -> None:
    """Malformed TOML → ``None``, not a crash (guards a partial write)."""
    _write_config(bridge_dir, 'model_reasoning_effort = "high\n[broken')

    assert read_codex_config_effort(bridge_dir) is None


def test_write_codex_config_model_replaces_top_level_key(bridge_dir: Path) -> None:
    """The existing top-level ``model`` line is replaced, sections untouched.

    An Omnigent-initiated switch (routing / web picker) must land on the same
    key an in-TUI ``/model`` writes, or the forwarder's next config re-read
    mirrors the stale launch model back and reverts the switch.
    """
    _write_config(
        bridge_dir,
        'model = "databricks-gpt-5-5"\n'
        'model_provider = "databricks"\n'
        "[model_providers.databricks]\n"
        'model = "section-model-not-touched"\n',
    )

    assert write_codex_config_model(bridge_dir, "gpt-5.6-luna") is True
    assert read_codex_config_model(bridge_dir) == "gpt-5.6-luna"
    body = (codex_home_for_bridge_dir(bridge_dir) / "config.toml").read_text()
    assert 'model = "section-model-not-touched"' in body
    assert 'model_provider = "databricks"' in body


def test_write_codex_config_model_inserts_when_absent(bridge_dir: Path) -> None:
    """A config with no top-level ``model`` gains one at the top."""
    _write_config(bridge_dir, 'model_provider = "databricks"\n')

    assert write_codex_config_model(bridge_dir, "gpt-5.6-luna") is True
    assert read_codex_config_model(bridge_dir) == "gpt-5.6-luna"


def test_write_codex_config_model_creates_missing_file(bridge_dir: Path) -> None:
    """No codex-home/config.toml yet → the writer creates it (best-effort)."""
    assert write_codex_config_model(bridge_dir, "gpt-5.6-luna") is True
    assert read_codex_config_model(bridge_dir) == "gpt-5.6-luna"


def test_write_codex_config_effort_replaces_top_level_key(bridge_dir: Path) -> None:
    """The existing top-level ``model_reasoning_effort`` line is replaced.

    An Omnigent-initiated effort change (web composer gear) must land on the
    same key an in-TUI ``/model`` writes, or a fresh forwarder state (thread
    resume / reconnect) re-reads the stale launch effort and mirrors it back,
    silently reverting the composer's pick.
    """
    _write_config(
        bridge_dir,
        'model = "gpt-5.5"\n'
        'model_reasoning_effort = "medium"\n'
        "[model_providers.databricks]\n"
        'model_reasoning_effort = "section-effort-not-touched"\n',
    )

    assert write_codex_config_effort(bridge_dir, "high") is True
    assert read_codex_config_effort(bridge_dir) == "high"
    body = (codex_home_for_bridge_dir(bridge_dir) / "config.toml").read_text()
    assert 'model_reasoning_effort = "section-effort-not-touched"' in body
    assert 'model = "gpt-5.5"' in body


def test_write_codex_config_effort_inserts_when_absent(bridge_dir: Path) -> None:
    """A config with no top-level effort key gains one at the top."""
    _write_config(bridge_dir, 'model = "gpt-5.5"\n')

    assert write_codex_config_effort(bridge_dir, "low") is True
    assert read_codex_config_effort(bridge_dir) == "low"
    assert read_codex_config_model(bridge_dir) == "gpt-5.5"


def test_write_codex_config_effort_creates_missing_file(bridge_dir: Path) -> None:
    """No codex-home/config.toml yet → the writer creates it (best-effort)."""
    assert write_codex_config_effort(bridge_dir, "high") is True
    assert read_codex_config_effort(bridge_dir) == "high"


def test_write_codex_config_effort_replaces_key_after_multiline_array(bridge_dir: Path) -> None:
    """A top-level multiline array must not end the top-level scan early.

    Its continuation lines can begin with ``[`` (nested arrays); mistaking one
    for a table header would miss the existing effort key below the array and
    insert a duplicate at the top — invalid TOML that ``tomllib`` (and codex
    itself) reject, corrupting the mirror rather than just staling it.
    """
    # The continuation line sits at column 0 — valid TOML, and the shape a
    # naive ``startswith("[")`` break mistakes for a table header.
    _write_config(
        bridge_dir,
        "notify = [\n"
        '["notify-send", "Codex"],\n'
        "]\n"
        'model = "gpt-5.5"\n'
        'model_reasoning_effort = "medium"\n',
    )

    assert write_codex_config_effort(bridge_dir, "high") is True
    assert read_codex_config_effort(bridge_dir) == "high"
    body = (codex_home_for_bridge_dir(bridge_dir) / "config.toml").read_text()
    assert body.count("model_reasoning_effort") == 1


def test_write_codex_config_model_replaces_key_after_multiline_array(bridge_dir: Path) -> None:
    """The model writer shares the array-aware scan (same duplicate-key hazard)."""
    _write_config(
        bridge_dir,
        'notify = [\n["notify-send", "Codex"],\n]\nmodel = "databricks-gpt-5-5"\n',
    )

    assert write_codex_config_model(bridge_dir, "gpt-5.6-luna") is True
    assert read_codex_config_model(bridge_dir) == "gpt-5.6-luna"
    body = (codex_home_for_bridge_dir(bridge_dir) / "config.toml").read_text()
    assert len([line for line in body.splitlines() if line.startswith("model =")]) == 1


def test_write_codex_config_effort_replaces_key_after_bracket_in_string(bridge_dir: Path) -> None:
    """Brackets inside string values/comments must not derail the upsert.

    A line-scanning heuristic that counts brackets sees the lone ``[`` in
    ``notify = ["["]`` as an unclosed array and skips every following key,
    inserting a duplicate — invalid TOML. The tomlkit-based upsert parses the
    document, so string/comment content cannot be mistaken for structure.
    """
    _write_config(
        bridge_dir,
        'notify = ["["]\n'
        'model = "gpt-5.5"  # experimental [beta\n'
        'model_reasoning_effort = "medium"\n',
    )

    assert write_codex_config_effort(bridge_dir, "high") is True
    assert read_codex_config_effort(bridge_dir) == "high"
    body = (codex_home_for_bridge_dir(bridge_dir) / "config.toml").read_text()
    assert body.count("model_reasoning_effort") == 1
    # The style-preserving rewrite keeps unrelated lines (and comments) intact.
    assert 'notify = ["["]' in body
    assert "# experimental [beta" in body


def test_write_codex_config_model_clamps_stale_effort_for_capped_model(bridge_dir: Path) -> None:
    """Switching onto a capped model clamps a too-high stale effort line.

    The switched-to thread inherits config.toml's effort; one above the new
    model's ladder would 400 the next turn, so the model write clamps it.
    """
    _write_config(bridge_dir, 'model = "gpt-5.5"\nmodel_reasoning_effort = "xhigh"\n')

    assert write_codex_config_model(bridge_dir, "databricks-glm-5-2") is True
    assert read_codex_config_model(bridge_dir) == "databricks-glm-5-2"
    assert read_codex_config_effort(bridge_dir) == "medium"


def test_write_codex_config_model_replaces_quoted_key(bridge_dir: Path) -> None:
    """A quoted top-level ``"model"`` key is the same key — replaced, not duplicated."""
    _write_config(bridge_dir, '"model" = "databricks-gpt-5-5"\n')

    assert write_codex_config_model(bridge_dir, "gpt-5.6-luna") is True
    assert read_codex_config_model(bridge_dir) == "gpt-5.6-luna"


def test_write_codex_config_effort_false_on_undecodable_or_malformed_file(
    bridge_dir: Path,
) -> None:
    """Undecodable or malformed files → ``False`` (best-effort), never made worse."""
    home = codex_home_for_bridge_dir(bridge_dir)
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_bytes(b"\xff\xfe\x00broken")

    assert write_codex_config_effort(bridge_dir, "high") is False
    assert write_codex_config_model(bridge_dir, "gpt-5.6-luna") is False

    # Malformed TOML (e.g. a torn partial write) is refused rather than
    # rewritten into something even a lenient reader cannot recover.
    (home / "config.toml").write_text('model_reasoning_effort = "high\n[broken')
    assert write_codex_config_effort(bridge_dir, "high") is False
    assert write_codex_config_model(bridge_dir, "gpt-5.6-luna") is False


def test_policy_hook_config_round_trips(bridge_dir: Path) -> None:
    """
    Written Omnigent coordinates read back verbatim for the policy hook.

    The codex hook subprocess depends on this exact payload to reach the
    Omnigent server. A failure (dropped/renamed field) would leave the hook
    unable to POST, silently disabling enforcement.
    """
    write_policy_hook_config(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer abc"},
    )
    config = read_policy_hook_config(bridge_dir)
    assert config == {
        "ap_server_url": "http://127.0.0.1:8787",
        "ap_auth_headers": {"Authorization": "Bearer abc"},
    }


def test_policy_hook_config_absent_returns_none(bridge_dir: Path) -> None:
    """
    Reading before any write returns None (no Omnigent server configured).

    The hook treats None as "nothing to enforce" and no-ops. A failure
    (e.g. raising, or returning a partial dict) would crash the hook or
    make it POST to a missing URL.
    """
    assert read_policy_hook_config(bridge_dir) is None


@pytest.mark.parametrize(
    ("active_turn_id", "completed_turn_id", "expected_return", "expected_active_after"),
    [
        # Matching terminal: the active turn really ended → clear + report
        # cleared, so the forwarder posts idle.
        ("turn_1", "turn_1", True, None),
        # Stale terminal for an older turn while a newer one is live → ignore,
        # leaving the newer turn intact (no premature idle).
        ("turn_1", "turn_2", False, "turn_1"),
        # No-id terminal while a turn is live is ambiguous → ignore. This is
        # the fix: clearing here posted a premature idle that hid the
        # "working" spinner mid-turn while Codex kept streaming.
        ("turn_1", None, False, "turn_1"),
        # No-id terminal with no active turn: nothing to protect → clear is a
        # no-op and reports cleared (the session is already idle).
        (None, None, True, None),
        # Id terminal with no active turn: it matches nothing → ignore.
        (None, "turn_1", False, None),
    ],
)
def test_clear_active_turn_id_if_matches(
    bridge_dir: Path,
    active_turn_id: str | None,
    completed_turn_id: str | None,
    expected_return: bool,
    expected_active_after: str | None,
) -> None:
    """
    Terminal events only clear the active turn when they belong to it.

    Guards the spinner/steering invariant: a terminal event clears the
    active turn (and lets the forwarder post idle) only when it matches
    the live turn. A stale id, or an ambiguous id-less event while a turn
    is live, must be ignored so a still-running turn is not marked idle.

    :param bridge_dir: Isolated bridge directory fixture.
    :param active_turn_id: Active turn id seeded before the call, e.g.
        ``"turn_1"``, or ``None`` for no running turn.
    :param completed_turn_id: Terminal event's turn id, e.g. ``"turn_1"``,
        or ``None`` when Codex omitted it.
    :param expected_return: Expected ``clear_active_turn_id_if_matches``
        return — ``True`` means the forwarder will post idle.
    :param expected_active_after: Expected ``active_turn_id`` afterward.
    :returns: None.
    """
    _seed_active_turn(bridge_dir, active_turn_id)

    result = clear_active_turn_id_if_matches(bridge_dir, completed_turn_id)

    # Return value drives whether the forwarder posts idle. A wrong True on
    # the (active="turn_1", completed=None) row is the spinner bug: idle
    # posted mid-turn. A wrong False on the matching row would leave the
    # spinner stuck on after the turn really ended.
    assert result is expected_return
    state = read_bridge_state(bridge_dir)
    assert state is not None
    # The cleared/preserved active turn id also governs steering: a turn
    # wrongly cleared here means later web messages stop steering it.
    assert state.active_turn_id == expected_active_after


@pytest.mark.parametrize(
    ("seed", "thread_id", "expected", "revision_after", "shell_after"),
    [
        pytest.param({"active_turn_id": "failed"}, "thread_test", (True, 1), 1, None, id="live"),
        pytest.param(
            {"active_shell_turn_id": "failed"}, "thread_test", (True, 1), 1, None, id="shell-turn"
        ),
        pytest.param(
            {"active_turn_id": "newer"}, "thread_test", (False, None), 0, None, id="newer-live"
        ),
        pytest.param(
            {"last_terminal_turn_id": "newer", "last_terminal_outcome": "completed"},
            "thread_test",
            (True, None),
            0,
            None,
            id="late-error-after-newer-terminal",
        ),
        pytest.param(
            {"active_shell_turn_id": "shell"},
            "thread_test",
            (True, None),
            0,
            "shell",
            id="other-shell",
        ),
        pytest.param({}, "thread_other", (False, None), 0, None, id="other-thread"),
        pytest.param(
            {"last_terminal_turn_id": "failed", "last_terminal_outcome": "failed"},
            "thread_test",
            (True, 0),
            0,
            None,
            id="already-recorded",
        ),
    ],
)
def test_record_failed_turn_versions_only_the_turn_it_ends(
    bridge_dir: Path,
    seed: dict[str, str],
    thread_id: str,
    expected: tuple[bool, int | None],
    revision_after: int,
    shell_after: str | None,
) -> None:
    """A standalone failure takes a terminal revision only for the turn it ends."""
    write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id="conv_test",
            socket_path=str(bridge_dir / "app-server.sock"),
            thread_id="thread_test",
            codex_home=str(bridge_dir / "codex-home"),
            **seed,
        ),
    )

    recorded, state = record_failed_turn(bridge_dir, "failed", thread_id)

    assert (recorded, state.active_turn_revision if state else None) == expected
    after = read_bridge_state(bridge_dir)
    assert after is not None
    assert (after.active_turn_revision, after.active_shell_turn_id) == (
        revision_after,
        shell_after,
    )


@pytest.mark.parametrize(
    ("active_turn_id", "next_turn_id"),
    [(None, None), ("turn_a", "turn_a"), (None, "turn_a"), ("turn_a", "turn_b"), ("turn_a", None)],
)
def test_active_turn_update_requires_storage_only_when_state_changes(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    active_turn_id: str | None,
    next_turn_id: str | None,
) -> None:
    _seed_active_turn(bridge_dir, active_turn_id)
    before = read_bridge_state(bridge_dir)

    def disk_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(codex_native_bridge.tempfile, "mkstemp", disk_full)
    if active_turn_id == next_turn_id:
        update_active_turn_id(bridge_dir, next_turn_id)
    else:
        with pytest.raises(OSError) as raised:
            update_active_turn_id(bridge_dir, next_turn_id)
        assert raised.value.errno == errno.ENOSPC
    assert read_bridge_state(bridge_dir) == before


@pytest.mark.parametrize(
    ("changed_owner", "published_turn_id", "incoming_revision", "expected_revision"),
    [
        pytest.param(None, "turn_a", 0, 4, id="same-owner-stale-revision"),
        pytest.param(None, "turn_a", 4, 4, id="same-owner-noop"),
        pytest.param(None, "turn_a", 9, 9, id="same-owner-newer-revision"),
        pytest.param(None, "turn_b", 0, 5, id="same-owner-start"),
        pytest.param(None, None, 0, 5, id="same-owner-clear"),
        pytest.param(None, "turn_b", 9, 9, id="same-owner-newer-start-revision"),
        pytest.param("session_id", "turn_b", 0, 0, id="new-session-reset"),
        pytest.param("thread_id", "turn_b", 0, 5, id="new-thread-advances"),
        pytest.param("socket_path", "turn_b", 0, 5, id="new-socket-advances"),
        pytest.param("codex_home", "turn_b", 0, 5, id="new-home-advances"),
    ],
)
def test_full_state_publication_preserves_revision_for_the_same_owner(
    bridge_dir: Path,
    changed_owner: str | None,
    published_turn_id: str | None,
    incoming_revision: int,
    expected_revision: int,
) -> None:
    _seed_active_turn(bridge_dir, "turn_a")
    current = read_bridge_state(bridge_dir)
    assert current is not None
    current = replace(current, active_turn_revision=4)
    write_bridge_state(bridge_dir, current)
    publication = replace(
        current,
        active_turn_id=published_turn_id,
        active_turn_revision=incoming_revision,
    )
    if changed_owner is not None:
        publication = replace(
            publication, **{changed_owner: f"{getattr(current, changed_owner)}-new"}
        )

    write_bridge_state(bridge_dir, publication)

    assert read_bridge_state(bridge_dir) == replace(
        publication, active_turn_revision=expected_revision
    )


@pytest.mark.parametrize(
    ("session_id", "terminal_revision", "expected_revision"),
    [("conv_test", 0, 4), ("conv_test", 8, 8), ("conv_new", 0, 0)],
)
def test_bridge_relaunch_preserves_only_the_same_sessions_revision(
    bridge_dir: Path, session_id: str, terminal_revision: int, expected_revision: int
) -> None:
    _seed_active_turn(bridge_dir, "turn_old")
    previous = read_bridge_state(bridge_dir)
    assert previous is not None
    write_bridge_state(bridge_dir, replace(previous, active_turn_revision=4))

    terminal_generation = (
        NativeTerminalGeneration(
            generation=terminal_revision,
            turn_id="codex_turn_old",
            runner_id="runner",
            status="idle",
            turn_completed=True,
            turn_outcome=None,
        )
        if terminal_revision
        else None
    )
    clear_bridge_state(bridge_dir, session_id=session_id, terminal_generation=terminal_generation)
    clear_bridge_state(bridge_dir)  # A failed launch can clear before publishing.
    assert read_bridge_state(bridge_dir) is None

    relaunched = replace(
        previous,
        session_id=session_id,
        socket_path="ws://127.0.0.1:1234",
        active_turn_id=None,
        active_turn_revision=0,
    )
    write_bridge_state(bridge_dir, relaunched)

    assert read_bridge_state(bridge_dir) == replace(
        relaunched, active_turn_revision=expected_revision
    )


def test_resumed_terminal_does_not_replace_concurrently_started_turn(bridge_dir: Path) -> None:
    _seed_active_turn(bridge_dir, "turn_a")
    observed = read_bridge_state(bridge_dir)
    assert observed is not None
    update_active_turn_id(bridge_dir, "turn_b")
    current = read_bridge_state(bridge_dir)
    assert (
        codex_native_bridge.record_resumed_terminal(bridge_dir, observed, ["turn_a"], "failed")
        is None
    )
    assert read_bridge_state(bridge_dir) == current


@pytest.mark.parametrize(
    ("server_status", "local_outcome"),
    [(None, "failed"), ("failed", "completed"), ("idle", None)],
)
async def test_cold_restore_retries_only_the_same_terminal_outcome_at_its_original_revision(
    bridge_dir: Path, server_status: str | None, local_outcome: str | None
) -> None:
    _seed_active_turn(bridge_dir, "turn_old" if local_outcome else None)
    seeded = read_bridge_state(bridge_dir)
    assert seeded is not None
    write_bridge_state(bridge_dir, replace(seeded, active_turn_revision=3 if local_outcome else 4))
    if local_outcome is not None:
        assert clear_active_turn_id_if_matches(
            bridge_dir, "turn_old", terminal_outcome=local_outcome
        )
    previous = read_bridge_state(bridge_dir)
    assert previous is not None

    labels = {}
    if server_status is not None:
        labels[NATIVE_TERMINAL_GENERATION_LABEL] = NativeTerminalGeneration(
            generation=3,
            turn_id="codex_turn_old",
            runner_id="runner",
            status=server_status,
            turn_completed=server_status == "idle",
            turn_outcome=None,
        ).model_dump_json()
    clear_bridge_state(
        bridge_dir,
        session_id=previous.session_id,
        terminal_generation=persisted_terminal_generation(labels, "runner"),
    )
    clear_bridge_state(bridge_dir)
    write_bridge_state(
        bridge_dir,
        replace(
            previous,
            socket_path="ws://127.0.0.1:1234",
            active_turn_revision=0,
            last_terminal_turn_id=None,
            last_terminal_outcome=None,
        ),
    )

    restored = read_bridge_state(bridge_dir)
    assert restored is not None
    assert restored.active_turn_revision == 4
    assert restored.active_turn_id is None
    assert restored.last_terminal_turn_id is None
    assert restored.last_terminal_outcome is None

    outcome = "completed" if server_status == "idle" else "failed"
    assert (
        codex_native_bridge.record_resumed_terminal(bridge_dir, restored, ["turn_old"], outcome)
        == restored
    )
    client = _RecordingClient()
    await codex_native_forwarder._post_resume_turn_status(
        client,
        session_id=restored.session_id,
        bridge_dir=bridge_dir,
        thread_id=restored.thread_id,
        turns=[{"id": "turn_old", "status": outcome}],
        replay_from_turn_id="turn_old",
    )
    [(_, retry)] = client.posts
    assert retry["data"]["response_id"] == "codex_turn_old"
    assert retry["data"]["native_turn_generation"] == (3 if server_status else 4)
    assert retry["data"]["status"] == ("idle" if outcome == "completed" else "failed")

    different = "failed" if outcome == "completed" else "completed"
    assert (
        codex_native_bridge.record_resumed_terminal(bridge_dir, restored, ["turn_old"], different)
        is None
    )
    assert read_bridge_state(bridge_dir) == restored

    # Compaction can drop the old ID even when it was known to the local bridge.
    history = ["turn_old", "turn_new"] if server_status == "idle" else ["turn_new"]
    new = codex_native_bridge.record_resumed_terminal(bridge_dir, restored, history, "completed")
    assert new is not None
    assert new.active_turn_revision == restored.active_turn_revision + 1 == 5
    assert new.last_terminal_turn_id == "turn_new"


def test_cold_restore_without_read_access_to_revision_floor(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_text = Path.read_text

    def read_without_floor(path: Path, *args, **kwargs) -> str:
        if path.name == codex_native_bridge._CLEARED_TURN_REVISION_FILE:
            raise PermissionError(errno.EACCES, "revision floor is unreadable")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_without_floor)
    clear_bridge_state(bridge_dir, session_id="conv_test")
    _seed_active_turn(bridge_dir, None)
    restored = read_bridge_state(bridge_dir)
    assert restored is not None and restored.active_turn_revision == 0


@pytest.mark.parametrize(
    ("sent_turn_id", "forwarder_events", "acknowledged_turn_id", "recorded", "active_after"),
    [
        (None, [], "turn_a", True, "turn_a"),
        (None, [("started", "turn_a")], "turn_a", True, "turn_a"),
        (None, [("started", "turn_native")], "turn_unstarted", False, "turn_native"),
        (None, [("started", "turn_a"), ("completed", "turn_a")], "turn_a", False, None),
        (
            None,
            [("started", "turn_native"), ("completed", "turn_native")],
            "turn_unstarted",
            False,
            None,
        ),
        ("turn_a", [], "turn_a", True, "turn_a"),
        ("turn_a", [("completed", "turn_a")], "turn_a", False, None),
        ("turn_a", [("completed", "turn_a"), ("started", "turn_b")], "turn_a", False, "turn_b"),
        (None, [("rewritten", "session_id")], "turn_a", False, None),
        (None, [("rewritten", "thread_id")], "turn_a", False, None),
        (None, [("rewritten", "socket_path")], "turn_a", False, None),
        pytest.param(
            None,
            [("rewritten", "codex_home")],
            "turn_a",
            False,
            None,
            id="home-only-rotation",
        ),
        pytest.param(
            "turn_a",
            [("rewritten", "codex_home")],
            "turn_a",
            True,
            "turn_a",
            id="already-recorded-home-rotation",
        ),
        pytest.param(
            "turn_a",
            [("published", "turn_a"), ("published", "turn_b"), ("published", "turn_a")],
            "turn_unstarted",
            False,
            "turn_a",
            id="full-state-publication-aba",
        ),
    ],
)
def test_acknowledged_turn_keeps_turn_changes_recorded_meanwhile(
    bridge_dir: Path,
    sent_turn_id: str | None,
    forwarder_events: list[tuple[str, str]],
    acknowledged_turn_id: str,
    recorded: bool,
    active_after: str | None,
) -> None:
    _seed_active_turn(bridge_dir, sent_turn_id)
    sent_state = read_bridge_state(bridge_dir)
    assert sent_state is not None
    for event, value in forwarder_events:
        if event == "started":
            update_active_turn_id(bridge_dir, value)
        elif event == "completed":
            assert clear_active_turn_id_if_matches(bridge_dir, value)
        elif event == "published":
            prior = read_bridge_state(bridge_dir)
            publication = replace(sent_state, active_turn_id=value)
            write_bridge_state(bridge_dir, publication)
            if publication == prior:
                assert read_bridge_state(bridge_dir) == prior
        else:
            # Launch, resume and rotation write fresh state with the revision reset.
            fresh_state = replace(sent_state, **{value: f"{getattr(sent_state, value)}-new"})
            write_bridge_state(bridge_dir, fresh_state)

    assert record_acknowledged_turn_id(bridge_dir, sent_state, acknowledged_turn_id) is recorded
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.active_turn_id == active_after


def test_clear_active_turn_id_if_matches_no_state_returns_true(bridge_dir: Path) -> None:
    """
    With no bridge state on disk, clearing reports cleared and runs ``on_cleared``.

    A missing state file means there is no turn to protect, so the helper
    returns True (nothing to ignore) and still fires the idle publish. A
    failure (returning False) would make the forwarder treat a normal
    terminal as stale and never post idle, hanging the spinner.
    """
    # bridge_dir exists (fixture) but no state.json was written.
    calls: list[str] = []
    assert (
        clear_active_turn_id_if_matches(
            bridge_dir, "turn_1", on_cleared=lambda: calls.append("cleared")
        )
        is True
    )
    assert calls == ["cleared"]


def test_active_turn_compare_and_clear_is_atomic_with_concurrent_update(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clearing turn A cannot overwrite a concurrent turn-B state update."""
    _seed_active_turn(bridge_dir, "turn_a")
    original_write = codex_native_bridge._write_bridge_state_unlocked
    clear_write_entered = threading.Event()
    release_clear_write = threading.Event()
    update_finished = threading.Event()
    clear_result: list[bool] = []

    def blocking_write(path: Path, state: CodexNativeBridgeState) -> None:
        """Hold turn A's clear after its read while it owns the state lock."""
        if state.active_turn_id is None:
            clear_write_entered.set()
            assert release_clear_write.wait(timeout=5.0)
        original_write(path, state)

    monkeypatch.setattr(codex_native_bridge, "_write_bridge_state_unlocked", blocking_write)

    def clear_turn_a() -> None:
        """Clear turn A through the compare-and-swap helper."""
        clear_result.append(clear_active_turn_id_if_matches(bridge_dir, "turn_a"))

    def publish_turn_b() -> None:
        """Publish the newer turn B and signal when its locked update lands."""
        update_active_turn_id(bridge_dir, "turn_b")
        update_finished.set()

    clear_thread = threading.Thread(target=clear_turn_a)
    update_thread = threading.Thread(target=publish_turn_b)
    clear_thread.start()
    assert clear_write_entered.wait(timeout=5.0)
    update_thread.start()
    try:
        assert not update_finished.wait(timeout=0.1), (
            "turn B wrote while turn A's compare-and-clear still held the state lock"
        )
    finally:
        release_clear_write.set()
        clear_thread.join(timeout=5.0)
        update_thread.join(timeout=5.0)

    assert not clear_thread.is_alive()
    assert not update_thread.is_alive()
    assert clear_result == [True]
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.active_turn_id == "turn_b"


def test_clear_active_turn_id_on_cleared_runs_only_when_turn_is_cleared(
    bridge_dir: Path,
) -> None:
    """``on_cleared`` fires for a real clear and is skipped for a preserved turn.

    The stale-interrupt reconciler publishes idle through ``on_cleared``, so it
    must run only when the matching turn is actually cleared. A superseded turn
    left intact must never trigger that idle.

    :param bridge_dir: Isolated bridge directory fixture.
    :returns: None.
    """
    _seed_active_turn(bridge_dir, "turn_b")
    calls: list[str] = []

    # A stale terminal for the old id finds the newer turn, so it is refused and
    # the idle publish does not run.
    assert (
        clear_active_turn_id_if_matches(
            bridge_dir, "turn_a", on_cleared=lambda: calls.append("preserved")
        )
        is False
    )
    assert calls == []

    # The matching terminal clears the turn and runs the idle publish once.
    assert (
        clear_active_turn_id_if_matches(
            bridge_dir, "turn_b", on_cleared=lambda: calls.append("cleared")
        )
        is True
    )
    assert calls == ["cleared"]


def test_clear_active_turn_id_logs_on_cleared_error_without_propagating(
    bridge_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising ``on_cleared`` is logged, not propagated, after the clear lands.

    The clear is already written when the callback runs, so a retry could not
    re-run it; the reconciler keeps the cleared turn and returns success rather
    than surface the callback's failure.

    :param bridge_dir: Isolated bridge directory fixture.
    :param caplog: Captures the swallowed-callback warning.
    :returns: None.
    """
    _seed_active_turn(bridge_dir, "turn_a")

    def boom() -> None:
        raise RuntimeError("idle publish failed")

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.codex_native.bridge"):
        cleared = clear_active_turn_id_if_matches(bridge_dir, "turn_a", on_cleared=boom)

    assert cleared is True
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.active_turn_id is None
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "cleared-turn callback raised" in r.getMessage()
    ]
    assert warnings


def test_clear_active_turn_id_publishes_idle_before_a_newer_turn_can_land(
    bridge_dir: Path,
) -> None:
    """The idle publish holds the state lock, so a newer turn cannot slip in first.

    A separate harness process can record a ``turn/started`` right after the old
    turn clears. Because ``on_cleared`` runs under the state lock, that update is
    serialized after the idle publish and can never be masked by it.

    :param bridge_dir: Isolated bridge directory fixture.
    :returns: None.
    """
    _seed_active_turn(bridge_dir, "turn_a")
    observed_during_publish: list[str | None] = []
    callback_failures: list[str] = []
    update_attempting = threading.Event()
    update_finished = threading.Event()

    def record_newer_turn() -> None:
        """Record turn B the way a concurrent forwarder process would."""
        update_attempting.set()
        update_active_turn_id(bridge_dir, "turn_b")
        update_finished.set()

    update_thread = threading.Thread(target=record_newer_turn)

    def publish_idle() -> None:
        """Stand in for the runner's idle publish, still under the state lock."""
        state = read_bridge_state(bridge_dir)
        observed_during_publish.append(state.active_turn_id if state is not None else None)
        update_thread.start()
        # Record failures instead of asserting: the production clear wraps this
        # callback in a broad ``except`` that would otherwise swallow them.
        if not update_attempting.wait(timeout=5.0):
            callback_failures.append("competing thread never attempted its update")
        elif update_finished.wait(timeout=0.1):
            callback_failures.append(
                "turn B landed while the idle publish still held the state lock"
            )

    cleared = clear_active_turn_id_if_matches(bridge_dir, "turn_a", on_cleared=publish_idle)
    update_thread.join(timeout=5.0)

    assert callback_failures == []
    assert cleared is True
    # The clear applied before the publish observed it, and B was blocked until
    # the lock released, so the publish could not overwrite a live newer turn.
    assert observed_during_publish == [None]
    assert update_finished.is_set()
    state = read_bridge_state(bridge_dir)
    assert state is not None
    assert state.active_turn_id == "turn_b"


def test_bridge_startup_error_round_trips_and_is_cleared(bridge_dir: Path) -> None:
    """
    The startup-error breadcrumb round-trips, and ``clear_bridge_state``
    drops it before each launch so stale failures don't linger (issue #59).
    """
    assert read_bridge_startup_error(bridge_dir) is None

    write_bridge_startup_error(bridge_dir, "thread never started (TimeoutError)")
    assert read_bridge_startup_error(bridge_dir) == "thread never started (TimeoutError)"

    clear_bridge_state(bridge_dir)
    assert read_bridge_startup_error(bridge_dir) is None


def test_bridge_startup_failure_round_trips_structured_fields(bridge_dir: Path) -> None:
    """
    A pending-startup record carries its code, title and remediation, and a
    message-only record (older runners) reads back with those fields unset.
    """
    write_bridge_startup_error(
        bridge_dir,
        "Codex is waiting for a sign-in in this session's terminal.",
        code="databricks_sign_in_pending",
        title="Codex can't start until you sign in to Databricks",
        remediation="Open https://signin.example.com/device and enter code HQ7M-2KPD.",
    )
    failure = read_bridge_startup_failure(bridge_dir)
    assert failure is not None
    assert failure.code == "databricks_sign_in_pending"
    assert failure.title == "Codex can't start until you sign in to Databricks"
    assert failure.remediation is not None
    assert "HQ7M-2KPD" in failure.remediation
    assert read_bridge_startup_error(bridge_dir) == failure.message

    write_bridge_startup_error(bridge_dir, "thread never started (TimeoutError)")
    plain = read_bridge_startup_failure(bridge_dir)
    assert plain is not None
    assert plain.message == "thread never started (TimeoutError)"
    assert (plain.code, plain.title, plain.remediation) == (None, None, None)


def test_record_app_server_stopped_leaves_a_coded_record_until_the_next_launch(
    bridge_dir: Path,
) -> None:
    """The stop is recorded with its code and cleared, like any launch failure, on relaunch."""
    record_app_server_stopped(bridge_dir)

    assert read_bridge_startup_failure(bridge_dir) == CODEX_APP_SERVER_STOPPED
    assert CODEX_APP_SERVER_STOPPED.code == "codex_app_server_stopped"

    clear_bridge_state(bridge_dir)
    assert read_bridge_startup_failure(bridge_dir) is None


def test_record_app_server_stopped_keeps_a_more_specific_cause(bridge_dir: Path) -> None:
    """A launch failure already on record explains more than a bare "stopped"."""
    write_bridge_startup_error(bridge_dir, "Codex stopped before it could start.", code="other")

    record_app_server_stopped(bridge_dir)

    failure = read_bridge_startup_failure(bridge_dir)
    assert failure is not None
    assert (failure.message, failure.code) == ("Codex stopped before it could start.", "other")


def test_record_app_server_stopped_does_not_recreate_a_removed_bridge(tmp_path: Path) -> None:
    """A session whose bridge was already deleted does not get a directory back."""
    gone = tmp_path / "deleted-bridge"

    record_app_server_stopped(gone)

    assert not gone.exists()


def test_bridge_startup_timeout_round_trips_and_is_cleared(bridge_dir: Path) -> None:
    """The configured-command marker is bounded and cleared before a new launch."""
    assert read_bridge_startup_timeout(bridge_dir) is None

    write_bridge_startup_timeout(bridge_dir, 120.0)
    assert read_bridge_startup_timeout(bridge_dir) == 120.0

    clear_bridge_state(bridge_dir)
    assert read_bridge_startup_timeout(bridge_dir) is None


@pytest.mark.parametrize("timeout", [0.0, -1.0, 180.1, float("inf"), float("nan")])
def test_bridge_startup_timeout_rejects_unbounded_values(
    bridge_dir: Path,
    timeout: float,
) -> None:
    """Invalid marker values cannot weaken the executor's bounded wait."""
    with pytest.raises(ValueError, match="finite, positive"):
        write_bridge_startup_timeout(bridge_dir, timeout)


@pytest.mark.parametrize("value", [True, "120", 180.1, 10**1000, None])
def test_bridge_startup_timeout_ignores_malformed_file_values(
    bridge_dir: Path,
    value: object,
) -> None:
    """Executor-visible marker parsing fails closed to the legacy wait."""
    bridge_dir.mkdir(parents=True, exist_ok=True)
    (bridge_dir / "startup_timeout.json").write_text(
        json.dumps({"timeout_seconds": value}),
        encoding="utf-8",
    )

    assert read_bridge_startup_timeout(bridge_dir) is None


def test_bridge_startup_timeout_ignores_invalid_utf8(bridge_dir: Path) -> None:
    """A marker that is not UTF-8 fails closed to the legacy wait."""
    bridge_dir.mkdir(parents=True, exist_ok=True)
    (bridge_dir / "startup_timeout.json").write_bytes(b"\xff")

    assert read_bridge_startup_timeout(bridge_dir) is None


def test_bridge_startup_timeout_ignores_overlong_integer(bridge_dir: Path) -> None:
    """A marker larger than the payload cap fails closed."""
    bridge_dir.mkdir(parents=True, exist_ok=True)
    (bridge_dir / "startup_timeout.json").write_text(
        '{"timeout_seconds": ' + "1" * 5000 + "}",
        encoding="utf-8",
    )

    assert read_bridge_startup_timeout(bridge_dir) is None


def test_bridge_startup_timeout_ignores_deeply_nested_json(bridge_dir: Path) -> None:
    """A recursively nested marker cannot escape the fail-closed boundary."""
    bridge_dir.mkdir(parents=True, exist_ok=True)
    (bridge_dir / "startup_timeout.json").write_text(
        "[" * 10_000 + "0" + "]" * 10_000,
        encoding="utf-8",
    )

    assert read_bridge_startup_timeout(bridge_dir) is None


def test_mcp_startup_updates_round_trip(bridge_dir: Path) -> None:
    """
    Per-server MCP startup updates accumulate and read back (issue #2058).

    The executor's first-turn gate and the runner's Stop handler both key
    off this map; the ``pending``/``waiting`` views must name exactly the
    servers whose latest status is ``starting``.
    """
    assert read_mcp_startup(bridge_dir) == {}
    assert pending_mcp_servers({}) == []
    assert mcp_startup_waiting_detail({}) is None

    update_mcp_server_startup(bridge_dir, "safe", "starting")
    update_mcp_server_startup(bridge_dir, "storage-console", "starting")
    servers = update_mcp_server_startup(bridge_dir, "safe", "failed", error="handshake failed")

    assert servers == read_mcp_startup(bridge_dir)
    assert read_mcp_startup(bridge_dir) == {
        "safe": {"status": "failed", "error": "handshake failed"},
        "storage-console": {"status": "starting", "error": None},
    }
    # Only still-starting servers are pending; the failed one settled.
    assert pending_mcp_servers(read_mcp_startup(bridge_dir)) == ["storage-console"]
    assert (
        mcp_startup_waiting_detail(read_mcp_startup(bridge_dir))
        == "MCP startup still waiting on storage-console"
    )


def test_cancel_pending_mcp_startup_flips_only_starting(bridge_dir: Path) -> None:
    """
    Stop's local cancel flips ``starting`` servers to ``cancelled`` only.

    Settled servers (ready/failed) must keep their state — rewriting them
    would misreport what actually happened; a second cancel is a no-op so
    a repeated Stop doesn't claim it cancelled anything.
    """
    update_mcp_server_startup(bridge_dir, "safe", "ready")
    update_mcp_server_startup(bridge_dir, "testman", "failed", error="boom")
    update_mcp_server_startup(bridge_dir, "storage-console", "starting")

    assert cancel_pending_mcp_startup(bridge_dir) == ["storage-console"]
    assert read_mcp_startup(bridge_dir) == {
        "safe": {"status": "ready", "error": None},
        "testman": {"status": "failed", "error": "boom"},
        "storage-console": {"status": "cancelled", "error": None},
    }
    # Nothing pending anymore → repeat cancel reports nothing flipped.
    assert cancel_pending_mcp_startup(bridge_dir) == []


def test_settle_pending_mcp_startup_drops_only_starting(bridge_dir: Path) -> None:
    """
    Settling drops unresolved ``starting`` entries and keeps terminal ones.

    Codex never delivers per-server outcomes to Omnigent's observer
    connection, so at settle the unresolved entries are removed rather
    than guessed; a locally-cancelled server must survive so the web band
    can keep saying it was cancelled. A second settle is a no-op.
    """
    update_mcp_server_startup(bridge_dir, "safe", "starting")
    update_mcp_server_startup(bridge_dir, "storage-console", "cancelled")

    servers, changed = settle_pending_mcp_startup(bridge_dir)

    assert changed is True
    assert servers == {"storage-console": {"status": "cancelled", "error": None}}
    assert read_mcp_startup(bridge_dir) == servers
    # Fully settled → nothing to drop, nothing rewritten.
    assert settle_pending_mcp_startup(bridge_dir) == (servers, False)


def test_fail_pending_mcp_startup_marks_only_starting(bridge_dir: Path) -> None:
    """
    Failing the round records the reason on ``starting`` entries only.

    Ready and cancelled servers keep their outcome; once nothing is
    ``starting`` the band has nothing to spin on, so a second call is a no-op.
    """
    update_mcp_server_startup(bridge_dir, "safe", "starting")
    update_mcp_server_startup(bridge_dir, "omnigent", "ready")
    update_mcp_server_startup(bridge_dir, "storage-console", "cancelled")

    servers, changed = fail_pending_mcp_startup(bridge_dir, "app-server stopped")

    assert changed is True
    assert servers == {
        "safe": {"status": "failed", "error": "app-server stopped"},
        "omnigent": {"status": "ready", "error": None},
        "storage-console": {"status": "cancelled", "error": None},
    }
    assert read_mcp_startup(bridge_dir) == servers
    assert fail_pending_mcp_startup(bridge_dir, "app-server stopped") == (servers, False)


def test_read_mcp_startup_ignores_malformed_entries(bridge_dir: Path) -> None:
    """
    Malformed or unknown-status entries are dropped on read.

    A corrupt file must degrade to "no state" rather than crash the
    executor gate or feed a bogus status into the web UI.
    """
    (bridge_dir / "mcp_startup.json").write_text("not json")
    assert read_mcp_startup(bridge_dir) == {}

    (bridge_dir / "mcp_startup.json").write_text(
        '{"servers": {"ok": {"status": "ready"}, "bad": {"status": "exploded"},'
        ' "": {"status": "ready"}}}'
    )
    assert read_mcp_startup(bridge_dir) == {"ok": {"status": "ready", "error": None}}


def test_clear_bridge_state_removes_mcp_startup(bridge_dir: Path) -> None:
    """
    ``clear_bridge_state`` drops the MCP startup map with the other
    runtime state, so a relaunch never gates its first turn on a prior
    app-server's startup round.
    """
    update_mcp_server_startup(bridge_dir, "safe", "starting")

    clear_bridge_state(bridge_dir)

    assert read_mcp_startup(bridge_dir) == {}


@pytest.mark.parametrize(
    ("patched_owner", "patched_name"),
    [(Path, "open"), (codex_native_bridge.tempfile, "mkstemp")],
    ids=["read-fails", "write-fails"],
)
def test_child_usage_baseline_storage_failure_keeps_recorded_baselines(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    patched_owner: object,
    patched_name: str,
) -> None:
    """
    A failed read or write while recording one child keeps the others' baselines
    and is logged, so a restarted forwarder still subtracts their inherited usage.
    """
    record_child_usage_baseline(bridge_dir, "thread_forked", (5000, 4000, 100))
    record_child_usage_baseline(bridge_dir, "thread_fresh", (0, 0, 0))

    def storage_error(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EIO, "Input/output error")

    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.WARNING, logger="omnigent.harnesses.codex_native.bridge"),
    ):
        patch.setattr(patched_owner, patched_name, storage_error)
        record_child_usage_baseline(bridge_dir, "thread_new", (300, 0, 30))

    assert read_child_usage_baselines(bridge_dir) == {
        "thread_forked": (5000, 4000, 100),
        "thread_fresh": (0, 0, 0),
    }
    assert any(
        "Could not record inherited Codex child usage" in record.getMessage()
        for record in caplog.records
    )


# ── owner-pid marker + orphan prune (bridge-dir reaping) ────────────────────


def test_prepare_bridge_dir_writes_owner_pid_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_bridge_dir records the creating pid so the periodic sweep can
    prune the dir only when its owner is provably dead."""
    import os

    from omnigent.harnesses.codex_native.bridge import prepare_bridge_dir

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", tmp_path / "codex-native"
    )

    bridge_dir = prepare_bridge_dir("bridge_owner")

    assert (bridge_dir / "owner.pid").read_text(encoding="utf-8").strip() == str(os.getpid())


def test_prune_orphaned_bridge_dirs_retains_recent_dead_owner_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recent dead-owner bridges remain fully intact during the grace period."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)

    dead_dir = root / "deadowner"
    dead_dir.mkdir()
    owner_marker = dead_dir / "owner.pid"
    owner_marker.write_text("999999", encoding="utf-8")
    rollout = (
        dead_dir
        / "codex-home"
        / "sessions"
        / "2026"
        / "09"
        / "09"
        / "rollout-2026-09-09T00-00-00-thread.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    bridge_config = dead_dir / "bridge.json"
    bridge_config.write_text("secret", encoding="utf-8")
    policy_config = dead_dir / "policy_hook.json"
    policy_config.write_text("secret", encoding="utf-8")
    ephemeral_dir = dead_dir / "mcp-runtime"
    ephemeral_dir.mkdir()
    runtime_token = ephemeral_dir / "token"
    runtime_token.write_text("secret", encoding="utf-8")
    os.utime(owner_marker, (now - 60, now - 60))

    def _unexpected_walk(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("recent owner activity should skip rollout scanning")

    monkeypatch.setattr(codex_native_bridge.os, "walk", _unexpected_walk)

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 0
    assert owner_marker.read_text(encoding="utf-8") == "999999"
    assert rollout.read_text(encoding="utf-8") == '{"type":"session_meta"}\n'
    assert bridge_config.read_text(encoding="utf-8") == "secret"
    assert policy_config.read_text(encoding="utf-8") == "secret"
    assert runtime_token.read_text(encoding="utf-8") == "secret"


def test_prune_orphaned_bridge_dirs_removes_expired_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead-owner bridge inactive for 7 days is removed wholesale."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)

    dead_dir = root / "deadowner"
    rollout = (
        dead_dir
        / "codex-home"
        / "sessions"
        / "2026"
        / "09"
        / "09"
        / "rollout-2026-09-09T00-00-00-thread.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    unrelated_jsonl = rollout.parent / "metadata.jsonl"
    unrelated_jsonl.write_text('{"recent":true}\n', encoding="utf-8")
    owner_marker = dead_dir / "owner.pid"
    owner_marker.write_text("999999", encoding="utf-8")
    (dead_dir / "bridge.json").write_text("secret", encoding="utf-8")
    expired_at = now - codex_native_bridge._ORPHAN_RETENTION_SECONDS
    for activity_path in (owner_marker, rollout):
        os.utime(activity_path, (expired_at, expired_at))
    os.utime(unrelated_jsonl, (now - 60, now - 60))

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 1
    assert not dead_dir.exists()


def test_prune_orphaned_bridge_dirs_uses_latest_rollout_activity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recent rollout keeps a bridge whose launch and owner marker are old."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)

    dead_dir = root / "deadowner"
    rollout = (
        dead_dir
        / "codex-home"
        / "sessions"
        / "2026"
        / "09"
        / "09"
        / "rollout-2026-09-09T00-00-00-thread.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    owner_marker = dead_dir / "owner.pid"
    owner_marker.write_text("999999", encoding="utf-8")
    expired_at = now - codex_native_bridge._ORPHAN_RETENTION_SECONDS - 1
    os.utime(owner_marker, (expired_at, expired_at))
    os.utime(rollout, (now - 60, now - 60))

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 0
    assert dead_dir.exists()
    assert rollout.exists()


def test_prune_orphaned_bridge_dirs_retains_bridge_when_rollout_scan_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An incomplete rollout scan fails closed instead of deleting the bridge."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)

    dead_dir = root / "deadowner"
    sessions_dir = dead_dir / "codex-home" / "sessions"
    sessions_dir.mkdir(parents=True)
    owner_marker = dead_dir / "owner.pid"
    owner_marker.write_text("999999", encoding="utf-8")
    expired_at = now - codex_native_bridge._ORPHAN_RETENTION_SECONDS - 1
    os.utime(owner_marker, (expired_at, expired_at))

    def _failed_walk(
        _root: Path,
        *,
        onerror: object,
    ) -> list[tuple[str, list[str], list[str]]]:
        assert callable(onerror)
        onerror(PermissionError("rollout directory unreadable"))
        return []

    monkeypatch.setattr(codex_native_bridge.os, "walk", _failed_walk)

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 0
    assert dead_dir.exists()


def test_prune_orphaned_bridge_dirs_keeps_live_and_unmarked_bridges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live-owner and unmarked bridges remain even when old."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda pid: pid == os.getpid())
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)
    expired_at = now - codex_native_bridge._ORPHAN_RETENTION_SECONDS - 1

    dead_dir = root / "deadowner"
    dead_dir.mkdir()
    dead_marker = dead_dir / "owner.pid"
    dead_marker.write_text("999999", encoding="utf-8")
    os.utime(dead_marker, (expired_at, expired_at))

    live_dir = root / "liveowner"
    live_dir.mkdir()
    live_marker = live_dir / "owner.pid"
    live_marker.write_text(str(os.getpid()), encoding="utf-8")
    os.utime(live_marker, (expired_at, expired_at))

    unmarked_dir = root / "unmarked"
    unmarked_dir.mkdir()

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 1
    assert not dead_dir.exists()
    assert live_dir.exists()
    assert unmarked_dir.exists()


@pytest.mark.parametrize(
    ("activity_age_days", "expire_history", "expect_pruned", "expect_trimmed"),
    [
        (8, True, 0, True),
        (6, True, 0, False),
        (71, True, 1, True),
        (71, False, 0, True),
    ],
)
def test_prune_orphaned_bridge_dirs_trims_caches_before_whole_dir_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    activity_age_days: int,
    expire_history: bool,
    expect_pruned: int,
    expect_trimmed: bool,
) -> None:
    """Caches are trimmed at 7 days; the whole bridge is kept until 70 days."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)

    outside = tmp_path / "outside"
    plugin_target = outside / "plugin-cache"
    plugin_target.mkdir(parents=True)
    (plugin_target / "plugin.txt").write_text("plugin", encoding="utf-8")
    auth_target = outside / "auth.json"
    auth_target.write_text("auth", encoding="utf-8")

    dead_dir = root / "deadowner"
    codex_home = dead_dir / "codex-home"
    rollout = (
        codex_home / "sessions" / "2026" / "09" / "09" / "rollout-2026-09-09T00-00-00-thread.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    owner_marker = dead_dir / "owner.pid"
    owner_marker.write_text("999999", encoding="utf-8")
    state = dead_dir / "state.json"
    state.write_text('{"session_id":"conv_dead"}\n', encoding="utf-8")
    policy = dead_dir / "policy_hook.json"
    policy.write_text('{"ap_server_url":"http://127.0.0.1:8787"}\n', encoding="utf-8")
    config = codex_home / "config.toml"
    config.write_text('model = "gpt-5.4"\n', encoding="utf-8")
    kept_files = (
        codex_home / "state_5.sqlite",
        codex_home / "thread_history_1.sqlite",
        codex_home / "session_index.jsonl",
    )
    for kept_file in kept_files:
        kept_file.write_text("kept", encoding="utf-8")
    trimmed_files = (
        codex_home / "models_cache.json",
        codex_home / "logs_2.sqlite",
        codex_home / "logs_2.sqlite-wal",
    )
    for trimmed_file in trimmed_files:
        trimmed_file.write_text("cache", encoding="utf-8")
    cache_dir = codex_home / "cache"
    cache_dir.mkdir()
    (cache_dir / "x.json").write_text("cache", encoding="utf-8")
    skills_dir = codex_home / "skills" / ".system"
    skills_dir.mkdir(parents=True)
    (skills_dir / "s.md").write_text("skill", encoding="utf-8")
    plugins_dir = codex_home / "plugins"
    plugins_dir.mkdir()
    (plugins_dir / "cache").symlink_to(plugin_target, target_is_directory=True)
    auth_link = codex_home / "auth.json"
    auth_link.symlink_to(auth_target)

    aged_at = now - activity_age_days * 24 * 60 * 60
    os.utime(owner_marker, (aged_at, aged_at))
    os.utime(rollout, (aged_at, aged_at))

    prune = (
        codex_native_bridge.prune_orphaned_bridge_dirs
        if expire_history
        else codex_native_bridge.prune_orphaned_bridge_runtime_files
    )
    assert prune() == expect_pruned

    if expect_pruned:
        assert not dead_dir.exists()
    else:
        assert dead_dir.exists()
        assert owner_marker.read_text(encoding="utf-8") == "999999"
        assert state.read_text(encoding="utf-8") == '{"session_id":"conv_dead"}\n'
        assert policy.exists()
        assert rollout.read_text(encoding="utf-8") == '{"type":"session_meta"}\n'
        assert config.exists()
        for kept_file in kept_files:
            assert kept_file.exists()
        assert auth_link.is_symlink()
        assert auth_target.read_text(encoding="utf-8") == "auth"
        for trimmed_file in trimmed_files:
            assert trimmed_file.exists() != expect_trimmed
        assert cache_dir.exists() != expect_trimmed
        assert (skills_dir / "s.md").exists() != expect_trimmed
        assert plugins_dir.exists() != expect_trimmed
        assert prune() == 0
        assert dead_dir.exists()

    assert (plugin_target / "plugin.txt").read_text(encoding="utf-8") == "plugin"
    assert auth_target.read_text(encoding="utf-8") == "auth"


_RETENTION_NOW = 2_000_000_000.0
_DAY = 24 * 60 * 60
_IDLE_SINCE = _RETENTION_NOW - 30 * _DAY


def _archived(
    at: float, *, child: bool = True, parent: str = "sess-parent"
) -> codex_native_bridge.SessionRetentionState:
    return codex_native_bridge.SessionRetentionState(
        "archived", archived_at=int(at), child=child, parent=parent if child else None
    )


_CHILD_14D = _archived(_RETENTION_NOW - 14 * _DAY)
_UNREACHABLE = codex_native_bridge.SessionRetentionState("unknown", stop=True)


@pytest.fixture
def retention_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A trusted ``<data dir>/codex-native`` root where pid 4242 is the only live process."""
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(tmp_path))
    root = tmp_path / "codex-native"
    root.mkdir()
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda pid: pid == 4242)
    return root


def _make_session_bridge(
    root: Path,
    name: str,
    *,
    session_id: str | None,
    owner: str | None = "999999",
    active_at: float = _IDLE_SINCE,
) -> Path:
    """Create a bridge dir owned by *session_id*, every entry last modified at *active_at*."""
    bridge_dir = root / name
    rollout = bridge_dir / "codex-home" / "sessions" / "rollout-2026-11-01T00-00-00-t.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    if owner is not None:
        (bridge_dir / "owner.pid").write_text(owner, encoding="utf-8")
    if session_id is not None:
        (bridge_dir / "state.json").write_text(
            json.dumps({"session_id": session_id}), encoding="utf-8"
        )
    for directory, subdirs, filenames in os.walk(bridge_dir, topdown=False):
        for name_ in (*filenames, *subdirs):
            os.utime(Path(directory) / name_, (active_at, active_at))
    os.utime(bridge_dir, (active_at, active_at))
    return bridge_dir


@pytest.mark.parametrize(
    ("listed", "answers", "owner", "active_at", "removed"),
    [
        (_CHILD_14D, (_CHILD_14D, _CHILD_14D), "999999", _IDLE_SINCE, True),
        (_archived(_RETENTION_NOW - 14 * _DAY + 60), (), "999999", _IDLE_SINCE, False),
        (_archived(_RETENTION_NOW - 30 * _DAY, child=False), (), "999999", _IDLE_SINCE, False),
        (None, (), "999999", _IDLE_SINCE, False),
        (
            _CHILD_14D,
            (codex_native_bridge.SessionRetentionState("active"),),
            "999999",
            _IDLE_SINCE,
            False,
        ),
        (
            _CHILD_14D,
            (codex_native_bridge.SessionRetentionState("not_found"),),
            "999999",
            _IDLE_SINCE,
            False,
        ),
        (
            _CHILD_14D,
            (_archived(_RETENTION_NOW - 14 * _DAY, child=False),),
            "999999",
            _IDLE_SINCE,
            False,
        ),
        (_CHILD_14D, (_UNREACHABLE,), "999999", _IDLE_SINCE, False),
        (
            _CHILD_14D,
            (_CHILD_14D, codex_native_bridge.SessionRetentionState("active")),
            "999999",
            _IDLE_SINCE,
            False,
        ),
        (
            _CHILD_14D,
            (_CHILD_14D, _archived(_RETENTION_NOW - 14 * _DAY, parent="sess-other")),
            "999999",
            _IDLE_SINCE,
            False,
        ),
        (_CHILD_14D, (_CHILD_14D, _UNREACHABLE), "999999", _IDLE_SINCE, False),
        (_CHILD_14D, (), "999999", _RETENTION_NOW - 13 * _DAY, False),
        (_CHILD_14D, (_CHILD_14D, _CHILD_14D), "not-a-pid", _IDLE_SINCE, True),
        (_CHILD_14D, (_CHILD_14D, _CHILD_14D), None, _IDLE_SINCE, True),
        (_CHILD_14D, (), "4242", _IDLE_SINCE, False),
    ],
    ids=[
        "child-archived-14d",
        "child-archived-under-14d",
        "main-archived-30d",
        "unlisted",
        "recheck-unarchived",
        "recheck-not-found",
        "recheck-role-changed",
        "recheck-unreachable",
        "final-unarchived",
        "final-other-parent",
        "final-unreachable",
        "recent-local-activity",
        "unreadable-owner-idle",
        "missing-owner-idle",
        "live-owner",
    ],
)
def test_session_retention_removes_only_idle_children_archived_14_days(
    retention_root: Path,
    caplog: pytest.LogCaptureFixture,
    listed: codex_native_bridge.SessionRetentionState | None,
    answers: tuple[codex_native_bridge.SessionRetentionState, ...],
    owner: str | None,
    active_at: float,
    removed: bool,
) -> None:
    bridge_dir = _make_session_bridge(
        retention_root, "b" * 32, session_id="sess-1", owner=owner, active_at=active_at
    )
    pending = iter(answers)
    rechecked: list[str] = []

    def _confirm(session_id: str) -> codex_native_bridge.SessionRetentionState:
        rechecked.append(session_id)
        return next(pending)

    with caplog.at_level(logging.INFO, logger=codex_native_bridge.__name__):
        counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
            lambda _session_id: listed, _confirm, now=_RETENTION_NOW
        )

    # A removal reads the session twice: once to authorize, once inside the lock.
    assert rechecked == ["sess-1"] * len(answers)
    assert bridge_dir.exists() is not removed
    assert counts["removed"] == int(removed)
    if removed:
        assert "for session sess-1:" in caplog.text
        assert f"{counts['removable_bytes']} bytes" in caplog.text
        assert counts["removable_bytes"] > 0


@pytest.mark.parametrize(
    "case",
    [
        "no-session",
        "foreign-name",
        "state-symlink",
        "state-dir",
        pytest.param("state-fifo", marks=pytest.mark.posix_only),
    ],
)
def test_session_retention_keeps_dirs_it_cannot_attribute(retention_root: Path, case: str) -> None:
    lender = _make_session_bridge(retention_root, "a" * 32, session_id=None, owner="4242")
    (lender / "state.json").write_text(json.dumps({"session_id": "sess-1"}), encoding="utf-8")
    name = "not-a-bridge-digest" if case == "foreign-name" else "c" * 32
    bridge_dir = _make_session_bridge(
        retention_root, name, session_id=None if case != "foreign-name" else "sess-1"
    )
    if case == "state-symlink":
        # An ownership file borrowed from another bridge does not count.
        (bridge_dir / "state.json").symlink_to(lender / "state.json")
    elif case == "state-dir":
        (bridge_dir / "state.json").mkdir()
    elif case == "state-fifo":
        # A FIFO with no writer must not block the read.
        os.mkfifo(bridge_dir / "state.json")
    rechecked: list[str] = []

    def _confirm(session_id: str) -> codex_native_bridge.SessionRetentionState:
        rechecked.append(session_id)
        return _CHILD_14D

    counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
        lambda _session_id: _CHILD_14D, _confirm, now=_RETENTION_NOW
    )

    assert bridge_dir.exists()
    assert counts["removed"] == 0
    assert rechecked == []


@pytest.mark.parametrize("case", ["root-symlink", "root-outside-data-dir"])
def test_session_retention_refuses_an_untrusted_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    data = tmp_path / "data"
    elsewhere = tmp_path / "restored" / "codex-native"
    elsewhere.mkdir(parents=True)
    data.mkdir()
    if case == "root-symlink":
        monkeypatch.setenv(DATA_DIR_ENV_VAR, str(data))
        root = data / "codex-native"
        root.symlink_to(elsewhere, target_is_directory=True)
    else:
        monkeypatch.setenv(DATA_DIR_ENV_VAR, str(data))
        root = elsewhere
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)
    bridge_dir = _make_session_bridge(elsewhere, "d" * 32, session_id="sess-1")
    asked: list[str] = []

    def _listed(session_id: str) -> codex_native_bridge.SessionRetentionState:
        asked.append(session_id)
        return _CHILD_14D

    counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
        _listed, lambda _session_id: _CHILD_14D, now=_RETENTION_NOW
    )

    assert counts["refused"] == 1
    assert asked == []
    assert bridge_dir.exists()


def test_session_retention_stops_when_the_root_is_replaced(
    retention_root: Path, tmp_path: Path
) -> None:
    _make_session_bridge(retention_root, "e" * 32, session_id="sess-1")
    moved = tmp_path / "moved"

    def _confirm(_session_id: str) -> codex_native_bridge.SessionRetentionState:
        # The root is swapped for another directory holding the same name.
        retention_root.rename(moved)
        _make_session_bridge(retention_root.parent / "codex-native", "e" * 32, session_id="other")
        return _CHILD_14D

    counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
        lambda _session_id: _CHILD_14D, _confirm, now=_RETENTION_NOW
    )

    assert counts["refused"] == 1
    assert counts["removed"] == 0
    assert (moved / ("e" * 32)).exists()
    assert (retention_root / ("e" * 32)).exists()


def test_session_retention_dry_run_writes_nothing_and_stops_on_unreachable_server(
    retention_root: Path,
) -> None:
    first = _make_session_bridge(retention_root, "d" * 32, session_id="sess-first")
    second = _make_session_bridge(retention_root, "e" * 32, session_id="sess-unreachable")
    later = _make_session_bridge(retention_root, "f" * 32, session_id="sess-later")
    answers = {
        "sess-first": _CHILD_14D,
        "sess-unreachable": codex_native_bridge.SessionRetentionState("unknown", stop=True),
    }
    rechecked: list[str] = []

    def _confirm(session_id: str) -> codex_native_bridge.SessionRetentionState:
        rechecked.append(session_id)
        return answers[session_id]

    counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
        lambda _session_id: _CHILD_14D, _confirm, now=_RETENTION_NOW, remove=False
    )

    assert rechecked == ["sess-first", "sess-unreachable"]
    assert counts["removable"] == 1
    assert counts["removable_bytes"] > 0
    assert counts["removed"] == 0
    assert counts["stopped"] == 1
    assert all(path.exists() for path in (first, second, later))
    # A dry run takes no cleanup lock, so it creates no lock files.
    assert sorted(path.name for path in retention_root.iterdir()) == ["d" * 32, "e" * 32, "f" * 32]


def test_session_retention_stops_before_a_delete_once_asked(retention_root: Path) -> None:
    bridge_dir = _make_session_bridge(retention_root, "a2" * 16, session_id="sess-1")
    rechecked: list[str] = []

    def _confirm(session_id: str) -> codex_native_bridge.SessionRetentionState:
        # The stop arrives during the final read inside the lock.
        rechecked.append(session_id)
        return _CHILD_14D

    counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
        lambda _session_id: _CHILD_14D,
        _confirm,
        now=_RETENTION_NOW,
        should_stop=lambda: len(rechecked) >= 2,
    )

    assert rechecked == ["sess-1", "sess-1"]
    assert bridge_dir.exists()
    assert counts["interrupted"] == 1
    assert counts["removed"] == 0


@pytest.mark.parametrize(("walk", "reads"), [("_newest_mtime", 0), ("_bridge_dir_bytes", 1)])
def test_session_retention_starts_no_read_after_a_stop_during_a_walk(
    retention_root: Path, monkeypatch: pytest.MonkeyPatch, walk: str, reads: int
) -> None:
    bridge_dir = _make_session_bridge(retention_root, "a3" * 16, session_id="sess-1")
    stop = False
    original = getattr(codex_native_bridge, walk)

    def _walk_then_stop(path: Path) -> object:
        nonlocal stop
        stop = True
        return original(path)

    monkeypatch.setattr(codex_native_bridge, walk, _walk_then_stop)
    rechecked: list[str] = []

    def _confirm(session_id: str) -> codex_native_bridge.SessionRetentionState:
        rechecked.append(session_id)
        return _CHILD_14D

    counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
        lambda _session_id: _CHILD_14D, _confirm, now=_RETENTION_NOW, should_stop=lambda: stop
    )

    assert rechecked == ["sess-1"] * reads
    assert bridge_dir.exists()
    assert counts["interrupted"] == 1


def test_session_retention_caps_reads_per_pass(retention_root: Path) -> None:
    first = _make_session_bridge(retention_root, "a4" * 16, session_id="sess-a")
    later = [
        _make_session_bridge(retention_root, name * 16, session_id=f"sess-{name}")
        for name in ("a5", "a6")
    ]
    rechecked: list[str] = []

    def _confirm(session_id: str) -> codex_native_bridge.SessionRetentionState:
        rechecked.append(session_id)
        return _CHILD_14D

    counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
        lambda _session_id: _CHILD_14D, _confirm, now=_RETENTION_NOW, max_reads=2
    )

    # Two reads remove the first dir; the rest wait for the next pass.
    assert rechecked == ["sess-a", "sess-a"]
    assert not first.exists()
    assert all(path.exists() for path in later)
    assert counts["removed"] == 1
    assert counts["interrupted"] == 1


def test_session_retention_keeps_a_bridge_resumed_during_the_recheck(retention_root: Path) -> None:
    bridge_dir = _make_session_bridge(retention_root, "a1" * 16, session_id="sess-1")

    def _confirm(_session_id: str) -> codex_native_bridge.SessionRetentionState:
        # A resume prepares the bridge and names its live runner meanwhile.
        (bridge_dir / "owner.pid").write_text("4242", encoding="utf-8")
        return _CHILD_14D

    counts = codex_native_bridge.prune_bridge_dirs_by_session_state(
        lambda _session_id: _CHILD_14D, _confirm, now=_RETENTION_NOW
    )

    assert bridge_dir.exists()
    assert counts["removed"] == 0
    assert counts["kept_owner"] == 1


def _make_unmarked_bridge(root: Path, *, inactive_since: float) -> tuple[Path, Path]:
    """Create a pre-marker bridge dir whose every entry was last written at *inactive_since*."""
    bridge_dir = root / ("a" * 32)
    rollout = (
        bridge_dir
        / "codex-home"
        / "sessions"
        / "2026"
        / "08"
        / "30"
        / "rollout-2026-08-30T00-00-00-thread.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    (bridge_dir / "bridge.json").write_text("secret", encoding="utf-8")
    for path in (rollout, bridge_dir / "bridge.json", bridge_dir / "codex-home", bridge_dir):
        os.utime(path, (inactive_since, inactive_since))
    return bridge_dir, rollout


@pytest.mark.posix_only
@pytest.mark.parametrize(
    "guard",
    [
        "none",
        "fresh",
        "fresh-sha",
        "fresh-lock",
        "fresh-dir",
        "locked",
        "open",
        "live",
        "unknown",
        "probe-error",
        "missing-lock",
        "symlink",
        "bridge-locked",
        "partial-delete",
        "scan-error",
        "replaced-lock",
        "staging-symlink",
        "unrelated-mount",
        "own-mount",
        "mixed-warnings",
        "two-mounts",
        "invalid-device",
        "nested-mount",
    ],
)
def test_prune_orphan_plugin_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    import contextlib
    import fcntl
    from unittest.mock import patch

    root = tmp_path / "codex-native"
    bridge_dir = root / "dead"
    bundle = bridge_dir / "codex-home" / ".tmp"
    plugins = bundle / "plugins"
    plugins.mkdir(parents=True)
    plugin = plugins / "plugin.txt"
    plugin.write_text("mirror")
    sha = bundle / "plugins.sha"
    sha.write_text("revision")
    lock = bundle / "plugins.sync.lock"
    lock.touch()
    other = bundle / "keep.txt"
    other.write_text("unrelated")
    marker = bridge_dir / "owner.pid"
    marker.write_text("invalid" if guard == "unknown" else "999999")
    now = codex_native_bridge.time.time()
    aged = now - 8 * 86400
    for path in (plugin, plugins, sha, lock, marker):
        os.utime(path, (aged, aged))
    if guard == "partial-delete":
        git_dir = plugins / ".git"
        git_dir.mkdir()
        for path in (git_dir, plugins):
            os.utime(path, (aged, aged))

        def partial_delete(path: Path, **kwargs: object) -> None:
            (path / "plugin.txt").unlink()
            raise OSError("interrupted recursive removal")

        rmtree = codex_native_bridge.shutil.rmtree
        monkeypatch.setattr(codex_native_bridge.shutil, "rmtree", partial_delete)
    if guard == "scan-error":

        def fail_scan(*args: object, **kwargs: object) -> None:
            raise PermissionError("unreadable tree")

        monkeypatch.setattr(codex_native_bridge.os, "walk", fail_scan)
    if guard == "replaced-lock":
        open_file = os.open

        def replace_lock(path: Any, flags: int, mode: int = 0o777) -> int:
            fd = open_file(path, flags, mode)
            if path == lock:
                replacement = bundle / "replacement"
                replacement.touch()
                replacement.replace(lock)
            return fd

        monkeypatch.setattr(codex_native_bridge.os, "open", replace_lock)
    if guard == "staging-symlink":
        external = tmp_path / "external"
        external.mkdir()
        (bridge_dir / "codex-home" / "tmp").symlink_to(external, target_is_directory=True)
    if guard == "nested-mount":
        nested = plugins / "mounted"
        nested.mkdir()
        for path in (plugins, nested):
            os.utime(path, (aged, aged))
        lstat = Path.lstat

        def mounted_stat(path: Path) -> os.stat_result:
            info = lstat(path)
            if path == nested:
                fields = list(info)
                fields[2] = 0x36000113
                return os.stat_result(fields)
            return info

        monkeypatch.setattr(Path, "lstat", mounted_stat)
    mount_cases = {
        "unrelated-mount",
        "own-mount",
        "mixed-warnings",
        "two-mounts",
        "invalid-device",
        "nested-mount",
    }
    if guard in mount_cases:
        monkeypatch.setattr(codex_native_bridge.sys, "platform", "darwin")
    fresh_path = {"fresh": plugin, "fresh-sha": sha, "fresh-lock": lock, "fresh-dir": plugins}.get(
        guard
    )
    if fresh_path is not None:
        os.utime(fresh_path, (now, now))
    if guard == "missing-lock":
        lock.unlink()
    if guard == "symlink":
        external = tmp_path / "external"
        plugins.rename(external)
        plugins.symlink_to(external, target_is_directory=True)
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", root)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _: guard == "live")
    opened = plugin if guard == "open" else lock
    cleanup_guard = codex_native_bridge.native_bridge_common.bridge_dir_preparation_lock(
        bridge_dir
    )
    with contextlib.ExitStack() as stack:
        if guard == "bridge-locked":
            stack.enter_context(cleanup_guard)
        fd = stack.enter_context(opened.open("rb")) if guard in {"locked", "open"} else None
        if guard == "locked":
            assert fd is not None
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        probe = codex_native_bridge._plugin_bundle_in_use

        def controlled_probe(paths: list[Path], lock_fd: int) -> bool:
            # Deterministic lsof output: unrelated host mounts can emit warnings.
            output = f"p{os.getpid()}\nf{lock_fd}\n"
            if guard == "open":
                assert fd is not None
                output += f"f{fd.fileno()}\n"
            result = subprocess.CompletedProcess(
                [], 1, output, "warning" if guard == "probe-error" else ""
            )
            if guard in mount_cases:
                device = 0x36000113  # Captured Time Machine mount-table device ID.
                if guard == "own-mount":
                    device = lock.stat().st_dev & 0xFFFFFFFF
                else:
                    assert device != lock.stat().st_dev & 0xFFFFFFFF
                # Captured macOS lsof 4.91 warning, with a neutral mount path.
                result.stderr = (
                    "lsof: WARNING: can't stat() smbfs file system /mnt/backup\n"
                    "      Output information may be incomplete.\n"
                    f'      assuming "dev={device:x}" from mount table\n'
                )
                if guard == "mixed-warnings":
                    result.stderr += "lsof: unexpected inspection warning\n"
                if guard == "two-mounts":
                    result.stderr += result.stderr.replace(
                        f"dev={device:x}", f"dev={lock.stat().st_dev & 0xFFFFFFFF:x}"
                    )
                if guard == "invalid-device":
                    result.stderr = result.stderr.replace(f"dev={device:x}", "dev=100000000")
            with patch.object(codex_native_bridge.subprocess, "run", return_value=result):
                return probe(paths, lock_fd)

        monkeypatch.setattr(codex_native_bridge, "_plugin_bundle_in_use", controlled_probe)
        assert codex_native_bridge.prune_orphaned_bridge_dirs() == 0
        for path in (plugins, sha, lock):
            if path == lock and guard == "missing-lock":
                assert not path.exists()
                continue
            removed = guard in {"none", "unrelated-mount"} or (
                guard == "partial-delete" and path == plugins
            )
            assert path.exists() != removed
        if guard == "partial-delete":
            assert list((bridge_dir / "codex-home" / "tmp").glob("plugins-trim-*/plugins/.git"))
            monkeypatch.setattr(codex_native_bridge.shutil, "rmtree", rmtree)
            assert codex_native_bridge.prune_orphaned_bridge_dirs() == 0
            assert not (bridge_dir / "codex-home" / "tmp").exists()
            assert not sha.exists()
            assert not lock.exists()
        assert other.read_text() == "unrelated"
        assert marker.exists()


@pytest.mark.parametrize(
    ("returncode", "output", "error", "busy"),
    [
        (0, "p123\nf4\n", "", False),
        (1, "p123\nf4\n", "", False),
        (0, "p123\nf4\nf5\n", "", True),
        (0, "p123\nf4\np999\nf4\n", "", True),
        (0, "p123\nf4\n", "warning", True),
        (0, "invalid", "", True),
        (0, "", "", True),
        (1, "", "", True),
        (1, "p999\nf4\n", "", True),
        (2, "", "", True),
    ],
)
def test_plugin_bundle_descriptor_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    output: str,
    error: str,
    busy: bool,
) -> None:
    result = subprocess.CompletedProcess([], returncode, output, error)
    monkeypatch.setattr(codex_native_bridge.os, "getpid", lambda: 123)
    monkeypatch.setattr(codex_native_bridge.subprocess, "run", lambda *a, **kw: result)
    assert codex_native_bridge._plugin_bundle_in_use([tmp_path], 4) is busy


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("lsof", 5)])
def test_plugin_bundle_descriptor_probe_failure_keeps_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(codex_native_bridge.subprocess, "run", fail)
    assert codex_native_bridge._plugin_bundle_in_use([tmp_path], 4)


def test_prune_orphaned_bridge_dirs_removes_expired_unmarked_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-marker bridge inactive for 7 days is removed instead of kept forever."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)
    expired_at = now - codex_native_bridge._ORPHAN_RETENTION_SECONDS - 1
    bridge_dir, _rollout = _make_unmarked_bridge(root, inactive_since=expired_at)

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 1
    assert not bridge_dir.exists()


def test_unmarked_cache_trim_preserves_retention_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = codex_native_bridge.time.time()
    bridge_dir, _rollout = _make_unmarked_bridge(tmp_path, inactive_since=now - 8 * 86400)
    home = bridge_dir / "codex-home"
    (home / "models_cache.json").write_text("cache")
    aged_ns = int((now - 8 * 86400) * 1_000_000_000)
    os.utime(home, ns=(aged_ns, aged_ns))
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)
    before = codex_native_bridge._codex_newest_activity_time(bridge_dir)
    assert not codex_native_bridge._codex_orphan_retention_expired(bridge_dir)
    assert not (home / "models_cache.json").exists()
    assert codex_native_bridge._codex_newest_activity_time(bridge_dir) == before
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now + 63 * 86400)
    assert codex_native_bridge._codex_orphan_retention_expired(bridge_dir)


def test_unmarked_cache_trim_preserves_retention_clock_without_follow_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform without ``utime`` follow_symlinks still trims and keeps the clock."""
    now = codex_native_bridge.time.time()
    bridge_dir, _rollout = _make_unmarked_bridge(tmp_path, inactive_since=now - 8 * 86400)
    home = bridge_dir / "codex-home"
    (home / "models_cache.json").write_text("cache")
    aged_ns = int((now - 8 * 86400) * 1_000_000_000)
    os.utime(home, ns=(aged_ns, aged_ns))
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)

    real_utime = os.utime
    follow_symlinks_used: list[bool] = []

    def no_follow_symlinks_utime(
        path: Any,
        times: Any = None,
        *,
        ns: Any = None,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        # Windows rejects the keyword before it touches the filesystem.
        follow_symlinks_used.append(follow_symlinks)
        if not follow_symlinks:
            raise NotImplementedError("utime: follow_symlinks unavailable on this platform")
        real_utime(path, times, ns=ns, dir_fd=dir_fd)

    monkeypatch.setattr(codex_native_bridge.os, "utime", no_follow_symlinks_utime)
    before = codex_native_bridge._codex_newest_activity_time(bridge_dir)
    assert not codex_native_bridge._codex_orphan_retention_expired(bridge_dir)
    assert not (home / "models_cache.json").exists()
    assert follow_symlinks_used == [False, True]
    assert codex_native_bridge._codex_newest_activity_time(bridge_dir) == before


def test_prune_orphaned_bridge_dirs_keeps_unmarked_bridge_with_recent_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recent top-level file or rollout keeps an otherwise old unmarked bridge."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)
    expired_at = now - codex_native_bridge._ORPHAN_RETENTION_SECONDS - 1
    bridge_dir, rollout = _make_unmarked_bridge(root, inactive_since=expired_at)

    relay = bridge_dir / "tool_relay.json"
    relay.write_text("{}", encoding="utf-8")
    os.utime(relay, (now - 60, now - 60))
    os.utime(bridge_dir, (expired_at, expired_at))
    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 0
    assert bridge_dir.exists()

    os.utime(relay, (expired_at, expired_at))
    os.utime(rollout, (now - 60, now - 60))
    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 0
    assert bridge_dir.exists()


def test_prune_orphaned_bridge_dirs_keeps_unmarked_non_bridge_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Old unmarked dirs not named like a bridge digest, e.g. process-owners, stay."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)
    expired_at = now - codex_native_bridge._ORPHAN_RETENTION_SECONDS - 1
    process_owners = root / "process-owners"
    process_owners.mkdir()
    os.utime(process_owners, (expired_at, expired_at))

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 0
    assert process_owners.exists()


@pytest.mark.parametrize("expired", [False, True])
def test_prune_ages_standalone_launch_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    expired: bool,
) -> None:
    """Launch-only state expires independently of the random-id runtime bridge."""
    from omnigent.harnesses.codex_native.state import read_launch_state, write_launch_state

    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(root))
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)
    activity_at = now - (71 if expired else 69) * 86400

    session_id = "0123456789abcdef0123456789abcdef"
    write_launch_state(session_id, str(tmp_path))
    (state_dir,) = root.iterdir()
    for path in (state_dir / "launch.json", state_dir):
        os.utime(path, (activity_at, activity_at))
    live_bridge = codex_native_bridge.prepare_bridge_dir("random-bridge-id")

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == int(expired)
    assert live_bridge.exists()
    launch_state = read_launch_state(session_id)
    if expired:
        assert launch_state is None
    else:
        assert launch_state is not None
        assert launch_state.working_directory == str(tmp_path)


def test_prune_removes_expired_unmarked_bridge_that_also_holds_launch_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Launch state alongside old bridge files does not pin the whole bridge."""
    root = tmp_path / "codex-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", root)
    now = 2_000_000_000.0
    monkeypatch.setattr(codex_native_bridge.time, "time", lambda: now)
    expired_at = now - codex_native_bridge._ORPHAN_RETENTION_SECONDS - 1
    bridge_dir, _rollout = _make_unmarked_bridge(root, inactive_since=expired_at)
    launch = bridge_dir / "launch.json"
    launch.write_text('{"working_directory": "/tmp"}', encoding="utf-8")
    for path in (launch, bridge_dir):
        os.utime(path, (expired_at, expired_at))

    assert codex_native_bridge.prune_orphaned_bridge_dirs() == 1
    assert not bridge_dir.exists()


def test_mirror_applied_codex_settings_records_failed_writes_until_the_config_changes(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed write stays recorded beside the config, and a later rewrite supersedes it."""
    home = codex_home_for_bridge_dir(bridge_dir)
    home.mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    config.write_text('model = "gpt-5.4"\nmodel_reasoning_effort = "low"\n')
    write_model = codex_native_bridge.write_codex_config_model
    monkeypatch.setattr(codex_native_bridge, "write_codex_config_model", lambda *_: False)

    failed = codex_native_bridge.mirror_applied_codex_settings(
        bridge_dir, {"effort": "high", "model": "gpt-6-sol"}
    )

    assert failed == {"model": "gpt-6-sol"}
    assert read_codex_config_effort(bridge_dir) == "high"
    assert codex_native_bridge.read_unmirrored_codex_settings(bridge_dir) == {"model": "gpt-6-sol"}
    # A later effort write keeps the model it does not replace recorded.
    assert codex_native_bridge.mirror_applied_codex_settings(bridge_dir, {"effort": "xhigh"}) == {}
    assert codex_native_bridge.read_unmirrored_codex_settings(bridge_dir) == {"model": "gpt-6-sol"}
    # Another writer replacing the config, such as a terminal /model, supersedes it.
    monkeypatch.setattr(codex_native_bridge, "write_codex_config_model", write_model)
    assert write_model(bridge_dir, "gpt-5.5")
    assert codex_native_bridge.read_unmirrored_codex_settings(bridge_dir) == {}


@pytest.mark.posix_only
def test_mirror_applied_codex_settings_holds_its_lock_while_writing(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process cannot interleave between the record's read and its stamp."""
    import fcntl

    home = codex_home_for_bridge_dir(bridge_dir)
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text('model_reasoning_effort = "low"\n')
    write_effort = codex_native_bridge.write_codex_config_effort
    held: list[bool] = []

    def probing_write(target: Path, effort: str) -> bool:
        fd = os.open(target / "unmirrored_settings.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held.append(True)
        else:
            held.append(False)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        return write_effort(target, effort)

    monkeypatch.setattr(codex_native_bridge, "write_codex_config_effort", probing_write)

    assert codex_native_bridge.mirror_applied_codex_settings(bridge_dir, {"effort": "high"}) == {}
    assert held == [True]
    assert read_codex_config_effort(bridge_dir) == "high"


def test_unmirrored_codex_settings_need_a_readable_config(bridge_dir: Path) -> None:
    """Without a readable config, no revision can show a later rewrite, so nothing is trusted."""
    codex_home_for_bridge_dir(bridge_dir).mkdir(parents=True, exist_ok=True)

    codex_native_bridge.write_unmirrored_codex_settings(bridge_dir, {"effort": "high"})

    assert codex_native_bridge.read_unmirrored_codex_settings(bridge_dir) == {}
    assert not (bridge_dir / "unmirrored_settings.json").exists()


def test_mirror_applied_codex_settings_ignores_values_codex_rewrote_after_them(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unlocked Codex rewrite between our writes and the stamp supersedes the record."""
    home = codex_home_for_bridge_dir(bridge_dir)
    home.mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    config.write_text('model = "gpt-5.4"\nmodel_reasoning_effort = "low"\n')
    monkeypatch.setattr(codex_native_bridge, "write_codex_config_model", lambda *_: False)
    record = codex_native_bridge.write_unmirrored_codex_settings

    def terminal_switch_then_record(*args: Any, **kwargs: Any) -> None:
        # An in-terminal /model replaces the config before the record is stamped.
        replacement = config.with_name("config.toml.terminal")
        replacement.write_text('model = "gpt-5.5"\n')
        os.replace(replacement, config)
        record(*args, **kwargs)

    monkeypatch.setattr(
        codex_native_bridge, "write_unmirrored_codex_settings", terminal_switch_then_record
    )

    failed = codex_native_bridge.mirror_applied_codex_settings(
        bridge_dir, {"model": "gpt-6-sol", "effort": "high"}
    )

    assert failed == {"model": "gpt-6-sol"}
    assert codex_native_bridge.read_unmirrored_codex_settings(bridge_dir) == {}


def test_clear_bridge_state_removes_egress_certificate_failure(tmp_path: Path) -> None:
    """A relaunch must not inherit the previous launcher's certificate evidence."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    record_certificate_failure(
        bridge_dir, CertificateFailure(evidence="certificate expired", expired=True)
    )
    assert read_certificate_failure(bridge_dir) is not None

    clear_bridge_state(bridge_dir)

    assert read_certificate_failure(bridge_dir) is None
