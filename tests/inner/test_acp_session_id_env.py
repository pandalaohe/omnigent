"""The spawned agent CLI tells its own shells which Omnigent session it is.

An agent shell that knows only "inside Omnigent" cannot name the session it
belongs to, so anything keyed on the vendor CLI's own conversation id (which the
vendor rotates on ``/clear``) loses the session exactly when the conversation
moves. ``OMNIGENT_SESSION_ID`` carries the Omnigent conversation id instead: it
is minted by Omnigent, and neither an ACP ``session/new`` nor an in-place clear
changes it.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import ExecutorConfig


def _executor(command: str = "agy acp --stdio") -> AcpExecutor:
    return AcpExecutor(AcpAgentConfig(command=command))


def test_spawn_env_carries_no_session_id_before_a_turn() -> None:
    """A bare executor (model probe, cold start) must not invent a session id."""
    env = _executor()._build_spawn_env()
    assert "OMNIGENT_SESSION_ID" not in env


def test_spawn_env_carries_the_omnigent_session_id_of_the_turn() -> None:
    """The conversation id handed to a turn is what the vendor CLI's shells see."""
    ex = _executor()
    ex._capture_omnigent_session_id(
        ExecutorConfig(extra={"conversation_id": "conv_ab12cd34ef56ab78cd90ef12ab34cd56"})
    )
    env = ex._build_spawn_env()
    assert env["OMNIGENT_SESSION_ID"] == "conv_ab12cd34ef56ab78cd90ef12ab34cd56"


def test_capture_is_stable_across_turns_and_an_in_place_clear() -> None:
    """The Omnigent id is minted by Omnigent: a clear does not change it.

    An ACP ``session/new`` (in-place ``/clear``) rotates the VENDOR conversation
    id. If the env var followed that id, a shell's identity would change
    mid-session; the Omnigent id is the one thing that does not.
    """
    ex = _executor()
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_first"}))
    # What an in-place clear does: it forgets the vendor thread, then binds a new
    # one. The Omnigent id is not part of that state.
    ex._session_id = "vendor-thread-before-clear"
    ex._reset_session_state()
    assert ex._session_id is None
    ex._session_id = "vendor-thread-after-clear"

    assert ex._build_spawn_env()["OMNIGENT_SESSION_ID"] == "conv_first"
    # A later turn of the same session re-reports the same Omnigent id.
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_first"}))
    assert ex._build_spawn_env()["OMNIGENT_SESSION_ID"] == "conv_first"


def test_a_later_turn_with_a_different_session_rebinds() -> None:
    """A successor session must not inherit the source's id."""
    ex = _executor()
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_source"}))
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_successor"}))
    assert ex._build_spawn_env()["OMNIGENT_SESSION_ID"] == "conv_successor"


@pytest.mark.parametrize("raw", [None, "", "   ", 17, {"id": "conv_x"}])
def test_a_missing_or_malformed_conversation_id_stamps_nothing(raw: object) -> None:
    """A turn without a usable id leaves the variable unset."""
    ex = _executor()
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": raw}))
    assert "OMNIGENT_SESSION_ID" not in ex._build_spawn_env()


def test_a_stale_inherited_value_never_reaches_the_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The variable is allowlisted, so a value already in our own env would pass.

    That value is the RUNNER's session, not this one's. The builder must drop it
    and stamp only what the current turn was told.
    """
    monkeypatch.setenv("OMNIGENT_SESSION_ID", "conv_the_runner_itself")
    ex = _executor()

    assert "OMNIGENT_SESSION_ID" not in ex._build_spawn_env()

    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_this_one"}))
    assert ex._build_spawn_env()["OMNIGENT_SESSION_ID"] == "conv_this_one"


def test_an_operator_deny_beats_the_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    """``env_unset`` is the host owner's call and wins, case-insensitively."""
    ex = _executor()
    ex._config = Mock(env_unset=("omnigent_session_id",), env_passthrough=())
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_this_one"}))

    assert "OMNIGENT_SESSION_ID" not in ex._build_spawn_env()


@pytest.mark.parametrize("raw", [None, "", "   ", 17])
def test_an_unidentified_turn_never_reuses_the_previous_sessions_id(raw: object) -> None:
    """An unnamed turn must not spawn under another session's name.

    Keeping the last good value would let a recovery turn (no ``conversation_id``)
    spawn a shell that claims the predecessor session.
    """
    ex = _executor()
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_before"}))
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": raw}))
    assert "OMNIGENT_SESSION_ID" not in ex._build_spawn_env()


def test_the_vendor_cli_still_reads_it_through_the_deny_by_default_scrub() -> None:
    """The marker must reach the vendor CLI despite the deny-by-default scrub.

    Its own shells read the variable, so the scrub cannot withhold it — which is
    exactly why the builder stamps it from the turn rather than forwarding it.
    """
    ex = _executor("grok agent stdio")
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_own"}))
    env = ex._build_spawn_env()
    assert env["OMNIGENT_SESSION_ID"] == "conv_own"


def test_the_id_survives_the_agy_acp_os_env_scrub() -> None:
    """The ag-acp row declares no passthrough, so only the shared allowlist carries it."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"))
    # The ACP executor reuses the shared base allowlist for its deny-by-default
    # spawn env; the marker must be in that base, not in a per-row passthrough.
    from omnigent.inner.agent_env import BASE_ALLOW_EXACT

    assert "OMNIGENT_SESSION_ID" in BASE_ALLOW_EXACT
    assert "OMNIGENT_SESSION_ID" not in ex._config.env_passthrough


def test_capture_ignores_a_turn_without_config() -> None:
    """``run_turn`` may be called with no ExecutorConfig at all."""
    ex = _executor()
    ex._capture_omnigent_session_id(None)
    assert "OMNIGENT_SESSION_ID" not in ex._build_spawn_env()


def test_the_start_process_path_reuses_the_captured_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The literal env handed to ``create_subprocess_exec`` carries the id."""
    captured: dict[str, object] = {}

    async def fake_exec(*argv: object, **kwargs: object) -> object:
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        raise RuntimeError("stop before a real spawn")

    ex = _executor()
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_spawn"}))

    import asyncio

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(ex, "_anchor_workspace_fd", lambda: None)
    monkeypatch.setattr(ex, "_sandbox_launch", lambda keys, resolved_argv=None: ("agy", ["acp"]))
    with pytest.raises(RuntimeError, match="stop before a real spawn"):
        import asyncio as _asyncio

        _asyncio.run(ex._start_process())

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["OMNIGENT_SESSION_ID"] == "conv_spawn"


def test_close_does_not_leak_a_stale_session_into_a_new_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two executors in one runner process never share a session id."""
    monkeypatch.delenv("OMNIGENT_SESSION_ID", raising=False)
    first = _executor()
    first._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_one"}))
    second = _executor()
    assert "OMNIGENT_SESSION_ID" not in second._build_spawn_env()


def test_the_canary_env_still_withholds_unrelated_secrets_with_the_new_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding the name must not widen the scrub to any other Omnigent value."""
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN", "must-not-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-leak")
    ex = _executor()
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_visible"}))
    env = ex._build_spawn_env()
    assert env["OMNIGENT_SESSION_ID"] == "conv_visible"
    assert "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_build_spawn_env_is_still_drivable_on_a_bare_executor() -> None:
    """The spawn-env canary drives this on a bare object; keep the defensive reads."""
    bare = object.__new__(AcpExecutor)
    bare.__dict__.update({"_config": None, "_os_env": None})
    env = AcpExecutor._build_spawn_env(bare)  # type: ignore[arg-type]
    assert isinstance(env, dict)


def test_session_marker_is_the_omnigent_conversation_id_not_the_vendor_one() -> None:
    """The variable name says Omnigent: never the ACP/vendor session id."""
    ex = _executor()
    ex._capture_omnigent_session_id(ExecutorConfig(extra={"conversation_id": "conv_omnigent"}))
    ex._session_id = "vendor-acp-session"
    assert ex._build_spawn_env()["OMNIGENT_SESSION_ID"] == "conv_omnigent"


def test_mock_double_does_not_confuse_the_capture() -> None:
    """A Mock config (tests) yields no string and must not stamp a Mock."""
    ex = _executor()
    ex._capture_omnigent_session_id(Mock())
    assert "OMNIGENT_SESSION_ID" not in ex._build_spawn_env()
