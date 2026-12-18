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
                "data": {"command": "/help", "kind": "skill", "skill": "help"},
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
    db_uri: str, tmp_path: Path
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
    # strips peer_delivery & settles SessionPeerMessage as delivered.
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
        assert body["disposition"] == "delivered"
        peer_rec = peer_store.get(body["peer_id"])
        assert peer_rec is not None
        assert peer_rec.state == "delivered"
        assert peer_rec.reason is not None and peer_rec.reason.startswith("held_discussion:")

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
            await _make_reuse_dispatch(deps)(conv_b, task)
            assert progress.started is True
            assert dispatched_marks == ["begun"]

            await _send_prompt(deps, conv_b, None, task)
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
    assert st_u == FocusState.OPEN
    assert disc_store.list_held_inputs(sr_b).items[0].replay_state == HeldReplayState.FAILED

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
    assert disc_store.list_held_inputs(s2_b).items[0].replay_state != HeldReplayState.FAILED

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
