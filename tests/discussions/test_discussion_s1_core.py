"""Unit and server/runner integration tests for discussion mode S1 core."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.entities import NewConversationItem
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
from omnigent.server.discussions.wakes import DiscussionWakeDispatcher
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
    w_failed = disc_store.get_wake_by_input_id(f"disc_{disc.id}_r1_B_member_a2")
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
