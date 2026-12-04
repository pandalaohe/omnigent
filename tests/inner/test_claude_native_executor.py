"""Tests for the native Claude Code bridge executor."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.claude_native.bridge import (
    REQUEST_SESSION_ID_ENV_VAR,
    ClaudeDeliveryUnconfirmed,
    ClaudePromptTimeout,
    ClaudeSignInPending,
    ClaudeTerminalDialog,
    ClaudeTerminalExited,
    TmuxSessionNotAdvertised,
)
from omnigent.inner import claude_native_executor
from omnigent.inner.claude_native_executor import ClaudeNativeExecutor
from omnigent.inner.executor import (
    ExecutorConfig,
    ExecutorError,
    ExecutorWait,
    InjectionDeliveryAmbiguous,
    TextChunk,
    TurnComplete,
)
from omnigent.inner.native_attachments import attachment_cache_dir
from omnigent.llms.context_window import ModelPricing
from tests.budgets import budget

# Minimal valid 1x1 white PNG used for multimodal attachment tests.
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg=="
)
_TINY_PNG_DATA_URI = f"data:image/png;base64,{_TINY_PNG_B64}"
_TINY_PNG_BYTES = base64.b64decode(_TINY_PNG_B64)


@pytest.fixture
def advertised_claude_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_claude_turn_running", lambda *_: False)
    bridge_dir = tmp_path / "bridge"
    claude_bridge.write_tmux_target(
        bridge_dir, socket_path=tmp_path / "tmux.sock", tmux_target="claude:0.0"
    )
    return bridge_dir


async def test_stale_automatic_retry_never_pastes_and_returns_receipt(tmp_path, monkeypatch):
    from omnigent.native.auto_retry import (
        AutoRetryGuard,
        admit_prompt,
        auto_retry_scope,
        observe_turn,
        read_receipt,
    )

    snapshot = observe_turn(tmp_path, "child", "failed-turn", idle=True)
    guard = AutoRetryGuard(
        session_id="child",
        chain_id="c" * 32,
        input_id="a" * 32,
        expected_turn_id="failed-turn",
        expected_input_generation=4,
        expected_native_generation=snapshot.generation,
        admission_deadline=time.time() + 60,
        attempt=1,
        of=3,
    )
    admit_prompt(tmp_path, "child", "replacement", turn_id="human-turn")
    observe_turn(tmp_path, "child", "human-turn", idle=True)
    monkeypatch.setattr(claude_bridge, "_claude_turn_running", lambda *args: False)
    monkeypatch.setattr(
        claude_bridge, "_run_tmux", lambda *args: pytest.fail("stale retry reached tmux")
    )

    def inject(bridge, *, content):
        claude_bridge._paste_and_submit(
            bridge, "unused.sock", "main", text=content, needle=content
        )

    monkeypatch.setattr(claude_native_executor, "inject_user_message", inject)
    with auto_retry_scope(guard):
        events = [
            event
            async for event in ClaudeNativeExecutor(tmp_path).run_turn(
                [{"role": "user", "content": "retry"}], [], ""
            )
        ]
    assert isinstance(events[0], ExecutorError) and events[0].undelivered
    assert events[0].code == "superseded_by_human_input"
    assert events[0].preserve_session
    assert read_receipt(tmp_path, guard.input_id).state == "rejected"


@pytest.mark.asyncio
async def test_run_turn_injects_user_message_without_streaming_transcript(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Web UI turns are typed into Claude's tmux pane only.

    The background transcript forwarder is the only path allowed to
    produce visible Omnigent chat items. This fails if the executor
    regresses to tailing JSONL and producing duplicate assistant text.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "claude.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    sent_messages: list[dict[str, Any]] = []

    def fake_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """
        Capture the injected message and write a transcript line.

        :param bridge_dir_arg: Bridge directory passed by the executor.
        :param content: Text typed into the Claude tmux pane.
        :param timeout_s: tmux-target readiness timeout (ignored
            here — the fake doesn't shell out).
        :returns: None.
        """
        del timeout_s
        sent_messages.append({"bridge_dir": bridge_dir_arg, "content": content})
        transcript_path.write_text("terminal-owned output\n", encoding="utf-8")

    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        fake_inject_user_message,
    )

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hello from web"}],
            tools=[],
            system_prompt="ignored",
        )
    ]

    # The executor must deliver exactly the user's text to the
    # bridge. If this assertion changes shape, the harness has
    # picked up an extra envelope (metadata, framing, etc.) that
    # wasn't in the original CLAUDE_NATIVE design.
    assert sent_messages == [
        {
            "bridge_dir": bridge_dir,
            "content": "hello from web",
        }
    ]
    assert events == [TurnComplete(response=None)]
    assert not (bridge_dir / "transcript_forwarder.json").exists()
    assert not (bridge_dir / "transcript_forwarder.pause.json").exists()


@pytest.mark.asyncio
async def test_run_turn_does_not_advertise_active_omnigent_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    The executor does not create a second AP-visible tool path.

    Claude-native chat visibility is terminal-originated. Web-chat
    submission is an input adapter, so tool activity must come back
    from Claude's transcript rather than from a transient Omnigent turn.
    """
    bridge_dir = tmp_path / "bridge"
    sent_messages: list[dict[str, Any]] = []

    def fake_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """
        Capture a web-message injection.

        :param bridge_dir_arg: Bridge directory passed by the executor.
        :param content: Text typed into the Claude tmux pane.
        :param timeout_s: tmux-target readiness timeout (ignored).
        :returns: None.
        """
        del timeout_s
        sent_messages.append({"bridge_dir": bridge_dir_arg, "content": content})

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fake_inject_user_message)

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "use a tool"}],
            tools=[
                {
                    "name": "sys_os_read",
                    "description": "Read a file.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            system_prompt="ignored",
        )
    ]

    assert sent_messages == [{"bridge_dir": bridge_dir, "content": "use a tool"}]
    assert events == [TurnComplete(response=None)]
    assert not (bridge_dir / "tool_relay.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_run_turn_rejects_stale_session_after_clear(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    queued: bool,
) -> None:
    """
    Old-session turns must not type into the post-``/clear`` Claude pane.

    The request session id comes from the harness spawn env. If it no
    longer matches the bridge's active session, the executor must fail
    before calling tmux injection.
    """
    (tmp_path / "bridge.json").write_text(
        '{"active_session_id": "conv_new"}',
        encoding="utf-8",
    )
    monkeypatch.setenv(REQUEST_SESSION_ID_ENV_VAR, "conv_old")

    def fail_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """
        Fail if stale-session protection reaches tmux injection.

        :param bridge_dir_arg: Bridge directory passed by the executor.
        :param content: Text that would be typed into tmux.
        :param timeout_s: tmux-target readiness timeout.
        :returns: Never returns.
        """
        del bridge_dir_arg, content, timeout_s
        raise AssertionError("stale session injected into tmux")

    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        fail_inject_user_message,
    )

    executor = ClaudeNativeExecutor(tmp_path)

    async def run() -> list[object]:
        return [
            event
            async for event in executor.run_turn(
                messages=[{"role": "user", "content": "old tab message"}],
                tools=[],
                system_prompt="ignored",
            )
        ]

    if queued:
        (tmp_path / "bridge.json").write_text('{"active_session_id": "conv_old"}')
        ready_for_lock = asyncio.Event()

        def model_command_arg(_model: str | None) -> None:
            ready_for_lock.set()

        monkeypatch.setattr(executor, "_model_command_arg", model_command_arg)
        async with executor._inject_lock:
            pending = asyncio.create_task(run())
            await ready_for_lock.wait()
            (tmp_path / "bridge.json").write_text('{"active_session_id": "conv_new"}')
        events = await pending
    else:
        events = await run()

    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "no longer active after /clear" in events[0].message
    assert events[0].undelivered is True


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/login", "/logout"])
@pytest.mark.parametrize(
    ("in_managed_sandbox", "required_phrases", "unreachable_remedy"),
    [
        (False, ("omni setup",), "new session"),
        (
            True,
            (
                "credentials at launch",
                "new session",
                "if sign-in still fails",
                "sandbox administrator",
                "refresh its credentials",
            ),
            "omni setup",
        ),
    ],
)
async def test_run_turn_points_auth_commands_at_a_remedy_reachable_from_the_host(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: str,
    in_managed_sandbox: bool,
    required_phrases: tuple[str, ...],
    unreachable_remedy: str,
) -> None:
    """
    ``/login`` must not be typed into the pane as a prompt.

    Claude Code's sign-in is an interactive TUI handoff the bridge
    cannot drive, so the bridge escapes ``/login`` into plain text and
    the CLI answers it as an ordinary message. On an expired login that
    answer is "Login expired · Please run /login" — the instruction the
    user just followed, so the turn is wasted and the session is stuck.
    Fail the turn with a remedy the user can perform: ``omni setup`` on
    their own host, or a new session (then the sandbox administrator) on a
    managed sandbox (``IS_SANDBOX=1``), which cannot run it.
    """
    if in_managed_sandbox:
        monkeypatch.setenv("IS_SANDBOX", "1")
    else:
        monkeypatch.delenv("IS_SANDBOX", raising=False)

    def fail_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """
        Fail if an auth command reaches tmux injection.

        :param bridge_dir_arg: Bridge directory passed by the executor.
        :param content: Text that would be typed into tmux.
        :param timeout_s: tmux-target readiness timeout.
        :returns: Never returns.
        """
        del bridge_dir_arg, content, timeout_s
        raise AssertionError("auth slash command injected into tmux")

    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        fail_inject_user_message,
    )

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": command}],
            tools=[],
            system_prompt="ignored",
        )
    ]

    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    for phrase in required_phrases:
        assert phrase in events[0].message
    assert unreachable_remedy not in events[0].message
    assert events[0].undelivered is True


@pytest.mark.asyncio
@pytest.mark.parametrize("free_bytes", [4096, 512 * 1024 * 1024])
@pytest.mark.parametrize(
    ("transcript_known", "full_filesystem"),
    [(True, "transcript"), (True, "bridge"), (False, "bridge")],
)
async def test_run_turn_holds_a_message_until_delivery_disks_have_space(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    free_bytes: int,
    transcript_known: bool,
    full_filesystem: str,
) -> None:
    """
    A full disk holds the message before typing and delivers once space returns.

    Claude Code would otherwise run the message without recording it, leaving
    the web transcript missing and later reporting a delivery failure.
    """
    transcript = tmp_path / "projects" / "session.jsonl"
    if transcript_known:
        (tmp_path / claude_bridge._STATE_FILE).write_text(
            json.dumps({"transcript_path": str(transcript)}), encoding="utf-8"
        )
    constrained_directory = transcript.parent if full_filesystem == "transcript" else tmp_path
    checked: list[Path] = []
    typed: list[str] = []

    def fake_disk_usage(path: Path) -> SimpleNamespace:
        checked.append(Path(path))
        available = free_bytes if Path(path) == constrained_directory else 512 * 1024 * 1024
        return SimpleNamespace(total=1 << 40, used=(1 << 40) - available, free=available)

    def fake_inject_user_message(
        bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0
    ) -> None:
        del bridge_dir_arg, timeout_s
        typed.append(content)

    monkeypatch.setattr(shutil, "disk_usage", fake_disk_usage)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", fake_inject_user_message)
    monkeypatch.setattr(claude_native_executor, "_HOST_DISK_POLL_S", 0.0, raising=False)

    executor = ClaudeNativeExecutor(tmp_path)
    turn = executor.run_turn(
        messages=[{"role": "user", "content": "hello from web"}],
        tools=[],
        system_prompt="ignored",
    )
    try:
        if free_bytes == 4096:
            assert await turn.__anext__() == TextChunk(
                text=claude_native_executor._HOST_DISK_WAIT_MESSAGE
            )
            assert typed == []
            free_bytes = 512 * 1024 * 1024
        assert [event async for event in turn] == [TurnComplete(response=None)]
    finally:
        await turn.aclose()
    assert constrained_directory in checked
    assert typed == ["hello from web"]


@pytest.mark.asyncio
async def test_run_turn_cancels_a_full_disk_hold_without_failing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Closing a full-disk turn releases the wait without an error or keystrokes."""
    transcript = tmp_path / "projects" / "session.jsonl"
    (tmp_path / claude_bridge._STATE_FILE).write_text(
        json.dumps({"transcript_path": str(transcript)}), encoding="utf-8"
    )
    monkeypatch.setattr(
        claude_native_executor,
        "_delivery_disk_full",
        Mock(return_value=True),
    )
    injected = Mock()
    monkeypatch.setattr(claude_native_executor, "inject_user_message", injected)
    executor = ClaudeNativeExecutor(tmp_path)
    turn = executor.run_turn(
        messages=[{"role": "user", "content": "hello from web"}],
        tools=[],
        system_prompt="ignored",
    )

    assert isinstance(await turn.__anext__(), TextChunk)
    assert isinstance(await turn.__anext__(), ExecutorWait)
    pending_next = asyncio.create_task(turn.__anext__())
    await asyncio.sleep(0)
    pending_next.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await pending_next
    await turn.aclose()

    injected.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/login", "/logout"])
async def test_enqueue_session_message_refuses_auth_commands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: str,
) -> None:
    """
    A live-steered ``/login`` must not be typed into the pane either.

    ``enqueue_session_message`` is the second injection path: a message
    sent while a turn is active. Refusing it (``False``) leaves the
    runner's buffered copy undelivered, so the message arrives as the
    next turn and ``run_turn``'s short-circuit answers it with the
    ``omni setup`` guidance. The monkeypatched injector raises, so this
    test fails if anything reaches tmux.
    """

    def fail_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """
        Fail if an auth command reaches tmux injection.

        :param bridge_dir_arg: Bridge directory passed by the executor.
        :param content: Text that would be typed into tmux.
        :param timeout_s: tmux-target readiness timeout.
        :returns: Never returns.
        """
        del bridge_dir_arg, content, timeout_s
        raise AssertionError("auth slash command injected into tmux")

    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        fail_inject_user_message,
    )

    executor = ClaudeNativeExecutor(tmp_path)
    accepted = await executor.enqueue_session_message("session-key", command)

    assert accepted is False


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_enqueue_session_message_rejects_stale_session_after_clear(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    queued: bool,
) -> None:
    """
    Stale-session steering must not reach the post-``/clear`` Claude pane.
    """
    (tmp_path / "bridge.json").write_text(
        '{"active_session_id": "conv_new"}',
        encoding="utf-8",
    )
    monkeypatch.setenv(REQUEST_SESSION_ID_ENV_VAR, "conv_old")

    def fail_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """
        Fail if stale-session steering reaches tmux injection.

        :param bridge_dir_arg: Bridge directory passed by the executor.
        :param content: Text that would be typed into tmux.
        :param timeout_s: tmux-target readiness timeout.
        :returns: Never returns.
        """
        del bridge_dir_arg, content, timeout_s
        raise AssertionError("stale session injected into tmux")

    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        fail_inject_user_message,
    )

    executor = ClaudeNativeExecutor(tmp_path)
    if queued:
        (tmp_path / "bridge.json").write_text('{"active_session_id": "conv_old"}')
        ready_for_lock = asyncio.Event()

        def content_to_text(_content: object, _bridge_dir: Path) -> str:
            ready_for_lock.set()
            return "old steering"

        monkeypatch.setattr(claude_native_executor, "_content_to_text", content_to_text)
        async with executor._inject_lock:
            pending = asyncio.create_task(executor.enqueue_session_message("main", "old steering"))
            await ready_for_lock.wait()
            (tmp_path / "bridge.json").write_text('{"active_session_id": "conv_new"}')
        injected = await pending
    else:
        injected = await executor.enqueue_session_message("main", "old steering")

    assert injected is False


@pytest.mark.asyncio
async def test_enqueue_session_message_injects_steering_into_terminal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    In-flight server messages are typed into Claude's tmux pane.

    This catches regressions where web UI steering is accepted by the
    harness but never reaches the native Claude Code process.
    """
    sent_messages: list[dict[str, Any]] = []

    def fake_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """
        Capture a steering injection.

        :param bridge_dir_arg: Bridge directory passed by the executor.
        :param content: Text typed into the Claude tmux pane.
        :param timeout_s: tmux-target readiness timeout (ignored).
        :returns: None.
        """
        del timeout_s
        sent_messages.append({"bridge_dir": bridge_dir_arg, "content": content})

    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        fake_inject_user_message,
    )

    executor = ClaudeNativeExecutor(tmp_path)
    accepted = await executor.enqueue_session_message("session-key", "steer me")

    assert accepted is True
    # Steering injection delivers raw text only — no envelope. The
    # session_key is intentionally NOT included since there is one
    # tmux pane per conversation; mixing in routing metadata would
    # cause Claude to see arbitrary key-value pairs as user input.
    assert sent_messages == [
        {
            "bridge_dir": tmp_path,
            "content": "steer me",
        }
    ]


@pytest.mark.asyncio
async def test_concurrent_injections_do_not_overlap_in_terminal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Two injections must not write to the tmux pane at the same time.

    Repro for the claude-native "12"/"23" message-combining symptom.
    ``inject_user_message`` is not atomic: it issues several ``tmux
    send-keys`` calls in sequence (clear line, type literal text, send
    Enter). The executor runs each injection via ``asyncio.to_thread``
    and does NOT serialize them, so a ``run_turn`` injection and a
    mid-turn ``enqueue_session_message`` injection can land in the
    thread pool concurrently and interleave their keystrokes against the
    same pane — e.g. typing "1" and "2" into one prompt as "12".

    This test drives those two real code paths concurrently. The fake
    ``inject_user_message`` records the maximum number of injections
    inside its (otherwise atomic) critical region at once. The invariant
    under test is that the executor serializes terminal writes, so that
    maximum must be 1.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)

    state = {"now": 0, "max": 0}
    state_lock = threading.Lock()
    release = threading.Event()

    def fake_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """Record peak concurrency, then hold the call open until released.

        :param bridge_dir_arg: Bridge directory (ignored).
        :param content: Text that would be typed into tmux (ignored).
        :param timeout_s: tmux-target readiness timeout (ignored).
        :returns: None.
        """
        del bridge_dir_arg, content, timeout_s
        with state_lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        # Hold the keystroke sequence open so a second, concurrent
        # injection (if the executor fails to serialize) is observed
        # inside this critical region at the same time, bumping max to 2.
        release.wait(timeout=2.0)
        with state_lock:
            state["now"] -= 1

    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        fake_inject_user_message,
    )

    executor = ClaudeNativeExecutor(tmp_path)

    async def _drive_run_turn() -> None:
        """Consume a run_turn (the initial-message injection path)."""
        async for _ in executor.run_turn(
            messages=[{"role": "user", "content": "one"}],
            tools=[],
            system_prompt="",
        ):
            pass

    # Path A: run_turn injection. Path B: mid-turn steering injection.
    # Both call inject_user_message via asyncio.to_thread concurrently.
    run_turn_task = asyncio.create_task(_drive_run_turn())
    enqueue_task = asyncio.create_task(executor.enqueue_session_message("k", "two"))

    # Sync gate: wait until at least one injection is inside the region.
    for _ in range(200):
        if state["max"] >= 1:
            break
        await asyncio.sleep(0.01)
    # Give the second injection a chance to enter concurrently. With
    # proper serialization it cannot — it would block until the first
    # releases — so max stays 1. Without it, both enter and max hits 2.
    for _ in range(50):
        if state["max"] >= 2:
            break
        await asyncio.sleep(0.01)

    release.set()
    await asyncio.gather(run_turn_task, enqueue_task)

    # max == 2 means both injections wrote to the pane simultaneously,
    # which is exactly the interleaving that combines "1" and "2" into
    # "12". A correct executor serializes terminal writes → max == 1.
    assert state["max"] == 1, (
        f"concurrent injections overlapped in the tmux pane "
        f"(peak concurrency {state['max']}); the executor must serialize "
        f"terminal writes so keystrokes from different messages cannot "
        f"interleave into a single prompt (the '12'/'23' bug)."
    )


# -- Multimodal attachment tests ------------------------------------------


def _stub_inject(
    sent: list[dict[str, Any]],
) -> Any:
    """
    Build a fake ``inject_user_message`` that captures calls.

    :param sent: Mutable list that receives one dict per invocation,
        keyed by ``bridge_dir`` and ``content``.
    :returns: Callable matching ``inject_user_message``'s signature.
    """

    def _fake(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        del timeout_s
        sent.append({"bridge_dir": bridge_dir_arg, "content": content})

    return _fake


@pytest.mark.asyncio
async def test_run_turn_materializes_image_to_bridge_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An ``input_image`` block with a resolved data URI is decoded to a
    file in the bridge directory and referenced by path in the text
    injected into Claude's terminal.
    """
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        _stub_inject(sent),
    )

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": _TINY_PNG_DATA_URI,
                            "filename": "screenshot.png",
                        },
                        {"type": "input_text", "text": "what is this?"},
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    # Turn completes successfully after injection.
    assert events == [TurnComplete(response=None)]
    assert len(sent) == 1
    injected = sent[0]["content"]

    # Attachment reference line appears before the user's text.
    # If the image block was silently dropped (pre-fix behavior),
    # the injected text would be just "what is this?" with no path.
    assert "[Attached:" in injected, (
        "Image block was dropped — _content_to_text did not materialize it"
    )
    assert "screenshot.png" in injected
    assert "what is this?" in injected
    # Attachment line must come before user text.
    attach_pos = injected.index("[Attached:")
    text_pos = injected.index("what is this?")
    assert attach_pos < text_pos, (
        "Attachment reference should precede user text so Claude sees the "
        "file path before the question"
    )

    # The file was written to disk with the correct content.
    uploads = attachment_cache_dir(tmp_path)
    written = list(uploads.iterdir())
    # Exactly 1 file — the materialized PNG.
    assert len(written) == 1, (
        f"Expected 1 written file, got {len(written)}. If 0, the attachment was not materialized."
    )
    assert written[0].name == "screenshot.png"
    # Byte-level check: decoded content matches the original PNG.
    assert written[0].read_bytes() == _TINY_PNG_BYTES


@pytest.mark.asyncio
async def test_run_turn_keeps_image_between_surrounding_text(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The live native turn preserves text-image-text semantic order."""
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(claude_native_executor, "inject_user_message", _stub_inject(sent))

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "before"},
                        {
                            "type": "input_image",
                            "image_url": _TINY_PNG_DATA_URI,
                            "filename": "middle.png",
                        },
                        {"type": "input_text", "text": "after"},
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    assert events == [TurnComplete(response=None)]
    injected = sent[0]["content"]
    assert injected.index("before") < injected.index("[Attached:") < injected.index("after")


async def test_resize_notice_uses_hidden_hook_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Claude terminal input excludes the framework notice."""
    from omnigent.inner.native_attachments import framework_notice_block, resize_notice

    dimensions = {"width": 6000, "height": 4000}
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(claude_native_executor, "inject_user_message", _stub_inject(sent))
    executor = ClaudeNativeExecutor(tmp_path)

    async for _ in executor.run_turn(
        [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "inspect this"},
                    framework_notice_block(dimensions),
                ],
            },
            {"role": "developer", "content": "unrelated context"},
        ],
        [],
        "",
    ):
        pass

    assert sent[0]["content"] == "inspect this"
    assert (tmp_path / "pending_framework_context.txt").read_text() == resize_notice(dimensions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [RuntimeError("injection failed"), ClaudePromptTimeout("timeout")]
)
async def test_failed_injection_clears_framework_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: Exception
) -> None:
    from omnigent.inner.native_attachments import framework_notice_block

    def fail_inject(*args: Any, **kwargs: Any) -> None:
        assert (tmp_path / "pending_framework_context.txt").exists()
        raise error

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(claude_native_executor, "kill_session", lambda *args, **kwargs: None)
    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "inspect this"},
                        framework_notice_block({"width": 6000, "height": 4000}),
                    ],
                }
            ],
            [],
            "",
        )
    ]
    assert isinstance(events[0], ExecutorError)
    assert not (tmp_path / "pending_framework_context.txt").exists()
    assert not await executor.enqueue_session_message(
        "session-key",
        [
            {"type": "input_text", "text": "inspect this"},
            framework_notice_block({"width": 6000, "height": 4000}),
        ],
    )
    assert not (tmp_path / "pending_framework_context.txt").exists()


@pytest.mark.asyncio
async def test_run_turn_image_only_no_text_still_injects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A message with only an image (no text) materializes the file and
    injects the path reference. The executor must not yield an error.
    """
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        _stub_inject(sent),
    )

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": _TINY_PNG_DATA_URI,
                            "filename": "photo.png",
                        },
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    # Must complete, not error — an image-only message is valid input.
    # If _content_to_text returned "" (dropping the image), the
    # executor would yield ExecutorError instead of TurnComplete.
    assert events == [TurnComplete(response=None)]
    assert len(sent) == 1
    assert "photo.png" in sent[0]["content"]


@pytest.mark.asyncio
async def test_run_turn_unresolved_file_id_emits_visible_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An ``input_image`` block with only a ``file_id`` (content resolver
    did not run) injects a visible could-not-load marker with the text.

    Silently skipping the block made the model hallucinate the image;
    the marker tells both the model and the user the attachment is gone.
    """
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        _stub_inject(sent),
    )

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "input_image", "file_id": "file_abc123"},
                        {"type": "input_text", "text": "analyze this"},
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    assert events == [TurnComplete(response=None)]
    assert len(sent) == 1
    # The unresolved image block becomes a visible marker, not a silent drop.
    assert sent[0]["content"] == ("[Attachment file_abc123 could not be loaded]\n\nanalyze this")
    # No uploads directory created — nothing to materialize.
    assert not (attachment_cache_dir(tmp_path)).exists()


@pytest.mark.asyncio
async def test_run_turn_materializes_zip_outside_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A ZIP reaches Claude by absolute cache path without changing the checkout."""
    import json

    workspace = tmp_path / "repo"
    workspace.mkdir()
    (tmp_path / "bridge.json").write_text(json.dumps({"workspace": str(workspace)}))

    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(claude_native_executor, "inject_user_message", _stub_inject(sent))

    zip_bytes = b"PK\x03\x04 fake zip"
    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_file",
                            "file_data": (
                                "data:application/zip;base64,"
                                f"{base64.b64encode(zip_bytes).decode()}"
                            ),
                            "filename": "bundle.zip",
                        },
                        {"type": "input_text", "text": "what is in here?"},
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    assert events == [TurnComplete(response=None)]
    materialized = attachment_cache_dir(tmp_path) / "bundle.zip"
    assert materialized.read_bytes() == zip_bytes
    assert list(workspace.iterdir()) == []
    assert f"[Attached: {materialized}]" in sent[0]["content"]


@pytest.mark.asyncio
async def test_run_turn_materializes_zip_without_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Attachment delivery works before any workspace is recorded at launch."""
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(claude_native_executor, "inject_user_message", _stub_inject(sent))

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_file",
                            "file_data": "data:application/zip;base64,UEsDBA==",
                            "filename": "bundle.zip",
                        },
                        {"type": "input_text", "text": "unpack this"},
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    assert events == [TurnComplete(response=None)]
    assert (
        sent[0]["content"]
        == f"[Attached: {attachment_cache_dir(tmp_path) / 'bundle.zip'}]\n\nunpack this"
    )


@pytest.mark.asyncio
async def test_run_turn_dedup_same_filename(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Two different images under the same filename produce distinct files
    (the second gets a unique suffix instead of overwriting the first).
    Identical bytes would instead reuse the existing file.
    """
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        _stub_inject(sent),
    )

    other_bytes = b"not-the-same-png"
    image_block = {
        "type": "input_image",
        "image_url": _TINY_PNG_DATA_URI,
        "filename": "dup.png",
    }
    other_block = {
        "type": "input_image",
        "image_url": "data:image/png;base64," + base64.b64encode(other_bytes).decode(),
        "filename": "dup.png",
    }
    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [image_block, other_block],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    assert events == [TurnComplete(response=None)]
    uploads = attachment_cache_dir(tmp_path)
    written = sorted(uploads.iterdir())
    # Two distinct files, not one overwritten file.
    assert len(written) == 2, (
        f"Expected 2 files (dedup suffix), got {len(written)}. "
        "If 1, the second image overwrote the first."
    )
    # Both payloads survive, each in its own file.
    assert {f.read_bytes() for f in written} == {_TINY_PNG_BYTES, other_bytes}


@pytest.mark.asyncio
async def test_run_turn_image_without_filename_gets_generated_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An image block without a ``filename`` field gets a generated name
    with the correct extension derived from the MIME type.
    """
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        _stub_inject(sent),
    )

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": _TINY_PNG_DATA_URI},
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    assert events == [TurnComplete(response=None)]
    uploads = attachment_cache_dir(tmp_path)
    written = list(uploads.iterdir())
    assert len(written) == 1
    # Generated name should have .png extension from the data URI MIME.
    assert written[0].suffix == ".png", (
        f"Expected .png extension, got {written[0].suffix}. "
        "MIME-to-extension mapping may be missing for image/png."
    )


@pytest.mark.asyncio
async def test_enqueue_session_message_materializes_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Steering messages with multimodal content blocks also materialize
    attachments (same path as ``run_turn``).
    """
    from omnigent.harnesses.claude_native.bridge import CLAUDE_FRAMEWORK_CONTEXT_FILE
    from omnigent.inner.native_attachments import framework_notice_block, resize_notice

    dimensions = {"width": 6000, "height": 4000}
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        _stub_inject(sent),
    )

    executor = ClaudeNativeExecutor(tmp_path)
    accepted = await executor.enqueue_session_message(
        "session-key",
        [
            {
                "type": "input_image",
                "image_url": _TINY_PNG_DATA_URI,
                "filename": "steering_img.png",
            },
            framework_notice_block(dimensions),
            {"type": "input_text", "text": "look at this"},
        ],
    )

    assert accepted is True
    assert len(sent) == 1
    injected = sent[0]["content"]
    assert "steering_img.png" in injected
    assert "look at this" in injected
    assert "downscaled" not in injected
    assert (tmp_path / CLAUDE_FRAMEWORK_CONTEXT_FILE).read_text() == resize_notice(dimensions)
    # File was written to the bridge directory.
    written = list((attachment_cache_dir(tmp_path)).iterdir())
    assert len(written) == 1
    assert written[0].name == "steering_img.png"
    assert await executor.enqueue_session_message("session-key", "follow-up")
    assert not (tmp_path / CLAUDE_FRAMEWORK_CONTEXT_FILE).exists()


@pytest.mark.asyncio
async def test_run_turn_malformed_data_uri_emits_visible_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An image block with a malformed data URI injects a visible
    could-not-load marker with the text; the turn does not error.
    """
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        _stub_inject(sent),
    )

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,NOT_VALID_BASE64!@#",
                        },
                        {"type": "input_text", "text": "still send this"},
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    # Turn completes — the bad image becomes a marker, text is injected.
    assert events == [TurnComplete(response=None)]
    assert len(sent) == 1
    assert sent[0]["content"] == ("[Attachment attachment could not be loaded]\n\nstill send this")
    # No file written for the malformed URI.
    assert not (attachment_cache_dir(tmp_path)).exists()


@pytest.mark.asyncio
async def test_run_turn_path_traversal_filename_sanitized(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A filename with path traversal components is stripped to the base name.
    """
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        _stub_inject(sent),
    )

    executor = ClaudeNativeExecutor(tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": _TINY_PNG_DATA_URI,
                            "filename": "../../.bashrc",
                        },
                    ],
                }
            ],
            tools=[],
            system_prompt="ignored",
        )
    ]

    assert events == [TurnComplete(response=None)]
    uploads = attachment_cache_dir(tmp_path)
    written = list(uploads.iterdir())
    assert len(written) == 1
    assert written[0].name == ".bashrc"
    assert written[0].parent == uploads


@pytest.mark.asyncio
@pytest.mark.parametrize("clear_during_switch", [False, True])
async def test_run_turn_applies_routed_model_before_message_under_one_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clear_during_switch: bool,
) -> None:
    """
    A routed model is switched via ``/model`` BEFORE the message, in order.

    Intelligent routing delivers the picked model on the turn (adapter maps
    ``request.model_override`` -> ``config.model``). The executor must type
    ``/model <routed>`` and then inject the message as one sequence under
    ``_inject_lock`` — never as a separate racing writer. This test records
    the call order across both injectors and asserts ``/model`` lands first,
    then the message, exactly once each. A regression that dropped the switch
    (or ran it concurrently) would fail the ordering assertion.

    The typed argument is the session's alias for the routed catalog id:
    ``/model`` rejects a bare gateway id and silently keeps the old model.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    bridge_dir = tmp_path / "bridge"
    if clear_during_switch:
        bridge_dir.mkdir()
        (bridge_dir / "bridge.json").write_text('{"active_session_id": "conv_old"}')
        monkeypatch.setenv(REQUEST_SESSION_ID_ENV_VAR, "conv_old")
    calls: list[tuple[str, str]] = []

    def fake_inject_slash_command(
        bridge_dir_arg: Path,
        *,
        command: str,
        timeout_s: float = 30.0,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        wait_for_startup: bool = False,
    ) -> None:
        """Record the ``/model`` switch keystroke and its auto_confirm flag."""
        del bridge_dir_arg, timeout_s
        assert wait_for_startup is True
        calls.append(("slash", command, auto_confirm))
        if clear_during_switch:
            (bridge_dir / "bridge.json").write_text('{"active_session_id": "conv_new"}')

    def fake_inject_user_message(
        bridge_dir_arg: Path,
        *,
        content: str,
        timeout_s: float = 30.0,
    ) -> None:
        """Record the message inject."""
        del bridge_dir_arg, timeout_s
        calls.append(("message", content))

    # No ucode profile at launch -> unknown baseline -> the routed model is
    # treated as a change and switched.
    monkeypatch.setattr(claude_native_executor, "read_launch_model", lambda _bridge: None)
    monkeypatch.setattr(
        claude_native_executor,
        "read_model_env",
        lambda _bridge: {"ANTHROPIC_DEFAULT_SONNET_MODEL": "databricks-claude-sonnet-5"},
    )
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", fake_inject_slash_command)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", fake_inject_user_message)

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "review this function"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="databricks-claude-sonnet-5"),
        )
    ]

    expected_calls = [
        # auto_confirm=True mirrors the manual picker path so the switch is
        # accepted if the CLI ever pops a confirmation dialog.
        ("slash", "/model sonnet", True),
        ("message", "review this function"),
    ]
    assert calls == (expected_calls[:1] if clear_during_switch else expected_calls)
    if clear_during_switch:
        assert len(events) == 1 and isinstance(events[0], ExecutorError)
        assert events[0].undelivered is True
        assert "no longer active after /clear" in events[0].message
    else:
        assert events == [TurnComplete(response=None)]


@pytest.mark.asyncio
async def test_run_turn_uses_the_custom_model_slot_id_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A model pinned to the custom picker slot is applied exactly."""
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    slash_calls: list[str] = []

    def fake_inject_slash_command(
        bridge_dir_arg: Path,
        *,
        command: str,
        timeout_s: float = 30.0,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        wait_for_startup: bool = False,
    ) -> None:
        del bridge_dir_arg, timeout_s, auto_confirm, confirm_hint
        slash_calls.append(command)

    monkeypatch.setattr(claude_native_executor, "read_launch_model", lambda _bridge: None)
    monkeypatch.setattr(
        claude_native_executor,
        "read_model_env",
        lambda _bridge: {
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "databricks-claude-sonnet-4-6",
            "ANTHROPIC_CUSTOM_MODEL_OPTION": "databricks-claude-sonnet-5",
        },
    )
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", fake_inject_slash_command)
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        lambda bridge_dir_arg, *, content, timeout_s=30.0: None,
    )

    executor = ClaudeNativeExecutor(tmp_path / "bridge")
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="databricks-claude-sonnet-5"),
        )
    ]

    assert slash_calls == ["/model databricks-claude-sonnet-5"]
    assert events == [TurnComplete(response=None)]


@pytest.mark.asyncio
async def test_run_turn_types_a_managed_picker_row_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A routed model of no Claude family is spelled by the pane's picker.

    A workspace-managed picker lists every served model by its own id, and
    ``/model`` takes those verbatim — but no alias pin covers them, so the
    switch was skipped and the turn ran on the launch model.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    slash_calls: list[str] = []

    def fake_inject_slash_command(
        bridge_dir_arg: Path,
        *,
        command: str,
        timeout_s: float = 30.0,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        wait_for_startup: bool = False,
    ) -> None:
        del bridge_dir_arg, timeout_s, auto_confirm, confirm_hint
        slash_calls.append(command)

    monkeypatch.setattr(claude_native_executor, "read_launch_model", lambda _bridge: None)
    monkeypatch.setattr(
        claude_native_executor,
        "read_model_env",
        lambda _bridge: {
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8[1m]",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "system.ai.claude-sonnet-4-6[1m]",
        },
    )
    monkeypatch.setattr(
        claude_native_executor,
        "read_model_picker_values",
        lambda _bridge: ["system.ai.claude-opus-4-8[1m]", "system.ai.glm-5-3"],
    )
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", fake_inject_slash_command)
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        lambda bridge_dir_arg, *, content, timeout_s=30.0: None,
    )

    executor = ClaudeNativeExecutor(tmp_path / "bridge")
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="system.ai.glm-5-3"),
        )
    ]

    assert slash_calls == ["/model system.ai.glm-5-3"]
    assert events == [TurnComplete(response=None)]


@pytest.mark.asyncio
async def test_run_turn_skips_switch_for_untranslatable_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A routed id this session can't spell fails open — message still sent.

    Typing a value ``/model`` doesn't accept leaves the pane on its old
    model while reporting success, so the switch is skipped instead.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    slash_calls: list[str] = []
    msg_calls: list[str] = []

    def fake_inject_slash_command(
        bridge_dir_arg: Path,
        *,
        command: str,
        timeout_s: float = 30.0,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        wait_for_startup: bool = False,
    ) -> None:
        del bridge_dir_arg, timeout_s, auto_confirm, confirm_hint
        slash_calls.append(command)

    def fake_inject_user_message(
        bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0
    ) -> None:
        del bridge_dir_arg, timeout_s
        msg_calls.append(content)

    monkeypatch.setattr(claude_native_executor, "read_launch_model", lambda _bridge: None)
    # Only opus is pinned, so a sonnet id has no spelling this pane accepts:
    # the bare "sonnet" alias would resolve to a vendor id the gateway rejects.
    monkeypatch.setattr(
        claude_native_executor,
        "read_model_env",
        lambda _bridge: {"ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8"},
    )
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", fake_inject_slash_command)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", fake_inject_user_message)

    executor = ClaudeNativeExecutor(tmp_path / "bridge")
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="databricks-claude-sonnet-5"),
        )
    ]

    assert slash_calls == []
    assert msg_calls == ["hello"]
    assert events == [TurnComplete(response=None)]


@pytest.mark.asyncio
async def test_run_turn_skips_switch_when_the_family_pin_drifted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A mismatched family pin must not be spoken as its alias.

    The workspace serves two opus generations and ``opus`` is pinned to the
    newer one, so ``/model opus`` would move the pane off the routed model
    while the transcript claimed it ran.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    slash_calls: list[str] = []
    msg_calls: list[str] = []

    monkeypatch.setattr(claude_native_executor, "read_launch_model", lambda _bridge: None)
    monkeypatch.setattr(
        claude_native_executor,
        "read_model_env",
        lambda _bridge: {"ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-5"},
    )
    monkeypatch.setattr(
        claude_native_executor,
        "inject_slash_command",
        lambda bridge_dir_arg, *, command, timeout_s=30.0, auto_confirm=False, confirm_hint=None: (
            slash_calls.append(command)
        ),
    )
    monkeypatch.setattr(
        claude_native_executor,
        "inject_user_message",
        lambda bridge_dir_arg, *, content, timeout_s=30.0: msg_calls.append(content),
    )

    executor = ClaudeNativeExecutor(tmp_path / "bridge")
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="databricks-claude-opus-4-8"),
        )
    ]

    assert slash_calls == []
    assert msg_calls == ["hello"]
    assert events == [TurnComplete(response=None)]


@pytest.mark.asyncio
async def test_run_turn_without_model_override_injects_message_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    No routed model -> no ``/model`` typed, message injected as before.

    A non-routing turn (config.model None) must not touch the model at all —
    typing ``/model`` on every turn would be wrong and noisy.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    bridge_dir = tmp_path / "bridge"
    slash_calls: list[str] = []
    msg_calls: list[str] = []

    def fake_inject_slash_command(
        bridge_dir_arg: Path,
        *,
        command: str,
        timeout_s: float = 30.0,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        wait_for_startup: bool = False,
    ) -> None:
        del bridge_dir_arg, timeout_s, auto_confirm, confirm_hint
        slash_calls.append(command)

    def fake_inject_user_message(
        bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0
    ) -> None:
        del bridge_dir_arg, timeout_s
        msg_calls.append(content)

    monkeypatch.setattr(claude_native_executor, "inject_slash_command", fake_inject_slash_command)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", fake_inject_user_message)

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model=None),
        )
    ]

    assert slash_calls == [], f"No /model expected without a routed model; got {slash_calls}."
    assert msg_calls == ["hi"]
    assert events == [TurnComplete(response=None)]


@pytest.mark.asyncio
async def test_run_turn_skips_model_switch_when_already_on_that_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A routed model equal to the pane's launch model types no ``/model``.

    ``read_launch_model`` reports what Claude booted with; if routing picks
    that same model there is nothing to switch, so the executor must inject
    the message only. Prevents a pointless ``/model`` (and the turn churn it
    would add) when the pane is already correct.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    bridge_dir = tmp_path / "bridge"
    slash_calls: list[str] = []
    msg_calls: list[str] = []

    def fake_inject_slash_command(
        bridge_dir_arg: Path,
        *,
        command: str,
        timeout_s: float = 30.0,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        wait_for_startup: bool = False,
    ) -> None:
        del bridge_dir_arg, timeout_s, auto_confirm, confirm_hint
        slash_calls.append(command)

    def fake_inject_user_message(
        bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0
    ) -> None:
        del bridge_dir_arg, timeout_s
        msg_calls.append(content)

    monkeypatch.setattr(
        claude_native_executor,
        "read_launch_model",
        lambda _bridge: "databricks-claude-opus-4-8",
    )
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", fake_inject_slash_command)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", fake_inject_user_message)

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="databricks-claude-opus-4-8"),
        )
    ]

    assert slash_calls == [], f"No /model expected when already on that model; got {slash_calls}."
    assert msg_calls == ["hello"]
    assert events == [TurnComplete(response=None)]


@pytest.mark.asyncio
async def test_routed_model_switch_waits_for_the_next_idle_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A busy pane gets no ``/model``: Claude Code would queue it, so its confirmation
    Enter would land blind. The message still goes in, and the next idle turn switches.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    calls: list[tuple[str, str]] = []
    busy = True

    def fake_inject_slash_command(
        bridge_dir_arg: Path,
        *,
        command: str,
        timeout_s: float = 30.0,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        wait_for_startup: bool = False,
    ) -> None:
        """Every ``/model`` keystroke and its confirmation Enter go through here."""
        del bridge_dir_arg, timeout_s, auto_confirm, confirm_hint, wait_for_startup
        calls.append(("slash", command))

    def fake_inject_user_message(
        bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0
    ) -> None:
        del bridge_dir_arg, timeout_s
        calls.append(("message", content))

    monkeypatch.setattr(claude_native_executor, "read_launch_model", lambda _bridge: None)
    monkeypatch.setattr(
        claude_native_executor,
        "read_model_env",
        lambda _bridge: {"ANTHROPIC_DEFAULT_SONNET_MODEL": "databricks-claude-sonnet-5"},
    )
    monkeypatch.setattr(claude_native_executor, "has_running_turn", lambda *_a, **_k: busy)
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", fake_inject_slash_command)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", fake_inject_user_message)
    executor = ClaudeNativeExecutor(tmp_path / "bridge")

    async def routed_turn(text: str) -> list[object]:
        return [
            event
            async for event in executor.run_turn(
                messages=[{"role": "user", "content": text}],
                tools=[],
                system_prompt="",
                config=ExecutorConfig(model="databricks-claude-sonnet-5"),
            )
        ]

    assert await routed_turn("steer while busy") == [TurnComplete(response=None)]
    assert calls == [("message", "steer while busy")]
    assert executor._applied_model is None
    busy = False
    assert await routed_turn("next idle turn") == [TurnComplete(response=None)]
    assert calls[1:] == [("slash", "/model sonnet"), ("message", "next idle turn")]
    assert executor._applied_model == "databricks-claude-sonnet-5"


@pytest.mark.asyncio
async def test_a_routed_first_message_switches_the_model_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    The replay of a routed first message must not re-issue ``/model``.

    First-message routing blocks the prompt, types the switch itself, then
    replays the prompt with the same ``model_override``. Seeding the baseline
    from ``launch_model`` (written once at bridge prepare) made the replay
    compare against the PRE-switch model and type a second, redundant
    ``/model`` — visible in the transcript ahead of the very first turn.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    bridge_dir = tmp_path / "bridge"
    slash_calls: list[str] = []
    msg_calls: list[str] = []

    def fake_inject_slash_command(bridge_dir_arg: Path, *, command: str, **kwargs: object) -> None:
        del bridge_dir_arg, kwargs
        slash_calls.append(command)

    def fake_inject_user_message(
        bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0
    ) -> None:
        del bridge_dir_arg, timeout_s
        msg_calls.append(content)

    # The launch model is stale — the turn router already moved the pane, and
    # only the statusLine capture knows it.
    monkeypatch.setattr(
        claude_native_executor,
        "read_launch_model",
        lambda _bridge: "databricks-claude-sonnet-5",
    )
    monkeypatch.setattr(
        claude_native_executor,
        "read_claude_status_model",
        lambda _bridge: "claude-opus-4-8",
    )
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", fake_inject_slash_command)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", fake_inject_user_message)

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="databricks-claude-opus-4-8"),
        )
    ]

    assert slash_calls == [], (
        f"The router already switched the pane; the replay must type nothing. Got {slash_calls}."
    )
    assert msg_calls == ["hello"]
    assert events == [TurnComplete(response=None)]


@pytest.mark.asyncio
async def test_run_turn_reaps_tmux_before_reporting_prompt_timeout(
    monkeypatch: pytest.MonkeyPatch,
    advertised_claude_bridge: Path,
) -> None:
    """A readiness timeout cannot leave a failed turn's pane alive."""
    bridge_dir = advertised_claude_bridge
    killed: list[Path] = []

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise ClaudePromptTimeout("terminal did not become ready")

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda bridge_dir_arg, **_kw: killed.append(bridge_dir_arg),
    )

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
        )
    ]

    assert killed == [bridge_dir]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)


@pytest.mark.asyncio
async def test_pre_paste_timeout_preserves_a_live_pane_with_an_unreadable_tracker(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path
) -> None:
    monkeypatch.setattr(claude_bridge, "_claude_turn_running", lambda *_: None)
    monkeypatch.setattr(
        claude_bridge, "_claude_pane_state", lambda *_: claude_bridge._ClaudePaneState(alive=True)
    )

    def fail_inject(*_args: object, **_kwargs: object) -> None:
        raise ClaudePromptTimeout("terminal did not become ready")

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda *_args, **_kwargs: pytest.fail("pane reaped"),
    )
    events = [
        event
        async for event in ClaudeNativeExecutor(advertised_claude_bridge).run_turn(
            [{"role": "user", "content": "follow-up"}], [], ""
        )
    ]
    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert events[0].undelivered and events[0].preserve_session


@pytest.mark.asyncio
async def test_run_turn_marks_its_timeout_reap_as_an_expected_close(
    monkeypatch: pytest.MonkeyPatch,
    advertised_claude_bridge: Path,
) -> None:
    """
    The runner must read the reap as Omnigent's close, not a terminal crash.

    The pane is alive when the readiness wait times out, and the reap ends it
    moments before the runner would otherwise report the exit as a failure.
    The turn's own error is the one failure the person should see.
    """
    kill_flags: list[bool] = []

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise ClaudePromptTimeout("terminal did not become ready")

    def record_kill(bridge_dir_arg: Path, *, expected_close: bool = False, **_kw: object) -> None:
        del bridge_dir_arg
        kill_flags.append(expected_close)

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(claude_native_executor, "kill_session", record_kill)

    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
        )
    ]

    assert kill_flags == [True]
    assert isinstance(events[0], ExecutorError)


@pytest.mark.asyncio
async def test_run_turn_does_not_mark_a_pane_that_exited_on_its_own(
    monkeypatch: pytest.MonkeyPatch,
    advertised_claude_bridge: Path,
) -> None:
    """A pane that already exited was not closed by Omnigent, so its exit still counts."""
    kill_flags: list[bool] = []

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise ClaudeTerminalExited("terminal exited", exit_status="1")

    def record_kill(bridge_dir_arg: Path, *, expected_close: bool = False, **_kw: object) -> None:
        del bridge_dir_arg
        kill_flags.append(expected_close)

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(claude_native_executor, "kill_session", record_kill)

    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
        )
    ]

    assert kill_flags == [False]


@pytest.mark.asyncio
async def test_run_turn_keeps_the_pane_when_a_terminal_dialog_blocks_delivery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A dialog holding the terminal fails the turn without reaping the pane.

    The person answers the dialog in the embedded terminal and resends, so
    killing the pane would destroy the very thing they need. Only readiness
    timeouts reap. The gate raised before anything was typed, so the error
    is classified undelivered and the sender's queued copy is settled.
    """
    bridge_dir = tmp_path / "bridge"
    killed: list[Path] = []

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise ClaudeTerminalDialog(
            "Claude Code is waiting for an answer in its terminal "
            "(New MCP server found in this project: e2e-noop), so the message was not delivered."
        )

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda bridge_dir_arg, *, timeout_s, expected_close=False: killed.append(bridge_dir_arg),
    )

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
        )
    ]

    assert killed == []
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "waiting for an answer" in events[0].message
    assert events[0].undelivered is True


@pytest.mark.asyncio
async def test_run_turn_reports_a_refused_routed_model_switch_as_undelivered(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A ``/model`` switch refused at an occupied input box fails the turn as undelivered.

    ``inject_slash_command`` raises :class:`ClaudeTerminalDialog` instead of
    typing into a surface Escape cannot clear (wrapper output before the
    input box mounts, a hintless confirmation). The routed switch runs before
    the message, so nothing has reached Claude Code: the message must not be
    injected behind it, the pane stays alive for the person to clear the
    surface, and the error is classified undelivered so the sender's queued
    copy is settled rather than lost on reload.
    """
    monkeypatch.delenv(REQUEST_SESSION_ID_ENV_VAR, raising=False)
    bridge_dir = tmp_path / "bridge"
    messages: list[str] = []
    killed: list[Path] = []

    def refuse_slash_command(bridge_dir_arg: Path, *, command: str, **kwargs: object) -> None:
        """Refuse the switch the way the bridge does at a surface Escape cannot clear."""
        del bridge_dir_arg, kwargs
        raise ClaudeTerminalDialog(
            f"Claude Code's input box is occupied by an overlay, so the command was "
            f"not sent ({command})."
        )

    def record_message(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        """Record a message inject that must never happen."""
        del bridge_dir_arg, timeout_s
        messages.append(content)

    monkeypatch.setattr(claude_native_executor, "read_launch_model", lambda _bridge: None)
    monkeypatch.setattr(
        claude_native_executor,
        "read_model_env",
        lambda _bridge: {"ANTHROPIC_DEFAULT_SONNET_MODEL": "databricks-claude-sonnet-5"},
    )
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", refuse_slash_command)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", record_message)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda bridge_dir_arg, *, timeout_s, expected_close=False: killed.append(bridge_dir_arg),
    )

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "review this function"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="databricks-claude-sonnet-5"),
        )
    ]

    assert messages == [], f"No message may follow a refused switch; got {messages}."
    assert killed == []
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert "occupied by an overlay" in error.message
    assert error.undelivered is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("submitted", "refusal"),
    [
        (False, "pending_prompt"),
        (True, "pending_prompt"),
        (True, "draft_persisted"),
        (True, "capture_lost"),
        (False, "missing_target"),
    ],
    ids=["before_submit", "after_submit", "draft_not_accepted", "capture_lost", "missing_target"],
)
async def test_run_turn_preserves_refused_input_but_keeps_post_submit_failures_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    submitted: bool,
    refusal: str,
) -> None:
    """
    Refusals preserve input; a prompt after Enter may belong to its accepted turn.
    """
    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    empty_composer = "──────\n❯ \n──────\n"
    draft_composer = "──────\n❯ review this function\n──────\n"
    pane = empty_composer
    enters = 0
    prompt_pending = False
    killed: list[Path] = []

    def run_tmux(args: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal pane, enters, prompt_pending
        if args[-1] == "Space" or ("send-keys" in args and "-l" in args):
            pane = empty_composer
        elif "paste-buffer" in args:
            pane = draft_composer
            prompt_pending = not submitted
        elif args[-1] == "Enter":
            # The draft stays visible, so submit verification looks to retry.
            enters += 1
            prompt_pending = refusal == "pending_prompt"
            if refusal == "capture_lost":
                pane = ""
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    if refusal == "missing_target":
        wait_for_target = claude_bridge._wait_for_tmux_info
        monkeypatch.setattr(
            claude_bridge,
            "_wait_for_tmux_info",
            lambda directory, **_kwargs: wait_for_target(directory, timeout_s=0.0),
        )
    else:
        claude_bridge.write_tmux_target(
            bridge_dir, socket_path=Path("/unused/socket"), tmux_target="main"
        )
        claude_bridge.record_hook_event(
            bridge_dir, {"hook_event_name": "UserPromptSubmit", "session_id": "claude-session"}
        )
    monkeypatch.setattr(claude_bridge, "_restore_occupied_input", lambda *_a, **_k: None)
    monkeypatch.setattr(claude_bridge, "_wait_for_claude_prompt_ready", lambda *_a, **_k: None)
    monkeypatch.setattr("subprocess.run", run_tmux)
    monkeypatch.setattr(claude_bridge, "_capture_pane", lambda *_a: pane)
    monkeypatch.setattr(claude_bridge, "_has_approval_wait", lambda _bridge: prompt_pending)
    monkeypatch.setattr(claude_bridge, "_PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr(claude_bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(claude_bridge, "_SUBMIT_RETRY_INTERVAL_S", 0.0)
    monkeypatch.setattr(claude_bridge, "_SUBMIT_VERIFY_TIMEOUT_S", 0.01)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda bridge_dir_arg, *, timeout_s, expected_close=False: killed.append(bridge_dir_arg),
    )

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "review this function"}],
            tools=[],
            system_prompt="",
        )
    ]

    if refusal == "draft_persisted":
        assert enters >= 1
        assert pane == draft_composer
    else:
        assert enters == int(submitted)
    assert killed == []
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    expected_detail = {
        "pending_prompt": "waiting for an explicit answer",
        "draft_persisted": "draft is still in the input box",
        "capture_lost": "Delivery of the pasted message could not be confirmed.",
        "missing_target": "tmux target is not advertised",
    }[refusal]
    assert expected_detail in error.message
    assert error.undelivered is (refusal == "missing_target")
    if refusal != "missing_target":
        assert error.code == "claude_delivery_unconfirmed"
        assert error.preserve_session


@pytest.mark.asyncio
async def test_run_turn_keeps_the_pane_when_a_sign_in_prompt_blocks_delivery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A launcher sign-in prompt fails the turn with the link and leaves the pane.

    The person signs in from the card's link and the launcher continues into
    Claude Code on its own; reaping the pane would destroy that prompt. The
    error carries the semantic code, headline and next step.
    """
    bridge_dir = tmp_path / "bridge"
    killed: list[Path] = []

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise ClaudeSignInPending(
            "Claude Code is waiting for a sign-in in this session's terminal, "
            "so the message was not delivered.",
            title="Claude Code can't start until you sign in to Databricks",
            remediation="Open https://signin.example.com/device and enter code HQ7M-2KPD.",
        )

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda bridge_dir_arg, *, timeout_s, expected_close=False: killed.append(bridge_dir_arg),
    )

    executor = ClaudeNativeExecutor(bridge_dir)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
        )
    ]

    assert killed == []
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert error.code == "databricks_sign_in_pending"
    assert error.title == "Claude Code can't start until you sign in to Databricks"
    assert error.remediation is not None
    assert "HQ7M-2KPD" in error.remediation
    # The gate failed before the prompt was typed: the message never reached Claude Code.
    assert error.undelivered is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exit_status", "expect_error_level"),
    [("0", False), ("1", True), ("137", True), (None, True)],
)
async def test_run_turn_logs_a_closed_terminal_below_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    exit_status: str | None,
    expect_error_level: bool,
) -> None:
    """
    Closing Claude Code is not an Omnigent defect, so it is not an ERROR.

    Claude Code exits 0 on ``/quit`` or a closed window. Every turn sent
    afterwards must still fail — the pane is gone — but logging that as an
    ERROR reports the person's own teardown as a mid-session failure. A
    pane that died on its own (any other wait-status, or none recorded)
    keeps the ERROR and its traceback.
    """
    bridge_dir = tmp_path / "bridge"

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise ClaudeTerminalExited(
            "The Claude Code terminal has exited, so the message was not delivered.",
            exit_status=exit_status,
        )

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda bridge_dir_arg, *, timeout_s, expected_close=False: None,
    )

    with caplog.at_level(logging.WARNING, logger="omnigent.inner.claude_native_executor"):
        events = [
            event
            async for event in ClaudeNativeExecutor(bridge_dir).run_turn(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                system_prompt="",
            )
        ]

    # The turn still fails: the pane is gone either way.
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].undelivered is True

    records = [r for r in caplog.records if "terminal exited" in r.getMessage()]
    assert len(records) == 1
    assert (records[0].levelno == logging.ERROR) is expect_error_level
    # A traceback only earns its place when something actually broke.
    assert bool(records[0].exc_info) is expect_error_level


@pytest.mark.asyncio
async def test_delivery_watchdog_after_paste_reports_unconfirmed_and_preserves_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_PASTE_SETTLE_S", 0.0)
    claude_bridge.write_tmux_target(
        bridge_dir, socket_path=Path("/tmp/example/tmux.sock"), tmux_target="claude:0.0"
    )
    visible = "────────────────\n❯\n────────────────\n"
    loop = asyncio.get_running_loop()
    reaped: list[Path] = []
    submits = 0
    watchdog = asyncio.timeout(3)

    def run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal visible, submits
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=visible, stderr="")
        if "paste-buffer" in cmd:
            visible = "────────────────\n❯ hello from the web\n────────────────\n"
        if cmd[-1] == "Enter":
            submits += 1
            visible = ""
            loop.call_soon_threadsafe(watchdog.reschedule, loop.time())
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr(
        claude_native_executor, "kill_session", lambda directory, **_kw: reaped.append(directory)
    )
    async with watchdog:
        try:
            events = [
                event
                async for event in ClaudeNativeExecutor(bridge_dir).run_turn(
                    [{"role": "user", "content": "hello from the web"}], [], ""
                )
            ]
        finally:
            assert reaped == [], "The watchdog reaped the pane after typing began."

    assert submits == 1
    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert events[0].code == "claude_delivery_unconfirmed"
    assert events[0].preserve_session and not events[0].undelivered


@pytest.mark.asyncio
async def test_readiness_deadline_bounds_executor_lock_wait(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path
) -> None:
    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    monkeypatch.setattr(claude_bridge, "MESSAGE_READINESS_TIMEOUT_S", 0.01)
    async with executor._inject_lock, asyncio.timeout(1):
        events = [
            event
            async for event in executor.run_turn([{"role": "user", "content": "queued"}], [], "")
        ]
        assert executor._inject_lock.locked()
    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert events[0].undelivered and "readiness wait expired" in events[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        "transcript-and-prompt",
        "transcript-only",
        "queued-mid-turn",
        "matching-hook",
        "no-receipt",
        "foreign-queued",
        "foreign-hook",
        "stale-hook",
        "tmux-unavailable",
        "paste-timeout",
    ],
)
async def test_hidden_composer_after_paste_settles_without_reaping_or_replaying(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path, outcome: str
) -> None:
    bridge_dir = advertised_claude_bridge
    content = "review the change from this session"
    native_id = "claude-session"
    transcript = bridge_dir / "session.jsonl"
    claude_bridge.record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": native_id,
            "transcript_path": str(transcript),
        },
    )
    now = 0.0
    receipt_written = False
    mutations: list[str] = []

    def advance(delay: float) -> None:
        nonlocal now
        now += delay

    def write_transcript_receipt() -> None:
        nonlocal receipt_written
        transcript.write_text(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": native_id,
                    "uuid": "receipt",
                    "message": {"role": "user", "content": content},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        receipt_written = True

    def run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal receipt_written
        pane = ""
        if "capture-pane" in cmd:
            if not mutations:
                pane = "────────────────\n❯ \n────────────────\n"
            elif outcome == "transcript-only" and not receipt_written and now >= 2.0:
                write_transcript_receipt()
            elif (
                outcome in {"queued-mid-turn", "foreign-queued"}
                and not receipt_written
                and now >= 2.0
            ):
                # Claude Code records a prompt submitted mid-turn as queued, not as a user record.
                receipt_written = True
                queued = content if outcome == "queued-mid-turn" else "<task-notification>"
                transcript.write_text(
                    json.dumps(
                        {
                            "type": "queue-operation",
                            "operation": "enqueue",
                            "sessionId": native_id,
                            "content": queued,
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
            elif (
                outcome in {"matching-hook", "foreign-hook"} and not receipt_written and now >= 2.0
            ):
                receipt_written = True
                claude_bridge.record_hook_event(
                    bridge_dir,
                    {
                        "hook_event_name": "UserPromptSubmit",
                        "session_id": native_id,
                        "prompt": content if outcome == "matching-hook" else "different text",
                    },
                )
        elif cmd[-1] == "#{?pane_id,#{pane_dead} #{pane_dead_status},missing}":
            return SimpleNamespace(
                returncode=int(outcome == "tmux-unavailable"), stdout="0", stderr=""
            )
        elif "paste-buffer" in cmd:
            mutations.append("paste")
            if outcome == "paste-timeout":
                raise subprocess.TimeoutExpired(cmd, timeout=3.0)
        elif "load-buffer" in cmd and outcome == "stale-hook":
            claude_bridge.record_hook_event(
                bridge_dir,
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": native_id,
                    "prompt": content,
                },
            )
        elif cmd[-1] == "Enter":
            mutations.append("submit")
        return SimpleNamespace(returncode=0, stdout=pane, stderr="")

    def pending_prompt(_bridge: Path) -> bool:
        if not mutations or now < 2.0 or outcome != "transcript-and-prompt":
            return False
        if not receipt_written:
            write_transcript_receipt()
        return True

    async def allow_paste(_deadline: float) -> bool:
        return True

    monkeypatch.setattr(
        claude_bridge,
        "time",
        SimpleNamespace(monotonic=lambda: now, sleep=advance, time=time.time),
    )
    monkeypatch.setattr(claude_bridge, "MESSAGE_READINESS_TIMEOUT_S", 3.0)
    monkeypatch.setattr(claude_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(claude_bridge, "has_pending_user_prompt", pending_prompt)
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda *_args, **_kwargs: pytest.fail("pane reaped"),
    )
    events = [
        event
        async for event in ClaudeNativeExecutor(bridge_dir).run_turn(
            [{"role": "user", "content": content}],
            [],
            "",
            config=ExecutorConfig(claim_native_delivery=allow_paste),
        )
    ]

    assert mutations == ["paste"]
    if outcome in {"matching-hook", "transcript-and-prompt", "transcript-only", "queued-mid-turn"}:
        assert receipt_written and now < 3.0
        # Claude's own record of the claimed paste is submit evidence.
        assert events == [TurnComplete(response=None, input_received=True)]
        monkeypatch.setattr(claude_bridge, "_claude_turn_running", lambda *_: None)
        # Same gate the runner uses for FIFO when the working pane cannot report its turn.
        assert claude_bridge.has_running_turn(
            bridge_dir, unknown_is_busy=claude_bridge.claude_pane_has_accepted_input(bridge_dir)
        )
    else:
        if outcome != "paste-timeout":
            assert now == pytest.approx(3.0, abs=0.3)
        assert len(events) == 1 and isinstance(events[0], ExecutorError)
        assert events[0].code == "native_input_delivery_uncertain"
        assert events[0].preserve_session and not events[0].undelivered


@pytest.mark.asyncio
async def test_cancelled_delivery_cannot_reap_a_pane_advertised_during_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    started, release = threading.Event(), threading.Event()
    kills: list[list[str]] = []

    def inject() -> None:
        started.set()
        assert release.wait(5)
        claude_bridge._check_injection_cancelled()

    def run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if "kill-session" in cmd:
            kills.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    executor = ClaudeNativeExecutor(bridge_dir)
    task = asyncio.create_task(executor._inject(inject))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        claude_bridge.write_tmux_target(
            bridge_dir, socket_path=tmp_path / "successor.sock", tmux_target="claude:0.0"
        )
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert kills == []


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_outcome", ["submit-confirmed", "submit-blind", "interrupted"])
async def test_stop_during_a_paste_reports_uncertain_only_when_the_worker_did_not_confirm(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path, worker_outcome: str
) -> None:
    loop = asyncio.get_running_loop()
    pasted = asyncio.Event()
    kills: list[Path] = []

    def inject(*_args: object, **_kwargs: object) -> bool:
        paste_started = claude_bridge._INJECTION_PASTE_STARTED.get()
        cancel_event = claude_bridge._INJECTION_CANCEL_EVENT.get()
        assert paste_started is not None and cancel_event is not None
        paste_started.set()
        loop.call_soon_threadsafe(pasted.set)
        # Stop lands while the worker is finishing the submit check.
        assert cancel_event.wait(5)
        if worker_outcome == "interrupted":
            claude_bridge._check_injection_cancelled()
        # A blind Enter returns normally without submit evidence.
        return worker_outcome == "submit-confirmed"

    monkeypatch.setattr(claude_native_executor, "inject_user_message", inject)
    monkeypatch.setattr(
        claude_native_executor, "kill_session", lambda bridge_dir, **_: kills.append(bridge_dir)
    )
    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    events: list[Any] = []

    async def deliver() -> None:
        async for event in executor.run_turn([{"role": "user", "content": "hello"}], [], ""):
            events.append(event)

    task = asyncio.create_task(deliver())
    try:
        async with asyncio.timeout(5):
            await pasted.wait()
            task.cancel()
            if worker_outcome == "submit-confirmed":
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    if worker_outcome == "submit-confirmed":
        # Delivered: only the Stop stands, with no "delivery uncertain" card.
        assert events == []
    else:
        assert len(events) == 1 and isinstance(events[0], ExecutorError)
        assert events[0].code == "claude_delivery_unconfirmed"
        assert events[0].preserve_session and not events[0].undelivered
    assert kills == []
    assert not executor._inject_lock.locked()


@pytest.mark.asyncio
async def test_busy_pane_refusal_returns_the_message_to_the_runner_queue(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path
) -> None:
    kills: list[Path] = []

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise claude_bridge.ClaudeInputBoxBusy("Claude Code's input box is hidden while it works.")

    monkeypatch.setattr(claude_native_executor, "inject_user_message", refuse)
    monkeypatch.setattr(
        claude_native_executor, "kill_session", lambda bridge_dir, **_: kills.append(bridge_dir)
    )
    executor = ClaudeNativeExecutor(advertised_claude_bridge)

    events = [
        event async for event in executor.run_turn([{"role": "user", "content": "hello"}], [], "")
    ]

    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert events[0].code == "claude_input_busy"
    assert events[0].undelivered and events[0].preserve_session
    assert kills == []


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["socket", "native-session"])
async def test_prompt_timeout_rechecks_ownership_when_reaping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    advertised_claude_bridge: Path,
    replacement: str,
) -> None:
    bridge_dir = advertised_claude_bridge
    claude_bridge.record_hook_event(
        bridge_dir, {"hook_event_name": "SessionStart", "session_id": "first-native-session"}
    )
    executor = ClaudeNativeExecutor(bridge_dir)
    reap = executor._reap_failed_turn
    kills: list[list[str]] = []

    def fail_inject(*_args: object, **_kwargs: object) -> None:
        raise ClaudePromptTimeout("terminal did not become ready")

    def replace_pane_and_reap(*args: Any, **kwargs: Any) -> str | None:
        if replacement == "socket":
            claude_bridge.write_tmux_target(
                bridge_dir, socket_path=tmp_path / "successor.sock", tmux_target="claude:0.0"
            )
        else:
            claude_bridge.record_hook_event(
                bridge_dir,
                {"hook_event_name": "SessionStart", "session_id": "successor-native-session"},
            )
        return reap(*args, **kwargs)

    def run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if "kill-session" in cmd:
            kills.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(executor, "_reap_failed_turn", replace_pane_and_reap)
    monkeypatch.setattr("subprocess.run", run)
    events = [
        event async for event in executor.run_turn([{"role": "user", "content": "hello"}], [], "")
    ]

    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert events[0].undelivered
    assert kills == []


@pytest.mark.asyncio
async def test_prompt_timeout_cleanup_skips_busy_lock_and_checks_owner_under_lock(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path
) -> None:
    from filelock import Timeout as FileLockTimeout

    bridge_dir = advertised_claude_bridge
    metadata = claude_bridge.native_bridge_common
    executor = ClaudeNativeExecutor(bridge_dir)
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    locked = asyncio.Event()
    release = threading.Event()
    forced_release = threading.Event()
    kills: list[str] = []

    def hold_metadata_lock() -> None:
        with metadata.bridge_dir_preparation_lock(bridge_dir):
            loop.call_soon_threadsafe(locked.set)
            # Hold until the turn ends; the bound only breaks a loop stalled on this lock.
            if not release.wait(30):
                forced_release.set()

    def fail_inject(*_args: object, **_kwargs: object) -> None:
        raise ClaudePromptTimeout("terminal did not become ready")

    async def failed_turn() -> None:
        events = [
            event
            async for event in executor.run_turn([{"role": "user", "content": "hello"}], [], "")
        ]
        assert len(events) == 1 and isinstance(events[0], ExecutorError)
        assert events[0].undelivered

    def assert_metadata_locked() -> None:
        assert threading.get_ident() != loop_thread
        assert executor._inject_lock.locked()
        with pytest.raises(FileLockTimeout):
            with metadata._bridge_dir_lock(bridge_dir).acquire(timeout=0):
                pass

    def kill(_socket: str, target: str, _expected_close: bool) -> None:
        kills.append(target)

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(claude_bridge, "_kill_tmux_session", kill)
    writer = asyncio.create_task(asyncio.to_thread(hold_metadata_lock))
    try:
        await asyncio.wait_for(locked.wait(), timeout=5)
        await failed_turn()
        # The turn ended while the lock was still held, and its cleanup skipped the pane.
        assert not forced_release.is_set()
        assert kills == []
    finally:
        release.set()
        await writer

    read_owner = claude_bridge.read_delivery_owner

    def read_locked_owner(directory: Path) -> claude_bridge.ClaudeDeliveryOwner | None:
        assert_metadata_locked()
        return read_owner(directory)

    def kill_locked(socket_path: str, target: str, expected_close: bool) -> None:
        assert_metadata_locked()
        kill(socket_path, target, expected_close)

    monkeypatch.setattr(claude_bridge, "read_delivery_owner", read_locked_owner)
    monkeypatch.setattr(claude_bridge, "_kill_tmux_session", kill_locked)
    await failed_turn()
    assert len(kills) == 1


@pytest.mark.asyncio
async def test_inband_cancellation_after_paste_reports_unconfirmed_to_runner(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path
) -> None:
    from omnigent.entities.subagent_retry import InputExecutionReceipt
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext, _format_sse_event
    from omnigent.server.schemas import (
        CreateResponseRequest,
        HarnessStreamEvent,
        InputExecutionClaimEvent,
    )

    events: asyncio.Queue[HarnessStreamEvent | None] = asyncio.Queue()
    ctx = TurnContext("resp_example", events, asyncio.Event(), session_id="conv_example")
    ctx._push_injection(
        CreateResponseRequest(
            model="example",
            input="hello from the web",
            injection_id="inj_example",
            input_id="input_example",
            input_admission_required=True,
        )
    )
    loop = asyncio.get_running_loop()
    pasted = asyncio.Event()
    submits = 0

    def run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal submits
        if "capture-pane" in cmd:
            return SimpleNamespace(
                returncode=0, stdout="──────────────\n❯\n──────────────\n", stderr=""
            )
        if "paste-buffer" in cmd:
            cancelled = claude_bridge._INJECTION_CANCEL_EVENT.get()
            assert cancelled is not None
            loop.call_soon_threadsafe(pasted.set)
            assert cancelled.wait(3)
        if cmd[-1] == "Enter":
            submits += 1
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="main")
    watcher = asyncio.create_task(adapter._watch_injections(ctx, executor))
    try:
        async with asyncio.timeout(2):
            claim = await events.get()
            assert isinstance(claim, InputExecutionClaimEvent)
            assert claim.claim.boundary == "injection_reserve"
            assert ctx._complete_input_claim(
                claim.claim_id, InputExecutionReceipt(state="reserved", reason="reserved")
            )
            await pasted.wait()
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher
    finally:
        if not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    assert submits == 0
    event = events.get_nowait()
    assert event is not None
    frame = _format_sse_event(event).split(b"data: ", 1)[1]
    payload = json.loads(frame)
    assert payload["type"] == "injection.unconfirmed"
    assert payload["injection_id"] == "inj_example"
    assert events.empty()


@pytest.mark.asyncio
async def test_inband_cancellation_before_paste_does_not_report_consumed(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path
) -> None:
    from omnigent.entities.subagent_retry import InputExecutionReceipt
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import (
        CreateResponseRequest,
        HarnessStreamEvent,
        InjectionUnconfirmedEvent,
        InputExecutionClaimEvent,
    )

    events: asyncio.Queue[HarnessStreamEvent | None] = asyncio.Queue()
    ctx = TurnContext("resp_example", events, asyncio.Event(), session_id="conv_example")
    ctx._push_injection(
        CreateResponseRequest(
            model="example",
            input="hello from the web",
            injection_id="inj_example",
            input_id="input_example",
            input_admission_required=True,
        )
    )
    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="main")
    enqueue_started = asyncio.Event()

    async def wait_before_paste(*_args: object) -> bool:
        enqueue_started.set()
        await asyncio.Future()
        raise AssertionError("a pre-paste cancellation was expected")

    monkeypatch.setattr(executor, "enqueue_session_message", wait_before_paste)
    watcher = asyncio.create_task(adapter._watch_injections(ctx, executor))
    try:
        async with asyncio.timeout(5):
            claim = await events.get()
            assert isinstance(claim, InputExecutionClaimEvent)
            assert claim.claim.boundary == "injection_reserve"
            assert ctx._complete_input_claim(
                claim.claim_id, InputExecutionReceipt(state="reserved", reason="reserved")
            )
            await enqueue_started.wait()
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher
    finally:
        if not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    event = events.get_nowait()
    assert isinstance(event, InjectionUnconfirmedEvent)
    assert event.injection_id == "inj_example"
    assert events.empty()


@pytest.mark.asyncio
async def test_failed_worker_submission_cannot_deliver_after_reporting_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pool = ThreadPoolExecutor(max_workers=2)
    asyncio.get_running_loop().set_default_executor(pool)
    occupied = threading.Event()
    release = threading.Event()
    delivered: list[str] = []

    def occupy_worker() -> None:
        occupied.set()
        assert release.wait(budget(10))

    existing = pool.submit(occupy_worker)
    assert occupied.wait(budget(2))
    executor = ClaudeNativeExecutor(tmp_path / "bridge")
    try:
        with monkeypatch.context() as patch:
            # submit queues the callback before attempting to grow the pool.
            patch.setattr(
                pool,
                "_adjust_thread_count",
                Mock(side_effect=RuntimeError("can't start new thread")),
            )
            with pytest.raises(RuntimeError, match="can't start new thread"):
                await executor._inject(lambda: delivered.append("rejected message"))
    finally:
        release.set()
        existing.result(timeout=budget(2))
        pool.shutdown(wait=True)

    assert delivered == [], "a failed submission must not type into the pane later"


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["message", "steering", "model"])
@pytest.mark.parametrize("watchdog", [False, True])
async def test_cancelled_delivery_drains_worker_before_unlocking(
    monkeypatch: pytest.MonkeyPatch,
    advertised_claude_bridge: Path,
    delivery: str,
    watchdog: bool,
) -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    commands: list[tuple[str, ...]] = []
    reaped: list[Path] = []

    def capture(socket_path: str, tmux_target: str) -> str:
        started.set()
        assert release.wait(5), "test did not release the in-flight capture"
        return "────────────────\n❯ \n────────────────\n"

    def inject(*args: Any, **kwargs: Any) -> None:
        try:
            claude_bridge._wait_for_claude_prompt_ready("/tmp/sock", "main", timeout_s=30)
            claude_bridge._run_tmux("/tmp/sock", "send-keys", "late message", "Enter")
        finally:
            finished.set()

    def reap(bridge_dir: Path, **_kwargs: object) -> None:
        assert finished.is_set()
        claude_bridge._check_injection_cancelled()
        reaped.append(bridge_dir)

    def run(cmd: list[str], **kwargs: Any) -> Any:
        commands.append(tuple(cmd))
        raise AssertionError("cancelled delivery sent keystrokes")

    monkeypatch.setattr(claude_bridge, "_capture_pane", capture)
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr(claude_native_executor, "inject_user_message", inject)
    monkeypatch.setattr(claude_native_executor, "inject_slash_command", inject)
    monkeypatch.setattr(claude_native_executor, "kill_session", reap)
    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    monkeypatch.setattr(
        executor, "_model_command_arg", lambda model: "sonnet" if delivery == "model" else None
    )

    async def deliver() -> None:
        async with asyncio.timeout(0.1 if watchdog else 5):
            if delivery == "steering":
                await executor.enqueue_session_message("session", "hello")
            else:
                async for _event in executor.run_turn(
                    messages=[{"role": "user", "content": "hello"}],
                    tools=[],
                    system_prompt="",
                ):
                    raise AssertionError("cancelled turn emitted a completion")

    task = asyncio.create_task(deliver())
    try:
        assert await asyncio.to_thread(started.wait, 2)
        if not watchdog:
            task.cancel()
        async with asyncio.timeout(2):
            while not task.cancelling():
                await asyncio.sleep(0.005)
        await asyncio.sleep(0)
        assert not task.done()
        assert executor._inject_lock.locked()
        if not watchdog:
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        await asyncio.wait({task}, timeout=2)
        assert task.done(), "cancelled delivery did not finish after its capture was released"
        with pytest.raises(TimeoutError if watchdog else asyncio.CancelledError):
            task.result()
        assert finished.is_set()
        assert not executor._inject_lock.locked()
        assert reaped == [advertised_claude_bridge]
        assert commands == []
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.wait({task})
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            task.result()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [RuntimeError("tmux send-keys failed"), ClaudeDeliveryUnconfirmed("paste unconfirmed")],
)
async def test_run_turn_does_not_reap_unrelated_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: RuntimeError,
) -> None:
    """Only the readiness failure that terminalizes the turn triggers cleanup."""
    killed: list[Path] = []

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise error

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda *args, **kwargs: killed.append(args[0]),
    )

    executor = ClaudeNativeExecutor(tmp_path / "bridge")
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
        )
    ]

    assert killed == []
    assert isinstance(events[0], ExecutorError)
    assert events[0].message == str(error)
    # An unconfirmed paste may already be queued or running: never requeue it.
    assert events[0].undelivered is False
    assert events[0].preserve_session is isinstance(error, ClaudeDeliveryUnconfirmed)
    if isinstance(error, ClaudeDeliveryUnconfirmed):
        assert events[0].code == "claude_delivery_unconfirmed"
        assert events[0].title == "Claude delivery is unconfirmed"
        assert events[0].remediation


@pytest.mark.asyncio
async def test_live_steer_reports_an_unconfirmed_paste_as_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A live-steered paste Claude may hold must not return to the runner for replay."""
    attempts: list[str] = []

    def unconfirmed(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, timeout_s
        attempts.append(content)
        raise ClaudeDeliveryUnconfirmed("Claude did not confirm this pasted message")

    monkeypatch.setattr(claude_native_executor, "inject_user_message", unconfirmed)
    executor = ClaudeNativeExecutor(tmp_path / "bridge")

    with pytest.raises(InjectionDeliveryAmbiguous):
        await executor.enqueue_session_message("session", "keep the original input")

    assert attempts == ["keep the original input"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["pending-answer", "matching-hook-block"])
async def test_post_enter_uncertainty_suppresses_runner_replay(
    monkeypatch: pytest.MonkeyPatch, advertised_claude_bridge: Path, failure: str
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest

    content = "keep the original input"
    writes: list[str] = []

    def run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if "paste-buffer" in cmd:
            writes.append("paste")
        if cmd[-1] == "Enter":
            writes.append("enter")
        draft = content if writes else ""
        return SimpleNamespace(
            returncode=0, stdout=f"────────────────\n❯ {draft}\n────────────────\n", stderr=""
        )

    def verify(*_args: object, **_kwargs: object) -> bool:
        assert writes == ["paste", "enter"]
        if failure == "pending-answer":
            raise claude_bridge.ClaudeUserPromptPending("a new answer is required")
        raise claude_bridge.ClaudeSubmitBlockedUnconfirmed("matching hook refusal")

    monkeypatch.setattr(claude_bridge, "_verify_submit_accepted", verify)
    monkeypatch.setattr(claude_bridge, "_PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr("subprocess.run", run)
    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    adapter = ExecutorAdapter(executor_factory=lambda: executor, session_key="session")
    request = CreateResponseRequest(
        model="m",
        input=content,
        injection_id="inj_uncertain",
        input_stable_id="a" * 32,
        input_admission_required=True,
    )
    ctx = SimpleNamespace(
        session_id="session",
        response_id="response",
        cancelled=asyncio.Event(),
        next_injection=AsyncMock(side_effect=[request, None]),
        claim_input_execution=AsyncMock(return_value=True),
        emit=Mock(),
    )
    await adapter._watch_injections(ctx, executor)

    assert writes == ["paste", "enter"]
    ctx.claim_input_execution.assert_awaited_once_with(request, boundary="injection_reserve")
    ctx.emit.assert_called_once()
    (marker,) = ctx.emit.call_args.args
    assert (marker.type, marker.injection_id) == ("injection.unconfirmed", "inj_uncertain")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ClaudePromptTimeout, ClaudeTerminalExited])
async def test_run_turn_reports_reap_failure_with_prompt_timeout(
    monkeypatch: pytest.MonkeyPatch,
    advertised_claude_bridge: Path,
    failure: type[ClaudePromptTimeout],
) -> None:
    """A failed hard-stop remains visible beside the delivery error."""

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise failure("terminal did not become ready")

    def fail_kill(bridge_dir_arg: Path, **_kwargs: object) -> None:
        del bridge_dir_arg
        raise RuntimeError("tmux kill failed")

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(claude_native_executor, "kill_session", fail_kill)

    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
        )
    ]

    assert isinstance(events[0], ExecutorError)
    assert "terminal did not become ready" in events[0].message
    assert "Cleanup also failed: tmux kill failed" in events[0].message
    assert events[0].undelivered is True


@pytest.mark.asyncio
async def test_run_turn_ignores_missing_tmux_during_timeout_reap(
    monkeypatch: pytest.MonkeyPatch,
    advertised_claude_bridge: Path,
) -> None:
    """A pane that exited during readiness polling needs no cleanup error."""

    def fail_inject(bridge_dir_arg: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir_arg, content, timeout_s
        raise ClaudePromptTimeout("terminal did not become ready")

    def absent_kill(bridge_dir_arg: Path, **_kwargs: object) -> None:
        del bridge_dir_arg
        raise TmuxSessionNotAdvertised("not advertised")

    monkeypatch.setattr(claude_native_executor, "inject_user_message", fail_inject)
    monkeypatch.setattr(claude_native_executor, "kill_session", absent_kill)

    executor = ClaudeNativeExecutor(advertised_claude_bridge)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
        )
    ]

    assert isinstance(events[0], ExecutorError)
    assert events[0].message == "terminal did not become ready"


@pytest.mark.asyncio
async def test_keep_warm_maps_a_guard_skip_onto_the_receipt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A guard refusal comes back as the skip receipt, with the inject lock held throughout."""
    bridge_dir = tmp_path / "bridge"
    observed: dict[str, Any] = {}

    def fake_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        observed["bridge_dir"] = bridge_dir_arg
        observed["lock_held"] = executor._inject_lock.locked()
        return claude_bridge.KeepWarmBtwResult("skipped", "composer_draft")

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fake_run)
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert observed == {"bridge_dir": bridge_dir, "lock_held": True}
    assert not executor._inject_lock.locked()
    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "skipped",
        "reason": "composer_draft",
        "input_total": None,
        "cache_read": None,
        "cache_write": None,
        "cost_usd": None,
        "estimated": False,
    }


@pytest.mark.asyncio
async def test_keep_warm_with_an_injection_in_flight_skips_busy_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An ``_inject_lock`` held past the bounded acquire wait means a real
    injection owns the pane: the ping waits only that budget, then answers
    ``skipped``/``busy`` — no queueing behind the holder, no bridge call."""
    bridge_dir = tmp_path / "bridge"

    def fail_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        del bridge_dir_arg
        raise AssertionError("run_keep_warm_btw must not be called")

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fail_run)
    monkeypatch.setattr(claude_native_executor, "_KEEP_WARM_LOCK_WAIT_S", 0.05, raising=False)
    executor = ClaudeNativeExecutor(bridge_dir)
    release = asyncio.Event()

    async def holder() -> None:
        async with executor._inject_lock:
            await release.wait()

    holder_task = asyncio.create_task(holder())
    await asyncio.sleep(0)  # the holder owns the lock before the ping starts

    started = time.monotonic()
    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")
    waited = time.monotonic() - started

    # The skip came from the bounded wait expiring, not a free lock.
    assert waited >= 0.04
    assert executor._inject_lock.locked()
    release.set()
    await holder_task
    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "skipped",
        "reason": "busy",
        "input_total": None,
        "cache_read": None,
        "cache_write": None,
        "cost_usd": None,
        "estimated": False,
    }


@pytest.mark.asyncio
async def test_keep_warm_queued_behind_a_woken_injection_skips_busy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The release race: the holder releases ``_inject_lock`` with an
    injection queued on it, and the ping reaches the acquire before the
    woken injection resumes. The free lock still has a live waiter, so the
    ping queues behind it and the bounded wait skips it ``busy``; the
    injection — not the ping — gets the lock, and the bridge never runs."""
    bridge_dir = tmp_path / "bridge"

    def fail_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        del bridge_dir_arg
        raise AssertionError("run_keep_warm_btw must not be called")

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fail_run)
    monkeypatch.setattr(claude_native_executor, "_KEEP_WARM_LOCK_WAIT_S", 0.05, raising=False)
    executor = ClaudeNativeExecutor(bridge_dir)
    injection_ran = asyncio.Event()
    finish_injection = asyncio.Event()

    await executor._inject_lock.acquire()  # the current holder

    async def injection() -> None:
        async with executor._inject_lock:
            injection_ran.set()
            await finish_injection.wait()

    injection_task = asyncio.create_task(injection())
    await asyncio.sleep(0)  # the injection parks on the held lock
    executor._inject_lock.release()  # wakes the injection; it has not resumed yet

    async def releaser() -> None:
        await asyncio.sleep(1.0)
        finish_injection.set()

    releaser_task = asyncio.create_task(releaser())
    # Awaiting the ping directly runs it into the acquire while the woken
    # injection is still queued to resume: the free lock has a live waiter,
    # so the ping queues behind it instead of seeing a free lock.
    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert injection_ran.is_set()
    assert executor._inject_lock.locked()
    releaser_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await releaser_task
    finish_injection.set()
    await injection_task
    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "skipped",
        "reason": "busy",
        "input_total": None,
        "cache_read": None,
        "cache_write": None,
        "cost_usd": None,
        "estimated": False,
    }


@pytest.mark.asyncio
async def test_keep_warm_ok_receipt_estimates_cost_from_the_statusline_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    ``ok`` prices the session's current context tokens (input + cache
    creation + cache read from ``context.json``) as cache reads on the
    statusLine's model, flagged ``estimated``.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "context.json").write_text(
        json.dumps(
            {
                "context_window_size": 1000000,
                "model": "claude-sonnet-4-6",
                "current_usage": {
                    "input_tokens": 1000,
                    "cache_creation_input_tokens": 2000,
                    "cache_read_input_tokens": 34000,
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        claude_native_executor,
        "run_keep_warm_btw",
        lambda _: claude_bridge.KeepWarmBtwResult("ok", None),
    )
    priced: dict[str, Any] = {}

    def fake_pricing(model: str) -> ModelPricing:
        priced["model"] = model
        return ModelPricing(
            input_per_token=3e-6,
            output_per_token=15e-6,
            cache_read_per_token=3e-7,
            cache_write_per_token=3.75e-6,
        )

    monkeypatch.setattr(claude_native_executor, "fetch_model_pricing", fake_pricing)
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert priced["model"] == "claude-sonnet-4-6"
    assert receipt["attempt_id"] == "att-1"
    assert receipt["outcome"] == "ok"
    assert receipt["reason"] is None
    assert receipt["input_total"] is None
    assert receipt["cache_read"] == 37000
    assert receipt["cache_write"] is None
    assert receipt["cost_usd"] == pytest.approx(0.0111)
    assert receipt["estimated"] is True


@pytest.mark.asyncio
async def test_keep_warm_ok_receipt_leaves_cost_none_when_unpriceable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """No snapshot at all → tokens unknown; an unpriceable model → no dollar figure."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    monkeypatch.setattr(
        claude_native_executor,
        "run_keep_warm_btw",
        lambda _: claude_bridge.KeepWarmBtwResult("ok", None),
    )
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "ok",
        "reason": None,
        "input_total": None,
        "cache_read": None,
        "cache_write": None,
        "cost_usd": None,
        "estimated": True,
    }

    (bridge_dir / "context.json").write_text(
        json.dumps(
            {
                "context_window_size": 1000000,
                "model": "some-unpriced-model",
                "current_usage": {"input_tokens": 37000},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(claude_native_executor, "fetch_model_pricing", lambda _: None)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert receipt["cache_read"] == 37000
    assert receipt["cost_usd"] is None


@pytest.mark.asyncio
async def test_keep_warm_cost_prices_on_a_worker_thread_not_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The catalog lookup may hit the network, so pricing must not block the loop."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "context.json").write_text(
        json.dumps(
            {
                "context_window_size": 1000000,
                "model": "claude-sonnet-4-6",
                "current_usage": {"input_tokens": 1000},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        claude_native_executor,
        "run_keep_warm_btw",
        lambda _: claude_bridge.KeepWarmBtwResult("ok", None),
    )
    loop_thread = threading.get_ident()
    priced_on: list[int] = []

    def fake_pricing(model: str) -> ModelPricing:
        del model
        priced_on.append(threading.get_ident())
        return ModelPricing(
            input_per_token=3e-6,
            output_per_token=15e-6,
            cache_read_per_token=3e-7,
            cache_write_per_token=3.75e-6,
        )

    monkeypatch.setattr(claude_native_executor, "fetch_model_pricing", fake_pricing)
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-thread", family="claude")

    assert receipt["cost_usd"] is not None
    assert priced_on and all(ident != loop_thread for ident in priced_on)


def _keep_warm_context_file(
    bridge_dir: Path, *, total_cost_usd: float, model: str = "claude-sonnet-4-6"
) -> None:
    """Write a statusLine snapshot carrying the given cumulative session cost."""
    payload = json.dumps(
        {
            "context_window_size": 1000000,
            "model": model,
            "current_usage": {
                "input_tokens": 1000,
                "cache_creation_input_tokens": 2000,
                "cache_read_input_tokens": 34000,
            },
            "total_cost_usd": total_cost_usd,
        }
    )
    # Atomic like the real statusLine writer: an injection's rewrite must
    # never read back torn now that pricing runs after the lock is released.
    tmp = bridge_dir / "context.json.tmp"
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, bridge_dir / "context.json")


def _keep_warm_pricing(model: str) -> ModelPricing:
    """The fixed price sheet the estimate assertions are worked from."""
    del model
    return ModelPricing(
        input_per_token=3e-6,
        output_per_token=15e-6,
        cache_read_per_token=3e-7,
        cache_write_per_token=3.75e-6,
    )


@pytest.mark.asyncio
async def test_keep_warm_ok_receipt_reports_the_measured_statusline_cost_delta(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    The statusLine's cumulative ``total_cost_usd`` includes the side
    question: when it moves after an ok ping, the receipt carries the real
    delta, ``estimated=False``, and a measured ``cache_result`` — here a
    $0.02 delta against a $0.0111 cache-read estimate is a hit.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    _keep_warm_context_file(bridge_dir, total_cost_usd=1.00)

    def fake_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        # Claude Code settles the side question's cost into the snapshot.
        _keep_warm_context_file(bridge_dir_arg, total_cost_usd=1.02)
        return claude_bridge.KeepWarmBtwResult("ok", None)

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fake_run)
    monkeypatch.setattr(claude_native_executor, "fetch_model_pricing", _keep_warm_pricing)
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "ok",
        "reason": None,
        "input_total": None,
        "cache_read": 37000,
        "cache_write": None,
        "cost_usd": pytest.approx(0.02),
        "estimated": False,
        "cache_result": "hit",
    }


@pytest.mark.asyncio
async def test_keep_warm_ok_receipt_marks_a_measured_miss(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A delta past 4x the cache-read estimate means the ping rebuilt the cache: ``miss``."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    _keep_warm_context_file(bridge_dir, total_cost_usd=1.00)

    def fake_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        _keep_warm_context_file(bridge_dir_arg, total_cost_usd=1.10)
        return claude_bridge.KeepWarmBtwResult("ok", None)

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fake_run)
    monkeypatch.setattr(claude_native_executor, "fetch_model_pricing", _keep_warm_pricing)
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    # Estimate: 37000 tokens x $3e-7 = $0.0111; the $0.10 delta is > 4x that.
    assert receipt["cost_usd"] == pytest.approx(0.10)
    assert receipt["estimated"] is False
    assert receipt["cache_result"] == "miss"


@pytest.mark.asyncio
async def test_keep_warm_ok_receipt_falls_back_to_the_estimate_when_no_delta_lands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A cumulative cost that never moves leaves today's estimate, with no ``cache_result``."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    _keep_warm_context_file(bridge_dir, total_cost_usd=1.00)
    monkeypatch.setattr(
        claude_native_executor,
        "run_keep_warm_btw",
        lambda _: claude_bridge.KeepWarmBtwResult("ok", None),
    )
    monkeypatch.setattr(claude_native_executor, "fetch_model_pricing", _keep_warm_pricing)
    # Keep the settle poll's real-time cost at test scale.
    monkeypatch.setattr(claude_native_executor, "_KEEP_WARM_COST_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(claude_native_executor, "_KEEP_WARM_COST_POLL_TIMEOUT_S", 0.05)
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "ok",
        "reason": None,
        "input_total": None,
        "cache_read": 37000,
        "cache_write": None,
        "cost_usd": pytest.approx(0.0111),
        "estimated": True,
    }


@pytest.mark.asyncio
async def test_keep_warm_measured_delta_without_an_estimate_carries_no_cache_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """No priceable estimate: the real delta still lands, but no hit/miss is claimed."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    _keep_warm_context_file(bridge_dir, total_cost_usd=1.00)

    def fake_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        _keep_warm_context_file(bridge_dir_arg, total_cost_usd=1.02)
        return claude_bridge.KeepWarmBtwResult("ok", None)

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fake_run)
    monkeypatch.setattr(claude_native_executor, "_keep_warm_cost_usd", lambda *_: None)
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "ok",
        "reason": None,
        "input_total": None,
        "cache_read": 37000,
        "cache_write": None,
        "cost_usd": pytest.approx(0.02),
        "estimated": False,
    }
    assert "cache_result" not in receipt


@pytest.mark.asyncio
async def test_keep_warm_slow_pricing_outlives_the_budget_and_reads_as_no_estimate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A catalog lookup slower than the remaining ping budget is cut off:
    the receipt still returns inside the budget with the measured delta and
    no estimate (hence no ``cache_result``)."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    _keep_warm_context_file(bridge_dir, total_cost_usd=1.00)

    def fake_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        _keep_warm_context_file(bridge_dir_arg, total_cost_usd=1.02)
        return claude_bridge.KeepWarmBtwResult("ok", None)

    def slow_cost(model: str | None, cache_read: int | None) -> float:
        del model, cache_read
        time.sleep(5.0)  # outlives the remaining ping budget
        return 0.01

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fake_run)
    monkeypatch.setattr(claude_native_executor, "_keep_warm_cost_usd", slow_cost)
    monkeypatch.setattr(claude_native_executor, "_KEEP_WARM_PING_BUDGET_S", 1.0, raising=False)
    executor = ClaudeNativeExecutor(bridge_dir)

    started = time.monotonic()
    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")
    elapsed = time.monotonic() - started

    assert elapsed < 3.0  # the 1 s budget, not the 5 s lookup, bounds the ping
    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "ok",
        "reason": None,
        "input_total": None,
        "cache_read": 37000,
        "cache_write": None,
        "cost_usd": pytest.approx(0.02),
        "estimated": False,
    }
    assert "cache_result" not in receipt


@pytest.mark.asyncio
async def test_keep_warm_estimate_prices_the_model_read_under_the_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A model switch landing after the ping's exchange (here mid settle
    poll, before the off-lock estimate runs) must not reprice the ping: the
    estimate — and so the hit/miss call — follows the model snapshot read
    under the lock."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    _keep_warm_context_file(bridge_dir, total_cost_usd=1.00)

    def fake_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        del bridge_dir_arg
        return claude_bridge.KeepWarmBtwResult("ok", None)

    def flipping_poll(bridge_dir_arg: Path, before: float, timeout_s: float) -> float | None:
        del before, timeout_s
        # The person switches to a far cheaper model right after the ping.
        _keep_warm_context_file(bridge_dir_arg, model="claude-cheap-1", total_cost_usd=1.02)
        return 1.02

    def fake_pricing(model: str) -> ModelPricing:
        return ModelPricing(
            input_per_token=3e-6,
            output_per_token=15e-6,
            cache_read_per_token=3e-7 if model == "claude-sonnet-4-6" else 3e-9,
            cache_write_per_token=3.75e-6,
        )

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fake_run)
    monkeypatch.setattr(claude_native_executor, "_poll_total_cost_usd", flipping_poll)
    monkeypatch.setattr(claude_native_executor, "fetch_model_pricing", fake_pricing)
    executor = ClaudeNativeExecutor(bridge_dir)

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    # Priced from the snapshot model: 37000 x $3e-7 = $0.0111, so the $0.02
    # delta is a hit; the switched model's $0.000111 estimate would read miss.
    assert receipt["cost_usd"] == pytest.approx(0.02)
    assert receipt["estimated"] is False
    assert receipt["cache_result"] == "hit"


@pytest.mark.asyncio
async def test_keep_warm_cost_window_excludes_an_injection_parked_behind_the_cost_poll(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A real injection reaching ``_inject_lock`` while the ping's settle poll is
    running only acquires it after the poll read the ping's own +$0.02, so the
    injection's +$0.50 (written once it holds the lock) is not in the delta.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    _keep_warm_context_file(bridge_dir, total_cost_usd=1.00)

    def fake_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        del bridge_dir_arg
        # Claude Code settles the side question's cost a moment later — mid-poll.
        return claude_bridge.KeepWarmBtwResult("ok", None)

    real_poll = claude_native_executor._poll_total_cost_usd
    poll_started = threading.Event()
    finish_poll = threading.Event()
    order: list[str] = []

    def gated_poll(bridge_dir_arg: Path, before: float, timeout_s: float) -> float | None:
        del bridge_dir_arg
        poll_started.set()
        assert finish_poll.wait(timeout=5.0), "test must release the poll"
        after = real_poll(bridge_dir, before, timeout_s)
        order.append("poll")
        return after

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fake_run)
    monkeypatch.setattr(claude_native_executor, "_poll_total_cost_usd", gated_poll)
    monkeypatch.setattr(claude_native_executor, "fetch_model_pricing", _keep_warm_pricing)
    executor = ClaudeNativeExecutor(bridge_dir)

    ping = asyncio.create_task(executor.keep_warm(attempt_id="att-1", family="claude"))
    assert await asyncio.to_thread(poll_started.wait, 5.0), "the settle poll must start"
    # The ping's own increment lands while the poll is still reading.
    _keep_warm_context_file(bridge_dir, total_cost_usd=1.02)

    async def injection() -> None:
        async with executor._inject_lock:
            order.append("injection")
            _keep_warm_context_file(bridge_dir, total_cost_usd=1.52)

    injection_task = asyncio.create_task(injection())
    for _ in range(10):
        await asyncio.sleep(0)  # the injection runs to the acquire and parks
    assert order == []  # still parked behind the ping's lock, poll not released yet
    finish_poll.set()

    receipt = await ping
    await injection_task

    assert order == ["poll", "injection"]
    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "ok",
        "reason": None,
        "input_total": None,
        "cache_read": 37000,
        "cache_write": None,
        "cost_usd": pytest.approx(0.02),
        "estimated": False,
        "cache_result": "hit",
    }


@pytest.mark.asyncio
async def test_keep_warm_bridge_failure_reports_unverified_close(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A tmux failure mid-sequence is one failed ping, and the lock is released."""

    def fail_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        del bridge_dir_arg
        raise RuntimeError("tmux command failed (rc=1): no server")

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fail_run)
    executor = ClaudeNativeExecutor(tmp_path / "bridge")

    receipt = await executor.keep_warm(attempt_id="att-1", family="claude")

    assert not executor._inject_lock.locked()
    assert receipt == {
        "attempt_id": "att-1",
        "outcome": "failed",
        "reason": "dismiss_failed",
        "input_total": None,
        "cache_read": None,
        "cache_write": None,
        "cost_usd": None,
        "estimated": False,
    }


@pytest.mark.asyncio
async def test_keep_warm_cancellation_drains_the_worker_before_releasing_the_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Cancel mid-sequence: the inject lock stays held until the bridge
    worker has finished, and the cancel flag refuses the worker's next key.
    """
    started = threading.Event()
    release = threading.Event()
    observed: dict[str, Any] = {}

    def fake_run(bridge_dir_arg: Path) -> claude_bridge.KeepWarmBtwResult:
        del bridge_dir_arg
        started.set()
        assert release.wait(timeout=5.0), "test must release the worker"
        # The bridge runs this check before every key it sends.
        try:
            claude_bridge._check_injection_cancelled()
        except claude_bridge.ClaudeInjectionCancelled:
            observed["key_blocked"] = True
        return claude_bridge.KeepWarmBtwResult("ok", None)

    monkeypatch.setattr(claude_native_executor, "run_keep_warm_btw", fake_run)
    executor = ClaudeNativeExecutor(tmp_path / "bridge")
    task = asyncio.create_task(executor.keep_warm(attempt_id="att-1", family="claude"))
    assert await asyncio.to_thread(started.wait, 5.0), "the worker must start"

    task.cancel()
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done(), "the ping must wait for the worker, not abandon it"
    assert executor._inject_lock.locked()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observed["key_blocked"] is True
    assert not executor._inject_lock.locked()
