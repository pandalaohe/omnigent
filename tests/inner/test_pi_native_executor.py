"""Unit tests for PiNativeExecutor — the harness-side Pi inbox enqueuer.

These cover the pi-native happy path WITHOUT a real LLM or a live Pi TUI.
The pi-native executor never drives a model: a native Pi process is already
running in the session terminal with the Omnigent extension loaded, and each
turn merely queues the latest user message into the bridge inbox for that
extension to consume. The "LLM" is the out-of-process Pi TUI, so the happy
path is verified by mocking the bridge sink (``enqueue_user_message``) and
asserting the executor queues the right text and yields ``TurnComplete`` —
the same shape the peer native ``test_goose_native_executor.py`` uses.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

from omnigent.inner import pi_native_executor as pne
from omnigent.inner.executor import ExecutorError, TurnComplete
from omnigent.native.native_bridge_common import write_agent_instructions_preamble
from omnigent.telemetry.request_headers import client_identity_headers


def test_supports_flags(tmp_path: Path) -> None:
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)
    # Output is emitted by the resident Pi extension, not streamed by the
    # executor, so streaming is off but live message queueing is on.
    assert ex.supports_streaming() is False
    assert ex.supports_live_message_queue() is True


@pytest.mark.parametrize("superseded", [False, True])
async def test_automatic_retry_enqueue_guard(tmp_path, monkeypatch, superseded):
    from omnigent.native.auto_retry import (
        AutoRetryGuard,
        admit_prompt,
        auto_retry_scope,
        observe_turn,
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
    if superseded:
        admit_prompt(tmp_path, "child", "replacement", turn_id="human-turn")
        observe_turn(tmp_path, "child", "human-turn", idle=True)
    enqueued = []
    monkeypatch.setattr(pne, "enqueue_user_message", lambda bridge, text: enqueued.append(text))
    monkeypatch.setattr(pne, "enqueue_model_change", lambda bridge, model: enqueued.append(model))
    with auto_retry_scope(guard):
        events = [
            event
            async for event in pne.PiNativeExecutor(tmp_path).run_turn(
                [{"role": "user", "content": "retry"}],
                [],
                "",
                config=pne.ExecutorConfig(model="provider/test-model"),
            )
        ]
    if superseded:
        assert enqueued == [] and isinstance(events[0], ExecutorError) and events[0].undelivered
        assert events[0].code == "superseded_by_human_input"
        assert events[0].preserve_session
    else:
        assert enqueued == ["provider/test-model", "retry"] and isinstance(events[0], TurnComplete)


def test_content_to_text_plain_and_parts(tmp_path: Path) -> None:
    assert pne._content_to_text("hello", tmp_path) == "hello"
    blocks = [
        {"type": "input_text", "text": "a"},
        {"type": "input_text", "text": "b"},
    ]
    assert pne._content_to_text(blocks, tmp_path) == "a\n\nb"


def test_latest_user_text_picks_last_user(tmp_path: Path) -> None:
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "second"},
    ]
    assert pne._latest_user_text(messages, tmp_path) == "second"


def test_bridge_dir_from_env_requires_var(monkeypatch) -> None:
    monkeypatch.delenv(pne.PI_NATIVE_BRIDGE_DIR_ENV_VAR, raising=False)
    with pytest.raises(RuntimeError):
        pne._bridge_dir_from_env()


async def test_run_turn_enqueues_latest_user_message(tmp_path: Path, monkeypatch) -> None:
    # Happy path: the latest user message is queued for the resident Pi
    # extension and the turn completes. No real LLM/Pi process is involved —
    # the bridge sink is the only boundary that needs mocking.
    enqueued: list[tuple[Path, str]] = []

    def _fake_enqueue(bridge_dir: Path, content: str) -> str:
        enqueued.append((bridge_dir, content))
        return "msg_test"

    monkeypatch.setattr(pne, "enqueue_user_message", _fake_enqueue)
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "do it"},
    ]
    events = [e async for e in ex.run_turn(messages, [], "system prompt")]

    # The latest user turn (not the earlier one) is what reaches Pi.
    assert enqueued == [(tmp_path, "do it")]
    assert len(events) == 1 and isinstance(events[0], TurnComplete)
    # pi-native does not synthesize an assistant response — the extension
    # mirrors Pi's output back over HTTP, so the executor returns no response.
    assert events[0].response is None


async def test_run_turn_never_prefixes_user_text(tmp_path: Path, monkeypatch) -> None:
    enqueued: list[str] = []
    monkeypatch.setattr(
        pne, "enqueue_user_message", lambda bridge_dir, content: enqueued.append(content)
    )
    # A stale first-message file from a previous launch must not leak into
    # Pi's user argument now that instructions use the native system prompt.
    write_agent_instructions_preamble(tmp_path, "old instructions")
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)

    events = [e async for e in ex.run_turn([{"role": "user", "content": "run now"}], [], "")]

    assert enqueued == ["run now"]
    assert len(events) == 1 and isinstance(events[0], TurnComplete)


async def test_run_turn_errors_with_no_user_text(tmp_path: Path, monkeypatch) -> None:
    enqueued: list[str] = []
    monkeypatch.setattr(
        pne, "enqueue_user_message", lambda bridge_dir, content: enqueued.append(content)
    )
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)
    events = [e async for e in ex.run_turn([{"role": "assistant", "content": "x"}], [], "")]

    # Nothing to send to Pi → surface an error, queue nothing.
    assert enqueued == []
    assert len(events) == 1 and isinstance(events[0], ExecutorError)


async def test_enqueue_session_message_queues_steering(tmp_path: Path, monkeypatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(
        pne, "enqueue_user_message", lambda bridge_dir, content: seen.append(content)
    )
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)

    assert await ex.enqueue_session_message("main", "steer") is True
    assert seen == ["steer"]
    # Empty content is a no-op (nothing queued, returns False).
    assert await ex.enqueue_session_message("main", "") is False
    assert seen == ["steer"]


async def test_turn_refreshes_baked_bearer(tmp_path: Path, monkeypatch) -> None:
    """Each turn re-mints the bearer into the config the extension re-reads.

    The token baked into ``config.json`` at launch dies with the ~1h
    Databricks OAuth lifetime; without a per-turn refresh the resident
    extension's policy/MCP POSTs fail closed once the session outlives it.
    Both turn paths (``run_turn`` and live steering) must refresh, and both
    must mint off the event loop: minting is synchronous and can run CLI auth.
    """
    import omnigent.runner._entry as entry

    mint_threads: list[int] = []

    def _mint() -> str:
        mint_threads.append(threading.get_ident())
        return "tok"

    monkeypatch.setattr(entry, "_make_auth_token_factory", lambda *a, **k: _mint)
    monkeypatch.setattr(pne, "enqueue_user_message", lambda *a: "msg")
    refreshed: list[dict[str, str]] = []
    monkeypatch.setattr(
        pne,
        "refresh_config_auth_headers",
        lambda bridge_dir, headers: bool(refreshed.append(headers)),
    )
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)

    [_ async for _ in ex.run_turn([{"role": "user", "content": "hi"}], [], "")]
    assert await ex.enqueue_session_message("main", "steer") is True
    identity = client_identity_headers()
    assert refreshed == [{**identity, "Authorization": "Bearer tok"}] * 2
    assert len(mint_threads) == 2
    assert threading.get_ident() not in mint_threads


async def test_slow_mint_keeps_overlapping_messages_in_arrival_order(
    tmp_path: Path, monkeypatch
) -> None:
    """A steering message sent during a turn's slow mint must queue after that turn."""
    import omnigent.runner._entry as entry

    first_mint_started = threading.Event()
    release_first_mint = threading.Event()
    mint_calls: list[int] = []

    def _mint() -> str:
        mint_calls.append(len(mint_calls))
        if len(mint_calls) == 1:
            first_mint_started.set()
            release_first_mint.wait(timeout=5)
        return "tok"

    monkeypatch.setattr(entry, "_make_auth_token_factory", lambda *a, **k: _mint)
    monkeypatch.setattr(pne, "refresh_config_auth_headers", lambda *a: True)
    queued: list[str] = []
    monkeypatch.setattr(pne, "enqueue_user_message", lambda bridge_dir, text: queued.append(text))
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)

    async def _run_turn() -> None:
        [_ async for _ in ex.run_turn([{"role": "user", "content": "turn"}], [], "")]

    turn = asyncio.create_task(_run_turn())
    assert await asyncio.to_thread(first_mint_started.wait, 5)
    steer = asyncio.create_task(ex.enqueue_session_message("main", "steer"))
    # Give an unserialized steer time to mint and queue ahead of the stalled turn.
    await asyncio.wait({steer}, timeout=0.2)
    release_first_mint.set()
    await asyncio.gather(turn, steer)

    assert queued == ["turn", "steer"]


async def test_turn_refresh_is_best_effort(tmp_path: Path, monkeypatch) -> None:
    """A mint failure never blocks the turn (best-effort refresh)."""
    import omnigent.runner._entry as entry

    def _boom(*_a, **_k):
        raise RuntimeError("sdk down")

    monkeypatch.setattr(entry, "_make_auth_token_factory", _boom)
    monkeypatch.setattr(pne, "enqueue_user_message", lambda *a: "msg")
    called: list[object] = []
    monkeypatch.setattr(pne, "refresh_config_auth_headers", lambda *a: called.append(a))
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)

    events = [e async for e in ex.run_turn([{"role": "user", "content": "hi"}], [], "")]
    # Turn still completes; the swallowed mint error means no rewrite was tried.
    assert len(events) == 1 and isinstance(events[0], TurnComplete)
    assert called == []


async def test_run_turn_queues_routed_model_before_message(tmp_path: Path) -> None:
    """A Smart Routing pick (``config.model``) switches Pi before the turn runs.

    The composer path routes a web message server-side and forwards the pick
    as ``model_override`` → ``ExecutorConfig.model``. The executor must queue a
    ``model_change`` that the extension's sorted inbox scan reads BEFORE the
    message, or the routed turn would silently run on the old model.
    """
    import json

    from omnigent.inner.executor import ExecutorConfig

    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)
    config = ExecutorConfig(model="omnigent/databricks-claude-haiku-4-5")
    [_ async for _ in ex.run_turn([{"role": "user", "content": "hi"}], [], "", config=config)]

    queued = [json.loads(p.read_text()) for p in sorted((tmp_path / "inbox").glob("*.json"))]
    assert [(q["type"], q.get("model") or q.get("content")) for q in queued] == [
        ("model_change", "omnigent/databricks-claude-haiku-4-5"),
        ("user_message", "hi"),
    ]


async def test_run_turn_without_model_queues_only_message(tmp_path: Path) -> None:
    import json

    from omnigent.inner.executor import ExecutorConfig

    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)
    [_ async for _ in ex.run_turn([{"role": "user", "content": "hi"}], [], "", ExecutorConfig())]

    queued = [json.loads(p.read_text()) for p in (tmp_path / "inbox").glob("*.json")]
    assert [q["type"] for q in queued] == ["user_message"]


async def test_run_turn_strict_steer_confirmed_by_extension_ack(tmp_path: Path) -> None:
    """Strict steer awaits the extension's ack file and completes when ``ok=True``."""
    import json

    from omnigent.inner.executor import ExecutorConfig

    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)

    async def _respond_ack() -> None:
        inbox = tmp_path / "inbox"
        for _ in range(100):
            files = list(inbox.glob("*.json")) if inbox.is_dir() else []
            if files:
                payload = json.loads(files[0].read_text())
                assert payload["strictSteer"] is True
                assert payload["deliverAs"] == "steer"
                ack_dir = tmp_path / "steer_acks"
                ack_dir.mkdir(exist_ok=True)
                (ack_dir / f"{payload['id']}.json").write_text(
                    json.dumps({"id": payload["id"], "ok": True, "delivered_as": "steer"})
                )
                files[0].unlink()
                return
            await asyncio.sleep(0.01)

    responder = asyncio.create_task(_respond_ack())
    events = [
        e
        async for e in ex.run_turn(
            [{"role": "user", "content": "pivot now"}],
            [],
            "",
            config=ExecutorConfig(extra={"delivery_mode": "steer"}),
        )
    ]
    await responder
    assert len(events) == 1 and isinstance(events[0], TurnComplete)


async def test_run_turn_strict_steer_refused_by_extension_ack(tmp_path: Path) -> None:
    """An extension refusal ack surfaces as an undelivered ``ExecutorError`` with its reason."""
    import json

    from omnigent.inner.executor import ExecutorConfig

    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)

    async def _respond_refusal() -> None:
        inbox = tmp_path / "inbox"
        for _ in range(100):
            files = list(inbox.glob("*.json")) if inbox.is_dir() else []
            if files:
                payload = json.loads(files[0].read_text())
                ack_dir = tmp_path / "steer_acks"
                ack_dir.mkdir(exist_ok=True)
                (ack_dir / f"{payload['id']}.json").write_text(
                    json.dumps(
                        {
                            "id": payload["id"],
                            "ok": False,
                            "reason": "no_active_turn",
                            "detail": "No active Pi turn to steer.",
                        }
                    )
                )
                files[0].unlink()
                return
            await asyncio.sleep(0.01)

    responder = asyncio.create_task(_respond_refusal())
    events = [
        e
        async for e in ex.run_turn(
            [{"role": "user", "content": "steer idle"}],
            [],
            "",
            config=ExecutorConfig(extra={"delivery_mode": "steer"}),
        )
    ]
    await responder
    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert events[0].code == "no_active_turn"
    assert events[0].undelivered is True
    assert events[0].preserve_session is True


async def test_run_turn_strict_steer_timeout_retracts_or_marks_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeout retracts unconsumed inbox files (undelivered) and marks consumed ones uncertain."""
    from omnigent.harnesses.pi_native import bridge as pi_bridge
    from omnigent.inner.executor import ExecutorConfig

    monkeypatch.setattr(pi_bridge, "STEER_ACK_TIMEOUT_S", 0.05)
    ex = pne.PiNativeExecutor(bridge_dir=tmp_path)

    # 1. Unconsumed file retracted -> provably undelivered steer_timeout, honoring
    #    the monkeypatched STEER_ACK_TIMEOUT_S at call time (not import-time default).
    started = asyncio.get_running_loop().time()
    events = [
        e
        async for e in ex.run_turn(
            [{"role": "user", "content": "nobody listening"}],
            [],
            "",
            config=ExecutorConfig(extra={"delivery_mode": "steer"}),
        )
    ]
    assert asyncio.get_running_loop().time() - started < 1.0
    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert events[0].code == "steer_timeout"
    assert events[0].undelivered is True
    assert list((tmp_path / "inbox").glob("*.json")) == []

    # 2. Consumed without writing an ack -> native_input_delivery_uncertain (ambiguous).
    async def _consume_silently() -> None:
        inbox = tmp_path / "inbox"
        for _ in range(100):
            files = list(inbox.glob("*.json")) if inbox.is_dir() else []
            if files:
                files[0].unlink()
                return
            await asyncio.sleep(0.005)

    consumer = asyncio.create_task(_consume_silently())
    events_ambig = [
        e
        async for e in ex.run_turn(
            [{"role": "user", "content": "silent consumer"}],
            [],
            "",
            config=ExecutorConfig(extra={"delivery_mode": "steer"}),
        )
    ]
    await consumer
    assert len(events_ambig) == 1 and isinstance(events_ambig[0], ExecutorError)
    assert events_ambig[0].code == "native_input_delivery_uncertain"
    assert events_ambig[0].undelivered is False


def test_pi_bridge_steer_acks_ignores_symlinks(tmp_path: Path) -> None:
    """Symlinked steer_acks dirs or ack files are never read or deleted by bridge helpers."""
    import json

    from omnigent.harnesses.pi_native import bridge as pi_bridge

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    msg_id = "steer_" + "a" * 32
    outside_ack = outside_dir / f"{msg_id}.json"
    outside_ack.write_text(json.dumps({"id": msg_id, "ok": True}))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "steer_acks").symlink_to(outside_dir)

    assert pi_bridge._read_steer_ack(bridge_dir, msg_id) is None
    pi_bridge.clear_inbox(bridge_dir)
    assert outside_ack.exists()

    # Replace with real dir containing a symlinked ack file -> also ignored and untouched.
    (bridge_dir / "steer_acks").unlink()
    real_ack_dir = bridge_dir / "steer_acks"
    real_ack_dir.mkdir()
    (real_ack_dir / f"{msg_id}.json").symlink_to(outside_ack)

    assert pi_bridge._read_steer_ack(bridge_dir, msg_id) is None
    pi_bridge.clear_inbox(bridge_dir)
    assert outside_ack.exists()


def test_pi_bridge_steer_ack_fifo_does_not_block(tmp_path: Path) -> None:
    """A FIFO planted under steer_acks is rejected without blocking the event loop."""
    import os

    from omnigent.harnesses.pi_native import bridge as pi_bridge

    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO test requires POSIX mkfifo")
    bridge_dir = tmp_path / "bridge"
    ack_dir = bridge_dir / "steer_acks"
    ack_dir.mkdir(parents=True)
    msg_id = "steer_" + "b" * 32
    os.mkfifo(ack_dir / f"{msg_id}.json")

    assert pi_bridge._read_steer_ack(bridge_dir, msg_id) is None
