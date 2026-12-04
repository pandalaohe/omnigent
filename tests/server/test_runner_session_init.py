"""Tests for server-owned runner session initialization coordination."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.db.utils import generate_agent_id
from omnigent.entities import (
    Conversation,
    MessageData,
    NewConversationItem,
    ProjectHostBinding,
    ProjectRepository,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.native_attachments import (
    CAP_FILESYSTEM_ATTACHMENTS,
    CAP_PATH_ATTACHMENTS,
)
from omnigent.runner.session_init_protocol import (
    build_runner_session_init_payload,
    parse_runner_session_init_envelope,
)
from omnigent.runner.session_runtime_lifecycle import SessionRuntimeLifecycle
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport
from omnigent.runtime import _globals
from omnigent.runtime.caps import RuntimeCaps
from omnigent.server.routing_backend import RoutingBackends
from omnigent.server.runner_session_init import (
    RunnerSessionInitializer,
    runner_archive_states_for_conversation,
    runner_permission_verified,
)
from omnigent.server.startup_admission import _dispatch, active_startup_attempt
from omnigent.startup_protocol import StartupAttemptRef
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import (
    ARTIFACT_LINK_KEY_LABEL,
    FORK_CARRY_HISTORY_LABEL_KEY,
    FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.budgets import budget


class _Registry:
    def __init__(self) -> None:
        self.connection: Any = SimpleNamespace(generation=1)

    def get(self, _runner_id: str) -> Any:
        return self.connection


class _Client:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.status_code = 201
        self.response_json: dict[str, Any] = {"status": "initialized"}

    async def post(self, _path: str, **kwargs: Any) -> httpx.Response:
        self.calls.append(kwargs["json"])
        self.entered.set()
        await self.release.wait()
        return httpx.Response(self.status_code, json=self.response_json)


def test_usage_hold_suppresses_both_recovery_entry_points(tmp_path) -> None:
    from omnigent.usage_export.cutover import UsageCutoverStore

    conv = _conversation()
    conv.host_id = "a" * 32
    conv.harness_override = "codex-native"
    uri = f"sqlite:///{tmp_path / 'hold.db'}"
    UsageCutoverStore(uri).create_hold("local", conv.host_id, "codex-native", 1)
    payload = build_runner_session_init_payload(
        conv, server_version="test", resume_interrupted_turn=True, usage_storage_location=uri
    )
    assert payload["session_init"]["suppress_recovery_turn"] is True
    assert payload["session_init"]["resume_interrupted_turn"] is False
    assert payload["session_init"]["recovery_id"] is None
    conv.host_id = "b" * 32
    other = build_runner_session_init_payload(
        conv, server_version="test", resume_interrupted_turn=True, usage_storage_location=uri
    )
    assert other["session_init"]["suppress_recovery_turn"] is False
    assert other["session_init"]["resume_interrupted_turn"] is True


def _conversation() -> Conversation:
    return Conversation(
        id="conv_init",
        created_at=10,
        updated_at=11,
        root_conversation_id="conv_init",
        agent_id="agent_init",
        runner_id="runner_init",
        workspace="/tmp/workspace",
        labels={"example": "value"},
    )


@pytest.mark.asyncio
async def test_prompt_override_changes_only_after_runner_generation_changes():
    registry = _Registry()
    client = _Client()
    client.release.set()
    current = "First owner prompt"
    initializer = RunnerSessionInitializer(
        registry,
        server_version="test",
        instructions_override_resolver=lambda _: current,
    )
    conversation = _conversation()
    await initializer.initialize(conversation, client, timeout=1)
    current = "Updated owner prompt"
    await initializer.initialize(conversation, client, timeout=1)
    assert len(client.calls) == 1
    registry.connection.generation = 2
    await initializer.initialize(conversation, client, timeout=1)
    assert len(client.calls) == 2
    snapshots = [parse_runner_session_init_envelope(body).snapshot for body in client.calls]
    assert [snapshot.instructions_override for snapshot in snapshots] == [
        "First owner prompt",
        "Updated owner prompt",
    ]


def test_permission_init_ack_requires_exact_revision_and_runner_epoch() -> None:
    from omnigent.server.permission_tiers import (
        PERMISSION_RUNTIME_ID_LABEL_KEY,
        PERMISSION_STATE_LABEL_KEY,
    )

    conversation = _conversation()
    conversation.labels[PERMISSION_STATE_LABEL_KEY] = json.dumps(
        {"tier": "auto", "revision": 4, "status": "ready"}
    )
    conversation.labels[PERMISSION_RUNTIME_ID_LABEL_KEY] = "a" * 32

    def response(revision: int, epoch: str) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "permission_tiers_capability": "permission_tiers_v1",
                "permission_tier_revision": revision,
                "permission_tier_runtime_id": epoch,
            },
        )

    assert runner_permission_verified(conversation, response(4, "a" * 32))
    assert not runner_permission_verified(conversation, response(3, "a" * 32))
    assert not runner_permission_verified(conversation, response(4, "b" * 32))
    assert not runner_permission_verified(conversation, httpx.Response(200, json={}))


@pytest.mark.asyncio
async def test_fresh_ready_pi_session_and_missing_ack_initialize_without_409(db_uri: str) -> None:
    """Fresh Pi sessions (status=ready, no cached runtime id) and missing ACKs never 409."""
    from omnigent.server.permission_tiers import (
        PERMISSION_RUNTIME_ID_LABEL_KEY,
        PERMISSION_STATE_LABEL_KEY,
    )

    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(
        agent_id=generate_agent_id(), runner_id="runner-init", workspace="/opt/work/fixture"
    )
    store.set_labels(
        conversation.id,
        {
            PERMISSION_STATE_LABEL_KEY: json.dumps(
                {"tier": "auto", "revision": 1, "status": "ready"}
            ),
        },
    )
    conversation = store.get_conversation(conversation.id)
    assert conversation is not None

    registry = _Registry()
    client = _Client()
    client.release.set()
    client.response_json = {
        "permission_tiers_capability": "permission_tiers_v1",
        "permission_tier_revision": 1,
        "permission_tier_runtime_id": "c" * 32,
    }
    initializer = RunnerSessionInitializer(
        registry, server_version="test", conversation_store=store
    )
    # Direct confirm_permission_ready without a valid permission ACK must not stamp labels.
    unacked_conv = dataclasses.replace(conversation, labels=dict(conversation.labels))
    await initializer.confirm_permission_ready(
        unacked_conv,
        httpx.Response(201, json={"inference_config_verified": True}),
        store_slots=None,
    )
    assert "omnigent.permission_tier.capability" not in unacked_conv.labels
    reloaded = store.get_conversation(conversation.id)
    assert reloaded is not None
    assert "omnigent.permission_tier.capability" not in reloaded.labels

    first = await initializer.initialize(conversation, client, timeout=1)
    assert first.status_code == 201
    assert conversation.labels[PERMISSION_RUNTIME_ID_LABEL_KEY] == "c" * 32

    # Advance tunnel generation so reconnect executes a fresh POST; missing ACK still succeeds.
    registry.connection = SimpleNamespace(generation=2)
    reconnect_client = _Client()
    reconnect_client.release.set()
    reconnect_client.response_json = {"status": "idle"}
    second = await initializer.initialize(conversation, reconnect_client, timeout=1)
    assert second.status_code == 201
    assert len(reconnect_client.calls) == 1


@pytest.mark.asyncio
async def test_permission_epoch_recovery_is_shared_by_distinct_joiners(db_uri: str) -> None:
    from omnigent.server.permission_tiers import (
        PERMISSION_RUNTIME_ID_LABEL_KEY,
        PERMISSION_STATE_LABEL_KEY,
    )

    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(
        agent_id=generate_agent_id(), runner_id="runner-init", workspace="/opt/work/fixture"
    )
    store.set_labels(
        conversation.id,
        {
            PERMISSION_STATE_LABEL_KEY: json.dumps(
                {"tier": "auto", "revision": 1, "status": "ready"}
            ),
            PERMISSION_RUNTIME_ID_LABEL_KEY: "a" * 32,
        },
    )
    conversation = store.get_conversation(conversation.id)
    assert conversation is not None
    joiner = dataclasses.replace(conversation, labels=dict(conversation.labels))

    class EpochClient(_Client):
        async def post(self, path: str, **kwargs: Any) -> httpx.Response:
            response = await super().post(path, **kwargs)
            if len(self.calls) == 1:
                return httpx.Response(
                    409,
                    json={
                        "error": "permission_tier_epoch_changed",
                        "permission_tier_runtime_id": "b" * 32,
                    },
                )
            return response

    client = EpochClient()
    client.response_json = {
        "permission_tiers_capability": "permission_tiers_v1",
        "permission_tier_revision": 2,
        "permission_tier_runtime_id": "b" * 32,
    }
    initializer = RunnerSessionInitializer(
        _Registry(), server_version="test", conversation_store=store
    )
    first = asyncio.create_task(initializer.initialize(conversation, client, timeout=1))
    await client.entered.wait()
    second = asyncio.create_task(initializer.initialize(joiner, client, timeout=1))
    await asyncio.sleep(0)
    client.release.set()
    responses = await asyncio.gather(first, second)
    assert [response.status_code for response in responses] == [201, 201]
    assert responses[0] is responses[1]
    assert len(client.calls) == 2
    assert json.loads(joiner.labels[PERMISSION_STATE_LABEL_KEY])["status"] == "ready"
    assert joiner.labels[PERMISSION_RUNTIME_ID_LABEL_KEY] == "b" * 32
    assert initializer.is_initialized(joiner, client)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [409, 503])
async def test_permission_init_preserves_runner_rejection(status: int) -> None:
    from omnigent.server.permission_tiers import PERMISSION_STATE_LABEL_KEY

    conversation = _conversation()
    conversation.labels[PERMISSION_STATE_LABEL_KEY] = json.dumps(
        {"tier": "auto", "revision": 1, "status": "blocked"}
    )
    client = _Client()
    client.status_code = status
    client.response_json = {
        "error": "permission_tier_unavailable",
        "detail": "Pi permission bootstrap failed: missing_ack",
    }
    client.release.set()
    initializer = RunnerSessionInitializer(_Registry(), server_version="test")
    response = await initializer.initialize(conversation, client, timeout=1)
    assert response.status_code == status
    assert response.json() == client.response_json


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["", "cancelled:", "sent:"])
async def test_saved_continuation_owns_recovery_instead_of_history_heuristic(phase: str) -> None:
    conversation = _conversation()
    conversation.labels["omnigent.interrupted_turn.recovery_id"] = phase + "c" * 32
    client = _Client()
    client.release.set()
    initializer = RunnerSessionInitializer(_Registry(), server_version="test")
    await initializer.initialize(conversation, client, timeout=1, resume_interrupted_turn=True)
    assert client.calls[0]["session_init"]["suppress_recovery_turn"] is True
    assert client.calls[0]["session_init"]["resume_interrupted_turn"] is False


@pytest.mark.asyncio
async def test_initializer_shares_result_for_one_tunnel_generation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        "omnigent.server.runner_session_init._read_build_info", lambda: (123.0, "a" * 40)
    )
    caplog.set_level(logging.INFO, logger="omnigent.server.runner_session_init")
    # A routing server, so the envelope's routing answer is the one under test.
    monkeypatch.setattr(
        _globals, "_caps", RuntimeCaps(routing_backends=RoutingBackends(local=Mock()))
    )
    registry = _Registry()
    client = _Client()
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        registry,
        server_version="0.6.0.dev0",
    )
    conversation = _conversation()

    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    first = asyncio.create_task(
        initializer.initialize(conversation, client, timeout=10, trigger="web_message")  # type: ignore[arg-type]
    )
    await client.entered.wait()
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    second = asyncio.create_task(
        initializer.initialize(conversation, client, timeout=10, trigger="runner_connect")  # type: ignore[arg-type]
    )
    await asyncio.sleep(0)
    client.release.set()
    first_response, second_response = await asyncio.gather(first, second)

    assert first_response is second_response
    assert initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    assert len(client.calls) == 1
    assert client.calls[0]["session_init"]["snapshot"]["workspace"] == "/tmp/workspace"
    assert client.calls[0]["session_init"]["smart_routing_available"] is True

    cached = await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert cached is first_response
    assert len(client.calls) == 1
    decisions = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_session_init_decision"
    ]
    assert [record.attributes["decision"] for record in decisions] == [
        "start",
        "join_in_flight",
        "reuse_completed",
    ]
    assert len({record.attributes["init_attempt_id"] for record in decisions}) == 1
    assert [record.attributes["init_trigger"] for record in decisions] == [
        "web_message",
        "runner_connect",
        "unspecified",
    ]
    for record in decisions:
        assert record.session_id == conversation.id
        assert record.attributes["runner_id"] == conversation.runner_id
        assert record.attributes["runner_generation"] == 1
        assert record.attributes["server_commit_sha"] == "a" * 40
    completion = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_session_initialized"
    )
    assert completion.attributes["init_attempt_id"] == decisions[0].attributes["init_attempt_id"]
    assert completion.attributes["duration_ms"] >= 0
    assert completion.attributes["init_trigger"] == "web_message"
    conversation.inference_snapshot = {"runtime_config": {"providers": {}}}
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    conversation.inference_snapshot = None

    initializer.invalidate_runner("runner_init")
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert len(client.calls) == 2
    registry.connection = SimpleNamespace(generation=2)
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    conversation.agent_id = "different_agent"
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    conversation.agent_id = "agent_init"
    conversation.sub_agent_name = "different_child"
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_reconnect_initialization_recovers_a_verified_attempt_without_dispatch_scope():
    registry, client = _Registry(), _Client()
    client.release.set()
    attempt = StartupAttemptRef(
        startup_id="a" * 32,
        attempt_id="b" * 32,
        input_id="c" * 32,
        runtime_id="runtime",
        host_generation="generation",
    )
    recovery = AsyncMock(return_value=(True, attempt))
    initializer = RunnerSessionInitializer(
        registry,
        server_version="0.6.0.dev0",
        startup_control_resolver=lambda _conversation: (True, None),
        startup_recovery_resolver=recovery,
    )
    conversation = _conversation()
    await initializer.initialize(conversation, client, timeout=10)
    assert client.calls[0]["startup_attempt"] == attempt.model_dump()
    recovery.assert_awaited_once_with(conversation)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_attempt", [False, True])
async def test_startup_rejection_supports_raise_for_status(missing_attempt):
    registry, client = _Registry(), _Client()
    registry.connection.hello = SimpleNamespace(capabilities=[])
    attempt = StartupAttemptRef(
        startup_id="a" * 32,
        attempt_id="b" * 32,
        input_id=None,
        runtime_id="runtime",
        host_generation="generation",
        mode="startup_only",
    )
    initializer = RunnerSessionInitializer(
        registry,
        server_version="test",
        startup_control_resolver=lambda _conversation: (
            True,
            None if missing_attempt else attempt,
        ),
    )
    response = await initializer.initialize(_conversation(), client, timeout=2)
    assert response.status_code == 503
    assert response.json()["error"] == (
        "startup_not_admitted" if missing_attempt else "startup_host_update_required"
    )
    with pytest.raises(httpx.HTTPStatusError):
        response.raise_for_status()
    assert client.calls == []


@pytest.mark.asyncio
async def test_initializer_reposts_when_startup_attempt_changes() -> None:
    registry = _Registry()
    client = _Client()
    client.release.set()
    attempt = StartupAttemptRef(
        startup_id="a" * 32,
        attempt_id="b" * 32,
        input_id=None,
        runtime_id="runtime",
        host_generation="generation",
    )
    control: list[tuple[bool, StartupAttemptRef | None]] = [(False, None)]
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        registry,
        server_version="0.6.0.dev0",
        startup_control_resolver=lambda _conversation: control[0],
    )
    conversation = _conversation()

    await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert "startup_required" not in client.calls[0]
    assert "startup_attempt" not in client.calls[0]
    assert initializer.is_initialized(conversation, client)  # type: ignore[arg-type]

    control[0] = (True, None)
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    refused = await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert refused.status_code == 503
    assert refused.json() == {"error": "startup_not_admitted"}
    assert len(client.calls) == 1

    control[0] = (True, attempt)
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert client.calls[1]["startup_required"] is True
    assert client.calls[1]["startup_attempt"] == attempt.model_dump()
    await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert len(client.calls) == 2

    next_attempt = attempt.model_copy(update={"attempt_id": "c" * 32})
    control[0] = (True, next_attempt)
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert client.calls[2]["startup_attempt"] == next_attempt.model_dump()


@pytest.mark.asyncio
async def test_initializer_rechecks_startup_control_before_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import runner_session_init

    client = _Client()
    client.release.set()
    control: list[tuple[bool, StartupAttemptRef | None]] = [(True, None)]
    attempt = StartupAttemptRef(
        startup_id="a" * 32,
        attempt_id="b" * 32,
        input_id=None,
        runtime_id="runtime",
        host_generation="generation",
    )
    entered, release = asyncio.Event(), asyncio.Event()
    original = runner_session_init.session_instructions_text

    async def pause_instructions(*args: Any, **kwargs: Any) -> str:
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(runner_session_init, "session_instructions_text", pause_instructions)
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        _Registry(),
        server_version="0.6.0.dev0",
        startup_control_resolver=lambda _conversation: control[0],
    )
    conversation = _conversation()
    pending = asyncio.create_task(initializer.initialize(conversation, client, timeout=10))  # type: ignore[arg-type]
    await entered.wait()
    control[0] = (True, attempt)
    release.set()
    await pending

    assert client.calls[0]["startup_attempt"] == attempt.model_dump()
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_initializer_permission_epoch_retry_preserves_startup_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _Registry()

    class EpochClient(_Client):
        async def post(self, path: str, **kwargs: Any) -> httpx.Response:
            response = await super().post(path, **kwargs)
            if len(self.calls) == 1:
                return httpx.Response(409, json={"error": "permission_tier_epoch_changed"})
            return response

    client = EpochClient()
    client.release.set()
    attempt = StartupAttemptRef(
        startup_id="a" * 32,
        attempt_id="b" * 32,
        input_id=None,
        runtime_id="runtime",
        host_generation="generation",
    )
    conversation = _conversation()
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        registry,
        server_version="0.6.0.dev0",
        startup_control_resolver=lambda _conversation: (True, attempt),
    )
    monkeypatch.setattr(
        initializer,
        "_advance_permission_epoch",
        AsyncMock(return_value=dataclasses.replace(conversation)),
    )

    response = await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert response.status_code == 201
    assert len(client.calls) == 2
    assert [call["startup_attempt"] for call in client.calls] == [
        attempt.model_dump(),
        attempt.model_dump(),
    ]


def test_active_startup_attempt_is_scoped_to_exact_session() -> None:
    attempt = StartupAttemptRef(
        startup_id="a" * 32,
        attempt_id="b" * 32,
        input_id=None,
        runtime_id="runtime",
        host_generation="generation",
    )
    token = _dispatch.set(("parent", attempt))
    try:
        assert active_startup_attempt("parent") == attempt
        assert active_startup_attempt("child") is None
    finally:
        _dispatch.reset(token)


@pytest.mark.asyncio
async def test_initializer_evicts_rejected_result_for_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.server.runner_session_init")
    registry = _Registry()
    client = _Client()
    client.release.set()
    client.status_code = 503
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        registry,
        server_version="0.6.0.dev0",
    )
    conversation = _conversation()

    first = await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    second = await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]

    assert first.status_code == second.status_code == 503
    assert not initializer.is_initialized(conversation, client)  # type: ignore[arg-type]
    assert len(client.calls) == 2
    failures = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_session_init_failed"
    ]
    assert len(failures) == 2
    assert len({attrs["init_attempt_id"] for attrs in failures}) == 2
    assert all(attrs["status_code"] == 503 and attrs["duration_ms"] >= 0 for attrs in failures)


@pytest.mark.asyncio
async def test_initializer_sends_resolved_model_and_member_changes_again() -> None:
    from omnigent.member_snapshot import encode_member_entry, member_label_key

    client = _Client()
    client.release.set()
    initializer = RunnerSessionInitializer(_Registry(), server_version="test")
    original = dataclasses.replace(_conversation(), model_override="old/example-model")
    resolved = dataclasses.replace(original, model_override="new/example-model")
    member_key = member_label_key("worker")
    with_member = dataclasses.replace(
        resolved,
        labels={
            **resolved.labels,
            member_key: encode_member_entry(
                {"host": "host-a", "harness": "codex", "model": "new/worker-model", "lead": False}
            ),
        },
    )
    for conversation in (original, resolved, with_member):
        assert not initializer.is_initialized(conversation, client)
        await initializer.initialize(conversation, client, timeout=10)
        assert initializer.is_initialized(conversation, client)
    snapshots = [call["session_init"]["snapshot"] for call in client.calls]
    assert [snapshot["model_override"] for snapshot in snapshots] == [
        "old/example-model",
        "new/example-model",
        "new/example-model",
    ]
    assert member_key not in snapshots[1]["labels"]
    assert snapshots[2]["labels"][member_key] == with_member.labels[member_key]


@pytest.mark.asyncio
async def test_initializer_reposts_after_archive_revision_changes() -> None:
    registry = _Registry()
    client = _Client()
    client.release.set()
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        registry,
        server_version="0.6.0.dev0",
    )
    archived = dataclasses.replace(
        _conversation(),
        archived=True,
        archive_revision=1,
        archive_close_requested_revision=1,
    )
    unarchived = dataclasses.replace(
        archived,
        archived=False,
        archive_revision=2,
        archive_close_requested_revision=None,
    )

    await initializer.initialize(archived, client, timeout=10)  # type: ignore[arg-type]
    assert initializer.is_initialized(archived, client)  # type: ignore[arg-type]
    assert not initializer.is_initialized(unarchived, client)  # type: ignore[arg-type]
    await initializer.initialize(unarchived, client, timeout=10)  # type: ignore[arg-type]
    assert initializer.is_initialized(unarchived, client)  # type: ignore[arg-type]

    assert len(client.calls) == 2
    assert client.calls[0]["session_init"]["snapshot"]["archive_fenced"] is True
    assert client.calls[1]["session_init"]["snapshot"]["archive_fenced"] is False


def test_completed_archive_keeps_runner_fenced_until_unarchive() -> None:
    completed = dataclasses.replace(
        _conversation(),
        archived=True,
        archive_revision=1,
        archive_close_requested_revision=1,
        archive_close_completed_revision=1,
    )

    payload = build_runner_session_init_payload(completed, server_version="0.6.0.dev0")
    envelope = parse_runner_session_init_envelope(payload)
    assert envelope is not None

    assert envelope.snapshot.archive_states[0].model_dump(mode="json") == {
        "scope_id": completed.id,
        "revision": 1,
        "archived": True,
    }


def test_runner_init_snapshot_omits_the_artifact_link_secret() -> None:
    """The runner gets every other label but never the artifact-link key.

    The key signs every artifact capability URL of the session; a runner (or
    anything reading the envelope on the host) holding it could forge links.
    """
    conversation = dataclasses.replace(
        _conversation(),
        labels={"example": "value", ARTIFACT_LINK_KEY_LABEL: "signing-secret"},
    )

    payload = build_runner_session_init_payload(conversation, server_version="0.6.0.dev0")
    envelope = parse_runner_session_init_envelope(payload)

    assert envelope is not None
    assert envelope.snapshot.labels == {"example": "value"}


@pytest.mark.asyncio
async def test_archive_states_include_an_archived_intermediate_ancestor(
    db_uri: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=root.id)
    grandchild = conversations.create_conversation(parent_conversation_id=child.id)
    archived_child = conversations.update_conversation(
        child.id,
        archived=True,
        close_cli_on_archive=True,
    )
    assert archived_child is not None
    current_grandchild = conversations.get_conversation(grandchild.id)
    assert current_grandchild is not None
    assert current_grandchild.archived is True
    assert current_grandchild.archive_revision == 1
    assert current_grandchild.archive_close_requested_revision is None

    states = await runner_archive_states_for_conversation(
        current_grandchild,
        conversations,
    )

    assert [(state.scope_id, state.revision, state.archived) for state in states] == [
        # The cascade changes persisted state; the ancestor owns the close fence.
        (grandchild.id, 1, False),
        (child.id, 1, True),
        (root.id, 0, False),
    ]
    lifecycle = SessionRuntimeLifecycle(boot_id="boot")
    for state in states:
        lifecycle.observe_archive_state(grandchild.id, **state.model_dump())
    assert not lifecycle.runtime_start_allowed(grandchild.id)

    conversations.update_conversation(child.id, archived=False)
    restored = conversations.get_conversation(grandchild.id)
    assert restored is not None and restored.archived is False
    restored_states = await runner_archive_states_for_conversation(restored, conversations)
    assert [(state.scope_id, state.revision, state.archived) for state in restored_states] == [
        (grandchild.id, 2, False),
        (child.id, 2, False),
        (root.id, 0, False),
    ]
    for state in restored_states:
        lifecycle.observe_archive_state(grandchild.id, **state.model_dump())
    assert lifecycle.runtime_start_allowed(grandchild.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_ready"),
    [
        ({"session_init_protocol_version": 2, "terminal_ready": True}, True),
        ({}, False),
    ],
    ids=["current-runner", "legacy-runner"],
)
async def test_session_init_readiness_is_explicit_and_backward_compatible(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    expected_ready: bool,
) -> None:
    """Only a current runner response suppresses the terminal ensure."""
    from omnigent.server.routes import sessions as sessions_routes

    async def _noop_recovered(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(sessions_routes, "_publish_runner_recovered_status", _noop_recovered)
    monkeypatch.setattr(sessions_routes, "_ensure_runner_relay_ready", _noop_recovered)
    monkeypatch.setattr(
        "omnigent.server.child_session_recovery.restore_active_children", _noop_recovered
    )

    class _Initializer:
        def generation_for(self, _runner_id: str, runner_client: object) -> int:
            return id(runner_client)

        async def initialize(self, *_args: Any, **_kwargs: Any) -> httpx.Response:
            return httpx.Response(
                201,
                json=payload,
                request=httpx.Request("POST", "http://runner/v1/sessions"),
            )

    ready = await sessions_routes._ensure_runner_session_initialized(
        "conv_init",
        _conversation(),
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        initializer=_Initializer(),  # type: ignore[arg-type]
    )

    assert ready is expected_ready


def test_reconnect_init_envelope_carries_fork_history_directives(db_uri: str) -> None:
    """A forked native session's fork directives survive to the runner envelope.

    End-to-end regression guard for the exact seam that dropped a forked
    claude-native session's history: the runner reconnect path
    (``_on_runner_connect``) sources its conversations from
    ``list_conversations_by_runner_id`` and hands each straight to
    ``build_runner_session_init_payload``, which projects
    ``conversation.labels`` into the init envelope the runner reads to decide
    whether to clone/rebuild the vendor transcript. When that store lookup
    returned label-less conversations, the envelope shipped no ``omnigent.fork.*``
    directives, so the runner skipped its clone/rebuild branch and launched the
    TUI fresh -- history lost -- even though the fork copied the history into the
    store.

    This drives the real store (fork included), not a hand-built envelope, so it
    fails if any layer between the by-runner-id lookup and the envelope stops
    carrying labels. The label-to-launch-metadata projection is covered
    separately by ``test_claude_launch_metadata_envelope_never_calls_server``.
    """
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)

    # A claude-native SOURCE with a captured native session id and a bound
    # workspace -- the two preconditions fork_conversation needs to stamp the
    # source-transcript directive.
    agent = agent_store.create(generate_agent_id(), "claude-native-ui", "bundle/loc")
    source = conversation_store.create_conversation(agent_id=agent.id, workspace="/tmp/ws")
    conversation_store.set_external_session_id(source.id, "src-claude-sid")

    # Fork it the way the route does for a same-family native target: carry
    # history and resume the source's native transcript.
    fork = conversation_store.fork_conversation(
        source.id,
        carry_history_into_native=True,
        resume_source_native_session=True,
    )
    # Bind the fork to a runner so the reconnect lookup returns it.
    assert conversation_store.set_runner_id(fork.id, "runner_fork")

    # The reconnect path: by-runner-id lookup -> init payload.
    bound = conversation_store.list_conversations_by_runner_id("runner_fork")
    assert [c.id for c in bound] == [fork.id]

    payload = build_runner_session_init_payload(bound[0], server_version="0.6.0.dev0")
    envelope = parse_runner_session_init_envelope(payload)
    assert envelope is not None

    # The directives that select the runner's clone/rebuild branch must be
    # present in the envelope the runner actually reads.
    labels = envelope.snapshot.labels
    assert labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"
    assert labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY) == "src-claude-sid"
    assert labels.get(FORK_SOURCE_LABEL_KEY) == source.id

    # And the runner's own projection reads them as launch directives -- the
    # boolean the clone/rebuild branch gates on.
    from omnigent.runner.app import _claude_launch_metadata_from_envelope

    metadata = _claude_launch_metadata_from_envelope(envelope)
    assert metadata.fork_carry_history is True
    assert metadata.fork_source_external_id == "src-claude-sid"


def test_init_envelope_carries_the_sessions_own_cost(db_uri: str) -> None:
    """The runner restores a cold-resumed Claude's running cost from the envelope.

    Drives the real store so the value is the one ``session_usage`` persists.
    """
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    agent = agent_store.create(generate_agent_id(), "claude-native-ui", "bundle/loc")
    session = conversation_store.create_conversation(agent_id=agent.id, workspace="/tmp/ws")
    conversation_store.set_session_usage(session.id, {"total_cost_usd": 1.25})
    stored = conversation_store.get_conversation(session.id)
    assert stored is not None

    envelope = parse_runner_session_init_envelope(
        build_runner_session_init_payload(stored, server_version="0.6.0.dev0")
    )

    assert envelope is not None
    assert envelope.snapshot.own_cost_usd == 1.25
    from omnigent.runner.app import _claude_launch_metadata_from_envelope

    assert _claude_launch_metadata_from_envelope(envelope).resume_cost_usd == 1.25


@pytest.mark.parametrize(
    "session_usage",
    [{}, {"total_cost_usd": 0}, {"total_cost_usd": 10**400}],
    ids=["absent", "zero", "overflow"],
)
def test_init_envelope_omits_a_cost_it_cannot_restore(session_usage: dict[str, Any]) -> None:
    """Only a positive cost that fits a float is restored into Claude."""
    envelope = parse_runner_session_init_envelope(
        build_runner_session_init_payload(
            replace(_conversation(), session_usage=session_usage), server_version="0.6.0.dev0"
        )
    )

    assert envelope is not None
    assert envelope.snapshot.own_cost_usd is None


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["child_recovery", "host_recovery"])
async def test_recovery_has_own_readiness_and_stable_identity_across_failed_posts(
    trigger: str,
) -> None:
    registry, client = _Registry(), _Client()
    client.release.set()
    initializer = RunnerSessionInitializer(registry, server_version="test")  # type: ignore[arg-type]
    conv = _conversation()
    prompt = "[System: session resumed]\nCheck the task checkpoint before continuing."
    await initializer.initialize(conv, client, timeout=10)  # type: ignore[arg-type]
    client.status_code = 500
    await initializer.initialize(  # type: ignore[arg-type]
        conv,
        client,
        timeout=10,
        resume_interrupted_turn=True,
        recovery_prompt=prompt,
        trigger=trigger,
    )
    first_id = client.calls[-1]["session_init"]["recovery_id"]
    client.status_code = 201
    await initializer.initialize(  # type: ignore[arg-type]
        conv,
        client,
        timeout=10,
        resume_interrupted_turn=True,
        recovery_prompt=prompt,
        trigger=trigger,
    )
    assert len(client.calls) == 3
    assert first_id and client.calls[-1]["session_init"]["recovery_id"] == first_id
    assert all(call["session_init"]["recovery_prompt"] == prompt for call in client.calls[1:])
    envelope = parse_runner_session_init_envelope(client.calls[-1])
    assert envelope is not None and envelope.recovery_prompt == prompt
    assert envelope.require_recovery_admission is (trigger == "host_recovery")
    assert not client.calls[0]["session_init"]["require_recovery_admission"]
    await initializer.initialize(  # type: ignore[arg-type]
        conv,
        client,
        timeout=10,
        resume_interrupted_turn=True,
        recovery_prompt=prompt,
        trigger=trigger,
    )
    assert len(client.calls) == 3
    # A later binding back to this live runner starts a distinct recovery.
    initializer.invalidate_session(conv.id)
    assert not initializer.is_initialized(conv, client)  # type: ignore[arg-type]
    await initializer.initialize(  # type: ignore[arg-type]
        conv,
        client,
        timeout=10,
        resume_interrupted_turn=True,
        recovery_prompt=prompt,
        trigger=trigger,
    )
    assert client.calls[-1]["session_init"]["recovery_id"] != first_id
    assert client.calls[-1]["session_init"]["recovery_prompt"] == prompt
    assert initializer.is_initialized(conv, client)  # type: ignore[arg-type]


class _AdvertisedRunner:
    generation = 1

    def __init__(self, capabilities: list[str]) -> None:
        self.hello = HelloFrame(
            runner_version="test", frame_protocol_version=1, capabilities=capabilities
        )


def _attachment_initializer(
    db_uri: str, filename: str | None, capabilities: list[str]
) -> tuple[RunnerSessionInitializer, Conversation, _Registry, _Client]:
    """Build an initializer over real persisted attachment metadata and history."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    agent = agent_store.create(generate_agent_id(), "native-attachment-test", "bundle/loc")
    conversation = conv_store.create_conversation(agent_id=agent.id, runner_id="a" * 32)
    if filename is not None:
        stored = file_store.create(filename, bytes=4, session_id=conversation.id)
        conv_store.append(
            conversation.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="b" * 32,
                    data=MessageData(
                        role="user", content=[{"type": "input_file", "file_id": stored.id}]
                    ),
                )
            ],
        )
    registry, client = _Registry(), _Client()
    registry.connection = _AdvertisedRunner(capabilities)
    initializer = RunnerSessionInitializer(
        registry,  # type: ignore[arg-type]
        server_version="test",
        conversation_store=conv_store,
        file_store=file_store,
    )
    return initializer, conversation, registry, client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,capabilities,allowed",
    [
        (None, [], True),
        ("sample.txt", [], True),
        ("sample.png", [], True),
        ("sample.zip", [], False),
        ("sample.sqlite", [], False),
        ("sample.docx", [], False),
        # The old capability alone cannot deliver a by-path file on reconnect.
        ("sample.zip", [CAP_FILESYSTEM_ATTACHMENTS], False),
        ("sample.zip", [CAP_PATH_ATTACHMENTS], True),
    ],
)
async def test_initializer_checks_retained_files_before_posting_to_runner(
    db_uri: str, filename: str | None, capabilities: list[str], allowed: bool
) -> None:
    """Reconnect cannot start a cold rebuild that silently loses by-path files."""
    initializer, conversation, _, client = _attachment_initializer(db_uri, filename, capabilities)
    client.release.set()
    if allowed:
        response = await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
        assert response.status_code == 201
        assert len(client.calls) == 1
    else:
        with pytest.raises(OmnigentError, match="Update Omnigent") as error:
            await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
        assert error.value.code == ErrorCode.CONFLICT
        assert not client.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("require_success", [False, True])
async def test_attachment_init_error_propagates_and_can_retry_after_upgrade(
    db_uri: str, require_success: bool
) -> None:
    """Message/retry helpers retain the actionable error and rejected inits are evicted."""
    from omnigent.server.routes import sessions as sessions_routes

    initializer, conversation, registry, client = _attachment_initializer(db_uri, "sample.zip", [])
    client.release.set()
    with pytest.raises(OmnigentError, match="Update Omnigent") as error:
        await sessions_routes._ensure_runner_session_initialized(
            conversation.id,
            conversation,
            client,  # type: ignore[arg-type]
            initializer._conversation_store,  # type: ignore[arg-type]
            initializer=initializer,
            require_success=require_success,
        )
    assert error.value.code == ErrorCode.CONFLICT
    assert not client.calls
    assert not initializer._tasks

    assert isinstance(registry.connection, _AdvertisedRunner)
    registry.connection.hello.capabilities.append(CAP_PATH_ATTACHMENTS)
    response = await initializer.initialize(conversation, client, timeout=10)  # type: ignore[arg-type]
    assert response.status_code == 201
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_attachment_validation_preserves_single_flight(db_uri: str) -> None:
    """Concurrent reconnect and message initialization share the async validation/post."""
    initializer, conversation, _, client = _attachment_initializer(
        db_uri, "sample.zip", [CAP_PATH_ATTACHMENTS]
    )
    first = asyncio.create_task(initializer.initialize(conversation, client, timeout=10))  # type: ignore[arg-type]
    await client.entered.wait()
    second = asyncio.create_task(initializer.initialize(conversation, client, timeout=10))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    client.release.set()
    first_response, second_response = await asyncio.gather(first, second)
    assert first_response is second_response
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_init_logs_rejection_retry_and_cached_success_once() -> None:
    from tests.debug_log_helpers import capture_debug_rows

    registry = _Registry()
    client = _Client()
    client.release.set()
    initializer = RunnerSessionInitializer(registry, server_version="test")  # type: ignore[arg-type]
    conversation = _conversation()
    client.response_json = {"error": "runner overloaded"}
    with capture_debug_rows("server") as rows:
        client.status_code = 503
        await initializer.initialize(conversation, client, timeout=1)  # type: ignore[arg-type]
        client.status_code = 201
        client.response_json = {"status": "initialized"}
        await initializer.initialize(conversation, client, timeout=1)  # type: ignore[arg-type]
        await initializer.initialize(conversation, client, timeout=1)  # type: ignore[arg-type]
    decisions = [row for row in rows if row["event_name"] == "runner_session_init_decision"]
    assert [row["attributes"]["decision"] for row in decisions] == [
        "start",
        "start",
        "reuse_completed",
    ]
    events = [
        row
        for row in rows
        if row["event_name"] and row["event_name"] != "runner_session_init_decision"
    ]
    assert [row["event_name"] for row in events] == [
        "runner_session_init_started",
        "runner_session_init_failed",
        "runner_session_init_started",
        "runner_session_initialized",
    ]
    assert all(row["session_id"] == conversation.id for row in events)
    assert all(row["attributes"]["runner_id"] == conversation.runner_id for row in events)
    # Non-2xx row carries status code, body snippet, and a distinct message.
    rejected: dict[str, Any] = events[1]
    assert rejected["attributes"]["status_code"] == "503"
    assert rejected["attributes"]["response_body"] == "runner overloaded"
    assert rejected["level"] == "WARNING"
    assert "finished" not in rejected["message"]
    # Success row logs at INFO.
    assert events[3]["level"] == "INFO"
    # The init-started row says what the server asked the runner to do.
    assert events[0]["attributes"]["resume_interrupted_turn"] == "False"
    assert events[0]["attributes"]["suppress_recovery_turn"] == "False"
    assert "recovery_id" not in events[0]["attributes"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("tunnel closed before request completed"),
        httpx.ConnectError("runner 'runner_init' is offline"),
    ],
)
async def test_init_attributes_dropped_tunnel_to_runner(error: Exception) -> None:
    """Both shapes the tunnel transport raises for a vanished runner."""
    from tests.debug_log_helpers import capture_debug_rows

    class _DroppedTunnelClient(_Client):
        async def post(self, _path: str, **kwargs: Any) -> httpx.Response:
            raise error

    initializer = RunnerSessionInitializer(_Registry(), server_version="test")  # type: ignore[arg-type]
    with capture_debug_rows("server") as rows, pytest.raises(type(error)):
        await initializer.initialize(_conversation(), _DroppedTunnelClient(), timeout=1)  # type: ignore[arg-type]
    [failed] = [row for row in rows if row["event_name"] == "runner_session_init_failed"]
    assert failed["attributes"]["error_category"] == "runner"
    assert failed["attributes"]["error_impact"] == "transient"
    assert failed["attributes"]["exc_type"] == type(error).__name__


@pytest.mark.asyncio
async def test_init_logs_transport_error_as_warning_without_traceback() -> None:
    """Transport loss during POST /v1/sessions is recoverable on the next reconnect."""
    from tests.debug_log_helpers import capture_debug_rows

    registry = _Registry()
    initializer = RunnerSessionInitializer(registry, server_version="test")  # type: ignore[arg-type]
    conversation = _conversation()

    class _TunnelDropClient:
        async def post(self, _path: str, **kwargs: Any) -> httpx.Response:
            raise httpx.ConnectError("tunnel closed before request completed")

    with capture_debug_rows("server") as rows:
        with pytest.raises(httpx.ConnectError):
            await initializer.initialize(conversation, _TunnelDropClient(), timeout=1)  # type: ignore[arg-type]

    transport_rows = [row for row in rows if row["event_name"] == "runner_session_init_failed"]
    assert len(transport_rows) == 1
    row: dict[str, Any] = transport_rows[0]
    assert row["level"] == "WARNING"
    assert row["stack_trace"] is None
    assert row["attributes"]["exc_type"] == "ConnectError"


@pytest.mark.asyncio
async def test_init_logs_unexpected_exception_as_error_with_traceback() -> None:
    """Unexpected exceptions during POST /v1/sessions stay at ERROR with traceback."""
    from tests.debug_log_helpers import capture_debug_rows

    registry = _Registry()
    initializer = RunnerSessionInitializer(registry, server_version="test")  # type: ignore[arg-type]
    conversation = _conversation()

    class _BrokenClient:
        async def post(self, _path: str, **kwargs: Any) -> httpx.Response:
            raise RuntimeError("unexpected internal error")

    with capture_debug_rows("server") as rows:
        with pytest.raises(RuntimeError):
            await initializer.initialize(conversation, _BrokenClient(), timeout=1)  # type: ignore[arg-type]

    error_rows = [row for row in rows if row["event_name"] == "runner_session_init_failed"]
    assert len(error_rows) == 1
    assert error_rows[0]["level"] == "ERROR"
    assert error_rows[0]["stack_trace"] is not None


@pytest.mark.asyncio
async def test_cancelling_waiter_preserves_shared_initialization() -> None:
    registry, client = _Registry(), _Client()
    initializer = RunnerSessionInitializer(registry, server_version="test")  # type: ignore[arg-type]
    conv = _conversation()
    waiter = asyncio.create_task(initializer.initialize(conv, client, timeout=10))  # type: ignore[arg-type]
    await client.entered.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    client.release.set()
    assert (await initializer.initialize(conv, client, timeout=10)).status_code == 201  # type: ignore[arg-type]
    assert len(client.calls) == 1


class _Agents:
    """Agent store stub whose ``get`` finds only the given ids."""

    def __init__(self, *ids: str) -> None:
        self.ids = set(ids)

    def get(self, agent_id: str) -> object | None:
        return object() if agent_id in self.ids else None


@pytest.mark.asyncio
async def test_initializer_skips_a_session_whose_agent_was_removed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The runner could only reject it: no POST, one info line, and a response
    callers recognize. An agent that still exists initializes as before."""
    from omnigent.server.runner_session_init import is_session_agent_removed

    client = _Client()
    client.release.set()
    conversation = _conversation()
    removed = RunnerSessionInitializer(  # type: ignore[arg-type]
        _Registry(), server_version="test", agent_store=_Agents()
    )
    with caplog.at_level(logging.INFO, logger="omnigent.server.runner_session_init"):
        response = await removed.initialize(conversation, client, timeout=1)  # type: ignore[arg-type]

    assert is_session_agent_removed(response)
    assert client.calls == []
    records = [r for r in caplog.records if r.name == "omnigent.server.runner_session_init"]
    assert [(r.levelname, r.exc_info) for r in records] == [("INFO", None)]
    assert records[0].event_name == "runner_session_init_decision"
    assert records[0].attributes["reason"] == "agent_removed"
    assert records[0].attributes["agent_id"] == conversation.agent_id

    present = RunnerSessionInitializer(  # type: ignore[arg-type]
        _Registry(), server_version="test", agent_store=_Agents(conversation.agent_id)
    )
    response = await present.initialize(conversation, client, timeout=1)  # type: ignore[arg-type]
    assert response.status_code == 201
    assert not is_session_agent_removed(response)
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_callers_arriving_during_the_agent_check_share_one_init() -> None:
    """The agent lookup yields, so a caller arriving meanwhile joins the first
    caller's initialization instead of sending the runner another."""
    client = _Client()
    client.release.set()
    conversation = _conversation()
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        _Registry(), server_version="test", agent_store=_Agents(conversation.agent_id)
    )
    responses = await asyncio.gather(
        *(initializer.initialize(conversation, client, timeout=1) for _ in range(2))  # type: ignore[arg-type]
    )
    assert [response.status_code for response in responses] == [201, 201]
    assert len(client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidate", ["runner", "session"])
@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_retired_initialization_preserves_each_callers_cancellation(
    invalidate: str, cancel_caller: bool
) -> None:
    registry, client = _Registry(), _Client()
    initializer = RunnerSessionInitializer(registry, server_version="test")  # type: ignore[arg-type]
    conv = _conversation()
    first = asyncio.create_task(initializer.initialize(conv, client, timeout=10))  # type: ignore[arg-type]
    await client.entered.wait()
    second = asyncio.create_task(initializer.initialize(conv, client, timeout=10))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    if cancel_caller:
        first.cancel()
    if invalidate == "runner":
        initializer.invalidate_runner("runner_init", generation=1)
    else:
        initializer.invalidate_session(conv.id)
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError if cancel_caller else ConnectionError)
    assert isinstance(results[1], ConnectionError)
    assert not second.cancelled()
    assert len(client.calls) == 1

    client.release.set()
    assert (await initializer.initialize(conv, client, timeout=10)).status_code == 201  # type: ignore[arg-type]
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_retiring_old_generation_cancels_only_its_initialization() -> None:
    registry = _Registry()
    old_client, new_client = _Client(), _Client()
    initializer = RunnerSessionInitializer(registry, server_version="test")  # type: ignore[arg-type]
    conv = _conversation()
    old = asyncio.create_task(
        initializer.initialize(conv, old_client, timeout=10, resume_interrupted_turn=True)  # type: ignore[arg-type]
    )
    await old_client.entered.wait()
    registry.connection = SimpleNamespace(generation=2)
    new = asyncio.create_task(
        initializer.initialize(conv, new_client, timeout=10, resume_interrupted_turn=True)  # type: ignore[arg-type]
    )
    await new_client.entered.wait()
    await asyncio.gather(
        *initializer.invalidate_runner(conv.runner_id, generation=1), return_exceptions=True
    )
    with pytest.raises(ConnectionError):
        await old
    assert not new.done()
    new_client.release.set()
    response = await new
    assert (
        await initializer.initialize(  # type: ignore[arg-type]
            conv, new_client, timeout=10, resume_interrupted_turn=True
        )
        is response
    )
    assert len(new_client.calls) == 1
    assert (
        old_client.calls[0]["session_init"]["recovery_id"]
        != new_client.calls[0]["session_init"]["recovery_id"]
    )


@pytest.mark.asyncio
async def test_replaced_connection_cannot_post_after_attachment_lookup(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.server.routes._sessions import helpers

    initializer, conv, registry, client = _attachment_initializer(db_uri, None, [])
    entered, release = threading.Event(), threading.Event()

    def blocked_lookup(*_args: Any) -> None:
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(helpers, "_filesystem_attachment_in_history", blocked_lookup)
    client.release.set()
    init = asyncio.create_task(initializer.initialize(conv, client, timeout=10))  # type: ignore[arg-type]
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        registry.connection = SimpleNamespace(generation=2)
        release.set()
        with pytest.raises(ConnectionError, match="tunnel changed"):
            await init
    finally:
        release.set()
        await asyncio.gather(init, return_exceptions=True)
    assert not client.calls


@pytest.mark.asyncio
async def test_delayed_initialization_cannot_follow_a_replacement_tunnel() -> None:
    """Even a request paused inside httpx remains pinned to its original connection."""
    reg = TunnelRegistry()
    hello = HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[])
    old = reg.register("runner_init", AsyncMock(), hello)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delay_send(_request: httpx.Request) -> None:
        entered.set()
        await release.wait()

    initializer = RunnerSessionInitializer(reg, server_version="test")
    async with httpx.AsyncClient(
        transport=WSTunnelTransport(reg, "runner_init"),
        base_url="http://runner",
        event_hooks={"request": [delay_send]},
    ) as client:
        init = asyncio.create_task(
            initializer.initialize(
                _conversation(), client, timeout=10, resume_interrupted_turn=True
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=budget(1))
            new = reg.register("runner_init", AsyncMock(), hello)
            assert new.generation > old.generation
            release.set()
            with pytest.raises(ConnectionError, match="before request was sent"):
                await asyncio.wait_for(init, timeout=budget(1))
        finally:
            release.set()
            init.cancel()
            await asyncio.gather(init, return_exceptions=True)
    assert not new.in_flight
    assert new.outbound_queue.empty()


@pytest.mark.asyncio
async def test_handshake_for_a_removed_agent_forwards_or_says_so() -> None:
    """A message forward goes ahead (the runner answers it); a caller that needs
    the runner ready gets the removed-agent error, not "runner unavailable"."""
    from omnigent.server.routes._sessions.orchestration import (
        _ensure_runner_session_initialized,
    )

    conversation = _conversation()
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        _Registry(), server_version="test", agent_store=_Agents()
    )
    client = _Client()
    client.release.set()

    forwarded = await _ensure_runner_session_initialized(
        conversation.id,
        conversation,
        client,
        Mock(),
        initializer,  # type: ignore[arg-type]
    )
    assert forwarded is False
    with pytest.raises(OmnigentError) as raised:
        await _ensure_runner_session_initialized(
            conversation.id,
            conversation,
            client,
            Mock(),
            initializer,
            require_success=True,  # type: ignore[arg-type]
        )
    assert raised.value.code == ErrorCode.SESSION_AGENT_MISSING
    assert client.calls == []


class _ProjectRows:
    """Sync store stub returning fixed rows, optionally raising."""

    def __init__(self, rows: list[Any] | None = None, *, error: Exception | None = None) -> None:
        self.rows = list(rows or [])
        self.error = error
        self.calls = 0

    def list_by_project(self, _project_id: str) -> list[Any]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return list(self.rows)


def _project_repository(
    repository_id: str,
    name: str,
    *,
    role: str = "related",
    remote_url: str = "",
    default_branch: str = "main",
) -> ProjectRepository:
    return ProjectRepository(
        id=repository_id,
        project_id="project_x",
        name=name,
        role=role,
        remote_url=remote_url,
        default_branch=default_branch,
        context_manifest_path=".agents/project/manifest.json",
        revision=1,
        created_at=1,
    )


def _project_binding(
    repository_id: str,
    *,
    host_id: str = "host_a",
    workspace: str = "/opt/work/omnigent",
    enabled: bool = True,
    name: str = "primary",
) -> ProjectHostBinding:
    return ProjectHostBinding(
        id=f"{name}-{host_id}",
        project_id="project_x",
        host_id=host_id,
        name=name,
        repository_id=repository_id,
        workspace=workspace,
        revision=1,
        created_at=1,
        enabled=enabled,
    )


def _project_conversation(
    *, project_id: str | None = "project_x", host_id: str | None = "host_a"
) -> Conversation:
    return dataclasses.replace(_conversation(), project_id=project_id, host_id=host_id)


def _code_initializer(
    repositories: _ProjectRows, bindings: _ProjectRows
) -> RunnerSessionInitializer:
    return RunnerSessionInitializer(  # type: ignore[arg-type]
        _Registry(),
        server_version="test",
        project_repository_store=repositories,
        project_host_binding_store=bindings,
    )


@pytest.mark.asyncio
async def test_init_snapshot_lists_this_hosts_enabled_repositories_code_first() -> None:
    """Only this host's enabled folders ride the snapshot; code comes first."""
    code = _project_repository(
        "a" * 32,
        "omnigent",
        role="code",
        remote_url="https://git.example.test/org/omnigent.git",
        default_branch="release",
    )
    related = _project_repository(
        "b" * 32, "coordination", remote_url="https://git.example.test/org/coordination.git"
    )
    initializer = _code_initializer(
        _ProjectRows([related, code]),
        _ProjectRows(
            [
                _project_binding(related.id, name="coordination"),
                _project_binding(
                    code.id, workspace="/opt/work/omnigent/fork/topic", name="primary"
                ),
                _project_binding(code.id, host_id="host_b", workspace="/opt/other"),
                _project_binding(related.id, workspace="/opt/disabled", enabled=False, name="old"),
            ]
        ),
    )
    client = _Client()
    client.release.set()

    await initializer.initialize(_project_conversation(), client, timeout=10)  # type: ignore[arg-type]

    snapshot = client.calls[0]["session_init"]["snapshot"]
    assert snapshot["project_code"] == [
        {
            "name": "omnigent",
            "role": "code",
            "folder": "/opt/work/omnigent/fork/topic",
            "remote_url": "https://git.example.test/org/omnigent.git",
            "default_branch": "release",
        },
        {
            "name": "coordination",
            "role": "related",
            "folder": "/opt/work/omnigent",
            "remote_url": "https://git.example.test/org/coordination.git",
            "default_branch": "main",
        },
    ]


@pytest.mark.asyncio
async def test_init_snapshot_redacts_remote_credentials() -> None:
    """A stored credentialed remote reaches the runner without its secret."""
    code = _project_repository(
        "a" * 32,
        "omnigent",
        role="code",
        remote_url=(
            "https://user:secret@git.example.test/org/omnigent.git?private_token=SECRETMARK#frag"
        ),
    )
    initializer = _code_initializer(
        _ProjectRows([code]),
        _ProjectRows([_project_binding(code.id)]),
    )
    client = _Client()
    client.release.set()

    await initializer.initialize(_project_conversation(), client, timeout=10)  # type: ignore[arg-type]

    snapshot = client.calls[0]["session_init"]["snapshot"]
    assert snapshot["project_code"][0]["remote_url"] == (
        "https://git.example.test/org/omnigent.git"
    )
    assert "secret" not in json.dumps(snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_id", "host_id"),
    [(None, "host_a"), ("project_x", None), ("project_x", "__sandbox__")],
)
async def test_init_snapshot_omits_project_code_when_nothing_applies(
    project_id: str | None, host_id: str | None
) -> None:
    """No project, no host, or a sandbox host leaves the field out entirely."""
    code = _project_repository("a" * 32, "omnigent", role="code")
    repositories = _ProjectRows([code])
    bindings = _ProjectRows([_project_binding(code.id)])
    initializer = _code_initializer(repositories, bindings)
    client = _Client()
    client.release.set()

    await initializer.initialize(  # type: ignore[arg-type]
        _project_conversation(project_id=project_id, host_id=host_id), client, timeout=10
    )

    assert "project_code" not in client.calls[0]["session_init"]["snapshot"]
    if project_id is None:
        assert repositories.calls == 0
        assert bindings.calls == 0


@pytest.mark.asyncio
async def test_init_snapshot_store_error_still_starts_the_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing collaboration store logs and costs the field, not the session."""
    bindings = _ProjectRows(
        [_project_binding("a" * 32)],
    )
    initializer = _code_initializer(
        _ProjectRows(error=RuntimeError("store down")),
        bindings,
    )
    client = _Client()
    client.release.set()

    with caplog.at_level(logging.WARNING, logger="omnigent.server.runner_session_init"):
        response = await initializer.initialize(  # type: ignore[arg-type]
            _project_conversation(), client, timeout=10
        )

    assert response.status_code == 201
    assert "project_code" not in client.calls[0]["session_init"]["snapshot"]
    assert any("Could not load project code locations" in r.message for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "level"),
    [(404, "WARNING"), (410, "WARNING"), (503, "WARNING"), (500, "ERROR"), (409, "ERROR")],
)
async def test_init_rejection_level_by_status(status: int, level: str) -> None:
    """Transient rejections warn; unexpected statuses stay ERROR, never 'finished'."""
    from tests.debug_log_helpers import capture_debug_rows

    client = _Client()
    client.release.set()
    client.status_code = status
    client.response_json = {"error": "nope"}
    initializer = RunnerSessionInitializer(_Registry(), server_version="test")  # type: ignore[arg-type]
    with capture_debug_rows("server") as rows:
        await initializer.initialize(_conversation(), client, timeout=1)  # type: ignore[arg-type]
    failed = [r for r in rows if r["event_name"] == "runner_session_init_failed"]
    assert len(failed) == 1
    rejected: dict[str, Any] = failed[0]
    assert rejected["attributes"]["failure_kind"] == "rejected"
    assert rejected["level"] == level
    assert rejected["attributes"]["response_body"] == "nope"
    assert "finished" not in rejected["message"]
