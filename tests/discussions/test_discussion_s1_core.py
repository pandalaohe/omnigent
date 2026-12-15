"""Unit and server/runner integration tests for discussion mode S1 core."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.entities import MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.app import create_runner_app
from omnigent.runner.tool_dispatch import (
    execute_tool,
    filter_discussion_tool_schemas,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.discussions import (
    DeferredTransition,
    DiscussionSettings,
    DiscussionStatus,
    FocusState,
    SqlAlchemyDiscussionStore,
    WakeState,
    WakeTurnPhase,
)
from omnigent.server.discussions.coordinator import (
    DiscussionCoordinator,
    DiscussionSessionHooks,
)
from omnigent.server.discussions.evidence import UNAUTHORIZED_EVIDENCE_PLACEHOLDER
from omnigent.server.discussions.packets import build_wake_packet
from omnigent.server.discussions.wakes import DiscussionWakeDispatcher, wake_input_id
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.schemas import SessionEventInput
from omnigent.spec.types import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.tools.manager import ToolManager
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient


def _uid() -> str:
    return uuid.uuid4().hex


def _setup_stores(
    tmp_path: Path,
) -> tuple[
    SqlAlchemyDiscussionStore,
    SqlAlchemyConversationStore,
    SqlAlchemyPermissionStore,
]:
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    disc_store = SqlAlchemyDiscussionStore(db_uri, artifact_store=artifacts)
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    return disc_store, conv_store, perm_store


def _make_test_app(
    tmp_path: Path,
    *,
    conv_store: SqlAlchemyConversationStore,
    feature_flags: Any,
    perm_store: SqlAlchemyPermissionStore | None = None,
    auth_provider: Any = None,
) -> Any:
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=perm_store,
        auth_provider=auth_provider,
        feature_flags=feature_flags,
    )


def _grant_owner(perm_store: SqlAlchemyPermissionStore, user_id: str, session_id: str) -> None:
    perm_store.ensure_user(user_id)
    perm_store.grant(user_id, session_id, LEVEL_OWNER)


class _Clock:
    def __init__(self, start_ms: int = 1_000_000) -> None:
        self.now = start_ms

    def __call__(self) -> int:
        return self.now


async def test_s1_wake_fence_acting_user_acceptance_and_restart_idempotency(
    tmp_path: Path,
) -> None:
    """#2 & #7: acting_user_id required, accept-only live binding, barrier recheck."""
    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    clock = _Clock(1_000_000)

    s_a = conv_store.create_conversation(title="starter A").id
    s_b = conv_store.create_conversation(title="seat B").id
    s_c = conv_store.create_conversation(title="seat C").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)
        conv_store.set_runner_id(sid, "runner-1")

    dispatched_calls: list[dict[str, Any]] = []
    accept_mode = {"forwarded": True, "response_id": "resp_wake_1"}

    async def fake_post_event(
        request: Any,
        session_id: str,
        body: SessionEventInput,
        *,
        acting_user_id: str | None = None,
    ) -> dict[str, Any]:
        dispatched_calls.append(
            {
                "session_id": session_id,
                "acting_user_id": acting_user_id,
                "discussion_wake": getattr(request.state, "discussion_wake", None),
                "stable_id": body.data.get("stable_id"),
            }
        )
        if not accept_mode["forwarded"]:
            # Simulate pre-forward persisted item without runner forwarding acceptance (#2).
            conv_store.append(
                session_id,
                [
                    NewConversationItem(
                        type="message",
                        status="completed",
                        response_id="resp_pre_1",
                        data={"role": "user", "content": [{"type": "input_text", "text": "x"}]},
                    )
                ],
            )
            return {"queued": True, "forwarded": False, "item_id": "pre_item_1"}
        return {
            "queued": True,
            "forwarded": True,
            "item_id": "item_wake_1",
            "response_id": accept_mode["response_id"],
            "turn_id": "turn_wake_1",
        }

    interrupt_calls: list[dict[str, Any]] = []

    async def fake_interrupt(
        session_id: str,
        *,
        expected_turn_id: str | None = None,
        expected_input_id: str | None = None,
        expected_response_id: str | None = None,
    ) -> dict[str, Any]:
        interrupt_calls.append(
            {
                "session_id": session_id,
                "expected_turn_id": expected_turn_id,
                "expected_input_id": expected_input_id,
                "expected_response_id": expected_response_id,
            }
        )
        return {"interrupted": False, "reason": "turn_mismatch"}

    dispatcher = DiscussionWakeDispatcher(
        discussion_store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        post_event_fn=fake_post_event,
        interrupt_fn=fake_interrupt,
    )
    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        dispatcher=dispatcher,
        permission_store=perm_store,
        clock_ms=clock,
    )
    disc, _ = coord.start_discussion(
        starting_session_id=s_a,
        owner_id="alice",
        question="Discuss topic",
        settings=DiscussionSettings(),
        seat_specs=[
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
    )

    # First tick moves STARTING -> RUNNING and wakes B & C with acting_user_id="alice".
    await coord.tick_discussion(disc.id)
    assert len(dispatched_calls) == 2
    assert all(call["acting_user_id"] == "alice" for call in dispatched_calls)
    assert all(call["discussion_wake"]["generation"] == 1 for call in dispatched_calls)

    # Move claim on a ready seat blocks later wake dispatch (#7).
    conv_store.replace_runner_id(s_b, "runner_token_move_host-x")
    assert (
        await dispatcher.dispatch_wake(
            discussion=disc_store.get_discussion(disc.id),  # type: ignore[arg-type]
            seat=next(s for s in disc_store.list_seats(disc.id) if s.letter == "B"),
            all_seats=disc_store.list_seats(disc.id),
            turn_phase=WakeTurnPhase.MEMBER,
            attempt_no=9,
            deadline_at=clock.now + 10_000,
            now_ms=clock.now,
        )
        is None
    )
    conv_store.replace_runner_id(s_b, "runner-1")

    # Simulated unforwarded pre-forward persist does NOT bind LIVE (#2).
    # First fence/settle attempt 1 on seat B so attempt 2 is eligible to dispatch cleanly.
    w_b1 = disc_store.get_live_wake_for_session(s_b)
    assert w_b1 is not None
    await dispatcher.interrupt_wake(w_b1, now_ms=clock.now)
    disc_store.settle_wake(
        w_b1.wake_id,
        target_state=WakeState.FENCED,
        seat_state=disc_store.list_seats(disc.id)[1].state.__class__.READY,
        owes_round=None,
        now_ms=clock.now,
        expected_states=(WakeState.FENCED,),
    )
    accept_mode["forwarded"] = False
    disc_now = disc_store.get_discussion(disc.id)
    assert disc_now is not None
    unfwd_wake = await dispatcher.dispatch_wake(
        discussion=disc_now,
        seat=next(s for s in disc_store.list_seats(disc.id) if s.letter == "B"),
        all_seats=disc_store.list_seats(disc.id),
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=2,
        deadline_at=clock.now + 300_000,
        now_ms=clock.now,
    )
    assert unfwd_wake is None
    expected_id = wake_input_id(
        disc.id, round_num=1, seat_letter="B", turn_phase=WakeTurnPhase.MEMBER, attempt_no=2
    )
    assert len(expected_id) == 32 and uuid.UUID(hex=expected_id).hex == expected_id
    w_failed = disc_store.get_wake_by_input_id(expected_id)
    assert w_failed is not None and w_failed.state == WakeState.FAILED

    # Timeout passes expected_turn_id / input_id / response_id into interrupt (#2).
    w_live = disc_store.get_live_wake_for_session(s_c)
    assert w_live is not None
    await dispatcher.interrupt_wake(w_live, now_ms=clock.now)
    assert interrupt_calls[-1]["expected_turn_id"] == "turn_wake_1"
    assert interrupt_calls[-1]["expected_response_id"] == "resp_wake_1"
    w_fenced = disc_store.get_wake(w_live.wake_id)
    assert w_fenced is not None and w_fenced.state == WakeState.FENCED


async def test_s1_state_machine_synthesis_fallback_simultaneous_limits_and_overshoot(
    tmp_path: Path,
) -> None:
    """#8: single synthesis table, fallback, paused/asking settlement, D8 validation."""
    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    clock = _Clock(1_000_000)

    s_a = conv_store.create_conversation(title="Mod").id
    s_b = conv_store.create_conversation(title="Mem B").id
    s_c = conv_store.create_conversation(title="Mem C").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)

    async def ok_post(
        request: Any,
        session_id: str,
        body: SessionEventInput,
        *,
        acting_user_id: str | None = None,
    ) -> dict[str, Any]:
        del request, session_id, body, acting_user_id
        return {
            "queued": True,
            "forwarded": True,
            "item_id": _uid(),
            "response_id": f"resp_{_uid()}",
            "turn_id": f"turn_{_uid()}",
        }

    dispatcher = DiscussionWakeDispatcher(
        discussion_store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        post_event_fn=ok_post,
    )
    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        dispatcher=dispatcher,
        permission_store=perm_store,
        clock_ms=clock,
    )
    settings = DiscussionSettings(max_rounds=2, max_minutes=5, at_limit="ask")
    disc, _ = coord.start_discussion(
        starting_session_id=s_a,
        owner_id="alice",
        question="Pick rollout plan",
        settings=settings,
        seat_specs=[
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
    )

    # Round 1 start
    await coord.tick_discussion(disc.id)
    wb = disc_store.get_live_wake_for_session(s_b)
    wc = disc_store.get_live_wake_for_session(s_c)
    assert wb is not None and wc is not None

    # Contribute from B and C cleanly
    await coord.handle_contribute(
        discussion_id=disc.id,
        session_id=s_b,
        turn_token=wb.turn_token,
        stance="propose",
        text="Proposal B",
        ops=[{"op": "propose", "id": "P1", "text": "Use option B"}],
    )
    # Test live settlement during PAUSED (#8): pause before C submits.
    await coord.pause(disc.id)
    await coord.handle_contribute(
        discussion_id=disc.id,
        session_id=s_c,
        turn_token=wc.turn_token,
        stance="object",
        text="Objection C",
        ops=[{"op": "raise", "id": "O1", "target": "P1", "text": "Needs guard"}],
    )
    paused_disc = disc_store.get_discussion(disc.id)
    assert paused_disc is not None and paused_disc.status == DiscussionStatus.PAUSED
    # Still paused: synthesis wake was not fired yet.
    assert disc_store.get_live_wake_for_session(s_a) is None

    # Resume -> fires synthesis turn on A.
    await coord.resume(disc.id)
    await coord.tick_discussion(disc.id)
    wa = disc_store.get_live_wake_for_session(s_a)
    assert wa is not None and wa.turn_phase == WakeTurnPhase.SYNTHESIS

    # Synthesis round 1 completes -> round 2.
    await coord.handle_moderate(
        discussion_id=disc.id,
        session_id=s_a,
        turn_token=wa.turn_token,
        phase="synthesis",
        ops=[{"op": "propose", "id": "P1", "text": "Keep P1"}],
        owes={"B": "respond", "C": "respond"},
    )
    r2_disc = disc_store.get_discussion(disc.id)
    assert r2_disc is not None and r2_disc.round == 2

    # Advance wall clock PAST max_time_s (350s > 300s) and hit limit.
    clock.now += 350_000
    await coord.tick_discussion(disc.id)
    both_asking = disc_store.get_discussion(disc.id)
    assert both_asking is not None and both_asking.status == DiscussionStatus.ASKING
    assert both_asking.hit_limits == ("time",)

    # Simulate hitting both rounds and time simultaneously on custom ask.
    gen = disc_store.claim_or_renew_lease(
        disc.id, owner=coord._worker_id, ttl_s=60, now_ms=clock.now
    )
    assert gen is not None
    disc_store.apply_coordinator_transition(
        disc.id,
        expected_lease_generation=gen,
        now_ms=clock.now,
        discussion_updates={
            "round": 2,
            "max_rounds": 2,
            "max_time_s": 300,
            "clock_checkpoint_s": 370,
            "clock_elapsed_ms": 370_000,
            "hit_limits": {"rounds", "time"},
            "deferred_transition": DeferredTransition.ADVANCE_ROUND,
            "pending_owes": {"B": "check", "C": "check"},
            "status": DiscussionStatus.ASKING,
        },
    )
    d_both = disc_store.get_discussion(disc.id)
    assert d_both is not None and d_both.open_ask_id is not None

    # Custom +1 minute does not lift 70s overshoot over max_time_s=300 (#8).
    with pytest.raises(OmnigentError) as err_overshoot:
        await coord.answer_ask(
            disc.id,
            ask_id=d_both.open_ask_id,
            choice="custom",
            rounds=0,
            minutes=1,
            user_id="alice",
        )
    assert err_overshoot.value.code == ErrorCode.INVALID_INPUT

    # Single-axis +1 round is accepted and keeps ASKING for remaining "time".
    _ask1, after_rounds = await coord.answer_ask(
        disc.id,
        ask_id=d_both.open_ask_id,
        choice="extend_rounds",
        user_id="alice",
    )
    assert after_rounds.status == DiscussionStatus.ASKING
    assert after_rounds.hit_limits == ("time",)
    assert after_rounds.max_rounds == 3
    assert after_rounds.open_ask_id is not None

    # Lift remaining time limit (+5 minutes -> 600 > 370) -> resumes & runs ADVANCE_ROUND.
    _ask2, resumed = await coord.answer_ask(
        disc.id,
        ask_id=after_rounds.open_ask_id,
        choice="extend_minutes",
        user_id="alice",
    )
    assert resumed.status == DiscussionStatus.RUNNING
    assert resumed.hit_limits == ()
    assert resumed.round == 3
    assert resumed.deferred_transition == DeferredTransition.NONE


async def test_s1_evidence_acl_option_a_no_transcript_leak_and_revocation(tmp_path: Path) -> None:
    """#3 Option A: reader gate, placeholder for unauthorized, packet/summary E<n> isolation."""
    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    clock = _Clock(2_000_000)

    s_a = conv_store.create_conversation(title="Shared starter").id
    s_b = conv_store.create_conversation(title="Private reused seat B").id
    s_c = conv_store.create_conversation(title="Shared created seat C").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)
    perm_store.ensure_user("bob")
    perm_store.grant(RESERVED_USER_PUBLIC if False else "bob", s_a, LEVEL_READ)
    perm_store.grant("bob", s_c, LEVEL_READ)
    # Bob has NO access to private reused seat B!

    # Add a bound tool result in B matching active wake response_id, containing a secret.
    fake_api_secret = "-".join(("sk", "live", "secretvalue1234567890"))
    item_secret_id = conv_store.append(
        s_b,
        [
            NewConversationItem(
                type="function_call_output",
                status="completed",
                response_id="resp_b1",
                data={
                    "call_id": "grep_tool",
                    "output": f"token={fake_api_secret} found in config " + ("y" * 700),
                },
            )
        ],
    )[0].id

    async def ok_post(
        request: Any,
        session_id: str,
        body: SessionEventInput,
        *,
        acting_user_id: str | None = None,
    ) -> dict[str, Any]:
        del request, acting_user_id
        return {
            "queued": True,
            "forwarded": True,
            "item_id": _uid(),
            "response_id": f"resp_{session_id}",
            "turn_id": f"turn_{_uid()}",
        }

    dispatcher = DiscussionWakeDispatcher(
        discussion_store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        post_event_fn=ok_post,
    )
    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        dispatcher=dispatcher,
        permission_store=perm_store,
        clock_ms=clock,
    )
    disc, seats = coord.start_discussion(
        starting_session_id=s_a,
        owner_id="alice",
        question="Check config",
        settings=DiscussionSettings(),
        seat_specs=[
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
                "origin": "created",
                "state": "ready",
            },
        ],
    )
    await coord.tick_discussion(disc.id)
    wb = disc_store.get_live_wake_for_session(s_b)
    assert wb is not None
    disc_store.update_wake_turn_identity(wb.wake_id, response_id="resp_b1", now_ms=clock.now)

    # Foreign response_id fails closed (#9).
    item_foreign_id = conv_store.append(
        s_b,
        [
            NewConversationItem(
                type="function_call_output",
                status="completed",
                response_id="resp_other",
                data={"call_id": "grep_tool", "output": "foreign"},
            )
        ],
    )[0].id
    with pytest.raises(OmnigentError) as foreign_err:
        await coord.handle_contribute(
            discussion_id=disc.id,
            session_id=s_b,
            turn_token=wb.turn_token,
            stance="propose",
            text="See evidence",
            evidence_refs=[{"item_id": item_foreign_id, "kind": "search"}],
        )
    assert foreign_err.value.code == ErrorCode.FORBIDDEN

    # Valid evidence redacted BEFORE truncation and stored cleanly.
    contrib = await coord.handle_contribute(
        discussion_id=disc.id,
        session_id=s_b,
        turn_token=wb.turn_token,
        stance="propose",
        text="Found evidence E1",
        evidence_refs=[{"item_id": item_secret_id, "kind": "search"}],
    )
    assert "E1" in contrib.cites
    ev = disc_store.get_evidence(disc.id, 1)
    assert ev is not None and ev.redacted is True
    assert fake_api_secret not in ev.excerpt
    full_text = disc_store.read_evidence_full(disc.id, 1).decode("utf-8")
    assert fake_api_secret not in full_text

    # Persisted packet to shared seat C must omit private excerpt text (#3).
    seat_c = next(s for s in seats if s.letter == "C")
    persisted_packet, eph = build_wake_packet(
        discussion=disc_store.get_discussion(disc.id),  # type: ignore[arg-type]
        target_seat=seat_c,
        seats=seats,
        contributions=(contrib,),
        evidence=(ev,),
        turn_phase=WakeTurnPhase.MEMBER,
        wake_id="w_c",
        turn_token="t_c",
        round_num=2,
        conversation_store=conv_store,
        permission_store=perm_store,
    )
    assert "E1" in persisted_packet
    assert ev.excerpt not in persisted_packet
    assert "E1" not in eph

    # Check Option A reader visibility across share grant and revocation (#3).
    from omnigent.server.discussions.packets import render_discussion_record_for_viewer

    bob_view = render_discussion_record_for_viewer(
        discussion=disc_store.get_discussion(disc.id),  # type: ignore[arg-type]
        seats=seats,
        contributions=(contrib,),
        evidence=(ev,),
        user_id="bob",
        conversation_store=conv_store,
        permission_store=perm_store,
    )
    assert bob_view["evidence"][0]["excerpt"] == UNAUTHORIZED_EVIDENCE_PLACEHOLDER
    assert bob_view["evidence"][0]["authorized"] is False

    # Also verify REST /v1/discussions/{id} & /evidence/1/full routes respect Option A & Matrix.
    class _HeaderAuth:
        def get_user_id(self, request: Any) -> str | None:
            return request.headers.get("X-Test-User")

    app = _make_test_app(
        tmp_path,
        conv_store=conv_store,
        perm_store=perm_store,
        auth_provider=_HeaderAuth(),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "discussions"}),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        alice_rec = await client.get(
            f"/v1/discussions/{disc.id}", headers={"X-Test-User": "alice"}
        )
        assert alice_rec.status_code == 200
        assert alice_rec.json()["evidence"][0]["excerpt"] == ev.excerpt
        alice_full = await client.get(
            f"/v1/discussions/{disc.id}/evidence/1/full", headers={"X-Test-User": "alice"}
        )
        assert alice_full.status_code == 200
        assert fake_api_secret not in alice_full.json()["full_text"]

        bob_rec = await client.get(f"/v1/discussions/{disc.id}", headers={"X-Test-User": "bob"})
        assert bob_rec.status_code == 200
        assert bob_rec.json()["evidence"][0]["excerpt"] == UNAUTHORIZED_EVIDENCE_PLACEHOLDER
        bob_full = await client.get(
            f"/v1/discussions/{disc.id}/evidence/1/full", headers={"X-Test-User": "bob"}
        )
        assert bob_full.status_code == 403

        perm_store.grant("bob", s_b, LEVEL_READ)
        bob_full_shared = await client.get(
            f"/v1/discussions/{disc.id}/evidence/1/full", headers={"X-Test-User": "bob"}
        )
        assert bob_full_shared.status_code == 200

        perm_store.revoke("bob", s_b)
        bob_full_revoked = await client.get(
            f"/v1/discussions/{disc.id}/evidence/1/full", headers={"X-Test-User": "bob"}
        )
        assert bob_full_revoked.status_code == 403


async def test_s1_tool_capability_gate_forged_metadata_and_flag_off_sweep(
    tmp_path: Path,
) -> None:
    """#9 & #10: turn-bound tool schema/execution, forged ingress, multi-ws sweep."""
    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    clock = _Clock(3_000_000)

    # 1. ToolManager + filter_discussion_tool_schemas strict gating (#9).
    spec = AgentSpec(spec_version=1, name="tester")
    mgr_off = ToolManager(spec, discussions_enabled=False)
    assert not any(
        s["function"]["name"].startswith("sys_discussion_") for s in mgr_off.get_tool_schemas()
    )
    mgr_on = ToolManager(spec, discussions_enabled=True)
    all_schemas = mgr_on.get_tool_schemas()
    member_filtered = filter_discussion_tool_schemas(
        all_schemas,
        enabled=True,
        capability={"generation": 1, "turn_phase": "member"},
    )
    member_names = {s["function"]["name"] for s in member_filtered}
    assert "sys_discussion_contribute" in member_names
    assert "sys_discussion_moderate" not in member_names

    mod_filtered = filter_discussion_tool_schemas(
        all_schemas,
        enabled=True,
        capability={"generation": 1, "turn_phase": "synthesis"},
    )
    mod_names = {s["function"]["name"] for s in mod_filtered}
    assert "sys_discussion_moderate" in mod_names
    assert "sys_discussion_contribute" not in mod_names

    # Missing/mismatched capability fails closed in execute_tool (#9).
    err_json = await execute_tool(
        tool_name="sys_discussion_contribute",
        arguments=json.dumps(
            {
                "discussion_id": "d1",
                "turn_token": "tok1",
                "stance": "propose",
                "text": "hi",
            }
        ),
        conversation_id="s1",
        discussion_capability=None,
    )
    assert "error" in json.loads(err_json)

    # 2. Forged client discussion_capability rejected on /v1/sessions/{id}/events (#9).
    app_on = _make_test_app(
        tmp_path,
        conv_store=conv_store,
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "discussions"}),
    )
    s_test = conv_store.create_conversation(title="Test session").id
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_on), base_url="http://test"
    ) as client:
        forged_resp = await client.post(
            f"/v1/sessions/{s_test}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "spoof"}],
                    "discussion_capability": {"generation": 1},
                },
            },
        )
        assert forged_resp.status_code == 403

    # 3. Runner compare-and-interrupt rejects turn_mismatch cleanly (#2).
    runner_app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
    ) as rclient:
        int_resp = await rclient.post(
            f"/v1/sessions/{s_test}/events",
            json={
                "type": "interrupt",
                "expected_turn_id": "turn_wrong",
            },
        )
        assert int_resp.status_code == 200
        assert int_resp.json() == {"interrupted": False, "reason": "turn_mismatch"}

    # 4. Flag-off multi-workspace sweep adjourns discussions & leaves obligations active (#10).
    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        dispatcher=DiscussionWakeDispatcher(
            discussion_store=disc_store,
            conversation_store=conv_store,
            permission_store=perm_store,
        ),
        permission_store=perm_store,
        clock_ms=clock,
    )
    with workspace_scope(11):
        sa1, sb1, sc1 = _uid(), _uid(), _uid()
        d1, _ = coord.start_discussion(
            starting_session_id=sa1,
            owner_id="alice",
            question="ws11",
            settings=DiscussionSettings(),
            seat_specs=[
                {
                    "letter": "A",
                    "session_id": sa1,
                    "role": "moderator",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "B",
                    "session_id": sb1,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "C",
                    "session_id": sc1,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
            ],
        )
    with workspace_scope(12):
        sa2, sb2, sc2 = _uid(), _uid(), _uid()
        d2, _ = coord.start_discussion(
            starting_session_id=sa2,
            owner_id="alice",
            question="ws12",
            settings=DiscussionSettings(),
            seat_specs=[
                {
                    "letter": "A",
                    "session_id": sa2,
                    "role": "moderator",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "B",
                    "session_id": sb2,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "C",
                    "session_id": sc2,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
            ],
        )

    adjourned_count = await coord.adjourn_on_feature_disabled_sweep()
    assert adjourned_count == 2
    with workspace_scope(11):
        d1_after = disc_store.get_discussion(d1.id)
        assert d1_after is not None and d1_after.status == DiscussionStatus.ADJOURNED
        assert d1_after.stop_reason == "feature_disabled"
        ob1 = disc_store.get_release_obligation(sb1)
        assert ob1 is not None and ob1.focus_state == FocusState.ACTIVE
    with workspace_scope(12):
        d2_after = disc_store.get_discussion(d2.id)
        assert d2_after is not None and d2_after.status == DiscussionStatus.ADJOURNED
        ob2 = disc_store.get_release_obligation(sb2)
        assert ob2 is not None and ob2.focus_state == FocusState.ACTIVE


async def test_s1_text_only_fallback_and_late_provenance(tmp_path: Path) -> None:
    """#2 & #8: final-text fallback for text_only seats + immutable record vs late provenance."""
    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    clock = _Clock(4_000_000)

    s_a = conv_store.create_conversation(title="Mod").id
    s_b = conv_store.create_conversation(title="TextOnly Native").id
    s_c = conv_store.create_conversation(title="Mem C").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)
    conv_store.update_conversation(s_b, harness_override="claude-native")

    async def ok_post(
        request: Any,
        session_id: str,
        body: SessionEventInput,
        *,
        acting_user_id: str | None = None,
    ) -> dict[str, Any]:
        del request, session_id, body, acting_user_id
        return {
            "queued": True,
            "forwarded": True,
            "pending_id": f"pend_{_uid()}",
            "turn_id": f"turn_{_uid()}",
        }

    dispatcher = DiscussionWakeDispatcher(
        discussion_store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        post_event_fn=ok_post,
    )
    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        dispatcher=dispatcher,
        permission_store=perm_store,
        clock_ms=clock,
    )
    disc, _ = coord.start_discussion(
        starting_session_id=s_a,
        owner_id="alice",
        question="Fallback check",
        settings=DiscussionSettings(),
        seat_specs=[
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
    )
    await coord.tick_discussion(disc.id)
    wb = disc_store.get_live_wake_for_session(s_b)
    assert wb is not None and wb.text_only is True

    # Native turn ends via session_hooks stored_turn_end -> fallback records final assistant text.
    conv_store.append(
        s_b,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_native",
                data={
                    "role": "assistant",
                    "agent": "claude-native",
                    "content": [{"type": "output_text", "text": "Plain text view"}],
                },
            )
        ],
    )
    assert await coord.reconcile_turn_end_fallback(s_b, "Plain text view", status="completed")
    contribs = disc_store.list_contributions(disc.id)
    assert any(c.seat_letter == "B" and c.text == "Plain text view" for c in contribs.items)

    # Submitting with stale turn_token logs late provenance without mutating contributions.
    with pytest.raises(OmnigentError):
        await coord.handle_contribute(
            discussion_id=disc.id,
            session_id=s_b,
            turn_token=wb.turn_token,
            stance="propose",
            text="Too late",
        )
    late = disc_store.list_late_submissions(disc.id)
    assert len(late.items) == 1 and late.items[0].reason == "no_live_wake"
    assert isinstance(DiscussionSessionHooks(coordinator=coord), DiscussionSessionHooks)


async def test_s1_dispatcher_startup_await_harness_and_pending_only(tmp_path: Path) -> None:
    """Standards #1 / R2-7: async startup awaited, harness resolved, pending_id stays INTENT."""
    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    clock = _Clock(5_000_000)

    s_a = conv_store.create_conversation(title="Mod").id
    s_b = conv_store.create_conversation(title="Native Agent B").id
    s_c = conv_store.create_conversation(title="Mem C").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)
        conv_store.set_runner_id(sid, "runner-1")
    conv_store.update_conversation(s_b, harness_override="claude-native")

    startup_calls: list[str] = []

    class _FakeStartup:
        def __init__(self) -> None:
            self.block = True

        async def accepts(self, conv: Any, app: Any) -> bool:
            del app
            startup_calls.append(conv.id)
            return self.block

    class _FakeState:
        def __init__(self, startup: Any) -> None:
            self.startup_inputs = startup
            self.agent_store = None
            self.agent_cache = None

    class _FakeApp:
        def __init__(self, startup: Any) -> None:
            self.state = _FakeState(startup)

    startup = _FakeStartup()
    fake_app = _FakeApp(startup)
    mode = {"forwarded": False, "pending_id": "pend_1"}
    posts: list[dict[str, Any]] = []

    async def post_fn(
        request: Any, session_id: str, body: SessionEventInput, acting_user_id: str | None = None
    ) -> dict[str, Any]:
        del acting_user_id
        posts.append(
            {
                "session_id": session_id,
                "stable_id": body.data["stable_id"],
                "text_only": request.state.discussion_wake["text_only"],
            }
        )
        return dict(mode)

    dispatcher = DiscussionWakeDispatcher(
        discussion_store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        app=fake_app,
        post_event_fn=post_fn,
    )
    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        dispatcher=dispatcher,
        permission_store=perm_store,
        clock_ms=clock,
    )
    disc, seats = coord.start_discussion(
        starting_session_id=s_a,
        owner_id="alice",
        question="Check await startup + pending",
        settings=DiscussionSettings(),
        seat_specs=[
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
    )
    gen = disc_store.claim_or_renew_lease(disc.id, owner="c", ttl_s=60, now_ms=clock.now)
    assert gen is not None
    disc = (
        disc_store.apply_coordinator_transition(
            disc.id,
            expected_lease_generation=gen,
            now_ms=clock.now,
            discussion_updates={
                "status": DiscussionStatus.RUNNING,
                "last_clock_tick_ms": clock.now,
            },
        )
        or disc
    )
    seat_b = next(s for s in seats if s.letter == "B")

    # Blocked while startup.accepts returns True (and does not burn wake rows).
    assert (
        await dispatcher.dispatch_wake(
            discussion=disc,
            seat=seat_b,
            all_seats=seats,
            turn_phase=WakeTurnPhase.MEMBER,
            attempt_no=1,
            deadline_at=clock.now + 60_000,
            now_ms=clock.now,
        )
        is None
    )
    assert startup_calls == [s_b] and posts == []

    # Unblocked: pending_id-only keeps WakeState.INTENT and native harness resolved text_only=True.
    startup.block = False
    w_pending = await dispatcher.dispatch_wake(
        discussion=disc,
        seat=seat_b,
        all_seats=seats,
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=1,
        deadline_at=clock.now + 60_000,
        now_ms=clock.now,
    )
    assert w_pending is not None and w_pending.state == WakeState.INTENT
    assert posts[-1]["text_only"] is True
    assert disc_store.get_live_wake_for_session(s_b) is None

    # Re-dispatching reconciles existing INTENT wake and promotes LIVE only on forwarded=True.
    seat_b = next(s for s in disc_store.list_seats(disc.id) if s.letter == "B")
    mode = {"forwarded": True, "response_id": "resp_b_ok", "turn_id": "turn_b_ok"}
    w_live = await dispatcher.dispatch_wake(
        discussion=disc,
        seat=seat_b,
        all_seats=seats,
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=1,
        deadline_at=clock.now + 60_000,
        now_ms=clock.now,
    )
    assert (
        w_live is not None
        and w_live.wake_id == w_pending.wake_id
        and w_live.state == WakeState.LIVE
    )
    assert len(posts) == 2 and posts[0]["stable_id"] == posts[1]["stable_id"]


async def test_s1_coordinator_run_once_2attempt_cap_validation_atomic_ask_and_hooks(
    tmp_path: Path,
) -> None:
    """Standards #1,#2 + R2-8,R2-9: run_once, 2-attempt cap, validation, MessageData."""
    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    clock = _Clock(6_000_000)

    s_a = conv_store.create_conversation(title="Mod").id
    s_b = conv_store.create_conversation(title="B fail").id
    s_c = conv_store.create_conversation(title="C ok").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)
        conv_store.set_runner_id(sid, "runner-1")

    async def fail_b_post(
        request: Any, session_id: str, body: SessionEventInput, acting_user_id: str | None = None
    ) -> dict[str, Any]:
        del request, body, acting_user_id
        if session_id == s_b:
            return {"forwarded": False}
        return {"forwarded": True, "response_id": f"resp_{session_id[:6]}", "turn_id": "t1"}

    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        dispatcher=DiscussionWakeDispatcher(
            discussion_store=disc_store,
            conversation_store=conv_store,
            permission_store=perm_store,
            post_event_fn=fail_b_post,
        ),
        permission_store=perm_store,
        clock_ms=clock,
    )
    disc, _ = coord.start_discussion(
        starting_session_id=s_a,
        owner_id="alice",
        question="2-attempt cap and hooks",
        settings=DiscussionSettings(max_rounds=2, at_limit="ask"),
        seat_specs=[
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
    )
    # 2 run_once ticks fail B twice -> B transitions to GAP rather than spinning attempt 3+.
    assert await coord.run_once() == 1
    assert await coord.run_once() == 1
    seats = disc_store.list_seats(disc.id)
    seat_b = next(s for s in seats if s.letter == "B")
    assert seat_b.state.wire == "gap" and seat_b.owes_reason == "dispatch_failed"
    assert (
        disc_store.next_wake_attempt_no(
            disc.id, seat_letter="B", round_num=1, turn_phase=WakeTurnPhase.MEMBER
        )
        == 3
    )

    # C submits fallback via DiscussionSessionHooks with typed MessageData and response boundary.
    wc = disc_store.get_live_wake_for_session(s_c)
    assert wc is not None
    hooks = DiscussionSessionHooks(coordinator=coord)
    conv_store.append(
        s_c,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_older",
                data=MessageData(
                    role="assistant",
                    agent="claude-native",
                    content=[{"type": "output_text", "text": "Old turn text"}],
                ),
            ),
            NewConversationItem(
                type="message",
                status="completed",
                response_id=wc.response_id or "",
                data=MessageData(
                    role="assistant",
                    agent="claude-native",
                    content=[{"type": "output_text", "text": "Current MessageData answer"}],
                ),
            ),
        ],
    )
    conv_c = hooks.capture_turn_end(
        s_c, "alice", conv_store, before_position=None, last_item_id=None, capture_current=True
    )
    assert conv_c is not None
    await asyncio.to_thread(hooks.stored_turn_end, conv_c, "alice", "completed", conv_store)
    contribs = disc_store.list_contributions(disc.id)
    assert any(c.text == "Current MessageData answer" for c in contribs.items)

    # Now moderator is woken for synthesis; verify cite & owes validation + atomic ask transition.
    await coord.run_once()
    mod_wake = disc_store.get_live_wake_for_session(s_a)
    assert mod_wake is not None and mod_wake.turn_phase == WakeTurnPhase.SYNTHESIS
    with pytest.raises(OmnigentError, match="Invalid synthesis owes target"):
        await coord.handle_moderate(
            discussion_id=disc.id,
            session_id=s_a,
            turn_token=mod_wake.turn_token,
            phase="synthesis",
            owes={"Z": "bad"},
        )
    with pytest.raises(OmnigentError, match="Unknown evidence citation"):
        await coord.handle_moderate(
            discussion_id=disc.id,
            session_id=s_a,
            turn_token=mod_wake.turn_token,
            phase="synthesis",
            ops=[{"op": "propose", "text": "Point", "cites": ["E99"]}],
        )
    # Round-1 synthesis -> round 2; hitting max_time_s opens ASKING + open_ask_id atomically.
    await coord.handle_moderate(
        discussion_id=disc.id,
        session_id=s_a,
        turn_token=mod_wake.turn_token,
        phase="synthesis",
        ops=[
            {"op": "propose", "id": "P1", "text": "Agreed point"},
            {"op": "raise", "id": "O1", "text": "Open obj"},
        ],
    )
    d_r2 = disc_store.get_discussion(disc.id)
    assert d_r2 is not None and d_r2.round == 2
    # Simulate clock hitting max_time_s in tick_discussion -> atomic ASKING + open_ask_id.
    clock.now += d_r2.max_time_s * 1000 + 5000
    asked = await coord.tick_discussion(disc.id)
    assert (
        asked is not None
        and asked.status == DiscussionStatus.ASKING
        and asked.open_ask_id is not None
    )
    ask_row = disc_store.get_ask(disc.id, asked.open_ask_id)
    assert ask_row is not None and ask_row.status.wire == "open"

    # Closing validation rejects invalid closing_summary keys.
    await coord.answer_ask(disc.id, ask_id=asked.open_ask_id, choice="wrap_up", user_id="alice")
    await coord.run_once()
    w_close = disc_store.get_live_wake_for_session(s_a)
    assert w_close is not None and w_close.turn_phase == WakeTurnPhase.CLOSING
    with pytest.raises(OmnigentError, match="Unsupported closing_summary"):
        await coord.handle_moderate(
            discussion_id=disc.id,
            session_id=s_a,
            turn_token=w_close.turn_token,
            phase="closing",
            closing_summary={"bogus": 123},
        )


async def test_s1_runner_route_wake_fence_and_ephemeral_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-1, R2-4, R2-10: routes enforce wake+runner fence; runner passes wake_id."""
    _disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    s_a = conv_store.create_conversation(title="Mod").id
    s_b = conv_store.create_conversation(title="Seat B").id
    s_c = conv_store.create_conversation(title="Seat C").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)
        conv_store.set_runner_id(sid, "runner-bound")

    class _HeaderAuth:
        def get_user_id(self, request: Any) -> str | None:
            return request.headers.get("X-Test-User")

    app_on = _make_test_app(
        tmp_path,
        conv_store=conv_store,
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "discussions"}),
        perm_store=perm_store,
        auth_provider=_HeaderAuth(),
    )
    coord = DiscussionCoordinator(
        store=app_on.state.discussion_store,
        conversation_store=conv_store,
        dispatcher=DiscussionWakeDispatcher(
            discussion_store=app_on.state.discussion_store,
            conversation_store=conv_store,
            permission_store=perm_store,
            post_event_fn=lambda req, sid, body, acting_user_id=None: _async_val(
                {
                    "forwarded": True,
                    "runner_id": "runner-bound",
                    "response_id": "r1",
                    "turn_id": "t1",
                }
            ),
        ),
        permission_store=perm_store,
    )
    # Validate routes reject caller_runner_id mismatch and stale wake_id.
    disc, _ = coord.start_discussion(
        starting_session_id=s_a,
        owner_id="alice",
        question="Route fence",
        settings=DiscussionSettings(),
        seat_specs=[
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
    )
    await coord.tick_discussion(disc.id)
    wb = app_on.state.discussion_store.get_live_wake_for_session(s_b)
    assert wb is not None

    with pytest.raises(OmnigentError, match="runner_mismatch"):
        await coord.handle_contribute(
            discussion_id=disc.id,
            session_id=s_b,
            turn_token=wb.turn_token,
            wake_id=wb.wake_id,
            caller_runner_id="wrong-runner",
            stance="propose",
            text="Spoofed runner",
        )
    with pytest.raises(OmnigentError, match="stale_wake_id"):
        await coord.handle_contribute(
            discussion_id=disc.id,
            session_id=s_b,
            turn_token=wb.turn_token,
            wake_id=_uid(),
            caller_runner_id="runner-bound",
            stance="propose",
            text="Wrong wake id",
        )

    # Invalid E<n> cite rejected at coordinator boundary.
    with pytest.raises(OmnigentError, match="Unknown evidence citation"):
        await coord.handle_contribute(
            discussion_id=disc.id,
            session_id=s_b,
            turn_token=wb.turn_token,
            wake_id=wb.wake_id,
            caller_runner_id="runner-bound",
            stance="propose",
            text="Bad cite",
            cites=["E42"],
        )

    # Verify execute_tool injects wake_id & posts to server route with Feature.DISCUSSIONS enabled.
    monkeypatch.setenv("OMNIGENT_FEATURES", "discussions")
    posted: list[tuple[str, dict[str, Any]]] = []

    def _mock_post(request: httpx.Request) -> httpx.Response:
        posted.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(
            200,
            json={"accepted": True, "contribution_id": "c1", "round": 1, "cites": []},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_post),
        base_url="http://server",
    ) as server_client:
        tool_res = await execute_tool(
            tool_name="sys_discussion_contribute",
            arguments=json.dumps(
                {
                    "discussion_id": disc.id,
                    "turn_token": wb.turn_token,
                    "stance": "propose",
                    "text": "Solid point",
                }
            ),
            conversation_id=s_b,
            server_client=server_client,
            discussion_capability={
                "discussion_id": disc.id,
                "wake_id": wb.wake_id,
                "turn_token": wb.turn_token,
                "generation": 1,
                "turn_phase": "member",
                "ephemeral_evidence": "[E1] private note",
            },
        )
    assert json.loads(tool_res)["accepted"] is True
    assert posted[0][0] == f"/v1/discussions/{disc.id}/contribute"
    assert posted[0][1]["wake_id"] == wb.wake_id


def _seed_three_sessions(
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
) -> tuple[str, str, str]:
    s_a = conv_store.create_conversation(title="starter A").id
    s_b = conv_store.create_conversation(title="seat B").id
    s_m = conv_store.create_conversation(title="mod M").id
    for sid in (s_a, s_b, s_m):
        _grant_owner(perm_store, "alice", sid)
        conv_store.set_runner_id(sid, "runner-1")
    return s_a, s_b, s_m


class _Round2HeaderAuth:
    def get_user_id(self, request: Any) -> str | None:
        return request.headers.get("X-Test-User")


@pytest.mark.asyncio
async def test_round2_routes_require_wake_id_and_paused_synthesis_counts_once(
    tmp_path: Path,
) -> None:
    """R2-1 & R2-9: contribute/moderate require wake_id; paused synthesis counts once."""
    from pydantic import ValidationError

    from omnigent.server.discussions.routes import ContributeToolRequest, ModerateToolRequest

    with pytest.raises(ValidationError):
        ContributeToolRequest.model_validate(
            {
                "session_id": "s1",
                "turn_token": "tok1",
                "stance": "propose",
                "text": "Missing wake_id",
            }
        )
    with pytest.raises(ValidationError):
        ModerateToolRequest.model_validate(
            {
                "session_id": "s1",
                "turn_token": "tok1",
                "phase": "synthesis",
            }
        )

    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    s_a, s_b, s_m = _seed_three_sessions(conv_store, perm_store)
    app = _make_test_app(
        tmp_path,
        conv_store=conv_store,
        perm_store=perm_store,
        auth_provider=_Round2HeaderAuth(),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "discussions"}),
    )
    app.state.discussion_store = disc_store
    app.state.discussion_coordinator = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        dispatcher=DiscussionWakeDispatcher(
            discussion_store=disc_store,
            conversation_store=conv_store,
            permission_store=perm_store,
        ),
        clock_ms=lambda: 1000,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        res_bad = await client.post(
            f"/v1/discussions/{_uid()}/contribute",
            headers={"X-Test-User": "alice"},
            json={"session_id": s_b, "turn_token": "tok1", "stance": "propose", "text": "hi"},
        )
        assert res_bad.status_code == 422

    # Paused synthesis updates decision_version & no_change once; resume preserves them.
    t = 1000
    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        dispatcher=DiscussionWakeDispatcher(
            discussion_store=disc_store,
            conversation_store=conv_store,
            permission_store=perm_store,
            post_event_fn=lambda req, sid, ev, **kw: _async_val({"forwarded": True}),
        ),
        clock_ms=lambda: t,
    )
    disc, _ = coord.start_discussion(
        starting_session_id=s_a,
        owner_id="alice",
        question="Pause no-double-count",
        settings=DiscussionSettings(max_rounds=4),
        seat_specs=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "member",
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
                "letter": "MOD",
                "session_id": s_m,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
            },
        ],
    )
    did = disc.id
    await coord.tick_discussion(did)
    wa = disc_store.get_live_wake_for_session(s_a)
    wb = disc_store.get_live_wake_for_session(s_b)
    assert wa is not None and wb is not None
    await coord.handle_contribute(
        discussion_id=did,
        session_id=s_a,
        turn_token=wa.turn_token,
        wake_id=wa.wake_id,
        caller_runner_id=None,
        stance="propose",
        text="A opening",
    )
    await coord.handle_contribute(
        discussion_id=did,
        session_id=s_b,
        turn_token=wb.turn_token,
        wake_id=wb.wake_id,
        caller_runner_id=None,
        stance="agree",
        text="B agrees",
    )
    await coord.tick_discussion(did)
    wm = disc_store.get_live_wake_for_session(s_m)
    assert wm is not None

    await coord.pause(did)
    paused = await coord.handle_moderate(
        discussion_id=did,
        session_id=s_m,
        turn_token=wm.turn_token,
        wake_id=wm.wake_id,
        caller_runner_id=None,
        phase="synthesis",
        ops=[],
        owes={"A": "turn", "B": "turn"},
    )
    assert paused.deferred_transition == DeferredTransition.POST_SYNTHESIS
    assert paused.decision_version == 1
    assert paused.consecutive_no_change == 1

    await coord.resume(did)
    resumed = await coord.tick_discussion(did)
    assert resumed is not None
    assert resumed.round == 2
    assert resumed.deferred_transition == DeferredTransition.NONE
    assert resumed.decision_version == 1
    assert resumed.consecutive_no_change == 1


@pytest.mark.asyncio
async def test_round2_runner_wake_id_interrupt_ephemeral_and_relay_response_id(
    tmp_path: Path,
) -> None:
    """R2-1, R2-4, R2-10: real response_id via relay, expected_wake_id guard, ephemeral."""
    from omnigent.server.routes._sessions.orchestration import (
        _relay_runner_stream_once,
        configure_relay_auto_rotation,
    )

    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    s_a, s_b, s_m = _seed_three_sessions(conv_store, perm_store)
    app = _make_test_app(
        tmp_path,
        conv_store=conv_store,
        perm_store=perm_store,
        auth_provider=_Round2HeaderAuth(),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "discussions"}),
    )
    app.state.discussion_store = disc_store
    did = _uid()
    disc_store.create_discussion(
        discussion_id=did,
        starting_session_id=s_a,
        owner_id="alice",
        question="Relay & ephemeral",
        settings=DiscussionSettings(),
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "member",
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
                "letter": "MOD",
                "session_id": s_m,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
            },
        ],
        now_ms=100,
    )
    gen = disc_store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=100)
    assert gen is not None
    disc_store.apply_coordinator_transition(
        did,
        expected_lease_generation=gen,
        now_ms=101,
        discussion_updates={"status": DiscussionStatus.RUNNING},
    )
    w_intent = disc_store.create_wake_intent(
        discussion_id=did,
        starting_session_id=s_a,
        seat_letter="B",
        session_id=s_b,
        round_num=1,
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=1,
        input_id=wake_input_id(
            did,
            round_num=1,
            seat_letter="B",
            turn_phase=WakeTurnPhase.MEMBER,
            attempt_no=1,
        ),
        text_only=False,
        deadline_at=5000,
        now_ms=102,
        expected_lease_generation=gen,
        capability_generation=1,
    )
    assert w_intent is not None
    w_live = disc_store.bind_wake_live(
        w_intent.wake_id,
        runner_id="r1",
        response_id=None,
        turn_id="turn_1",
        now_ms=103,
        expected_lease_generation=gen,
    )
    assert w_live is not None and w_live.response_id is None

    # Relay SSE response.created binds runner's real response_id onto LIVE wake.
    configure_relay_auto_rotation(conv_store, app.state)
    sse_payload = (
        b'data: {"type":"session.heartbeat"}\n\n'
        b'data: {"type":"response.created","response":{"id":"resp_real_999"}}\n\n'
        b"data: [DONE]\n\n"
    )

    class _StreamTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=sse_payload)

    try:
        async with httpx.AsyncClient(transport=_StreamTransport(), base_url="http://runner") as rc:
            await _relay_runner_stream_once(s_b, rc, conv_store, auto_rotation_app_state=app.state)
    finally:
        configure_relay_auto_rotation(conv_store, None)

    reloaded = disc_store.get_wake(w_live.wake_id)
    assert reloaded is not None and reloaded.response_id == "resp_real_999"

    # Runner: non-native cached_spec preserves ephemeral_evidence dict & rejects wrong wake_id.
    harness = _ScriptedHarnessClient(
        [
            'data: {"type":"response.created","response":{"id":"resp_wake_1"}}\n\n',
            'data: {"type":"response.completed","response":{"id":"resp_wake_1"}}\n\n',
        ]
    )

    async def _spec_resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return AgentSpec(spec_version=1, name="member", instructions="Base system prompt")

    runner_app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_spec_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
    ) as rclient:
        r_create = await rclient.post(
            "/v1/sessions",
            json={"session_id": s_b, "agent_id": "member"},
        )
        assert r_create.status_code == 201, r_create.text
        r_evt = await rclient.post(
            f"/v1/sessions/{s_b}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "wake"}],
                "harness": "codex",
                "discussion_capability": {
                    "discussion_id": did,
                    "wake_id": w_live.wake_id,
                    "turn_token": w_live.turn_token,
                    "generation": 1,
                    "turn_phase": "member",
                    "seat_letter": "B",
                    "ephemeral_evidence": {
                        "E1": {
                            "id": "E1",
                            "title": "Secret log",
                            "excerpt": "ephemeral snippet 42",
                        }
                    },
                },
            },
        )
        assert r_evt.status_code in (200, 202), r_evt.text
        for _ in range(50):
            if harness.posted_bodies:
                break
            await asyncio.sleep(0.01)
        assert harness.posted_bodies
        sent_instr = str(harness.posted_bodies[-1].get("instructions") or "")
        assert "Secret log" in sent_instr and "ephemeral snippet 42" in sent_instr

        r_int_bad = await rclient.post(
            f"/v1/sessions/{s_b}/events",
            json={"type": "interrupt", "expected_wake_id": "wrong-wake-id"},
        )
        assert r_int_bad.status_code == 200
        assert r_int_bad.json() == {"interrupted": False, "reason": "turn_mismatch"}


@pytest.mark.asyncio
async def test_round2_coordinator_reconciles_unexpired_intent_wake(tmp_path: Path) -> None:
    """R2-1/R2-10: coordinator re-drives unexpired INTENT wakes instead of hanging."""
    disc_store, conv_store, perm_store = _setup_stores(tmp_path)
    s_a, s_b, s_m = _seed_three_sessions(conv_store, perm_store)
    t = 1000
    disc, _ = disc_store.create_discussion(
        discussion_id=_uid(),
        starting_session_id=s_a,
        owner_id="alice",
        question="Intent reconciliation",
        settings=DiscussionSettings(turn_timeout_s=60),
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "member",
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
                "letter": "MOD",
                "session_id": s_m,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
            },
        ],
        now_ms=t,
    )
    gen = disc_store.claim_or_renew_lease(disc.id, owner="crashed-coord", ttl_s=1, now_ms=t)
    assert gen is not None
    disc_store.apply_coordinator_transition(
        disc.id,
        expected_lease_generation=gen,
        now_ms=t + 1,
        discussion_updates={"status": DiscussionStatus.RUNNING, "round": 1},
    )
    # Crashed dispatch after INTENT creation for seat A (still < deadline_at).
    w_intent = disc_store.create_wake_intent(
        discussion_id=disc.id,
        starting_session_id=s_a,
        seat_letter="A",
        session_id=s_a,
        round_num=1,
        turn_phase=WakeTurnPhase.MEMBER,
        attempt_no=1,
        input_id=wake_input_id(
            disc.id,
            round_num=1,
            seat_letter="A",
            turn_phase=WakeTurnPhase.MEMBER,
            attempt_no=1,
        ),
        text_only=False,
        deadline_at=t + 60_000,
        now_ms=t + 2,
        expected_lease_generation=gen,
        capability_generation=1,
    )
    assert w_intent is not None and w_intent.state == WakeState.INTENT

    coord = DiscussionCoordinator(
        store=disc_store,
        conversation_store=conv_store,
        permission_store=perm_store,
        dispatcher=DiscussionWakeDispatcher(
            discussion_store=disc_store,
            conversation_store=conv_store,
            permission_store=perm_store,
            post_event_fn=lambda req, sid, ev, **kw: _async_val({"forwarded": True}),
        ),
        clock_ms=lambda: t + 5000,
    )
    await coord.tick_discussion(disc.id)
    reconciled = disc_store.get_wake(w_intent.wake_id)
    assert reconciled is not None and reconciled.state == WakeState.LIVE


async def test_runner_handles_stub_resource_registry_without_feature_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner turn setup tolerates test resource registries lacking ``_feature_flags``."""
    monkeypatch.setenv("OMNIGENT_FEATURES", "discussions")
    harness = _ScriptedHarnessClient(
        [
            'data: {"type":"response.created","response":{"id":"resp_stub_1"}}\n\n',
            'data: {"type":"response.completed","response":{"id":"resp_stub_1"}}\n\n',
        ]
    )

    from omnigent.runner.resource_registry import SessionResourceRegistry

    no_flags_reg = SessionResourceRegistry()
    del no_flags_reg._feature_flags

    async def _spec_resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return AgentSpec(spec_version=1, name="member", instructions="Base prompt")

    runner_app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        resource_registry=no_flags_reg,
        spec_resolver=_spec_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
    ) as rclient:
        r_create = await rclient.post(
            "/v1/sessions",
            json={"session_id": "conv_stub_reg", "agent_id": "member"},
        )
        assert r_create.status_code == 201, r_create.text
        r_evt = await rclient.post(
            "/v1/sessions/conv_stub_reg/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello"}],
                "harness": "codex",
            },
        )
        assert r_evt.status_code in (200, 202), r_evt.text
        for _ in range(50):
            if harness.posted_bodies:
                break
            await asyncio.sleep(0.01)
    assert len(harness.posted_bodies) == 1


async def _async_val(val: Any) -> Any:
    return val
