"""Unit, server integration, and DB tests for discussion focus mode (S3)."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.requests import HTTPConnection

from omnigent.db.db_models import workspace_scope
from omnigent.entities import (
    ErrorData,
    NewConversationItem,
)
from omnigent.entities.scheduled_task import ScheduledRunLogContext, ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runtime.agent_cache import AgentCache
from omnigent.scheduled_context import scheduled_run_scope
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, AuthProvider
from omnigent.server.discussions import (
    ArtifactState,
    DiscussionSettings,
    DiscussionStatus,
    FocusState,
    HeldProducerKind,
    HeldReplayState,
    SeatState,
    SqlAlchemyDiscussionStore,
    WakeState,
    WakeTurnPhase,
)
from omnigent.server.discussions.coordinator import DiscussionCoordinator
from omnigent.server.discussions.focus import (
    DISCUSSION_FOCUS_LABEL,
    HELD_DISCUSSION_OUTCOME,
    DiscussionFocusManager,
    evaluate_focus_ingress,
)
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.routes._sessions.orchestration import (
    _post_system_message,
    _wake_parent_for_blocked_child,
)
from omnigent.server.scheduled.fire import (
    _PROMPT_SEND_PROGRESS,
    FireDeps,
    _make_managed_sandbox_dispatch,
    _make_reuse_dispatch,
    _PromptSendProgress,
    _send_prompt,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import StartupInputContext
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


def _uid() -> str:
    return uuid.uuid4().hex


class _HeaderAuth(AuthProvider):
    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("X-Test-User")


def _grant_owner(perm_store: SqlAlchemyPermissionStore, user_id: str, session_id: str) -> None:
    perm_store.ensure_user(user_id)
    perm_store.grant(user_id, session_id, LEVEL_OWNER)


def _setup_app(
    db_uri: str,
    tmp_path: Path,
    *,
    features: str = "discussions,session_peer_messaging",
    with_auth: bool = True,
    with_peer_store: bool = True,
    runner_tunnel_tokens: frozenset[str] | None = None,
) -> tuple[
    Any,
    SqlAlchemyDiscussionStore,
    SqlAlchemyConversationStore,
    SqlAlchemyPermissionStore | None,
    SqlAlchemyPeerMessageStore | None,
]:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri) if with_auth else None
    peer_store = SqlAlchemyPeerMessageStore(db_uri) if with_peer_store else None
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=perm_store,
        peer_message_store=peer_store,
        user_preferences_store=SqlAlchemyUserPreferencesStore(db_uri),
        auth_provider=_HeaderAuth() if with_auth else None,
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        runner_tunnel_tokens=runner_tunnel_tokens,
    )
    disc_store: SqlAlchemyDiscussionStore = app.state.discussion_store
    return app, disc_store, conv_store, perm_store, peer_store


def _create_three_seat_discussion(
    disc_store: SqlAlchemyDiscussionStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore | None,
    *,
    owner: str = "alice",
    now_ms: int = 1_000_000,
    status: DiscussionStatus = DiscussionStatus.RUNNING,
    seat_b_state: str = "ready",
) -> tuple[str, str, str, str]:
    s_a = conv_store.create_conversation(title="starter A").id
    s_b = conv_store.create_conversation(title="seat B").id
    s_c = conv_store.create_conversation(title="seat C").id
    if perm_store is not None:
        for sid in (s_a, s_b, s_c):
            _grant_owner(perm_store, owner, sid)
    did = _uid()
    disc_store.create_discussion(
        discussion_id=did,
        starting_session_id=s_a,
        owner_id=owner,
        question="Focus verification",
        settings=DiscussionSettings(),
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
                "focus_required": True,
            },
            {
                "letter": "B",
                "session_id": s_b,
                "role": "member",
                "origin": "reused",
                "state": seat_b_state,
                "focus_required": True,
            },
            {
                "letter": "C",
                "session_id": s_c,
                "role": "member",
                "origin": "reused",
                "state": "ready",
                "focus_required": True,
            },
        ],
        now_ms=now_ms,
        initial_status=status,
    )
    return did, s_a, s_b, s_c


@pytest.mark.asyncio
async def test_s3_hold_point_refusals_exemptions_and_bound_interrupt(
    db_uri: str, tmp_path: Path
) -> None:
    """Verify _post_event_core hold order.

    Checks auth/validation/archive/refusal before hold and purpose exemptions.
    """
    app, disc_store, conv_store, perm_store, _peer_store = _setup_app(
        db_uri, tmp_path, runner_tunnel_tokens=frozenset({"tok_b"})
    )
    did, _s_a, s_b, _s_c = _create_three_seat_discussion(disc_store, conv_store, perm_store)
    conv_store.set_runner_id(s_b, token_bound_runner_id("tok_b"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Auth failure runs BEFORE focus hold
        # (non-member -> 404; read-only -> 403, nothing held).
        r_no_perm = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "bob"},
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "hijack"}]},
            },
        )
        assert r_no_perm.status_code == 404
        assert disc_store.list_held_inputs(s_b).items == ()

        assert perm_store is not None
        perm_store.ensure_user("bob")
        perm_store.grant("bob", s_b, LEVEL_READ)
        r_auth = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "bob"},
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "hijack"}]},
            },
        )
        assert r_auth.status_code == 403
        assert disc_store.list_held_inputs(s_b).items == ()

        # 2. Forged discussion_wake / discussion_release metadata in body.data -> 403.
        r_forge = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={
                "type": "message",
                "data": {"role": "user", "discussion_release": {"fence_generation": 1}},
            },
        )
        assert r_forge.status_code == 403

        # 3. Payload validation runs BEFORE focus hold (bad message schema -> 400, nothing held).
        r_bad = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={"type": "message", "data": {"role": "user", "content": "not-a-list"}},
        )
        assert r_bad.status_code == 400
        assert disc_store.list_held_inputs(s_b).items == ()

        # 4. compact, clear, retry_session, and external subagent starts -> 409 Conflict.
        for ctrl_type in ("compact", "clear", "retry_session"):
            r_ctrl = await client.post(
                f"/v1/sessions/{s_b}/events",
                headers={"X-Test-User": "alice"},
                json={"type": ctrl_type, "data": {}},
            )
            assert r_ctrl.status_code == 409, ctrl_type

        r_sub_start = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice", RUNNER_TUNNEL_TOKEN_HEADER: "tok_b"},
            json={
                "type": "external_subagent_start",
                "data": {"tool_use_id": "tu_1", "agent_id": "helper"},
            },
        )
        assert r_sub_start.status_code == 409

        # 5. Unbound interrupt (no live discussion wake) -> 409 Conflict.
        r_int_unbound = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={"type": "interrupt", "data": {}},
        )
        assert r_int_unbound.status_code == 409

        # Create a live wake for s_b; mismatched expected_wake_id still -> 409;
        # matching passes check.
        gen = disc_store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=1_000_100)
        assert gen is not None
        wake = disc_store.create_wake_intent(
            discussion_id=did,
            starting_session_id=_s_a,
            seat_letter="B",
            session_id=s_b,
            round_num=1,
            turn_phase=WakeTurnPhase.MEMBER,
            attempt_no=1,
            input_id=_uid(),
            text_only=False,
            deadline_at=2_000_000,
            now_ms=1_000_100,
            expected_lease_generation=gen,
        )
        assert wake is not None
        live_wake = disc_store.bind_wake_live(
            wake.wake_id,
            runner_id="runner-b",
            response_id="resp_b_1",
            turn_id="turn_b_1",
            now_ms=1_000_200,
            expected_lease_generation=gen,
        )
        assert live_wake is not None

        r_int_bad = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={"type": "interrupt", "data": {"expected_wake_id": _uid()}},
        )
        assert r_int_bad.status_code == 409

        # Matching bound interrupt passes focus check (no runner tunnel connected ->
        # 503 RUNNER_UNAVAILABLE, not 409).
        r_int_bound = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={"type": "interrupt", "data": {"expected_wake_id": live_wake.wake_id}},
        )
        assert r_int_bound.status_code == 503

        # 6. Exempt: external_conversation_item, subagent.status, approval, steer refused.
        r_ext = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice", RUNNER_TUNNEL_TOKEN_HEADER: "tok_b"},
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "item_data": {
                        "role": "assistant",
                        "agent": "default",
                        "content": [{"type": "output_text", "text": "ok"}],
                    },
                },
            },
        )
        assert r_ext.status_code == 202

        r_sub_status = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice", RUNNER_TUNNEL_TOKEN_HEADER: "tok_b"},
            json={"type": "subagent.status", "data": {"idle": True}},
        )
        assert r_sub_status.status_code == 202

        r_steer = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "delivery_mode": "steer",
                    "content": [{"type": "input_text", "text": "steer me"}],
                },
            },
        )
        assert r_steer.status_code == 409
        assert r_steer.json()["reason"] == "session_in_discussion"

        # 7. Held inputs: web composer message, slash command, runner child wake,
        # server runtime notice.
        r_msg = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "composer 1"}],
                },
            },
        )
        assert r_msg.status_code == 202
        b_msg = r_msg.json()
        assert b_msg["delivery_outcome"] == HELD_DISCUSSION_OUTCOME
        assert b_msg["held"] == "discussion"

        r_slash = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={
                "type": "slash_command",
                "data": {"command": "/help", "kind": "skill", "name": "help"},
            },
        )
        assert r_slash.status_code == 202
        assert r_slash.json()["delivery_outcome"] == HELD_DISCUSSION_OUTCOME

        r_child_wake = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice", RUNNER_TUNNEL_TOKEN_HEADER: "tok_b"},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "runtime_notice": True,
                    "content": [
                        {
                            "type": "input_text",
                            "text": "[System: sub-agent helper finished (completed) — result]",
                        }
                    ],
                },
            },
        )
        assert r_child_wake.status_code == 202
        assert r_child_wake.json()["delivery_outcome"] == HELD_DISCUSSION_OUTCOME

        held_items = disc_store.list_held_inputs(s_b).items
        assert len(held_items) == 3
        assert [h.producer_kind for h in held_items] == [
            HeldProducerKind.COMPOSER,
            HeldProducerKind.COMPOSER,
            HeldProducerKind.CHILD_NOTICE,
        ]
        assert [h.seq for h in held_items] == [1, 2, 3]

        # 8. Archived / closed checks still refuse BEFORE holding.
        conv_store.update_conversation(s_b, archived=True)
        r_arch = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "after archive"}],
                },
            },
        )
        assert r_arch.status_code == 409
        assert len(disc_store.list_held_inputs(s_b).items) == 3


@pytest.mark.asyncio
async def test_s3_prefocus_startup_exempt_and_joining_to_ready_and_wake_bypass(
    db_uri: str, tmp_path: Path
) -> None:
    """#7: pre-focus StartupInputContext settles without recapture.

    Also verifies JOINING->READY promotion and discussion_wake bypassing wait_for_startup.
    """
    app, disc_store, conv_store, _perm_store, _peer_store = _setup_app(
        db_uri, tmp_path, with_auth=False, with_peer_store=False
    )
    s_a = conv_store.create_conversation(title="starter A").id
    s_b = conv_store.create_conversation(title="seat B").id
    s_c = conv_store.create_conversation(title="seat C").id

    # Pre-focus pending startup input on s_b (label startup=pending).
    conv_store.set_labels(s_b, {"omnigent.startup": "pending"})
    [pending_item] = conv_store.append(
        s_b,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "pre-focus startup"}],
                },
            )
        ],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_create = await client.post(
            "/v1/discussions",
            json={
                "starting_session_id": s_a,
                "question": "Pre-focus startup drain",
                "seats": [
                    {"letter": "A", "session_id": s_a, "role": "moderator"},
                    {"letter": "B", "session_id": s_b, "role": "member"},
                    {"letter": "C", "session_id": s_c, "role": "member"},
                ],
            },
        )
        assert r_create.status_code == 200
        did = r_create.json()["id"]

    seats = disc_store.list_seats(did)
    seat_b = next(s for s in seats if s.letter == "B")
    assert seat_b.state == SeatState.JOINING

    # While JOINING with pre-focus startup input, tick keeps STARTING.
    coord: DiscussionCoordinator = app.state.discussion_coordinator
    await coord.tick_discussion(did)
    disc_now = disc_store.get_discussion(did)
    assert disc_now is not None and disc_now.status == DiscussionStatus.STARTING

    # Verified StartupInputContext is EXEMPT from focus hold.
    ctx = StartupInputContext(
        app=app,
        headers=httpx.Headers({}),  # type: ignore[arg-type]
        user_id=None,
        input_id=pending_item.id,
    )
    decision = evaluate_focus_ingress(
        discussion_store=disc_store,
        conversation_store=conv_store,
        request=ctx,
        session_id=s_b,
        body=SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": "pre-focus startup"}],
            },
        ),
    )
    assert decision.action == "exempt_startup"
    assert disc_store.list_held_inputs(s_b).items == ()

    # Settle the pre-focus startup item and clear startup label ->
    # tick promotes JOINING -> READY -> RUNNING.
    conv_store.transition_pending_input(s_b, pending_item.id, expected="in_progress", status=None)
    conv_store.delete_label(s_b, "omnigent.startup")
    await coord.tick_discussion(did)
    disc_after = disc_store.get_discussion(did)
    assert disc_after is not None and disc_after.status == DiscussionStatus.RUNNING

    # Validated discussion_wake bypasses wait_for_startup even when startup label is "pending".
    conv_store.set_labels(s_c, {"omnigent.startup": "pending"})
    wake_now = max(2_000_000, (disc_after.lease_until or 0) + 1_000)
    gen = disc_store.claim_or_renew_lease(did, owner="coord-2", ttl_s=60, now_ms=wake_now)
    assert gen is not None
    wake_c = disc_store.create_wake_intent(
        discussion_id=did,
        starting_session_id=s_a,
        seat_letter="C",
        session_id=s_c,
        round_num=1,
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=9,
        input_id=_uid(),
        text_only=False,
        deadline_at=wake_now + 1_000_000,
        now_ms=wake_now,
        expected_lease_generation=gen,
    )
    assert wake_c is not None
    req = PeerSweeper._synthetic_request(s_c, app, runtime_notice=True)
    req.state.discussion_wake = {
        "discussion_id": did,
        "wake_id": wake_c.wake_id,
        "turn_token": wake_c.turn_token,
        "generation": 1,
    }
    wake_decision = evaluate_focus_ingress(
        discussion_store=disc_store,
        conversation_store=conv_store,
        request=req,
        session_id=s_c,
        body=SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "wake"}]},
        ),
    )
    assert wake_decision.action == "exempt_wake"


@pytest.mark.asyncio
async def test_s3_direct_dispatch_scheduled_child_wake_and_peer_handoff(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#6: scheduled/fire.py, orchestration._wake_parent_for_blocked_child,
    and SDK peer handoff.
    """
    app, disc_store, conv_store, perm_store, peer_store = _setup_app(
        db_uri,
        tmp_path,
        with_auth=True,
        with_peer_store=True,
        runner_tunnel_tokens=frozenset({"tok_sender"}),
    )
    assert perm_store is not None and peer_store is not None
    _did, s_a, s_b, _s_c = _create_three_seat_discussion(disc_store, conv_store, perm_store)

    # 1. SDK peer send to idle focused seat s_b:
    # Focus holds the input. Only receiver acceptance can mark it delivered.
    sender = conv_store.get_conversation(s_a)
    assert sender is not None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Bind sender's runner id to the allow-listed tunnel token so peer-messages authorizes it.
        conv_store.set_runner_id(s_a, token_bound_runner_id("tok_sender"))
        r_peer = await client.post(
            f"/v1/sessions/{s_b}/peer-messages",
            headers={"X-Test-User": "alice", RUNNER_TUNNEL_TOKEN_HEADER: "tok_sender"},
            json={"sender_session_id": s_a, "text": "peer hello during discussion"},
        )
        assert r_peer.status_code == 200
        body = r_peer.json()
        assert body["disposition"] == "queued"
        assert body["reason"] == "uncertain"
        peer_rec = peer_store.get(body["peer_id"])
        assert peer_rec is not None
        assert peer_rec.state == "delivering"
        assert peer_rec.accepted_at is None

        # Steer peer message refused with session_in_discussion.
        r_peer_steer = await client.post(
            f"/v1/sessions/{s_b}/peer-messages",
            headers={"X-Test-User": "alice", RUNNER_TUNNEL_TOKEN_HEADER: "tok_sender"},
            json={
                "sender_session_id": s_a,
                "text": "steer hello",
                "delivery": "steer",
            },
        )
        assert r_peer_steer.status_code == 200
        assert r_peer_steer.json()["disposition"] == "refused"
        assert r_peer_steer.json()["reason"] == "session_in_discussion"

    held_peer = disc_store.list_held_inputs(s_b).items[-1]
    assert held_peer.producer_kind == HeldProducerKind.PEER
    assert peer_rec.reason == f"deferred:{held_peer.input_id}"
    payload_json = json.loads(disc_store.read_held_payload(held_peer).decode("utf-8"))
    assert "peer_delivery" not in payload_json["data"]
    assert "sdk_peer_delivery" not in payload_json["data"]
    assert payload_json["data"]["peer_message_id"] == body["peer_id"]
    assert held_peer.producer_context.get("trusted_peer") is True

    # 2. Scheduled fire (_send_prompt, _make_reuse_dispatch, _make_managed_sandbox_dispatch).
    task = ScheduledTask(
        id="task_s3_1",
        name="Check status",
        prompt="Run periodic check",
        agent_id="agent-1",
        rrule="FREQ=DAILY",
        user_id="alice",
        timezone="UTC",
        created_at=1_000_000,
        session_mode="continue",
        session_id=s_b,
        execution_target="connected_host",
    )
    conv_b = conv_store.get_conversation(s_b)
    assert conv_b is not None
    dispatched_marks: list[str] = []

    async def _mark_dispatch() -> None:
        dispatched_marks.append("begun")

    class _FakeStartup:
        async def enqueue(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("startup_inputs.enqueue must not run while focused")

    deps = FireDeps(
        scheduled_task_store=None,
        agent_store=app.state.agent_store if hasattr(app.state, "agent_store") else None,
        conversation_store=conv_store,
        permission_store=perm_store,
        host_store=None,
        host_registry=None,
        startup_inputs=_FakeStartup(),
        app_state=app.state,
    )
    progress = _PromptSendProgress(_mark_dispatch)
    tok = _PROMPT_SEND_PROGRESS.set(progress)
    try:
        with scheduled_run_scope(
            ScheduledRunLogContext(
                task_id="task_s3_1",
                run_id="run_s3_1",
                task_workspace_id=0,
                scheduled_at=1_000,
                target="connected_host",
                session_mode="continue",
            ),
            session_id=s_b,
        ):
            from types import SimpleNamespace

            from omnigent.server.scheduled import fire as fire_mod

            # Exercise retries across seconds without changing the database or asyncio clock.
            now = 1_000
            monkeypatch.setattr(fire_mod, "time", SimpleNamespace(time=lambda: now))
            await _make_reuse_dispatch(deps)(conv_b, task)
            assert progress.started is True
            assert dispatched_marks == ["begun"]

            now += 1
            await _send_prompt(deps, conv_b, None, task)
            now += 1
            await _make_managed_sandbox_dispatch(deps)(conv_b, task)
    finally:
        _PROMPT_SEND_PROGRESS.reset(tok)

    sched_held = [
        h
        for h in disc_store.list_held_inputs(s_b).items
        if h.producer_kind == HeldProducerKind.SCHEDULED_FIRE
    ]
    assert len(sched_held) == 1  # deterministic scheduled_input_id deduplicated cleanly
    assert sched_held[0].producer_context["scheduled_run"]["run_id"] == "run_s3_1"

    # 3. _wake_parent_for_blocked_child -> held_discussion mapped to True,
    # while card_answer_wake stays untouched.
    child_conv = conv_store.create_conversation(title="child", parent_conversation_id=s_b)
    woke = await _wake_parent_for_blocked_child(
        s_b,
        child_conv,
        "[System: sub-agent child is blocked awaiting human approval]",
        conversation_store=conv_store,
        runner_router=None,
    )
    assert woke is True
    child_notices = [
        h
        for h in disc_store.list_held_inputs(s_b).items
        if h.producer_kind == HeldProducerKind.CHILD_NOTICE
    ]
    assert len(child_notices) == 1

    # Card/approval callbacks via _post_system_message bypass focus hold
    # (not held; returns False with no runner).
    card_ok = await _post_system_message(
        s_b,
        "[System: card answer]",
        conversation_store=conv_store,
        runner_router=None,
        approval_notice_id="notice_1",
    )
    assert card_ok is False
    assert (
        len(
            [
                h
                for h in disc_store.list_held_inputs(s_b).items
                if h.producer_kind == HeldProducerKind.CHILD_NOTICE
            ]
        )
        == 1
    )


@pytest.mark.asyncio
async def test_s3_strict_hol_drain_oversize_concurrency_reconcile_and_flag_off(
    db_uri: str, tmp_path: Path
) -> None:
    """#1, #4, #10: oversize payloads, HOL blocking, uncertain reconcile, race,
    label retry, and flag-off drain.
    """
    app, disc_store, conv_store, perm_store, _peer_store = _setup_app(
        db_uri, tmp_path, with_auth=True
    )
    assert perm_store is not None
    did, _s_a, s_b, _s_c = _create_three_seat_discussion(disc_store, conv_store, perm_store)

    # Enqueue 3 inputs: inline (seq 1), oversize >4KB ArtifactStore (seq 2), inline peer (seq 3).
    ob = disc_store.get_release_obligation(s_b)
    assert ob is not None
    oversize_text = "O" * 5_500
    ev1 = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "msg-1"}]},
    )
    ev2 = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": oversize_text}]},
    )
    ev3 = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "peer_message_id": "pm_3",
            "content": [{"type": "input_text", "text": "msg-3"}],
        },
    )
    id1 = _uid()
    id2 = _uid()
    id3 = _uid()
    disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did,
        input_id=id1,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(ev1.model_dump(mode="json")).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=100,
    )
    r2, _ = disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did,
        input_id=id2,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(ev2.model_dump(mode="json")).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=101,
    )
    assert r2.artifact_state == ArtifactState.COMMITTED
    assert r2.payload_artifact_key is not None
    disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did,
        input_id=id3,
        producer_kind=HeldProducerKind.PEER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(ev3.model_dump(mode="json")).encode("utf-8"),
        producer_context={"trusted_peer": True, "peer_message_id": "pm_3"},
        cancel_generation=0,
        now_ms=102,
    )

    # Adjourn the discussion.
    gen = disc_store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=200)
    assert gen is not None
    disc_store.apply_coordinator_transition(
        did,
        expected_lease_generation=gen,
        now_ms=200,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 200},
        ensure_obligations=True,
        release_active_guards=True,
    )

    # Simulate seq 1 experiencing lost acceptance (ambiguous TransportError),
    # AFTER persist_input wrote a raw user item!
    # Raw persist_input user row MUST NOT mark seq 1 delivered;
    # seq 2 & 3 MUST remain blocked (HOL)!
    delivered_ids: list[str] = []
    clock_box = {"now": 1_000}

    async def scripted_post(
        request: Any,
        session_id: str,
        body: SessionEventInput,
        *,
        acting_user_id: str | None = None,
        trusted_peer: bool = False,
    ) -> dict[str, Any]:
        sid_input = str(body.data.get("stable_id") or "")
        if sid_input == id1:
            # Write raw pre-forward user item, then raise ambiguous TransportError.
            conv_store.append(
                session_id,
                [
                    NewConversationItem(
                        stable_id=id1,
                        type="message",
                        status="completed",
                        response_id="turn_prefwd_1",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": "msg-1"}],
                        },
                    )
                ],
            )
            raise httpx.ReadTimeout("lost reply")
        delivered_ids.append(sid_input)
        return {"queued": True, "forwarded": True, "item_id": f"item_{sid_input}"}

    reconcile_verdict: dict[str, str | None] = {"v": None}

    async def custom_reconcile(session_id: str, head: Any) -> str | None:
        return reconcile_verdict["v"]

    mgr = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=scripted_post,
        reconcile_fn=custom_reconcile,
        clock_ms=lambda: clock_box["now"],
    )

    state1 = await mgr.drain_session(s_b)
    assert state1 == FocusState.DRAINING
    # Verify label projected to releasing@<did>@2.
    conv_b_after = conv_store.get_conversation(s_b)
    assert conv_b_after is not None
    assert conv_b_after.labels[DISCUSSION_FOCUS_LABEL].startswith(f"releasing@{did}@")

    # Head row seq 1 is UNCERTAIN; seq 2 & 3 MUST NOT have dispatched!
    items_mid = disc_store.list_held_inputs(s_b).items
    assert items_mid[0].replay_state == HeldReplayState.UNCERTAIN
    assert items_mid[1].replay_state == HeldReplayState.HELD
    assert items_mid[2].replay_state == HeldReplayState.HELD
    assert delivered_ids == []

    # Second drain pass while still within grace & no receipt -> STILL blocked at seq 1!
    clock_box["now"] = 2_000
    state2 = await mgr.drain_session(s_b)
    assert state2 == FocusState.DRAINING
    assert delivered_ids == []

    # Now correlated receipt confirms seq 1 actually succeeded (e.g. assistant turn item landed)!
    conv_store.append(
        s_b,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="turn_prefwd_1",
                data={
                    "role": "assistant",
                    "agent": "default",
                    "content": [{"type": "output_text", "text": "reply"}],
                },
            )
        ],
    )
    # Create a new FocusManager (simulating server restart after lease TTL)
    # with no custom_reconcile!
    clock_box["now"] = 70_000
    mgr_restarted = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=scripted_post,
        clock_ms=lambda: clock_box["now"],
    )
    state3 = await mgr_restarted.drain_session(s_b)
    assert state3 == FocusState.OPEN
    # seq 1 reconciled as DELIVERED without resending; seq 2 (oversize) & seq 3 replayed in order!
    assert delivered_ids == [id2, id3]
    final_items = disc_store.list_held_inputs(s_b).items
    assert [h.replay_state for h in final_items] == [
        HeldReplayState.DELIVERED,
        HeldReplayState.DELIVERED,
        HeldReplayState.DELIVERED,
    ]
    ob_final = disc_store.get_release_obligation(s_b)
    assert ob_final is not None and ob_final.focus_state == FocusState.OPEN
    assert ob_final.drain_cursor_seq == 3
    conv_b_open = conv_store.get_conversation(s_b)
    assert conv_b_open is not None and DISCUSSION_FOCUS_LABEL not in conv_b_open.labels


@pytest.mark.asyncio
async def test_s3_failed_replay_posts_quoted_notice_and_flag_off_multi_workspace(
    db_uri: str, tmp_path: Path
) -> None:
    """#1 & #10: definitive failure posts quoted resend notice.

    Also verifies flag-off drains active + already-adjourned across workspaces.
    """
    app, disc_store, conv_store, perm_store, _peer_store = _setup_app(
        db_uri, tmp_path, features="", with_auth=False
    )

    # Workspace 1: active discussion with 1 held input
    # (will fail replay to test quoted resend notice).
    with workspace_scope(1):
        did_1, _s1_a, s1_b, _s1_c = _create_three_seat_discussion(
            disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
        )
        fail_id = _uid()
        disc_store.enqueue_held_input(
            session_id=s1_b,
            discussion_id=did_1,
            input_id=fail_id,
            producer_kind=HeldProducerKind.COMPOSER,
            acting_user_id=None,
            event_type="message",
            payload_bytes=json.dumps(
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "secret-free failed msg "
                                    + ("x" * 125)
                                    + " https://alice:topsecretpass123@example.com/path"
                                ),
                            }
                        ],
                    },
                ).model_dump(mode="json")
            ).encode("utf-8"),
            producer_context={},
            cancel_generation=0,
            now_ms=100,
        )

    # Workspace 2: already-adjourned discussion whose release obligation is
    # still ACTIVE + held input.
    with workspace_scope(2):
        did_2, _s2_a, s2_b, _s2_c = _create_three_seat_discussion(
            disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
        )
        ok_id = _uid()
        disc_store.enqueue_held_input(
            session_id=s2_b,
            discussion_id=did_2,
            input_id=ok_id,
            producer_kind=HeldProducerKind.COMPOSER,
            acting_user_id=None,
            event_type="message",
            payload_bytes=json.dumps(
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "ws2 replay"}],
                    },
                ).model_dump(mode="json")
            ).encode("utf-8"),
            producer_context={},
            cancel_generation=0,
            now_ms=100,
        )
        g2 = disc_store.claim_or_renew_lease(did_2, owner="coord", ttl_s=60, now_ms=200)
        assert g2 is not None
        disc_store.apply_coordinator_transition(
            did_2,
            expected_lease_generation=g2,
            now_ms=200,
            discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 200},
            ensure_obligations=True,
            release_active_guards=True,
        )

    replayed_ws2: list[str] = []

    async def mixed_post(
        request: Any,
        session_id: str,
        body: SessionEventInput,
        *,
        acting_user_id: str | None = None,
        trusted_peer: bool = False,
    ) -> dict[str, Any]:
        if session_id == s1_b:
            raise OmnigentError("rejected permanently", code=ErrorCode.INVALID_INPUT)
        replayed_ws2.append(str(body.data.get("stable_id")))
        return {"queued": True, "forwarded": True, "item_id": "ok_item"}

    coord: DiscussionCoordinator = app.state.discussion_coordinator
    focus_mgr = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=mixed_post,
    )

    adj, rem_disc = await coord.adjourn_on_feature_disabled_pass()
    assert adj == 1
    assert rem_disc == 0

    rem_focus = await focus_mgr.run_once()
    assert rem_focus == 0

    with workspace_scope(1):
        d1_after = disc_store.get_discussion(did_1)
        assert d1_after is not None and d1_after.stop_reason == "feature_disabled"
        ob1 = disc_store.get_release_obligation(s1_b)
        assert ob1 is not None and ob1.focus_state == FocusState.OPEN
        h1 = disc_store.list_held_inputs(s1_b).items[0]
        assert h1.replay_state == HeldReplayState.FAILED
        # Quoted resend notice was posted to s1_b.
        items_s1 = conv_store.list_items(s1_b, limit=10).data
        assert any(
            isinstance(it.data, ErrorData)
            and it.data.code == "discussion_held_replay_failed"
            and "secret-free failed msg" in it.data.message
            and "topsecretpass123" not in it.data.message
            for it in items_s1
        )

    with workspace_scope(2):
        assert replayed_ws2 == [ok_id]
        ob2 = disc_store.get_release_obligation(s2_b)
        assert ob2 is not None and ob2.focus_state == FocusState.OPEN


def test_s3_db_triple_focus_lease_and_held_lifecycle(db_uri: str, tmp_path: Path) -> None:
    """DB triple (SQLite/PG/MySQL/CRDB): lease claim and held transitions.

    Covers claim_next_held_with_lease, settle, revert, and atomic open.
    """
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    disc_store = SqlAlchemyDiscussionStore(db_uri, artifact_store=artifacts)
    conv_store = SqlAlchemyConversationStore(db_uri)
    with workspace_scope(1):
        s_a = _uid()
        s_b = _uid()
        s_c = _uid()
        did = _uid()
        disc_store.create_discussion(
            discussion_id=did,
            starting_session_id=s_a,
            owner_id="alice",
            question="DB focus triple",
            settings=DiscussionSettings(),
            seats=[
                {
                    "letter": "A",
                    "session_id": s_a,
                    "role": "moderator",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "B",
                    "session_id": s_b,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "C",
                    "session_id": s_c,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
            ],
            now_ms=100,
            initial_status=DiscussionStatus.ADJOURNED,
        )
        big_payload = json.dumps(
            {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Z" * 5000}]},
            }
        ).encode("utf-8")
        h_rec, created = disc_store.enqueue_held_input(
            session_id=s_b,
            discussion_id=did,
            input_id=_uid(),
            producer_kind=HeldProducerKind.COMPOSER,
            acting_user_id="alice",
            event_type="message",
            payload_bytes=big_payload,
            producer_context={"trusted_peer": False},
            cancel_generation=1,
            now_ms=101,
        )
        assert created is True
        assert h_rec.artifact_state == ArtifactState.COMMITTED

        ob_draining = disc_store.transition_obligation_draining(s_b, discussion_id=did, now_ms=102)
        assert ob_draining is not None and ob_draining.focus_state == FocusState.DRAINING

        mgr1 = DiscussionFocusManager(
            discussion_store=disc_store, conversation_store=conv_store, worker_id="w1"
        )
        mgr2 = DiscussionFocusManager(
            discussion_store=disc_store, conversation_store=conv_store, worker_id="w2"
        )
        assert mgr1._claim_release_lease(s_b, now_ms=200) is not None
        assert mgr2._claim_release_lease(s_b, now_ms=201) is None

        att = _uid()
        claimed = mgr1._claim_next_held_with_lease(
            s_b, attempt_id=att, expected_fence_generation=ob_draining.fence_generation, now_ms=202
        )
        assert claimed is not None and claimed.replay_state == HeldReplayState.DISPATCHING

        # Revert DISPATCHING -> HELD and re-claim.
        assert mgr1._revert_held_to_held(
            s_b,
            seq=claimed.seq,
            attempt_id=att,
            expected_fence_generation=ob_draining.fence_generation,
            now_ms=203,
        )
        att2 = _uid()
        claimed2 = mgr1._claim_next_held_with_lease(
            s_b,
            attempt_id=att2,
            expected_fence_generation=ob_draining.fence_generation,
            now_ms=204,
        )
        assert claimed2 is not None
        assert mgr1._settle_held_with_lease(
            s_b,
            seq=claimed2.seq,
            attempt_id=att2,
            new_state=HeldReplayState.DELIVERED,
            advance_cursor=True,
            now_ms=205,
            expected_fence_generation=ob_draining.fence_generation,
        )
        assert disc_store.atomic_open_obligation_if_empty(
            s_b, expected_fence_generation=ob_draining.fence_generation, now_ms=206
        )
        final_ob = disc_store.get_release_obligation(s_b)
        assert final_ob is not None and final_ob.focus_state == FocusState.OPEN


@pytest.mark.asyncio
async def test_s3_split_db_stale_label_retry_and_concurrent_race_and_idle_notice(
    db_uri: str, tmp_path: Path
) -> None:
    """Split-DB stale label never re-blocks; label clear retries;
    concurrent race falls through cleanly.
    """
    app, disc_store, conv_store, perm_store, peer_store = _setup_app(
        db_uri, tmp_path, with_auth=False
    )
    did, _s_a, s_b, _s_c = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.ADJOURNED
    )
    # Simulate stale UI projection label left behind while obligation already reached OPEN.
    conv_store.set_labels(s_b, {DISCUSSION_FOCUS_LABEL: f"releasing@{did}@2"})
    ob = disc_store.transition_obligation_draining(s_b, discussion_id=did, now_ms=1_000)
    assert ob is not None
    assert disc_store.atomic_open_obligation_if_empty(
        s_b, expected_fence_generation=ob.fence_generation, now_ms=1_001
    )

    # Stale label alone MUST NOT block admission in _post_event_core!
    dec = evaluate_focus_ingress(
        discussion_store=disc_store,
        conversation_store=conv_store,
        request=PeerSweeper._synthetic_request(s_b, app),
        session_id=s_b,
        body=SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "after open"}]},
        ),
    )
    assert dec.action == "not_focused"

    # Non-default workspace (ws=3) stale OPEN label clears on boot sweep,
    # and subsequent 1s ticks skip full list_label_values scans.
    with workspace_scope(3):
        did_w3, _s3_a, s3_b, _s3_c = _create_three_seat_discussion(
            disc_store, conv_store, perm_store, status=DiscussionStatus.ADJOURNED
        )
        conv_store.set_labels(s3_b, {DISCUSSION_FOCUS_LABEL: f"releasing@{did_w3}@2"})
        ob_w3 = disc_store.transition_obligation_draining(s3_b, discussion_id=did_w3, now_ms=1_000)
        assert ob_w3 is not None
        assert disc_store.atomic_open_obligation_if_empty(
            s3_b, expected_fence_generation=ob_w3.fence_generation, now_ms=1_001
        )

    orig_list_labels = conv_store.list_label_values
    label_scans: list[str] = []

    def counting_list_labels(key: str) -> dict[str, str]:
        label_scans.append(key)
        return orig_list_labels(key)

    conv_store.list_label_values = counting_list_labels  # type: ignore[method-assign]

    # Transient label clear failure retries on subsequent run_once() and eventually clears label.
    orig_delete_label = conv_store.delete_label
    fail_once = {"flag": True}

    def flaky_delete_label(sid: str, key: str) -> Any:
        if sid == s_b and fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("transient ConversationBase error")
        return orig_delete_label(sid, key)

    conv_store.delete_label = flaky_delete_label  # type: ignore[method-assign]
    mgr = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=lambda *a, **kw: asyncio.sleep(0, result={"forwarded": True}),
    )
    rem1 = await mgr.run_once()
    assert rem1 >= 1
    assert DISCUSSION_FOCUS_LABEL in (conv_store.get_conversation(s_b).labels or {})  # type: ignore[union-attr]
    with workspace_scope(3):
        conv_w3 = conv_store.get_conversation(s3_b)
        assert conv_w3 is not None and DISCUSSION_FOCUS_LABEL not in (conv_w3.labels or {})
    boot_scans = len(label_scans)
    assert boot_scans >= 1

    rem2 = await mgr.run_once()
    assert rem2 == 0
    assert DISCUSSION_FOCUS_LABEL not in (conv_store.get_conversation(s_b).labels or {})  # type: ignore[union-attr]
    assert len(label_scans) == boot_scans  # no full label scan on subsequent tick

    # Re-held HELD_DISCUSSION_OUTCOME during replay reverts DISPATCHING -> HELD cleanly,
    # and _runner_input_error_id uncertain card resolves UNCERTAIN -> FAILED.
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes._sessions.orchestration import _runner_input_error_id

    did_r, _sr_a, sr_b, _sr_c = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    rid = _uid()
    disc_store.enqueue_held_input(
        session_id=sr_b,
        discussion_id=did_r,
        input_id=rid,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id=None,
        event_type="message",
        payload_bytes=json.dumps(
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "rehold"}]},
            ).model_dump(mode="json")
        ).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=100,
    )
    gr = disc_store.claim_or_renew_lease(did_r, owner="coord", ttl_s=60, now_ms=200)
    assert gr is not None
    disc_store.apply_coordinator_transition(
        did_r,
        expected_lease_generation=gr,
        now_ms=200,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 200},
        ensure_obligations=True,
        release_active_guards=True,
    )
    rehold_mgr = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=lambda *a, **kw: asyncio.sleep(
            0, result={"queued": True, "delivery_outcome": HELD_DISCUSSION_OUTCOME}
        ),
    )
    st_rehold = await rehold_mgr.drain_session(sr_b)
    assert st_rehold == FocusState.DRAINING
    assert disc_store.list_held_inputs(sr_b).items[0].replay_state == HeldReplayState.HELD

    # Mark UNCERTAIN and insert native_input_delivery_uncertain via _runner_input_error_id.
    raw_pid = pending_inputs.make_pending_id(sr_b, rid)
    err_id = _runner_input_error_id(sr_b, raw_pid, None, True)
    conv_store.append(
        sr_b,
        [
            NewConversationItem(
                stable_id=err_id,
                response_id="resp_uncertain",
                type="error",
                data=ErrorData(
                    source="execution",
                    code="native_input_delivery_uncertain",
                    message="uncertain",
                ),
            )
        ],
    )
    ob_r = disc_store.get_release_obligation(sr_b)
    assert ob_r is not None
    att_u = _uid()
    assert (
        rehold_mgr._claim_next_held_with_lease(
            sr_b,
            attempt_id=att_u,
            expected_fence_generation=ob_r.fence_generation,
            now_ms=300,
        )
        is not None
    )
    assert rehold_mgr._settle_held_with_lease(
        sr_b,
        seq=1,
        attempt_id=att_u,
        new_state=HeldReplayState.UNCERTAIN,
        advance_cursor=False,
        now_ms=301,
        expected_fence_generation=ob_r.fence_generation,
    )
    st_u = await rehold_mgr.drain_session(sr_b)
    assert st_u == FocusState.DRAINING
    assert disc_store.list_held_inputs(sr_b).items[0].replay_state == HeldReplayState.UNCERTAIN

    # routes_peer.peer_send with request=None & app_state refuses steer with session_in_discussion.
    from fastapi import APIRouter

    from omnigent.server.routes.sessions.routes_peer import register_peer_routes

    assert peer_store is not None
    peer_send = register_peer_routes(
        APIRouter(),
        post_event_impl=app.state.discussion_post_event_impl,
        conversation_store=conv_store,
        feature_flags=app.state.feature_flags,
        peer_message_store=peer_store,
        app_state=app.state,
    ).send

    _did_p, sp_a, sp_b, _sp_c = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    sender_conv = conv_store.get_conversation(sp_a)
    assert sender_conv is not None
    peer_steer_res = await peer_send(
        sender=sender_conv,
        receiver_id=sp_b,
        text="steer via app_state",
        correlation_id=None,
        delivery="steer",
    )
    assert peer_steer_res["disposition"] == "refused"
    assert peer_steer_res["reason"] == "session_in_discussion"

    # Concurrent race: hold_event_for_discussion called with stale ACTIVE
    # obligation after OPEN returns None.
    from omnigent.server.discussions.focus import hold_event_for_discussion

    raced = hold_event_for_discussion(
        discussion_store=disc_store,
        session_id=s_b,
        obligation=ob,
        body=SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "raced"}]},
        ),
        acting_user_id=None,
    )
    assert raced is None


@pytest.mark.asyncio
async def test_s3_codex_review_regressions(db_uri: str, tmp_path: Path) -> None:
    """Verify Codex R1 findings: atomic leases, WRITING/duplicate held safety,
    slash pre-validation/correlation, WRONG_REPLICA yield, retryable notices,
    pre-focus watermark + deliver_turn gating, and wake readiness recheck.
    """
    from unittest.mock import patch

    from sqlalchemy import update
    from starlette.datastructures import Headers

    from omnigent.db.discussion_models import SqlDiscussionHeldInput
    from omnigent.runtime import pending_inputs
    from omnigent.server.discussions.focus import (
        _HEX32_RE,
        _validate_release_marker,
        hold_event_for_discussion,
    )
    from omnigent.server.startup_inputs import deliver_turn

    app, disc_store, conv_store, perm_store, _peer_store = _setup_app(
        db_uri, tmp_path, with_auth=True, with_peer_store=False
    )
    did, s_a, s_b, s_c = _create_three_seat_discussion(disc_store, conv_store, perm_store)
    ob = disc_store.get_release_obligation(s_b)
    assert ob is not None

    # 1. Malformed non-hex stable_id normalized to 32-hex; edited draft allocates fresh id;
    # different author reusing same stable_id -> 409 CONFLICT.
    ack1 = hold_event_for_discussion(
        discussion_store=disc_store,
        session_id=s_b,
        obligation=ob,
        body=SessionEventInput(
            type="message",
            data={
                "role": "user",
                "stable_id": "bad/not-hex-id",
                "content": [{"type": "input_text", "text": "first"}],
            },
        ),
        acting_user_id="alice",
        now_ms=1_000,
    )
    assert ack1 is not None
    assert _HEX32_RE.fullmatch(ack1["held_id"])

    same_stable = _uid()
    ack2 = hold_event_for_discussion(
        discussion_store=disc_store,
        session_id=s_b,
        obligation=ob,
        body=SessionEventInput(
            type="message",
            data={
                "role": "user",
                "stable_id": same_stable,
                "content": [{"type": "input_text", "text": "draft v1"}],
            },
        ),
        acting_user_id="alice",
        now_ms=1_001,
    )
    assert ack2 is not None and ack2["held_id"] == same_stable

    # Identical retry returns same held_id; edited draft allocates fresh 32-hex id.
    ack2_dup = hold_event_for_discussion(
        discussion_store=disc_store,
        session_id=s_b,
        obligation=ob,
        body=SessionEventInput(
            type="message",
            data={
                "role": "user",
                "stable_id": same_stable,
                "content": [{"type": "input_text", "text": "draft v1"}],
            },
        ),
        acting_user_id="alice",
        now_ms=1_002,
    )
    assert ack2_dup is not None and ack2_dup["held_id"] == same_stable

    ack2_edit = hold_event_for_discussion(
        discussion_store=disc_store,
        session_id=s_b,
        obligation=ob,
        body=SessionEventInput(
            type="message",
            data={
                "role": "user",
                "stable_id": same_stable,
                "content": [{"type": "input_text", "text": "draft v2 edited"}],
            },
        ),
        acting_user_id="alice",
        now_ms=1_003,
    )
    assert ack2_edit is not None and ack2_edit["held_id"] != same_stable

    with pytest.raises(OmnigentError) as exc_author:
        hold_event_for_discussion(
            discussion_store=disc_store,
            session_id=s_b,
            obligation=ob,
            body=SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "stable_id": same_stable,
                    "content": [{"type": "input_text", "text": "draft v1"}],
                },
            ),
            acting_user_id="bob",
            now_ms=1_004,
        )
    assert exc_author.value.code == ErrorCode.CONFLICT

    # 2. Malformed slash_command fails before hold (400 INVALID_INPUT, not held).
    before_count = len(disc_store.list_held_inputs(s_b).items)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_bad_slash = await client.post(
            f"/v1/sessions/{s_b}/events",
            headers={"X-Test-User": "alice"},
            json={"type": "slash_command", "data": {"kind": "builtin", "name": "clear"}},
        )
        assert r_bad_slash.status_code == 400
    assert len(disc_store.list_held_inputs(s_b).items) == before_count

    # 3. Pre-focus join_watermark_seq rejects post-focus startup items; deliver_turn holds!
    post_item_id = _uid()
    conv_store.append(
        s_b,
        [
            NewConversationItem(
                stable_id=post_item_id,
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "post-focus"}]},
            )
        ],
    )
    post_ctx = StartupInputContext(
        app=app, headers=Headers(), user_id="alice", input_id=post_item_id
    )
    post_dec = evaluate_focus_ingress(
        discussion_store=disc_store,
        conversation_store=conv_store,
        request=post_ctx,
        session_id=s_b,
        body=SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "post-focus"}]},
        ),
    )
    assert post_dec.action == "hold"

    conv_b = conv_store.get_conversation(s_b)
    assert conv_b is not None
    startup_q = app.state.startup_inputs
    assert (
        await deliver_turn(
            app,
            startup_q,
            conv_b,
            "factory annotation during focus",
            user_id="alice",
            stable_id=_uid(),
        )
        is True
    )
    assert disc_store.list_held_inputs(s_b).items[-1].producer_kind == (
        HeldProducerKind.RUNTIME_NOTICE
    )

    # 4. Wake readiness recheck at _post_event_core ingress defers when startup becomes pending.
    conv_store.set_labels(s_c, {"omnigent.startup": "pending"})
    gen_c = disc_store.claim_or_renew_lease(did, owner="coord-w", ttl_s=60, now_ms=2_000_000)
    assert gen_c is not None
    wake_c = disc_store.create_wake_intent(
        discussion_id=did,
        starting_session_id=s_a,
        seat_letter="C",
        session_id=s_c,
        round_num=1,
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=3,
        input_id=_uid(),
        text_only=False,
        deadline_at=3_000_000,
        now_ms=2_000_000,
        expected_lease_generation=gen_c,
    )
    assert wake_c is not None
    req_wake = PeerSweeper._synthetic_request(s_c, app, runtime_notice=True)
    req_wake.state.discussion_wake = {
        "discussion_id": did,
        "wake_id": wake_c.wake_id,
        "turn_token": wake_c.turn_token,
        "generation": 1,
    }
    res_deferred = await app.state.discussion_post_event_impl(
        req_wake,
        s_c,
        SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "wake"}]},
        ),
        acting_user_id="alice",
    )
    assert res_deferred == {"queued": False, "deferred": "seat_not_ready"}

    # 5. Atomic release lease + release marker owner/attempt check + WRITING timeout +
    # pending_inputs raw vs accepted + WRONG_REPLICA relinquish + retryable notice append!
    did2, _s2_a, s2_b, _s2_c = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    w_id = _uid()
    row_w, _ = disc_store.enqueue_held_input(
        session_id=s2_b,
        discussion_id=did2,
        input_id=w_id,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "w"}]},
            ).model_dump(mode="json")
        ).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=100,
    )
    # Mark row WRITING (simulating crashed oversize artifact upload).
    with disc_store._session("test_force_writing") as sess:
        sess.execute(
            update(SqlDiscussionHeldInput)
            .where(SqlDiscussionHeldInput.input_id == w_id)
            .values(
                inline_payload=None,
                payload_artifact_key="missing/key",
                artifact_state=int(ArtifactState.WRITING),
            )
        )
        sess.commit()

    g2 = disc_store.claim_or_renew_lease(did2, owner="coord", ttl_s=60, now_ms=200)
    assert g2 is not None
    disc_store.apply_coordinator_transition(
        did2,
        expected_lease_generation=g2,
        now_ms=200,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 200},
        ensure_obligations=True,
        release_active_guards=True,
    )

    clock_w = {"now": 1_000}
    mgr_w1 = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=lambda *a, **kw: asyncio.sleep(0, result={"forwarded": True}),
        worker_id="worker-1",
        clock_ms=lambda: clock_w["now"],
    )
    mgr_w2 = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=lambda *a, **kw: asyncio.sleep(0, result={"forwarded": True}),
        worker_id="worker-2",
        clock_ms=lambda: clock_w["now"],
    )
    # < 30s WRITING yields DRAINING cleanly without spinning.
    assert await mgr_w1.drain_session(s2_b) == FocusState.DRAINING
    # Displaced worker cannot steal unexpired lease or forge release marker.
    assert mgr_w2._claim_release_lease(s2_b, now_ms=1_500) is None
    assert (
        _validate_release_marker(
            disc_store,
            s2_b,
            {
                "session_id": s2_b,
                "fence_generation": 2,
                "held_seq": row_w.seq,
                "attempt_id": _uid(),
                "worker_id": "worker-2",
            },
        )
        is False
    )

    # Past 30s WRITING timeout + transient append failure retries notice before settling FAILED.
    clock_w["now"] = 40_000
    orig_append = conv_store.append
    append_fail = {"once": True}

    def flaky_append(sid: str, items: Any, **kw: Any) -> Any:
        if sid == s2_b and append_fail["once"]:
            append_fail["once"] = False
            raise RuntimeError("transient append failure")
        return orig_append(sid, items, **kw)

    with patch.object(conv_store, "append", side_effect=flaky_append):
        assert await mgr_w1.drain_session(s2_b) == FocusState.DRAINING
    persisted_intent = disc_store.list_held_inputs(s2_b).items[0]
    assert persisted_intent.replay_state == HeldReplayState.UNCERTAIN
    assert isinstance(persisted_intent.producer_context.get("pending_fail_notice"), dict)

    # Subsequent tick retries notice append -> succeeds and opens obligation.
    assert await mgr_w1.drain_session(s2_b) == FocusState.OPEN
    assert disc_store.list_held_inputs(s2_b).items[0].replay_state == HeldReplayState.FAILED

    # Test WRONG_REPLICA relinquishes lease & raw pending_inputs does NOT mark delivered.
    did3, _s3_a, s3_b, _s3_c = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    wr_id = _uid()
    disc_store.enqueue_held_input(
        session_id=s3_b,
        discussion_id=did3,
        input_id=wr_id,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "wrong rep"}]},
            ).model_dump(mode="json")
        ).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=100,
    )
    g3 = disc_store.claim_or_renew_lease(did3, owner="coord", ttl_s=60, now_ms=200)
    assert g3 is not None
    disc_store.apply_coordinator_transition(
        did3,
        expected_lease_generation=g3,
        now_ms=200,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 200},
        ensure_obligations=True,
        release_active_guards=True,
    )
    mgr_wr = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=lambda *a, **kw: (_ for _ in ()).throw(
            OmnigentError("other replica", code=ErrorCode.WRONG_REPLICA)
        ),
        worker_id="wrong-worker",
        clock_ms=lambda: 1_000,
    )
    assert await mgr_wr.drain_session(s3_b) == FocusState.DRAINING
    ob_wr = disc_store.get_release_obligation(s3_b)
    assert ob_wr is not None and ob_wr.lease_owner is None
    assert disc_store.list_held_inputs(s3_b).items[0].replay_state == HeldReplayState.HELD

    # Raw queued pending_inputs entry without forward_accepted must remain UNCERTAIN.
    pid_raw = pending_inputs.record(s3_b, [{"type": "input_text", "text": "q"}], stable_id=wr_id)
    assert pid_raw
    ob_wr2 = disc_store.get_release_obligation(s3_b)
    assert ob_wr2 is not None
    assert mgr_wr._claim_release_lease(s3_b, now_ms=1_000) is not None
    att_wr = _uid()
    claimed_wr = mgr_wr._claim_next_held_with_lease(
        s3_b, attempt_id=att_wr, expected_fence_generation=ob_wr2.fence_generation, now_ms=1_000
    )
    assert claimed_wr is not None
    assert await mgr_wr._check_correlated_receipts(s3_b, claimed_wr, now_ms=50_000) is None
    pending_inputs.mark_delivery_stage(s3_b, pid_raw, "forward_accepted")
    assert await mgr_wr._check_correlated_receipts(s3_b, claimed_wr, now_ms=50_000) == "delivered"


@pytest.mark.asyncio
async def test_s3_slash_reuse_author_payload_and_receipt_recovery(
    db_uri: str, tmp_path: Path
) -> None:
    """Slash stable_id enforces author/payload checks (even flag-off) & reconciles receipts."""
    from omnigent.entities import Agent
    from omnigent.runtime import pending_inputs
    from omnigent.server.discussions.focus import slash_receipt_id
    from omnigent.server.routes._sessions.helpers import _dispatch_skill_slash_command_to_runner

    app, disc_store, conv_store, perm_store, _ = _setup_app(db_uri, tmp_path, features="")
    assert perm_store is not None
    sid = conv_store.create_conversation(title="slash-session").id
    _grant_owner(perm_store, "alice", sid)
    agent = Agent(id="agent-1", created_at=0, name="helper", bundle_location="")
    sid_1 = _uid()

    seen_bodies: list[dict[str, Any]] = []
    fail_post = {"active": False}

    class _MockRunnerClient:
        async def post(self, path: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
            del timeout
            if path.endswith("/skills/resolve"):
                return httpx.Response(
                    200,
                    json={
                        "meta_text": f"<skill>{json.get('name')}:{json.get('arguments')}</skill>"
                    },
                )
            seen_bodies.append(dict(json))
            if fail_post["active"]:
                raise httpx.ConnectError("runner reset token=secret-tok-123")
            return httpx.Response(202, json={"status": "accepted"})

    runner = _MockRunnerClient()
    conv = conv_store.get_conversation(sid)
    assert conv is not None
    body_a = SessionEventInput(
        type="slash_command",
        data={"kind": "skill", "name": "review", "arguments": "r1", "stable_id": sid_1},
    )

    # First run with lost 2xx after append: persists visible+meta, sends pending_id.
    fail_post["active"] = True
    with pytest.raises(OmnigentError) as exc_lost:
        await _dispatch_skill_slash_command_to_runner(
            sid,
            conv,
            body_a,
            conv_store,
            runner,
            agent=agent,
            has_mcp_servers=False,
            created_by="alice",  # type: ignore[arg-type]
        )
    assert exc_lost.value.code == ErrorCode.RUNNER_UNAVAILABLE
    assert len(seen_bodies) == 1
    assert seen_bodies[0]["input_stable_id"] == sid_1
    assert seen_bodies[0]["pending_id"] == pending_inputs.make_pending_id(sid, sid_1)
    assert conv_store.get_item(sid, slash_receipt_id(sid, sid_1)) is None

    # Author mismatch on existing stable_id MUST reject with 409 CONFLICT even with flag off.
    with pytest.raises(OmnigentError) as exc_auth:
        await _dispatch_skill_slash_command_to_runner(
            sid,
            conv,
            body_a,
            conv_store,
            runner,
            agent=agent,
            has_mcp_servers=False,
            created_by="bob",  # type: ignore[arg-type]
        )
    assert exc_auth.value.code == ErrorCode.CONFLICT

    # Same author + different command/arguments MUST NOT reuse existing item or skip execution.
    fail_post["active"] = False
    body_diff = SessionEventInput(
        type="slash_command",
        data={"kind": "skill", "name": "review", "arguments": "different", "stable_id": sid_1},
    )
    res_diff = await _dispatch_skill_slash_command_to_runner(
        sid,
        conv,
        body_diff,
        conv_store,
        runner,
        agent=agent,
        has_mcp_servers=False,
        created_by="alice",  # type: ignore[arg-type]
    )
    assert res_diff.item_id != sid_1
    assert len(seen_bodies) == 2

    # Exact retry succeeds and persists durable receipt; subsequent exact retry short-circuits.
    res_ok = await _dispatch_skill_slash_command_to_runner(
        sid,
        conv,
        body_a,
        conv_store,
        runner,
        agent=agent,
        has_mcp_servers=False,
        created_by="alice",  # type: ignore[arg-type]
    )
    assert res_ok.item_id == sid_1
    assert conv_store.get_item(sid, slash_receipt_id(sid, sid_1)) is not None
    assert len(seen_bodies) == 3

    res_dedup = await _dispatch_skill_slash_command_to_runner(
        sid,
        conv,
        body_a,
        conv_store,
        runner,
        agent=agent,
        has_mcp_servers=False,
        created_by="alice",  # type: ignore[arg-type]
    )
    assert res_dedup.item_id == sid_1
    assert len(seen_bodies) == 3

    # Correlated receipt reconciles in DiscussionFocusManager even without assistant reply.
    did, _, s_b, _ = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    slash_hid = _uid()
    row_s, _ = disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did,
        input_id=slash_hid,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="slash_command",
        payload_bytes=json.dumps(
            SessionEventInput(
                type="slash_command",
                data={
                    "kind": "skill",
                    "name": "review",
                    "arguments": "r1",
                    "stable_id": slash_hid,
                },
            ).model_dump(mode="json")
        ).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=100,
    )
    mgr = DiscussionFocusManager(
        discussion_store=disc_store, conversation_store=conv_store, app=app
    )
    assert await mgr._check_correlated_receipts(s_b, row_s, now_ms=200) is None
    conv_store.append(
        s_b,
        [
            NewConversationItem(
                type="resource_event",
                response_id="turn_slash",
                stable_id=slash_receipt_id(s_b, slash_hid),
                data={
                    "event_type": "session.slash.accepted",
                    "resource_id": slash_hid,
                    "resource_type": "slash_command",
                },
            )
        ],
    )
    assert await mgr._check_correlated_receipts(s_b, row_s, now_ms=200) == "delivered"


@pytest.mark.asyncio
async def test_s3_reclaiming_writing_slow_upload_and_durable_notice_restart(
    db_uri: str, tmp_path: Path
) -> None:
    """RECLAIMING_WRITING yields/fails cleanly, slow upload is fenced, and notice survives."""
    from unittest.mock import patch

    from sqlalchemy import update

    from omnigent.db.discussion_models import SqlDiscussionHeldInput

    app, disc_store, conv_store, perm_store, _ = _setup_app(db_uri, tmp_path)
    did, _, s_b, _ = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    big_bytes = json.dumps(
        {
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "B" * 5000}]},
        }
    ).encode("utf-8")

    # 1. Slow upload race: once worker claims stale WRITING -> RECLAIMING_WRITING,
    # commit_held fails with CONFLICT (never acked as held_discussion).
    slow_id = _uid()
    artifacts = disc_store._require_artifact_store()
    orig_put = artifacts.put
    entered = {"hit": False}

    def slow_put(key: str, data: bytes) -> None:
        orig_put(key, data)
        if not entered["hit"]:
            entered["hit"] = True
            # Simulate worker reclaiming the stale WRITING row while upload was paused.
            g_tmp = disc_store.claim_or_renew_lease(did, owner="coord-r", ttl_s=60, now_ms=50_000)
            assert g_tmp is not None
            disc_store.apply_coordinator_transition(
                did,
                expected_lease_generation=g_tmp,
                now_ms=50_000,
                discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 50_000},
                ensure_obligations=True,
                release_active_guards=True,
            )
            disc_store.transition_obligation_draining(s_b, discussion_id=did, now_ms=50_001)
            mgr_fast = DiscussionFocusManager(
                discussion_store=disc_store,
                conversation_store=conv_store,
                app=app,
                post_event_fn=lambda *a, **kw: asyncio.sleep(0, result={"forwarded": True}),
                worker_id="fast-reclaim",
                clock_ms=lambda: 100_000,
            )
            assert mgr_fast._claim_release_lease(s_b, now_ms=100_000) is not None
            ob_f = disc_store.get_release_obligation(s_b)
            assert ob_f is not None
            head_f = disc_store.peek_oldest_incomplete_held_input(s_b)
            assert head_f is not None
            assert (
                mgr_fast._claim_stale_writing_held_with_lease(
                    s_b,
                    seq=head_f.seq,
                    attempt_id=_uid(),
                    expected_fence_generation=ob_f.fence_generation,
                    now_ms=100_000,
                )
                is not None
            )

    with patch.object(artifacts, "put", side_effect=slow_put):
        with pytest.raises(OmnigentError) as exc_slow:
            disc_store.enqueue_held_input(
                session_id=s_b,
                discussion_id=did,
                input_id=slow_id,
                producer_kind=HeldProducerKind.COMPOSER,
                acting_user_id="alice",
                event_type="message",
                payload_bytes=big_bytes,
                producer_context={},
                cancel_generation=0,
                now_ms=1_000,
            )
        assert exc_slow.value.code == ErrorCode.CONFLICT

    # 2. RECLAIMING_WRITING row: claims, deletes blob, persists failure intent across restart.
    did2, _, s2_b, _ = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    rw_id = _uid()
    disc_store.enqueue_held_input(
        session_id=s2_b,
        discussion_id=did2,
        input_id=rw_id,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=big_bytes,
        producer_context={},
        cancel_generation=0,
        now_ms=1_000,
    )
    with disc_store._session("force_reclaiming_writing") as sess:
        sess.execute(
            update(SqlDiscussionHeldInput)
            .where(SqlDiscussionHeldInput.input_id == rw_id)
            .values(
                inline_payload=None,
                artifact_state=int(ArtifactState.RECLAIMING_WRITING),
            )
        )
        sess.commit()
    g2 = disc_store.claim_or_renew_lease(did2, owner="coord-2", ttl_s=60, now_ms=2_000)
    assert g2 is not None
    disc_store.apply_coordinator_transition(
        did2,
        expected_lease_generation=g2,
        now_ms=2_000,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 2_000},
        ensure_obligations=True,
        release_active_guards=True,
    )
    mgr1 = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=lambda *a, **kw: asyncio.sleep(0, result={"forwarded": True}),
        worker_id="mgr-1",
        clock_ms=lambda: 3_000,
    )
    with patch.object(conv_store, "append", side_effect=RuntimeError("db down")):
        assert await mgr1.drain_session(s2_b) == FocusState.DRAINING
    # Release lease and start a fresh manager (empty memory) to prove restart recovery.
    assert mgr1._relinquish_release_lease(s2_b, now_ms=3_001) is True
    mgr2 = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=lambda *a, **kw: asyncio.sleep(0, result={"forwarded": True}),
        worker_id="mgr-2",
        clock_ms=lambda: 4_000,
    )
    assert await mgr2.drain_session(s2_b) == FocusState.OPEN
    final_row = disc_store.list_held_inputs(s2_b).items[0]
    assert final_row.replay_state == HeldReplayState.FAILED
    assert final_row.artifact_state == ArtifactState.NONE
    items = conv_store.list_items(s2_b, limit=10).data
    assert any(
        it.type == "error" and it.data.code == "discussion_held_replay_failed" for it in items
    )

    # 3. Diagnostic policy reason containing spaces/sensitive strings is sanitized to safe code.
    did3, _, s3_b, _ = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    pol_id = _uid()
    disc_store.enqueue_held_input(
        session_id=s3_b,
        discussion_id=did3,
        input_id=pol_id,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "p"}]},
            ).model_dump(mode="json")
        ).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=100,
    )
    g3 = disc_store.claim_or_renew_lease(did3, owner="coord-3", ttl_s=60, now_ms=200)
    assert g3 is not None
    disc_store.apply_coordinator_transition(
        did3,
        expected_lease_generation=g3,
        now_ms=200,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 200},
        ensure_obligations=True,
        release_active_guards=True,
    )
    mgr_pol = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=lambda *a, **kw: asyncio.sleep(
            0, result={"denied": True, "reason": "blocked secret header sk-arbitrary-diag-999"}
        ),
        worker_id="mgr-pol",
        clock_ms=lambda: 300,
    )
    assert await mgr_pol.drain_session(s3_b) == FocusState.OPEN
    pol_items = conv_store.list_items(s3_b, limit=10).data
    assert any(
        it.type == "error"
        and "denied:policy_denied" in it.data.message
        and "sk-arbitrary-diag-999" not in it.data.message
        for it in pol_items
    )


@pytest.mark.asyncio
async def test_s3_concurrent_lease_displaced_marker_wrong_replica_and_uncertain(
    db_uri: str, tmp_path: Path
) -> None:
    """Concurrent lease contention, stale marker fencing, takeover, and uncertain preservation."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.discussions.focus import assert_release_fence_valid
    from omnigent.server.routes._sessions.orchestration import _runner_input_error_id

    app, disc_store, conv_store, perm_store, _ = _setup_app(db_uri, tmp_path)
    did, _, s_b, _ = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    mid = _uid()
    disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did,
        input_id=mid,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "concurrent"}]},
            ).model_dump(mode="json")
        ).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=100,
    )
    g1 = disc_store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=200)
    assert g1 is not None
    disc_store.apply_coordinator_transition(
        did,
        expected_lease_generation=g1,
        now_ms=200,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 200},
        ensure_obligations=True,
        release_active_guards=True,
    )
    disc_store.transition_obligation_draining(s_b, discussion_id=did, now_ms=201)

    # 1. Concurrent lease acquisition via asyncio.gather: at most one succeeds.
    m1 = DiscussionFocusManager(
        discussion_store=disc_store, conversation_store=conv_store, worker_id="c1"
    )
    m2 = DiscussionFocusManager(
        discussion_store=disc_store, conversation_store=conv_store, worker_id="c2"
    )
    r1, r2 = await asyncio.gather(
        asyncio.to_thread(m1._claim_release_lease, s_b, now_ms=500),
        asyncio.to_thread(m2._claim_release_lease, s_b, now_ms=500),
    )
    winners = [r for r in (r1, r2) if r is not None]
    assert len(winners) == 1
    winner_mgr = m1 if r1 is not None else m2
    loser_mgr = m2 if r1 is not None else m1

    # 2. Winner claims row; displaced worker fails assert_release_fence_valid at before_forward,
    # and stale marker after lease expiry fails evaluate_focus_ingress with CONFLICT.
    ob_w = winners[0]
    att_w = _uid()
    claimed_w = winner_mgr._claim_next_held_with_lease(
        s_b, attempt_id=att_w, expected_fence_generation=ob_w.fence_generation, now_ms=600
    )
    assert claimed_w is not None
    stale_marker = {
        "session_id": s_b,
        "fence_generation": ob_w.fence_generation,
        "held_seq": claimed_w.seq,
        "attempt_id": att_w,
        "worker_id": loser_mgr._worker_id,
    }
    with pytest.raises(OmnigentError) as exc_fence:
        assert_release_fence_valid(disc_store, s_b, stale_marker)
    assert exc_fence.value.code == ErrorCode.CONFLICT

    # Stale release marker in evaluate_focus_ingress raises CONFLICT rather than falling through.
    req_stale = PeerSweeper._synthetic_request(s_b, app, runtime_notice=False)
    req_stale.state.discussion_release = stale_marker
    with pytest.raises(OmnigentError) as exc_ing:
        evaluate_focus_ingress(
            discussion_store=disc_store,
            conversation_store=conv_store,
            request=req_stale,
            session_id=s_b,
            body=SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "x"}]},
            ),
        )
    assert exc_ing.value.code == ErrorCode.CONFLICT

    # 3. WRONG_REPLICA relinquishes -> owning replica takes over and delivers once-only.
    forwarded_ids: list[str] = []

    async def _wrong_rep(*a: Any, **kw: Any) -> dict[str, Any]:
        raise OmnigentError("wrong replica", code=ErrorCode.WRONG_REPLICA)

    async def _owner_rep(req: Any, sid: str, body: SessionEventInput, **kw: Any) -> dict[str, Any]:
        forwarded_ids.append(str(body.data.get("stable_id")))
        return {"queued": True, "forwarded": True, "item_id": _uid()}

    assert winner_mgr._revert_held_to_held(
        s_b,
        seq=claimed_w.seq,
        attempt_id=att_w,
        expected_fence_generation=ob_w.fence_generation,
        now_ms=700,
    )
    assert winner_mgr._relinquish_release_lease(s_b, now_ms=701)

    mgr_wrong = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=_wrong_rep,
        worker_id="replica-wrong",
        clock_ms=lambda: 800,
    )
    mgr_owner = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        post_event_fn=_owner_rep,
        worker_id="replica-owner",
        clock_ms=lambda: 805,
    )
    assert await mgr_wrong.drain_session(s_b) == FocusState.DRAINING
    assert await mgr_owner.drain_session(s_b) == FocusState.OPEN
    assert forwarded_ids == [mid]

    # 4. native_input_delivery_uncertain stays UNCERTAIN without false fail.
    did_u, _, s_u, _ = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    uid_u = _uid()
    disc_store.enqueue_held_input(
        session_id=s_u,
        discussion_id=did_u,
        input_id=uid_u,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "u"}]},
            ).model_dump(mode="json")
        ).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=100,
    )
    g_u = disc_store.claim_or_renew_lease(did_u, owner="coord-u", ttl_s=60, now_ms=200)
    assert g_u is not None
    disc_store.apply_coordinator_transition(
        did_u,
        expected_lease_generation=g_u,
        now_ms=200,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 200},
        ensure_obligations=True,
        release_active_guards=True,
    )
    disc_store.transition_obligation_draining(s_u, discussion_id=did_u, now_ms=201)
    raw_pid = pending_inputs.make_pending_id(s_u, uid_u)
    err_id = _runner_input_error_id(s_u, raw_pid, None, True)
    conv_store.append(
        s_u,
        [
            NewConversationItem(
                type="error",
                response_id="turn_u",
                stable_id=err_id,
                data=ErrorData(
                    source="execution",
                    code="native_input_delivery_uncertain",
                    message="This message may have arrived.",
                    level="warning",
                ),
            )
        ],
    )
    mgr_u = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        app=app,
        worker_id="u-w",
        clock_ms=lambda: 500,
    )
    assert mgr_u._claim_release_lease(s_u, now_ms=500) is not None
    ob_u = disc_store.get_release_obligation(s_u)
    assert ob_u is not None
    c_u = mgr_u._claim_next_held_with_lease(
        s_u, attempt_id=_uid(), expected_fence_generation=ob_u.fence_generation, now_ms=500
    )
    assert c_u is not None
    assert await mgr_u._check_correlated_receipts(s_u, c_u, now_ms=600) is None
    assert await mgr_u.drain_session(s_u) == FocusState.DRAINING


@pytest.mark.asyncio
async def test_s3_wake_deferral_startup_handoff_and_scheduled_recovery(
    db_uri: str, tmp_path: Path
) -> None:
    """Deferred wakes keep INTENT (no attempt loss), startup hands off, scheduled recovers."""
    from omnigent.entities.scheduled_task import ScheduledTaskRun
    from omnigent.server.discussions.focus import bump_join_watermark_post_start
    from omnigent.server.discussions.wakes import DiscussionWakeDispatcher
    from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
    from omnigent.server.scheduled.fire import ClaimedRunExecutor
    from omnigent.server.startup_inputs import STARTUP_LABEL

    app, disc_store, conv_store, perm_store, _ = _setup_app(db_uri, tmp_path)
    did, s_a, s_b, _ = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    disc = disc_store.get_discussion(did)
    assert disc is not None
    seats = disc_store.list_seats(did)
    seat_b = next(s for s in seats if s.letter == "B")

    # 1. Deferred wake (readiness race) keeps WakeState.INTENT without consuming attempts.
    race_injected = {"done": False}
    orig_post = app.state.discussion_post_event_impl

    async def _racing_post(req: Any, sid: str, body: Any, **kw: Any) -> dict[str, Any]:
        if not race_injected["done"]:
            race_injected["done"] = True
            conv_store.set_labels(s_b, {HOST_LOAD_LABEL: "queued@host-1"})
            return await orig_post(req, sid, body, **kw)
        return {"queued": True, "forwarded": True, "item_id": _uid()}

    dispatcher = DiscussionWakeDispatcher(
        discussion_store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        app=app,
        post_event_fn=_racing_post,
    )
    w1 = await dispatcher.dispatch_wake(
        discussion=disc,
        seat=seat_b,
        all_seats=seats,
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=1,
        deadline_at=5_000_000,
        now_ms=1_000_000,
    )
    assert w1 is not None and w1.state == WakeState.INTENT and w1.attempt_no == 1
    # Clear the barrier and re-dispatch with refreshed seat: reuses attempt 1 -> LIVE cleanly.
    conv_store.delete_label(s_b, HOST_LOAD_LABEL)
    seats_refreshed = disc_store.list_seats(did)
    seat_b_refreshed = next(s for s in seats_refreshed if s.letter == "B")
    w1_live = await dispatcher.dispatch_wake(
        discussion=disc,
        seat=seat_b_refreshed,
        all_seats=seats_refreshed,
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=1,
        deadline_at=5_000_000,
        now_ms=1_000_001,
    )
    assert w1_live is not None and w1_live.state == WakeState.LIVE and w1_live.attempt_no == 1
    assert (
        disc_store.next_wake_attempt_no(
            did, seat_letter="B", round_num=disc.round, turn_phase=WakeTurnPhase.MEMBER
        )
        == 2
    )

    # 2. Real ManagedStartupInputs._deliver transfers single ownership cleanly.
    from starlette.datastructures import Headers

    conv_store.set_labels(s_b, {STARTUP_LABEL: "pending"})
    await app.state.startup_inputs.enqueue(
        s_b,
        SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "post-join"}]},
        ),
        user_id="alice",
        headers=Headers(),
    )
    pending_before = conv_store.list_pending_inputs(s_b)
    assert len(pending_before) == 1

    outcome = await app.state.startup_inputs._deliver(app, s_b, pending_before[0])
    assert outcome == "submitted"
    assert conv_store.list_pending_inputs(s_b) == []
    assert any(h.input_id == pending_before[0].id for h in disc_store.list_held_inputs(s_b).items)

    # bump_join_watermark_post_start advances watermark for pre-focus pending items.
    p_pre = _uid()
    conv_store.append(
        s_a,
        [
            NewConversationItem(
                stable_id=p_pre,
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "race-pre"}]},
            )
        ],
    )
    new_wm = bump_join_watermark_post_start(
        disc_store, conv_store, session_id=s_a, discussion_id=did
    )
    ob_a = disc_store.get_release_obligation(s_a)
    assert ob_a is not None and new_wm > 0 and ob_a.join_watermark_seq >= new_wm

    # 3. Scheduled recovery inspects deterministic held row before _undelivered_outcome.
    task = ScheduledTask(
        id="task_rec",
        name="rec",
        prompt="scheduled prompt",
        agent_id="agent-1",
        rrule="FREQ=DAILY",
        user_id="alice",
        timezone="UTC",
        created_at=1_000_000,
    )
    run_id = "run_rec_1"
    deps = FireDeps(
        scheduled_task_store=None,  # type: ignore[arg-type]
        agent_store=app.state.agent_store,
        conversation_store=conv_store,
        permission_store=perm_store,  # type: ignore[arg-type]
        host_store=None,
        host_registry=None,
        app_state=app.state,
    )
    rec_checker = ClaimedRunExecutor(deps, now=lambda: 100.0)
    from omnigent.server.discussions.focus import (
        hold_direct_dispatch_if_focused,
        scheduled_input_id,
    )

    ob_b = disc_store.get_release_obligation(s_b)
    assert ob_b is not None
    held_sched = hold_direct_dispatch_if_focused(
        discussion_store=disc_store,
        session_id=s_b,
        body=SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": task.prompt}]},
        ),
        producer_kind=HeldProducerKind.SCHEDULED_FIRE,
        acting_user_id="alice",
        input_id=scheduled_input_id(run_id, s_b, task.id),
    )
    assert held_sched is not None
    run_row = ScheduledTaskRun(
        id=run_id,
        scheduled_task_id=task.id,
        workspace_id=0,
        status="starting",
        scheduled_at=10,
        conversation_id=s_b,
        prompt_dispatch="not_started",
    )
    assert await rec_checker._inspect_startup(run_row) == "running"

    # When held row is absent and prompt_dispatch == "not_started", recovery returns "unsent".
    run_unsent = ScheduledTaskRun(
        id="run_never_inserted",
        scheduled_task_id=task.id,
        workspace_id=0,
        status="starting",
        scheduled_at=10,
        conversation_id=s_b,
        prompt_dispatch="not_started",
    )
    # An old task-scoped hold is not evidence for this occurrence.
    assert (
        hold_direct_dispatch_if_focused(
            discussion_store=disc_store,
            session_id=s_b,
            body=SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": task.prompt}]},
            ),
            producer_kind=HeldProducerKind.SCHEDULED_FIRE,
            acting_user_id="alice",
            input_id=scheduled_input_id(None, s_b, task.id),
        )
        is not None
    )
    assert await rec_checker._inspect_startup(run_unsent) == "unsent"


@pytest.mark.asyncio
async def test_s3_false_ack_o_changed_and_independent_split_db_repair(
    db_uri: str, tmp_path: Path
) -> None:
    """Active WRITING conflict, FAILED/prior-disc fresh id, O(changed), and split-DB repair."""
    from omnigent.server.discussions.focus import hold_event_for_discussion
    from omnigent.stores.artifact_store.local import LocalArtifactStore

    # Separate ConversationBase DB URI from DiscussionBase db_uri!
    split_conv_uri = f"sqlite:///{tmp_path / 'independent_conv.db'}"
    conv_store = SqlAlchemyConversationStore(split_conv_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "split_artifacts"))
    disc_store = SqlAlchemyDiscussionStore(db_uri, artifact_store=artifacts)
    perm_store = SqlAlchemyPermissionStore(split_conv_uri)

    s_a = conv_store.create_conversation(title="split-A").id
    s_b = conv_store.create_conversation(title="split-B").id
    s_c = conv_store.create_conversation(title="split-C").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)
    did1 = _uid()
    disc_store.create_discussion(
        discussion_id=did1,
        starting_session_id=s_a,
        owner_id="alice",
        question="Split DB",
        settings=DiscussionSettings(),
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
            },
            {
                "letter": "B",
                "session_id": s_b,
                "role": "member",
                "origin": "reused",
                "state": "ready",
            },
            {
                "letter": "C",
                "session_id": s_c,
                "role": "member",
                "origin": "reused",
                "state": "ready",
            },
        ],
        now_ms=100,
    )
    ob1 = disc_store.get_release_obligation(s_b)
    assert ob1 is not None

    # 1. Active WRITING retry raises CONFLICT instead of launching duplicate upload.
    writing_id = _uid()
    disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did1,
        input_id=writing_id,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=b'{"type":"message","data":{"role":"user","content":[{"type":"input_text","text":"w"}]}}',
        producer_context={},
        cancel_generation=0,
        now_ms=101,
    )
    from sqlalchemy import update

    from omnigent.db.discussion_models import SqlDiscussionHeldInput

    with disc_store._session("mark_writing_conflict") as sess:
        sess.execute(
            update(SqlDiscussionHeldInput)
            .where(SqlDiscussionHeldInput.input_id == writing_id)
            .values(inline_payload=None, artifact_state=int(ArtifactState.WRITING))
        )
        sess.commit()
    with pytest.raises(OmnigentError) as exc_w:
        hold_event_for_discussion(
            discussion_store=disc_store,
            session_id=s_b,
            obligation=ob1,
            body=SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "stable_id": writing_id,
                    "content": [{"type": "input_text", "text": "w"}],
                },
            ),
            acting_user_id="alice",
            now_ms=102,
        )
    assert exc_w.value.code == ErrorCode.CONFLICT

    # 2. Old FAILED row with same stable_id mints a fresh HELD row instead of false ack.
    failed_id = _uid()
    disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did1,
        input_id=failed_id,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=json.dumps(
            {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "retry me"}]},
            }
        ).encode("utf-8"),
        producer_context={},
        cancel_generation=0,
        now_ms=103,
    )
    with disc_store._session("mark_failed_row") as sess:
        sess.execute(
            update(SqlDiscussionHeldInput)
            .where(SqlDiscussionHeldInput.input_id == failed_id)
            .values(replay_state=int(HeldReplayState.FAILED), settled_at=104)
        )
        sess.commit()
    ack_fresh = hold_event_for_discussion(
        discussion_store=disc_store,
        session_id=s_b,
        obligation=ob1,
        body=SessionEventInput(
            type="message",
            data={
                "role": "user",
                "stable_id": failed_id,
                "content": [{"type": "input_text", "text": "retry me"}],
            },
        ),
        acting_user_id="alice",
        now_ms=105,
    )
    assert ack_fresh is not None and ack_fresh["held_id"] != failed_id

    # 3. Stale projection race across independent split DB: stale delete after gen 2 cleared sync
    # is repaired on current generation even though gen 2 label_sync_needed is False.
    mgr_split = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        worker_id="split-w",
        clock_ms=lambda: 200,
    )
    from unittest.mock import patch

    # Simulate worker reading gen 1, deleting label while gen 2 commits & clears label_sync_needed.
    orig_mark = disc_store.mark_obligation_label_synced
    raced = {"done": False}

    def _raced_mark(session_id: str, *, fence_generation: int, now_ms: int) -> bool:
        if session_id == s_c and not raced["done"]:
            raced["done"] = True
            disc_store.transition_obligation_draining(s_c, discussion_id=did1, now_ms=210)
            orig_mark(s_c, fence_generation=fence_generation + 1, now_ms=211)
            conv_store.delete_label(s_c, DISCUSSION_FOCUS_LABEL)
            return False
        return orig_mark(session_id, fence_generation=fence_generation, now_ms=now_ms)

    with patch.object(disc_store, "mark_obligation_label_synced", side_effect=_raced_mark):
        assert await mgr_split.reconcile_label(s_c) is True
    conv_c = conv_store.get_conversation(s_c)
    assert (
        conv_c is not None and conv_c.labels.get(DISCUSSION_FOCUS_LABEL) == f"releasing@{did1}@2"
    )

    # 4. O(changed): steady-state run_once after boot sweep skips unrelated ACTIVE seats.
    assert await mgr_split.drain_session(s_c) == FocusState.OPEN
    await mgr_split.run_once()  # boot sweep done

    with patch.object(disc_store, "get_discussion", wraps=disc_store.get_discussion) as spy_get:
        mgr_split.notify_active_change(workspace_id=1, session_ids=[s_b])
        # s_b is ACTIVE in did1; only s_b is visited (not s_a!).
        await mgr_split.run_once()
        assert spy_get.call_count <= 1


@pytest.mark.asyncio
async def test_s3_scheduled_hold_persists_session_before_enqueue_and_rechecks_under_barrier(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 #3/#4: persist conversation_id before hold; re-check focus under session_barrier."""
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from omnigent.server.routes import sessions as sessions_routes
    from omnigent.server.scheduled import fire as fire_mod
    from omnigent.server.scheduled.dispatch_scheduler import StartupLease
    from omnigent.server.scheduled.fire import (
        ClaimedRunExecutor,
        _ClaimedRunRecorder,
        _maybe_hold_scheduled_for_discussion,
    )
    from omnigent.server.scheduled.schedule import sandbox_host_id
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    app, disc_store, conv_store, perm_store, _ = _setup_app(db_uri, tmp_path)
    _did, _s_a, s_b, _s_c = _create_three_seat_discussion(
        disc_store, conv_store, perm_store, status=DiscussionStatus.RUNNING
    )
    sched_store = SqlAlchemyScheduledTaskStore(db_uri)
    sched_store.configure_dispatch(True)
    task = sched_store.create(
        _uid(),
        "continued-hold",
        "Check held recovery",
        "FREQ=DAILY",
        "alice",
        _uid(),
        "UTC",
        session_mode="continue",
        session_id=s_b,
        execution_target="connected_host",
    )
    due_task = sched_store.get(task.id)
    assert due_task is not None and due_task.next_run_at is not None
    run = sched_store.claim_scheduled_run(
        due_task,
        now=due_task.next_run_at,
        next_run_at=due_task.next_run_at + 86400,
        host_id=None,
        lease_seconds=120,
    )
    assert run is not None and run.conversation_id is None
    lease = StartupLease(
        sched_store, run, now=lambda: float(due_task.next_run_at), lease_seconds=120
    )
    deps = FireDeps(
        scheduled_task_store=sched_store,
        agent_store=app.state.agent_store,
        conversation_store=conv_store,
        permission_store=perm_store,  # type: ignore[arg-type]
        host_store=None,
        host_registry=None,
        app_state=app.state,
    )
    recorder = _ClaimedRunRecorder(deps, due_task, lease)
    conv_b = conv_store.get_conversation(s_b)
    assert conv_b is not None

    conv_store.append(
        s_b,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="previous-turn",
                data={"role": "user", "content": [{"type": "input_text", "text": "older prompt"}]},
            )
        ],
    )
    checker = ClaimedRunExecutor(deps, now=lambda: float(due_task.next_run_at))
    outcomes = []

    async def inspect_boundary() -> None:
        snapshot = sched_store.get_run(run.id)
        assert snapshot is not None and snapshot.conversation_id == s_b
        assert snapshot.prompt_dispatch == "not_started"
        outcomes.append(await checker._inspect_startup(snapshot))

    async def attach(session_id: str) -> None:
        await recorder.session_created(session_id)
        await inspect_boundary()

    async def begin() -> None:
        await inspect_boundary()
        await recorder.dispatching()

    progress = _PromptSendProgress(begin, attach_session=attach)
    tok = _PROMPT_SEND_PROGRESS.set(progress)
    try:
        with scheduled_run_scope(
            ScheduledRunLogContext(
                task_id=due_task.id,
                run_id=run.id,
                task_workspace_id=0,
                scheduled_at=run.scheduled_at,
                target="connected_host",
                session_mode="continue",
            ),
            session_id=s_b,
        ):
            held = await _maybe_hold_scheduled_for_discussion(
                deps,
                conv_b,
                due_task,
                SessionEventInput(
                    type="message",
                    data={"role": "user", "content": [{"type": "input_text", "text": "check"}]},
                ),
            )
            assert held is True
    finally:
        _PROMPT_SEND_PROGRESS.reset(tok)

    persisted_run = sched_store.get_run(run.id)
    assert persisted_run is not None and persisted_run.conversation_id == s_b
    assert outcomes == ["unsent", "running"]
    assert await checker._inspect_startup(persisted_run) == "running"

    # A fresh sandbox still needs launch cleanup before the first dispatch.
    fresh = conv_store.create_conversation(title="fresh sandbox")
    conv_store.set_labels(fresh.id, {fire_mod.SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: run.id})
    startup = SimpleNamespace(record_launch_failure=AsyncMock())
    sandbox_checker = ClaimedRunExecutor(
        replace(deps, startup_inputs=startup), now=lambda: float(due_task.next_run_at)
    )
    sandbox_run = replace(
        run,
        conversation_id=fresh.id,
        trigger_key="fresh",
        host_id=sandbox_host_id(task.id, run.workspace_id, "fresh"),
        lease_expires_at=0,
        prompt_dispatch="not_started",
    )
    assert await sandbox_checker._inspect_startup(sandbox_run) == "unsent"
    startup.record_launch_failure.assert_awaited_once()

    # R1 #4: focus begins during _ensure_runner_session_initialized -> barriered re-check holds.
    s_late = conv_store.create_conversation(title="late-focus").id
    s_m = conv_store.create_conversation(title="late-mod").id
    s_n = conv_store.create_conversation(title="late-peer").id
    assert perm_store is not None
    for sid in (s_late, s_m, s_n):
        _grant_owner(perm_store, "alice", sid)
    conv_late = conv_store.get_conversation(s_late)
    assert conv_late is not None
    late_task = ScheduledTask(
        id="task_late_focus",
        name="late",
        prompt="must hold",
        agent_id=_uid(),
        rrule="FREQ=DAILY",
        user_id="alice",
        timezone="UTC",
        created_at=1_000_000,
        session_mode="continue",
        session_id=s_late,
        execution_target="connected_host",
    )
    runner_dispatch = AsyncMock(return_value=SimpleNamespace(accepted=True))

    async def _activate_focus_during_init(*_args: Any, **_kwargs: Any) -> None:
        disc_store.create_discussion(
            discussion_id=_uid(),
            starting_session_id=s_m,
            owner_id="alice",
            question="Race focus?",
            settings=DiscussionSettings(),
            seats=[
                {
                    "letter": "A",
                    "session_id": s_m,
                    "role": "moderator",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "B",
                    "session_id": s_late,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "C",
                    "session_id": s_n,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
            ],
            now_ms=2_000,
        )

    monkeypatch.setattr(
        sessions_routes, "_ensure_runner_session_initialized", _activate_focus_during_init
    )
    monkeypatch.setattr(sessions_routes, "_dispatch_session_event_to_runner", runner_dispatch)
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    await _send_prompt(deps, conv_late, object(), late_task)
    assert runner_dispatch.await_count == 0
    held_late = disc_store.list_held_inputs(s_late).items
    assert len(held_late) == 1 and held_late[0].producer_kind == HeldProducerKind.SCHEDULED_FIRE


@pytest.mark.asyncio
async def test_s3_reclaim_deleting_artifacts_preserves_failed_deletions_for_retry(
    db_uri: str, tmp_path: Path
) -> None:
    """R1 #12: transient delete failure leaves row in DELETING until a later sweep succeeds."""
    from unittest.mock import patch

    from sqlalchemy import select, update

    from omnigent.db.discussion_models import SqlDiscussionHeldInput
    from omnigent.stores.artifact_store.local import LocalArtifactStore

    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    conv_store = SqlAlchemyConversationStore(db_uri)
    disc_store = SqlAlchemyDiscussionStore(db_uri, artifact_store=artifacts)
    s_a = conv_store.create_conversation(title="art-a").id
    s_b = conv_store.create_conversation(title="art-b").id
    s_c = conv_store.create_conversation(title="art-c").id
    did = _uid()
    disc_store.create_discussion(
        discussion_id=did,
        starting_session_id=s_a,
        owner_id="alice",
        question="Reclaim retry",
        settings=DiscussionSettings(),
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
            },
            {
                "letter": "B",
                "session_id": s_b,
                "role": "member",
                "origin": "reused",
                "state": "ready",
            },
            {
                "letter": "C",
                "session_id": s_c,
                "role": "member",
                "origin": "reused",
                "state": "ready",
            },
        ],
        now_ms=100,
    )
    key_fail = f"held/{_uid()}"
    key_ok = f"held/{_uid()}"
    artifacts.put(key_fail, b"fail-once")
    artifacts.put(key_ok, b"ok-first")
    h1, _ = disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did,
        input_id=_uid(),
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=b"{}",
        producer_context={},
        cancel_generation=0,
        now_ms=101,
    )
    h2, _ = disc_store.enqueue_held_input(
        session_id=s_b,
        discussion_id=did,
        input_id=_uid(),
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=b"{}",
        producer_context={},
        cancel_generation=0,
        now_ms=102,
    )
    with disc_store._session("mark_deleting") as sess:
        sess.execute(
            update(SqlDiscussionHeldInput)
            .where(SqlDiscussionHeldInput.seq == h1.seq)
            .values(artifact_state=int(ArtifactState.DELETING), payload_artifact_key=key_fail)
        )
        sess.execute(
            update(SqlDiscussionHeldInput)
            .where(SqlDiscussionHeldInput.seq == h2.seq)
            .values(artifact_state=int(ArtifactState.DELETING), payload_artifact_key=key_ok)
        )
        sess.commit()

    mgr = DiscussionFocusManager(
        discussion_store=disc_store,
        conversation_store=conv_store,
        worker_id="reclaim-w",
        clock_ms=lambda: 200,
    )
    orig_delete = artifacts.delete
    attempts = {"fail_key": 0}

    def _flaky_delete(key: str) -> None:
        if key == key_fail and attempts["fail_key"] == 0:
            attempts["fail_key"] += 1
            raise OSError("transient storage failure")
        orig_delete(key)

    with patch.object(artifacts, "delete", side_effect=_flaky_delete):
        assert mgr._reclaim_deleting_held_artifacts_sync(limit=2) == 1
        with disc_store._session("check_after_partial") as sess:
            rows = {
                int(r.seq): (int(r.artifact_state), r.payload_artifact_key)
                for r in sess.scalars(select(SqlDiscussionHeldInput)).all()
            }
        assert rows[h1.seq] == (int(ArtifactState.DELETING), key_fail)
        assert rows[h2.seq] == (int(ArtifactState.NONE), None)

        assert mgr._reclaim_deleting_held_artifacts_sync(limit=2) == 1
        with disc_store._session("check_after_retry") as sess:
            rows_after = {
                int(r.seq): (int(r.artifact_state), r.payload_artifact_key)
                for r in sess.scalars(select(SqlDiscussionHeldInput)).all()
            }
        assert rows_after[h1.seq] == (int(ArtifactState.NONE), None)


@pytest.mark.asyncio
async def test_setup_restart_releases_only_expired_focus(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, store, conversations, permissions, _ = _setup_app(db_uri, tmp_path)
    old, starter, sid, _ = _create_three_seat_discussion(
        store,
        conversations,
        permissions,
        status=DiscussionStatus.SETUP,
    )
    store.enqueue_held_input(
        session_id=sid,
        discussion_id=old,
        input_id="before-crash",
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=b"hello",
        producer_context={},
        cancel_generation=0,
        now_ms=1_000_001,
    )
    coord: DiscussionCoordinator = app.state.discussion_coordinator
    live, _, _, _ = _create_three_seat_discussion(
        store,
        conversations,
        permissions,
        status=DiscussionStatus.SETUP,
        now_ms=coord._clock_ms(),
    )
    racing, _, racing_sid, _ = _create_three_seat_discussion(
        store,
        conversations,
        permissions,
        status=DiscussionStatus.SETUP,
    )
    abort = store.abort_setup_discussion

    def finish_before_abort(discussion_id: str, **kwargs: Any) -> list[tuple[str, int]]:
        if discussion_id == racing:
            assert store.promote_setup_to_starting(racing, now_ms=coord._clock_ms()) is not None
        return abort(discussion_id, **kwargs)

    monkeypatch.setattr(store, "abort_setup_discussion", finish_before_abort)
    await coord.run_once()
    assert store.promote_setup_to_starting(live, now_ms=coord._clock_ms()) is not None
    assert store.list_active_starters_for_sessions([starter]) == []
    obligation = store.get_release_obligation(sid)
    assert obligation is not None and obligation.focus_state == FocusState.DRAINING
    assert store.promote_setup_to_starting(old, now_ms=coord._clock_ms()) is None
    winner = store.get_discussion(racing)
    assert winner is not None and winner.status == DiscussionStatus.STARTING
    assert store.has_unresolved_focus(racing_sid)
