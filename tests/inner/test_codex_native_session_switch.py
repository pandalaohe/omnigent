"""Exercise explicit native provider picks without enabling a launcher or using an account."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from websockets.asyncio.server import ServerConnection, serve

from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerResponseError,
)
from omnigent.harnesses.codex_native.bridge import (
    CodexNativeBridgeState,
    mirror_applied_codex_settings,
    read_codex_config_model,
    read_unmirrored_codex_settings,
    update_active_turn_id,
    write_bridge_state,
)
from omnigent.harnesses.codex_native.session_switch import (
    CompletionScope,
    PickerIntent,
    ProviderSwitch,
    SwitchRefused,
)
from omnigent.inner.codex_native_executor import CodexNativeExecutor
from omnigent.inner.executor import ExecutorConfig, ExecutorError, ExecutorWait, TurnComplete
from omnigent.native.input_diagnostics import input_delivery_scope

_PICK = PickerIntent(
    "session", "thread", "a" * 32, "b" * 32, "north", "cxrouter/shared", "south/shared"
)
_MARKER = "c" * 32


def _choice() -> dict[str, object]:
    return {
        "ok": True,
        "result": {
            "pending": True,
            "model": _PICK.model,
            "responsesapiClientMetadataPatch": {"cxrouter_choice_id": _MARKER},
        },
    }


def _binding(provider: str = "north") -> dict[str, object]:
    return {
        "ok": True,
        "result": [
            {
                "thread_id": "thread",
                "route": provider,
                "accepted": 1,
                "pinned": int(provider == "south"),
            }
        ],
    }


@pytest.mark.parametrize("target", ["north/shared", "cxrouter/shared"])
@pytest.mark.parametrize("wrong", ["pin", "turn", "client", "model", "stale", "thread", None])
async def test_same_route_requires_fresh_matching_completion(
    target: str, wrong: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = replace(_PICK, model=target)
    pin = int(target == "north/shared")
    row = {
        "thread_id": "thread",
        "accepted": 1,
        "route": "north",
        "pinned": 1 - pin if wrong == "pin" else pin,
        "last_seen": 1.0 if wrong == "stale" else 2.0,
    }
    switch = ProviderSwitch(
        intent,
        AsyncMock(return_value={"ok": True, "result": [row]}),
        lambda *_: True,
        previous_seen=1.0,
    )
    switch.pending = "delivery"
    switch.turn_id = "turn"
    state = CodexNativeBridgeState("session", "ws://127.0.0.1:9", "thread", "/opt/work/session")
    client = CodexAppServerClient(ws_url=state.socket_path)
    item = {
        "type": "userMessage",
        "id": "item",
        "clientId": "other" if wrong == "client" else intent.attempt_id,
    }
    turn = {
        "id": "other" if wrong == "turn" else "turn",
        "status": "completed",
        "model": "south/other" if wrong == "model" else target,
        "items": [item],
    }
    thread = {"id": "other" if wrong == "thread" else "thread", "turns": [turn]}
    request = AsyncMock(return_value={"result": {"thread": thread}})
    monkeypatch.setattr(client, "request", request)
    assert await switch.reconcile(state, client, lambda: None) == (None if wrong else target)
    request.assert_awaited_once_with("thread/read", {"threadId": "thread", "includeTurns": True})


@pytest.mark.parametrize(
    "scenario",
    [
        "completed",
        "failed",
        "rejected",
        "lost",
        "uncertain",
        "settings_refused",
        "changed",
        "fallback",
    ],
)
async def test_user_pick_through_native_executor(
    tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = []
    verified = True

    async def handle(socket: ServerConnection) -> None:
        nonlocal verified
        async for raw in socket:
            frame = json.loads(raw)
            if "id" not in frame:
                continue
            method, params = frame["method"], frame["params"]
            requests.append((method, params))
            result = {}
            if method == "initialize":
                assert params["capabilities"]["experimentalApi"] is True
            if (
                method == "thread/settings/update"
                and params.get("model") == _PICK.model
                and scenario == "changed"
            ):
                verified = False
            if (method == "turn/start" and scenario == "rejected") or (
                method == "thread/settings/update" and scenario == "settings_refused"
            ):
                await socket.send(
                    json.dumps(
                        {
                            "id": frame["id"],
                            "error": {
                                "code": -32600,
                                "message": "Server is draining; retry after reconnecting",
                            },
                        }
                    )
                )
                continue
            if method == "turn/start":
                if scenario in {"lost", "uncertain"}:
                    await socket.close()
                    return
                result = {"turn": {"id": "picked"}}
            if method == "thread/read":
                result = {
                    "thread": {
                        "id": "thread",
                        "turns": [
                            {
                                "id": "picked",
                                "status": "failed" if scenario == "failed" else "completed",
                                "items": [
                                    {
                                        "type": "userMessage",
                                        "id": "item",
                                        "clientId": "0" * 32
                                        if scenario == "uncertain"
                                        else _PICK.attempt_id,
                                    }
                                ],
                            }
                        ],
                    }
                }
            await socket.send(json.dumps({"id": frame["id"], "result": result}))

    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text('model = "cxrouter/shared"\n')
    invoke = AsyncMock(
        side_effect=[_binding(), _choice(), _binding("north" if scenario == "failed" else "south")]
    )
    switch = ProviderSwitch(_PICK, invoke, lambda state, client: verified, {"other": "preserved"})
    if scenario in {"rejected", "failed", "completed"}:
        (home / "config.toml").write_text(
            'model = "cxrouter/shared"\nmodel_reasoning_effort = "low"\n'
        )
        switch.effort = "high"
        monkeypatch.setattr(
            "omnigent.inner.codex_native_executor.resolve_codex_effort_for_model",
            AsyncMock(return_value="high"),
        )
    executor = CodexNativeExecutor(tmp_path)
    async with serve(handle, "127.0.0.1", 0) as server:
        sock = next(iter(server.sockets))
        port = sock.getsockname()[1]
        state = CodexNativeBridgeState("session", f"ws://127.0.0.1:{port}", "thread", str(home))
        write_bridge_state(tmp_path, state)
        await executor.stage_model_pick(switch)

        async def send():
            with input_delivery_scope(
                {"input_stable_id": _PICK.input_id, "delivery_attempt_id": _PICK.attempt_id}
            ):
                return [
                    event
                    async for event in executor.run_turn(
                        [{"role": "user", "content": "one"}],
                        [],
                        "",
                        ExecutorConfig(model=_PICK.model),
                    )
                ][-1]

        first = await send()
        assert read_codex_config_model(tmp_path) == _PICK.previous_model
        assert isinstance(
            first,
            TurnComplete if scenario in {"completed", "failed", "fallback"} else ExecutorError,
        )
        if scenario in {"lost", "uncertain"}:
            assert isinstance(first, ExecutorError) and not first.undelivered
        update_active_turn_id(tmp_path, None)
        if scenario == "fallback":
            monkeypatch.setattr(
                "omnigent.harnesses.codex_native.bridge.write_codex_config_model", lambda *_: False
            )
        if scenario in {"completed", "failed", "fallback"}:
            await executor.reconcile_model_pick()
            assert not switch.unresolved
        if scenario == "fallback":
            assert read_unmirrored_codex_settings(tmp_path).get("model") == _PICK.model
        replay = await send()
        assert isinstance(replay, ExecutorError)
        if scenario in {"lost", "completed", "failed", "fallback"}:
            assert not replay.undelivered and replay.code == "codex_input_already_received"
        if scenario == "uncertain":
            assert not replay.undelivered and replay.code == "codex_delivery_unconfirmed"
        assert invoke.await_args_list[0].args == (
            "cxrouter",
            "threads",
            "--thread",
            "thread",
            "--json",
        )
        assert invoke.await_args_list[1].args == (
            "cxrouter",
            "select-model",
            "--thread",
            "thread",
            "--from-provider",
            "north",
            "--model",
            "south/shared",
            "--json",
        )
        assert sum(call.args[1] == "select-model" for call in invoke.await_args_list) == 1
        assert switch.unresolved == (scenario in {"uncertain", "changed"})
        models = [
            params["model"]
            for name, params in requests
            if name == "thread/settings/update" and "model" in params
        ]
        assert models == (
            [_PICK.model, _PICK.previous_model]
            if scenario in {"rejected", "failed"}
            else [_PICK.model]
        )
        assert read_codex_config_model(tmp_path) == (
            _PICK.model if scenario in {"completed", "lost"} else _PICK.previous_model
        )
        if scenario in {"rejected", "failed", "completed"}:
            from omnigent.harnesses.codex_native.bridge import read_codex_config_effort

            expected = ["high"] if scenario == "completed" else ["high", "low"]
            assert [p["effort"] for m, p in requests if m == "thread/settings/update"] == expected
            assert read_codex_config_effort(tmp_path) == expected[-1]
        starts = [params for name, params in requests if name == "turn/start"]
        assert len(starts) == (0 if scenario in {"settings_refused", "changed"} else 1)
        for params in starts:
            assert params["clientUserMessageId"] == _PICK.attempt_id
            assert params["responsesapiClientMetadataPatch"] == {
                "other": "preserved",
                "cxrouter_choice_id": _MARKER,
            }
        assert all(
            "responsesapiClientMetadataPatch" not in params
            for name, params in requests
            if name != "turn/start"
        )


@pytest.mark.parametrize(
    "case",
    [
        "retry",
        "steer",
        "tool",
        "fork",
        "resume",
        "default",
        "missing_identity",
        "sibling",
        "prior_missing",
    ],
)
async def test_only_the_matching_full_user_input_can_select(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    invoke = AsyncMock()
    switch = ProviderSwitch(_PICK, invoke, lambda state, client: case != "missing_identity")
    state = CodexNativeBridgeState(
        "sibling" if case == "sibling" else "session",
        "ws://127.0.0.1:9",
        "fork" if case == "fork" else "thread",
        str(tmp_path / "codex-home"),
    )
    write_bridge_state(tmp_path, state)
    client = CodexAppServerClient(ws_url=state.socket_path)
    request = AsyncMock(return_value={"result": {"turn": {"id": "ordinary"}}})
    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor._connect_to_app_server",
        AsyncMock(return_value=client),
    )
    executor = CodexNativeExecutor(tmp_path)
    if case != "default":
        await executor.stage_model_pick(switch)
    messages = [{"role": "user", "content": "request"}]
    if case == "tool":
        messages.append({"role": "tool", "content": "result"})
    with input_delivery_scope(
        {
            "input_stable_id": "d" * 32 if case == "resume" else _PICK.input_id,
            "delivery_attempt_id": "e" * 32 if case == "retry" else _PICK.attempt_id,
        }
    ):
        events = [
            event
            async for event in executor.run_turn(
                messages,
                [],
                "",
                ExecutorConfig(
                    model=_PICK.model, extra={"delivery_mode": "steer"} if case == "steer" else {}
                ),
            )
        ]
    invoke.assert_not_awaited()
    if case in {"resume", "default"}:
        assert isinstance(events[-1], TurnComplete)
        assert all(
            "responsesapiClientMetadataPatch" not in call.args[1]
            for call in request.await_args_list
        )
    else:
        assert isinstance(events[-1], ExecutorError)
        request.assert_not_awaited()


@pytest.mark.parametrize(
    "failure",
    ["unbound", "wrong_source", "wrong_target", "collision", "other_metadata", "empty", "denied"],
)
async def test_invalid_authorization_never_leaves_the_host(failure: str) -> None:
    result = _choice()
    choice = result["result"]
    assert isinstance(choice, dict)
    if failure == "wrong_target":
        choice["model"] = "west/shared"
    if failure == "other_metadata":
        choice["responsesapiClientMetadataPatch"] = {
            "cxrouter_choice_id": _MARKER,
            "other": "overwrite",
        }
    if failure == "empty":
        choice["responsesapiClientMetadataPatch"] = {"cxrouter_choice_id": ""}
    if failure == "denied":
        result["ok"] = False
    invoke = AsyncMock(
        side_effect=[
            {"ok": True, "result": []}
            if failure == "unbound"
            else _binding("south" if failure == "wrong_source" else "north"),
            result,
            {"ok": True, "result": {"aliases": {}}},
        ]
    )
    switch = ProviderSwitch(
        _PICK,
        invoke,
        lambda state, client: True,
        {"cxrouter_choice_id": "old"} if failure == "collision" else {},
    )
    state = CodexNativeBridgeState("session", "ws://127.0.0.1:9", "thread", "/opt/work/session")
    with pytest.raises(SwitchRefused):
        await switch.consume(
            state,
            CodexAppServerClient(ws_url=state.socket_path),
            {"input_stable_id": _PICK.input_id, "delivery_attempt_id": _PICK.attempt_id},
        )


@pytest.mark.parametrize(
    "mismatch",
    [
        "host",
        "policy_revision",
        "publication_revision",
        "thread_key",
        "canonical_model",
        "identity_generation",
        "sequence",
        "expires_at",
        "attribution_state",
        "status",
        "duplicate",
        "pinned",
        "valid",
    ],
)
async def test_completed_route_owns_the_compaction_settings(mismatch: str) -> None:
    scope = CompletionScope(
        "test", "policy", "publication", 3, "thread", "cxrouter/shared", {"south": "current"}
    )
    revisions = {"policy_revision": "policy", "publication_revision": "publication"}
    row: dict[str, object] = {
        **revisions,
        "thread_key": hashlib.sha256(b"thread").hexdigest(),
        "provider_id": "south",
        "canonical_model": "shared",
        "identity_generation": "current",
        "sequence": 4,
        "accepted_at": 98,
        "expires_at": 102,
        "attribution_state": "verified",
    }
    snapshot: dict[str, object] = {
        "schema": "collab.cx-completion/1",
        "version": 1,
        "host": "test",
        **revisions,
        "sequence": 4,
        "route_identities": {"south": "current"},
        "rows": [row],
    }
    if mismatch == "pinned":
        scope = replace(scope, model="north/shared")
    elif mismatch == "duplicate":
        snapshot["rows"] = [row, row]
    elif mismatch == "host":
        snapshot["host"] = "another"
    elif mismatch in row:
        row[mismatch] = {"expires_at": 100, "sequence": 3}.get(mismatch, "other")
    entry = {
        "slug": "south/shared",
        "context_window": 872000,
        "effective_context_window_percent": 95,
        "auto_compact_token_limit": 272000,
    }
    fetch = AsyncMock(
        return_value={
            "models": [
                {**entry, "slug": "cxrouter/shared", "auto_compact_token_limit": 550000},
                entry,
            ]
        }
    )
    settings = await scope.refresh(
        snapshot,
        now=100,
        status="failed" if mismatch == "status" else "completed",
        config={},
        fetch=fetch,
    )
    if mismatch != "valid":
        assert settings is None
        fetch.assert_not_awaited()
        return
    assert settings == {"model_context_window": 872000, "model_auto_compact_token_limit": 272000}
    assert fetch.await_args is not None and fetch.await_args.args[0] == "/codex/omnigent/models"
    assert json.loads(fetch.await_args.args[1]["x-codex-turn-metadata"]) == {"thread_id": "thread"}
    assert await scope.refresh(
        snapshot,
        now=100,
        status="completed",
        config={"model_context_window": 200000, "model_auto_compact_token_limit": 300000},
        fetch=fetch,
    ) == {"model_context_window": 200000, "model_auto_compact_token_limit": 180000}
    assert (
        await scope.refresh(
            snapshot,
            now=100,
            status="completed",
            config={"features": {"async_compaction": True}},
            fetch=fetch,
        )
        is None
    )


@pytest.mark.parametrize(
    "race",
    [
        "rebound",
        "new_turn",
        "lost_pin",
        "late_failure",
        "wrong_turn",
        "worker_rebind",
        "worker_revision",
    ],
)
async def test_reconciliation_cannot_mutate_a_replaced_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    """An exact client receipt is insufficient if its owner changed during the read."""
    state = CodexNativeBridgeState(
        "session", "ws://127.0.0.1:9", "thread", str(tmp_path / "codex-home")
    )
    write_bridge_state(tmp_path, state)
    executor = CodexNativeExecutor(tmp_path)
    switch = ProviderSwitch(
        _PICK,
        AsyncMock(return_value=_binding("north" if race == "lost_pin" else "south")),
        lambda current, client: True,
    )
    await executor.stage_model_pick(switch)
    switch.consumed = True
    switch.pending = "delivery"
    switch.turn_id = "picked"
    client = CodexAppServerClient(ws_url=state.socket_path)

    async def read(method: str, params: dict[str, object]) -> dict[str, object]:
        assert method == "thread/read"
        if race == "rebound":
            write_bridge_state(tmp_path, replace(state, thread_id="other"))
        if race == "new_turn":
            update_active_turn_id(tmp_path, "other")
        return {
            "result": {
                "thread": {
                    "id": "thread",
                    "turns": [
                        {
                            "id": "different" if race == "wrong_turn" else "picked",
                            "status": "failed" if race == "late_failure" else "completed",
                            "items": [
                                {"type": "userMessage", "id": "item", "clientId": _PICK.attempt_id}
                            ],
                        }
                    ],
                }
            }
        }

    monkeypatch.setattr(client, "request", read)
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor._connect_to_app_server",
        AsyncMock(return_value=client),
    )
    if race.startswith("worker"):

        def rebind_at_write(*args, **kwargs):
            if race == "worker_rebind":
                write_bridge_state(tmp_path, replace(state, session_id="new"))
            else:
                update_active_turn_id(tmp_path, "another")
                update_active_turn_id(tmp_path, None)
            return mirror_applied_codex_settings(*args, **kwargs)

        monkeypatch.setattr(
            "omnigent.inner.codex_native_executor.mirror_applied_codex_settings", rebind_at_write
        )
    if race in {"rebound", "new_turn", "worker_rebind", "worker_revision"}:
        with pytest.raises(SwitchRefused):
            await executor.reconcile_model_pick()
    else:
        await executor.reconcile_model_pick()
    assert switch.unresolved
    assert read_codex_config_model(tmp_path) is None
    with pytest.raises(SwitchRefused):
        await executor.stage_model_pick(replace(switch, intent=replace(_PICK, input_id="e" * 32)))


async def test_concurrent_sibling_cannot_redeem_a_picker_action(tmp_path: Path) -> None:
    """An unverified private home must never reach the router, even on a matching input."""
    state = CodexNativeBridgeState("session", "ws://127.0.0.1:9", "thread", str(tmp_path / "one"))
    attrs = {"input_stable_id": _PICK.input_id, "delivery_attempt_id": _PICK.attempt_id}
    invoke = AsyncMock(side_effect=[_binding(), _choice()])
    switch = ProviderSwitch(
        _PICK, invoke, lambda current, client: current.codex_home == state.codex_home
    )
    client = CodexAppServerClient(ws_url=state.socket_path)
    with pytest.raises(SwitchRefused):
        await switch.consume(replace(state, codex_home=str(tmp_path / "two")), client, attrs)
    invoke.assert_not_awaited()
    outcomes = await asyncio.gather(
        switch.consume(state, client, attrs),
        switch.consume(state, client, attrs),
        return_exceptions=True,
    )
    assert sum(isinstance(value, SwitchRefused) for value in outcomes) == 1
    assert invoke.await_count == 2


@pytest.mark.parametrize(
    "case",
    ["timeout", "cancel", "rollback_lost", "unknown", "read_lost", "busy", "shell", "reconnect"],
)
async def test_delivery_recovery_separates_settings_and_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text('model = "cxrouter/shared"\n')
    state = CodexNativeBridgeState(
        "session",
        "ws://127.0.0.1:9",
        "thread",
        str(home),
        active_turn_id="prior" if case == "busy" else None,
        pending_shell_command_id="command" if case == "shell" else None,
    )
    write_bridge_state(tmp_path, state)
    client = CodexAppServerClient(ws_url=state.socket_path)
    executor = CodexNativeExecutor(tmp_path)
    invoke = AsyncMock(side_effect=[_binding(), _choice(), _binding()])
    switch = ProviderSwitch(
        _PICK,
        invoke,
        lambda current, conn: current.thread_id == state.thread_id and conn is client,
    )
    await executor.stage_model_pick(switch)
    models = []
    starts = []
    reads = []

    async def request(method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "turn/steer":
            assert case == "shell" and params["input"] == []
            invoke.assert_not_awaited()
            raise CodexAppServerResponseError(
                {"code": -32600, "message": "no active turn to steer"}
            )
        if method == "thread/settings/update":
            models.append(params["model"])
            if case == "timeout" and len(models) == 1:
                raise TimeoutError
            if case == "cancel" and len(models) == 1:
                raise asyncio.CancelledError
            if case == "rollback_lost" and len(models) == 2:
                raise ConnectionResetError
        if method == "turn/start":
            starts.append(params["clientUserMessageId"])
            if case == "rollback_lost" and len(starts) == 1:
                raise CodexAppServerResponseError({"code": -32600, "message": "refused"})
            if case in {"unknown", "read_lost", "reconnect"}:
                raise TimeoutError
            return {"result": {"turn": {"id": "picked"}}}
        if method == "thread/read":
            reads.append(method)
            if case == "read_lost":
                raise RuntimeError("reconciliation unavailable")
            return {"result": {"thread": {"id": "thread", "turns": []}}}
        return {"result": {}}

    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(
        "omnigent.inner.codex_native_executor._connect_to_app_server",
        AsyncMock(return_value=client),
    )

    async def send(followup: bool = False):
        with input_delivery_scope(
            {
                "input_stable_id": "d" * 32 if followup else _PICK.input_id,
                "delivery_attempt_id": "e" * 32 if followup else _PICK.attempt_id,
            }
        ):
            stream = executor.run_turn(
                [{"role": "user", "content": "next" if followup else "first"}],
                [],
                "",
                ExecutorConfig(model=None if followup else _PICK.model),
            )
            if case == "busy":
                assert isinstance(await anext(stream), ExecutorWait)
                assert not models and not starts
                invoke.assert_not_awaited()
                update_active_turn_id(tmp_path, None)
            return [event async for event in stream][-1]

    if case in {"busy", "shell"}:
        assert isinstance(await send(), TurnComplete)
        assert starts == [_PICK.attempt_id]
        return
    if case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await send()
    else:
        outcome = await send()
        assert isinstance(outcome, ExecutorError)
        assert outcome.undelivered == (case not in {"unknown", "read_lost", "reconnect"})
    if case == "reconnect":
        monkeypatch.setattr(
            "omnigent.inner.codex_native_executor._connect_to_app_server",
            AsyncMock(return_value=None),
        )
        duplicate = await send()
        assert (
            isinstance(duplicate, ExecutorError)
            and not duplicate.undelivered
            and duplicate.code == "codex_delivery_unconfirmed"
        )
        assert starts == [_PICK.attempt_id]
        return
    if case in {"unknown", "read_lost"}:
        blocked = await send(True)
        assert (
            isinstance(blocked, ExecutorError) and blocked.undelivered and blocked.preserve_session
        )
        assert switch.unresolved and starts == [_PICK.attempt_id]
        assert models == [_PICK.model]
    else:
        await executor.reconcile_model_pick()
        assert not switch.unresolved and not reads
        assert models == [_PICK.model] + [_PICK.previous_model] * (
            2 if case == "rollback_lost" else 1
        )
        assert starts == ([_PICK.attempt_id] if case == "rollback_lost" else [])
        assert isinstance(await send(True), TurnComplete)
        assert starts[-1] == "e" * 32
    assert sum(call.args[1] == "select-model" for call in invoke.await_args_list) == 1
