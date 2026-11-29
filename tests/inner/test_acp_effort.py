"""Advertised ACP effort is model-specific and must be acknowledged."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import ExecutorConfig, ExecutorError, TurnComplete
from omnigent.models.model_catalog_store import binary_identity, fingerprint_of, write_catalog
from omnigent.util.reasoning_effort import efforts_for_harness


def options(model="model-a", values=("quick", "deliberate"), current="quick"):
    result = [
        {
            "id": "model",
            "category": "model",
            "currentValue": model,
            "options": [{"value": "model-a", "name": "A"}, {"value": "model-b", "name": "B"}],
        }
    ]
    if values:
        result.append(
            {
                "id": "thinking-budget",
                "category": "thought_level",
                "type": "select",
                "currentValue": current,
                "options": [{"value": value, "name": value} for value in values],
            }
        )
    return result


@pytest.fixture
def executor(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    return AcpExecutor(
        AcpAgentConfig(command="neutral-acp-agent", omnigent_mcp=False), cwd=str(tmp_path)
    )


def test_acp_effort_is_deferred_to_the_session_advertisement():
    assert efforts_for_harness("acp") is None
    assert efforts_for_harness("acp:neutral") is None


@pytest.mark.asyncio
async def test_start_effort_is_in_initialize_and_not_a_live_control(executor):
    executor._start_effort = "high"
    executor._rpc = AsyncMock(
        return_value={"result": {"_meta": {"omnigent": {"start_efforts": ["low", "high"]}}}}
    )
    await executor._ensure_initialized()
    assert executor._rpc.await_args.args[1]["_meta"] == {"omnigent": {"start_effort": "high"}}
    executor._note_config_options(options(values=()))
    assert executor.model_options()[0]["start_efforts"] == ["low", "high"]
    assert executor.model_options()[0]["efforts"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["config", "legacy"])
@pytest.mark.parametrize("result_mode", ["auto", "review", "refused"])
async def test_agent_mode_switch_uses_its_protocol_and_reports_refusal(
    executor, protocol, result_mode
):
    executor._config = replace(executor._config, permission_concepts={"auto": "automatic"})
    rows = [{"id": "review", "name": "Review"}, {"id": "auto", "name": "Auto"}]

    def state(mode):
        if protocol == "legacy":
            return {"modes": {"currentModeId": mode, "availableModes": rows}}
        return {
            "configOptions": [
                {
                    "id": "agent-mode",
                    "category": "mode",
                    "currentValue": mode,
                    "options": [{"value": row["id"], "name": row["name"]} for row in rows],
                }
            ]
        }

    initial = state("review")
    executor._note_session_modes(initial.get("modes"))
    executor._note_config_options(initial.get("configOptions"))
    response = (
        {"error": {"code": -1}} if result_mode == "refused" else {"result": state(result_mode)}
    )
    executor._rpc = AsyncMock(return_value=response)
    notice = await executor._apply_session_mode("fresh-session", "auto")
    method, params = executor._rpc.await_args.args
    assert method == ("session/set_config_option" if protocol == "config" else "session/set_mode")
    assert params == (
        {"sessionId": "fresh-session", "configId": "agent-mode", "value": "auto"}
        if protocol == "config"
        else {"sessionId": "fresh-session", "modeId": "auto"}
    )
    assert notice == (None if result_mode == "auto" else "Agent kept review.\n\n")
    from omnigent.models.model_catalog_store import read_catalog

    key = fingerprint_of(executor._config.command, binary_identity(executor._argv[0]))
    assert read_catalog("acp-modes", key) == [
        {"value": "review", "label": "Review"},
        {"value": "auto", "label": "Auto", "concept": "automatic"},
    ]


def test_effort_without_a_model_option_is_visible(executor):
    executor._note_config_options(options()[1:])
    assert executor.model_options()[0]["isDefault"]
    assert executor.model_options()[0]["efforts"] == ["quick", "deliberate"]


@pytest.mark.asyncio
async def test_effort_uses_category_id_values_and_confirmation(executor):
    executor._note_config_options(options())
    executor._rpc = AsyncMock(
        return_value={"result": {"configOptions": options(current="deliberate")}}
    )
    await executor._apply_effort_override("fresh-session", "deliberate")
    executor._rpc.assert_awaited_once_with(
        "session/set_config_option",
        {"sessionId": "fresh-session", "configId": "thinking-budget", "value": "deliberate"},
    )
    assert executor.model_options()[0]["efforts"] == ["quick", "deliberate"]


@pytest.mark.asyncio
async def test_absent_category_skips_stored_effort_and_logs(executor, caplog):
    executor._note_config_options(
        [{"id": "effort", "type": "select", "options": [{"value": "high"}]}]
    )
    executor._rpc = AsyncMock()
    with caplog.at_level("INFO"):
        await executor._apply_effort_override("fresh-session", "high")
    executor._rpc.assert_not_awaited()
    assert "not advertised" in caplog.text


@pytest.mark.asyncio
async def test_model_change_replaces_effort_and_drops_absent_option(executor, caplog):
    executor._note_config_options(options())
    executor._rpc = AsyncMock(return_value={"result": {"configOptions": options("model-b", ())}})
    await executor._apply_model_override("fresh-session", "model-b")
    with pytest.raises(RuntimeError, match="not advertised"):
        await executor._apply_effort_override("fresh-session", "deliberate")
    assert executor._rpc.await_count == 1
    assert executor.model_options()[1]["efforts"] == []
    executor._note_config_options(options("model-b", ("precise",), "precise"))
    assert executor.model_options()[1]["efforts"] == ["precise"]


@pytest.mark.asyncio
async def test_model_default_stays_stable_after_switch(executor):
    executor._config = replace(executor._config, default_model="")
    executor._note_config_options(options())
    executor._rpc = AsyncMock(return_value={"result": {"configOptions": options("model-b")}})
    await executor._apply_model_override("fresh-session", "model-b")
    rows = executor.model_options()
    assert rows[0]["isDefault"] and not rows[0]["isActive"]
    assert rows[1]["isActive"] and not rows[1]["isDefault"]
    await executor._apply_model_override("fresh-session", "model-b")
    assert executor._rpc.await_count == 1
    executor._rpc.return_value = {"result": {"configOptions": options()}}
    await executor._apply_model_override("fresh-session", None)
    assert executor._active_model == "model-a"


@pytest.mark.asyncio
async def test_legacy_models_and_effort_only_options_keep_initial_reset(executor):
    executor._config = replace(executor._config, available_models=("model-a", "model-b"))
    executor._rpc = AsyncMock(
        return_value={
            "result": {
                "sessionId": "fresh-session",
                "models": {
                    "currentModelId": "model-a",
                    "availableModels": [
                        {"modelId": "model-a"},
                        {"modelId": "model-b"},
                    ],
                },
                "configOptions": options()[1:],
            }
        }
    )
    await executor._ensure_session()
    assert [row["id"] for row in executor.model_options()] == ["model-a", "model-b"]
    assert executor.model_options()[0]["efforts"] == ["quick", "deliberate"]
    executor._rpc.side_effect = [
        {"result": {"configOptions": options(current="deliberate")[1:]}},
        {"result": {"configOptions": options()[1:]}},
    ]
    await executor._apply_effort_override("fresh-session", "deliberate")
    await executor._apply_effort_override("fresh-session", None)
    assert executor._rpc.await_args is not None
    assert executor._rpc.await_args.args[1]["value"] == "quick"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {"error": {"code": -32602, "message": "effort not found"}},
        {"result": {"configOptions": options(current="quick")}},
        {"result": {}},
    ],
)
async def test_refusal_or_missing_confirmation_is_error(executor, response):
    executor._note_config_options(options())
    executor._rpc = AsyncMock(return_value=response)
    with pytest.raises(RuntimeError, match="effort"):
        await executor._apply_effort_override("fresh-session", "deliberate")


@pytest.mark.asyncio
async def test_clear_restores_agent_initial_effort(executor):
    executor._note_config_options(options())
    executor._rpc = AsyncMock(
        side_effect=[
            {"result": {"configOptions": options(current="deliberate")}},
            {"result": {"configOptions": options(current="quick")}},
        ]
    )
    await executor._apply_effort_override("fresh-session", "deliberate")
    await executor._apply_effort_override("fresh-session", None)
    assert executor._rpc.await_args is not None
    assert executor._rpc.await_args.args[1]["value"] == "quick"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {"error": {"code": -32602, "message": "not available"}},
        {"result": {"configOptions": options(current="quick")}},
        {"result": {}},
    ],
)
async def test_turn_transports_effort_before_prompt_and_blocks_refusal(executor, response):
    executor._proc = type("Running", (), {"returncode": None})()
    executor._ensure_initialized = AsyncMock()
    executor._ensure_session = AsyncMock(return_value="fresh-session")

    async def finish_prompt(message):
        executor._pending.pop(message["id"]).set_result({"result": {"stopReason": "end_turn"}})

    executor._send = AsyncMock(side_effect=finish_prompt)
    executor._note_config_options(options())
    executor._rpc = AsyncMock(return_value=response)
    events = [
        event
        async for event in executor.run_turn(
            [{"role": "user", "content": "unused"}],
            [],
            "",
            ExecutorConfig(extra={"reasoning_effort": "deliberate"}),
        )
    ]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].retryable is False
    assert "No prompt was sent" in events[0].message
    assert not any(isinstance(event, TurnComplete) for event in events)
    assert executor._rpc.await_args is not None
    assert executor._rpc.await_args.args[0] == "session/set_config_option"
    executor._send.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_turn_confirms_effort_before_prompt(executor):
    executor._proc = type("Running", (), {"returncode": None})()
    executor._ensure_initialized = AsyncMock()
    executor._ensure_session = AsyncMock(return_value="fresh-session")
    executor._note_config_options(options())
    executor._rpc = AsyncMock(
        return_value={"result": {"configOptions": options(current="deliberate")}}
    )

    async def finish_prompt(message):
        assert executor._effort_option["currentValue"] == "deliberate"
        executor._rpc.assert_awaited_once()
        assert message["method"] == "session/prompt"
        executor._pending.pop(message["id"]).set_result({"result": {"stopReason": "end_turn"}})

    executor._send = AsyncMock(side_effect=finish_prompt)
    events = [
        event
        async for event in executor.run_turn(
            [{"role": "user", "content": "unused"}],
            [],
            "",
            ExecutorConfig(extra={"reasoning_effort": "deliberate"}),
        )
    ]
    assert isinstance(events[-1], TurnComplete)
    executor._send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", [False, True])
async def test_review_major1_switch_without_echo_still_applies_effort(executor, catalog):
    executor._note_config_options(options())
    if catalog:
        executor._session_model_ids = {"model-a", "model-b"}
    executor._rpc = AsyncMock(
        side_effect=[
            {"result": {}},
            {"result": {"configOptions": options("model-b", ("precise",), "precise")}},
        ]
    )
    await executor._apply_model_override("fresh-session", "model-b")
    await executor._apply_effort_override("fresh-session", "precise")
    assert executor._rpc.await_count == 2
    assert executor._rpc.await_args is not None
    assert executor._rpc.await_args.args[1]["configId"] == "thinking-budget"


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("failure", ["error", "transport"])
async def test_review_major1_failed_switch_keeps_advertisement(executor, catalog, failure):
    executor._note_config_options(options())
    if catalog:
        executor._session_model_ids = {"model-a", "model-b"}
    original = executor._effort_option

    async def rpc(*args, **kwargs):
        # Even a notification arriving during the refused RPC must roll back.
        executor._note_config_options(options("model-b", ()))
        if failure == "transport":
            raise ConnectionError("neutral disconnected")
        return {"error": {"code": -32602, "message": "model refused"}}

    executor._rpc = AsyncMock(side_effect=rpc)
    if failure == "transport":
        with pytest.raises(ConnectionError):
            await executor._apply_model_override("fresh-session", "model-b")
    else:
        await executor._apply_model_override("fresh-session", "model-b")
    assert executor._active_model == "model-a"
    assert executor._effort_option == original
    assert executor.model_options()[0]["efforts"] == ["quick", "deliberate"]


@pytest.mark.asyncio
async def test_review_major1_new_model_without_effort_refuses_visibly(executor):
    executor._note_config_options(options())
    executor._rpc = AsyncMock(return_value={"result": {"configOptions": options("model-b", ())}})
    await executor._apply_model_override("fresh-session", "model-b")
    with pytest.raises(RuntimeError, match="not advertised"):
        await executor._apply_effort_override("fresh-session", "deliberate")
    assert executor._rpc.await_count == 1


@pytest.mark.asyncio
async def test_review_major1_failed_switch_keeps_inactive_model_choices(executor):
    executor._note_config_options(options("model-b", ("precise",), "precise"))
    executor._note_config_options(options())

    async def reject_after_notification(*args, **kwargs):
        executor._note_config_options(options("model-b", ()))
        return {"error": {"code": -32602, "message": "model refused"}}

    executor._rpc = AsyncMock(side_effect=reject_after_notification)
    await executor._apply_model_override("fresh-session", "model-b")
    assert executor.model_options()[1]["efforts"] == ["precise"]


@pytest.mark.asyncio
async def test_review_minor1_clear_does_not_capture_carried_override(executor):
    executor._note_config_options(options("model-b"))
    executor._note_config_options(options())
    executor._rpc = AsyncMock(
        side_effect=[
            {"result": {"configOptions": options(current="deliberate")}},
            {"result": {"configOptions": options("model-b", current="deliberate")}},
            {"result": {"configOptions": options("model-b")}},
        ]
    )
    await executor._apply_effort_override("fresh-session", "deliberate")
    await executor._apply_model_override("fresh-session", "model-b")
    await executor._apply_effort_override("fresh-session", None)
    assert executor._rpc.await_args is not None
    assert executor._rpc.await_args.args[1]["value"] == "quick"


@pytest.fixture
def turn_executor(executor):
    executor._proc = type("Running", (), {"returncode": None})()
    executor._ensure_initialized = AsyncMock()
    executor._ensure_session = AsyncMock(return_value="fresh-session")

    async def finish_prompt(message):
        assert message["method"] == "session/prompt"
        executor._pending.pop(message["id"]).set_result({"result": {"stopReason": "end_turn"}})

    executor._send = AsyncMock(side_effect=finish_prompt)
    return executor


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("source", ["echo", "catalogue", "unknown"])
@pytest.mark.parametrize("notification", [False, True])
async def test_review_minor1_unseen_model_clear_uses_evidence_or_actionable_refusal(
    turn_executor, catalog, source, notification
):
    executor = turn_executor
    executor._note_config_options(options())
    executor._rpc = AsyncMock(
        return_value={"result": {"configOptions": options(current="deliberate")}}
    )
    await executor._apply_effort_override("fresh-session", "deliberate")
    assert "model-b" not in executor._effort_defaults
    if catalog:
        executor._session_model_ids = {"model-a", "model-b"}
    if source != "unknown":
        key = fingerprint_of(executor._config.command, binary_identity(executor._argv[0]))
        write_catalog(
            "acp",
            key,
            [{"id": "model-b", "defaultReasoningEffort": "quick"}],
        )
    # A different live echo outranks the previous host advertisement.
    current = "precise" if source == "echo" else "deliberate"
    values = ("quick", "deliberate", "precise")
    expected = "precise" if source == "echo" else "quick"
    executor._rpc.reset_mock()

    async def select(method, params):
        if params.get("configId") == "thinking-budget":
            return {"result": {"configOptions": options("model-b", values, expected)}}
        echoed = options("model-b", values, current)
        if notification:
            executor._handle_session_update(
                {"sessionUpdate": "config_option_update", "configOptions": echoed}
            )
            return {"result": {}}
        return {"result": {"configOptions": echoed}}

    executor._rpc.side_effect = select

    async def send(effort=None):
        return [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "neutral input"}],
                [],
                "",
                ExecutorConfig(model="model-b", extra={"reasoning_effort": effort}),
            )
        ]

    events = await send()
    if source == "unknown":
        for attempt in (events, await send()):
            assert len(attempt) == 1 and isinstance(attempt[0], ExecutorError)
            assert "select an explicit effort, or start a new session" in attempt[0].message
            assert "clear the override" not in attempt[0].message
            assert attempt[0].retryable is False
        executor._send.assert_not_awaited()
        executor._rpc.assert_awaited_once()
        assert executor._effort_overridden
        assert "model-b" not in executor._effort_defaults
        # Following the advice must unblock the same session, without a restart.
        events = await send("quick")
        assert executor._effort_overridden
    else:
        assert not executor._effort_overridden
    assert isinstance(events[-1], TurnComplete)
    if source == "echo":
        # The model-switch echo already applied the target default effort, so no
        # redundant effort RPC is sent.
        assert executor._rpc.await_count == 1
        assert executor.live_settings()["effort"] == expected
    else:
        assert executor._rpc.await_count == 2
        assert executor._rpc.await_args is not None
        assert executor._rpc.await_args.args[1]["value"] == expected
    executor._send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refusal", "transport"])
async def test_review_minor1_failed_switch_rolls_back_echo_default(executor, failure):
    executor._note_config_options(options())
    executor._rpc = AsyncMock(
        return_value={"result": {"configOptions": options(current="deliberate")}}
    )
    await executor._apply_effort_override("fresh-session", "deliberate")

    async def reject_switch(*args, **kwargs):
        executor._handle_session_update(
            {"sessionUpdate": "config_option_update", "configOptions": options("model-b")}
        )
        assert executor._effort_defaults["model-b"] == "quick"
        if failure == "transport":
            raise ConnectionError("neutral transport failure")
        return {"error": {"code": -32602, "message": "model refused"}}

    executor._rpc = AsyncMock(side_effect=reject_switch)
    if failure == "transport":
        with pytest.raises(ConnectionError):
            await executor._apply_model_override("fresh-session", "model-b")
    else:
        await executor._apply_model_override("fresh-session", "model-b")
    assert executor._active_model == "model-a"
    assert executor._effort_defaults == {"model-a": "quick"}
    assert executor._effort_overridden
    assert executor._effort_override_value == "deliberate"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError, EOFError, RuntimeError])
async def test_review_n3_transient_effort_failure_can_retry(turn_executor, failure):
    executor = turn_executor
    executor._note_config_options(options())
    executor._rpc = AsyncMock(
        side_effect=[
            failure("neutral transport failure"),
            {"result": {"configOptions": options(current="deliberate")}},
        ]
    )
    config = ExecutorConfig(extra={"reasoning_effort": "deliberate"})
    events = [
        event
        async for event in executor.run_turn(
            [{"role": "user", "content": "neutral input"}], [], "", config
        )
    ]
    assert len(events) == 1 and isinstance(events[0], ExecutorError)
    assert events[0].retryable is True
    assert "No prompt was sent; retry" in events[0].message
    assert executor._effort_override_value is None
    executor._send.assert_not_awaited()
    events = [
        event
        async for event in executor.run_turn(
            [{"role": "user", "content": "neutral input"}], [], "", config
        )
    ]
    assert isinstance(events[-1], TurnComplete)
    executor._send.assert_awaited_once()


def test_review_minor2_inactive_models_keep_last_advertisement(executor):
    executor._note_config_options(options("model-b", ("precise",), "precise"))
    executor._note_config_options(options())
    assert executor.model_options()[1]["efforts"] == ["precise"]


def test_review_nit_b_full_config_state_replaces_removed_ids(executor):
    executor._note_config_options(options())
    executor._note_config_options(options()[1:])
    assert executor._config_option_ids == {"thinking-budget"}
    executor._note_config_options([])
    assert executor._config_option_ids == set()
    assert executor._effort_option is None


@pytest.mark.asyncio
async def test_review_nit_c_no_configured_default_keeps_previous_model(executor):
    executor._note_config_options(options())

    async def set_model(_method, params):
        return {"result": {"configOptions": options(params["value"])}}

    executor._rpc = AsyncMock(side_effect=set_model)
    await executor._apply_model_override("fresh-session", "model-b")
    # Without a configured default, clearing falls back to the observed initial model.
    await executor._apply_model_override("fresh-session", None)
    assert executor._active_model == "model-a"
    assert executor._rpc.await_count == 2

    # When neither a configured default nor an observed initial model exists, keep current.
    await executor._apply_model_override("fresh-session", "model-b")
    executor._initial_model = None
    await executor._apply_model_override("fresh-session", None)
    assert executor._active_model == "model-b"
    assert executor._rpc.await_count == 3
