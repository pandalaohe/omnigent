"""Pi runner session initialization and task-lifecycle regression tests."""

import asyncio
import json

import httpx
import pytest


def _pi_turn_double(reply: str, order: list[str]):
    from omnigent.inner.pi_executor import _PiRpcSession

    class Writer:
        def __init__(self):
            self.data = []

        def write(self, data):
            self.data.append(data)

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            pass

    class Process:
        def __init__(self):
            self.stdin = Writer()
            self.returncode = None

        async def wait(self):
            return 0

    rpc = _PiRpcSession()
    rpc.process = Process()
    for event in (
        {"type": "response", "success": True},
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": reply},
        },
        {"type": "agent_end", "messages": []},
    ):
        rpc._line_queue.put_nowait(json.dumps(event))
    prompts = []
    started, release = asyncio.Event(), asyncio.Event()
    original_send = rpc.send_command

    async def send(command):
        if command.get("type") == "prompt":
            prompts.append(command)
            order.append("prompt")
            started.set()
            await release.wait()
        await original_send(command)

    rpc.send_command = send
    return rpc, prompts, started, release


async def _first_turn_before_init(tmp_path, monkeypatch, *, init_error: bool):
    from omnigent.inner import pi_harness
    from omnigent.inner.pi_executor import PiExecutor
    from omnigent.runner.session_init_protocol import build_runner_session_init_payload
    from omnigent.stores.conversation_store import Conversation
    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    session = f"late-init-{'failure' if init_error else 'success'}"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    app, manager = await _build_app_for_spec(_harness_spec("pi"))
    order = []
    rpc, prompts, prompt_started, release = _pi_turn_double("FIRST_TURN_OK", order)
    entered = asyncio.Event()

    async def external_process(*_args, **_kwargs):
        entered.set()
        return rpc

    executor = PiExecutor(
        cwd=str(workspace), pi_path="/opt/bin/pi", context_files=False, permission_controlled=True
    )
    monkeypatch.setattr(executor, "_ensure_rpc", external_process)
    install_calls = []
    if init_error:

        def fail_install(envelope, *_args, **_kwargs):
            install_calls.append(envelope.session_id)
            raise RuntimeError("bootstrap failure")

        monkeypatch.setattr(app.state.permission_tiers, "install", fail_install)
    monkeypatch.setattr(pi_harness, "_build_pi_executor", lambda: executor)
    harness_app = pi_harness.create_app()
    harness_app.state.conversation_id = session
    harness_app.state.harness_auth_token = "nonsecret-fixture"
    client_kwargs = (
        {}
        if init_error
        else {"permission_harness": "pi", "permission_snapshot": {"workspace": str(workspace)}}
    )
    init_body: dict[str, object]
    if init_error:
        conv = Conversation(
            id=session,
            created_at=1,
            updated_at=1,
            root_conversation_id=session,
            agent_id="test-agent",
            labels={"omnigent.pi.permission_tier": "auto"},
        )
        init_body = build_runner_session_init_payload(conv, server_version="test")
    else:
        init_body = {"session_id": session, "agent_id": "test-agent"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=harness_app),
        base_url="http://harness",
        headers={"Authorization": "Bearer nonsecret-fixture"},
    ) as harness_client:
        manager._client = harness_client
        async with _runner_client(app, **client_kwargs) as client:
            response = await client.post(
                f"/v1/sessions/{session}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": "test-agent",
                    "content": [{"type": "input_text", "text": "FIRST_TURN_OK"}],
                },
            )
            assert response.status_code == 202, response.text
            turn = app.state.active_turns[session]
            await asyncio.wait_for(prompt_started.wait(), timeout=2)
            try:
                initialized = await client.post("/v1/sessions", json=init_body)
                assert initialized.status_code == 201, initialized.text
                order.append("ready")
                release.set()
                await asyncio.wait_for(turn, 2)
            finally:
                release.set()
                if not turn.done():
                    turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)
            return app, entered, prompts, prompt_started, order, initialized, install_calls


@pytest.mark.asyncio
async def test_late_initialization_completes_before_first_pi_turn(tmp_path, monkeypatch):
    """Under the permission baseline, first Pi turn runs without blocking on init confirmation."""
    (
        app,
        entered,
        prompts,
        _prompt_started,
        order,
        _initialized,
        _install_calls,
    ) = await _first_turn_before_init(tmp_path, monkeypatch, init_error=False)
    assert entered.is_set()
    assert order == ["prompt", "ready"]
    assert [prompt["message"] for prompt in prompts] == ["FIRST_TURN_OK"]
    assert app.state.permission_tiers.state("late-init-success").status == "ready"


@pytest.mark.asyncio
async def test_late_initialization_failure_allows_first_pi_turn(tmp_path, monkeypatch):
    """Under the permission baseline, bootstrap failure logs and does not fail-close the turn."""
    (
        _app,
        entered,
        prompts,
        _prompt_started,
        order,
        initialized,
        install_calls,
    ) = await _first_turn_before_init(tmp_path, monkeypatch, init_error=True)
    assert install_calls == ["late-init-failure"]
    assert "permission_tier_runtime_id" not in initialized.json()
    assert entered.is_set()
    assert order == ["prompt", "ready"]
    assert [prompt["message"] for prompt in prompts] == ["FIRST_TURN_OK"]


def _init_task_registry(app):
    route = next(
        route for route in app.routes if route.path == "/v1/sessions" and "POST" in route.methods
    )
    cells = zip(
        route.endpoint.__code__.co_freevars,
        route.endpoint.__closure__,
        strict=False,
    )
    return next(cell.cell_contents for name, cell in cells if name == "_session_init_tasks")


def _superseded_init_registry(app):
    """The per-session superseded-init sets, or None when the runner keeps none."""
    route = next(
        route for route in app.routes if route.path == "/v1/sessions" and "POST" in route.methods
    )
    cells = zip(
        route.endpoint.__code__.co_freevars,
        route.endpoint.__closure__,
        strict=False,
    )
    return next(
        (cell.cell_contents for name, cell in cells if name == "_session_superseded_init_tasks"),
        None,
    )


async def _retired_init_task(outcome: str):
    if outcome == "cancelled":
        task = asyncio.create_task(asyncio.sleep(60))
        task.cancel()
    else:

        async def fail():
            raise RuntimeError("old init failed")

        task = asyncio.create_task(fail())
    await asyncio.gather(task, return_exceptions=True)
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cancelled", "exception"])
async def test_new_init_generation_supersedes_old_failure(outcome):
    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    session = f"generation-{outcome}"
    app, manager = await _build_app_for_spec(_harness_spec("codex"))
    registry = _init_task_registry(app)
    registry[(session, "old-agent", "old-subagent", "old-recovery")] = await _retired_init_task(
        outcome
    )
    async with _runner_client(app) as client:
        initialized = await client.post(
            "/v1/sessions", json={"session_id": session, "agent_id": "test-agent"}
        )
        assert initialized.status_code == 201, initialized.text
        # Initialization spawns the harness itself, so only the calls the turn
        # adds after the event show whether the turn was admitted.
        calls_before_turn = len(manager.get_client_calls)
        response = await client.post(
            f"/v1/sessions/{session}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "test-agent",
                "content": [{"type": "input_text", "text": "NEW_GENERATION_OK"}],
            },
        )
        assert response.status_code == 202, response.text
        turn = app.state.active_turns[session]
        await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), 2)
    turn_calls = [call[0] for call in manager.get_client_calls[calls_before_turn:]]
    assert turn_calls == [session]
    statuses = [
        event["status"]
        for event in list(app.state.session_event_queues[session]._queue)
        if event.get("type") == "session.status"
    ]
    assert statuses[-1] == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["replacement", "delete"])
async def test_init_task_records_are_cleaned_on_replacement_and_delete(cleanup):
    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    session = f"cleanup-{cleanup}"
    app, _manager = await _build_app_for_spec(_harness_spec("codex"))
    registry = _init_task_registry(app)
    for index, outcome in enumerate(("cancelled", "exception")):
        registry[(session, f"old-agent-{index}", None, None)] = await _retired_init_task(outcome)
    async with _runner_client(app) as client:
        if cleanup == "replacement":
            response = await client.post(
                "/v1/sessions", json={"session_id": session, "agent_id": "test-agent"}
            )
            assert response.status_code == 201, response.text
        else:
            response = await client.delete(f"/v1/sessions/{session}")
            assert response.status_code == 200, response.text
    assert not [key for key in registry if key[0] == session]


@pytest.mark.asyncio
async def test_delete_cancels_superseded_running_init():
    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    session = "superseded-delete"
    app, _manager = await _build_app_for_spec(_harness_spec("codex"))
    registry = _init_task_registry(app)
    superseded = _superseded_init_registry(app)
    assert superseded is not None, "runner keeps no superseded-init registry"
    running = asyncio.create_task(asyncio.sleep(60))
    registry[(session, "old-agent", None, None)] = running
    async with _runner_client(app) as client:
        replacement = await client.post(
            "/v1/sessions", json={"session_id": session, "agent_id": "test-agent"}
        )
        assert replacement.status_code == 201, replacement.text
        # A superseded init that is still running stays reachable for teardown.
        assert running in superseded[session]
        assert not running.done()
        deleted = await client.delete(f"/v1/sessions/{session}")
        assert deleted.status_code == 200, deleted.text
    await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), 2)
    assert running.cancelled()
    assert session not in superseded
    assert not [key for key in registry if key[0] == session]
