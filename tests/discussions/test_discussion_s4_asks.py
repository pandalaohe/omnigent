"""Integration tests for discussion S4: asks, approval mirror, and summary routing."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from omnigent.runtime import pending_elicitations, session_stream
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, AuthProvider
from omnigent.server.discussions import (
    DeferredTransition,
    DiscussionSettings,
    DiscussionStatus,
    SqlAlchemyDiscussionStore,
    WakeTurnPhase,
)
from omnigent.server.discussions.asks import (
    DISCUSSION_ASK_CARD_KIND,
    DISCUSSION_ASK_PHASE,
    build_discussion_ask_schema,
    reset_discussion_ask_runtime_for_tests,
    wait_for_discussion_ask_card_settled,
)
from omnigent.server.discussions.coordinator import DiscussionCoordinator
from omnigent.server.discussions.summary import (
    SUMMARY_EVENT_TYPE,
    SUMMARY_RESOURCE_TYPE,
    route_summary_cards,
)
from omnigent.server.discussions.types import AskStatus
from omnigent.server.discussions.wakes import DiscussionWakeDispatcher
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._sessions.orchestration import (
    _publish_and_wait_for_harness_elicitation,
    cancel_detached_elicitation_tasks,
)
from omnigent.server.routes.sessions import routes_hooks
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

pytestmark = pytest.mark.asyncio


class _HeaderAuth(AuthProvider):
    def get_user_id(self, request: Any) -> str | None:
        return request.headers.get("X-Test-User")


class _Clock:
    def __init__(self, start_ms: int = 1_000_000) -> None:
        self.now = start_ms

    def __call__(self) -> int:
        return self.now


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_detached_asks() -> AsyncIterator[None]:
    pending_elicitations.reset_for_tests()
    reset_discussion_ask_runtime_for_tests()
    try:
        yield
    finally:
        await cancel_detached_elicitation_tasks()
        pending_elicitations.reset_for_tests()
        reset_discussion_ask_runtime_for_tests()


def _grant_owner(perm_store: SqlAlchemyPermissionStore, user_id: str, session_id: str) -> None:
    perm_store.ensure_user(user_id)
    perm_store.grant(user_id, session_id, LEVEL_OWNER)


def _setup_app(
    tmp_path: Path,
    *,
    clock: _Clock | None = None,
) -> tuple[
    Any,
    SqlAlchemyDiscussionStore,
    SqlAlchemyConversationStore,
    SqlAlchemyPermissionStore,
    DiscussionCoordinator,
]:
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=perm_store,
        auth_provider=_HeaderAuth(),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "discussions"}),
    )
    disc_store: SqlAlchemyDiscussionStore = app.state.discussion_store
    coord: DiscussionCoordinator = app.state.discussion_coordinator
    if clock is not None:
        coord._clock_ms = clock
    return app, disc_store, conv_store, perm_store, coord


def _make_asking_discussion(
    disc_store: SqlAlchemyDiscussionStore,
    conv_store: SqlAlchemyConversationStore,
    perm_store: SqlAlchemyPermissionStore,
    *,
    clock: _Clock,
    max_rounds: int = 2,
    round_num: int = 2,
    max_minutes: int = 5,
    clock_checkpoint_s: int = 0,
    hit_limits: set[str] | None = None,
    summary_to_seats: bool = False,
    fresh_all: bool = False,
) -> tuple[str, str, str, str]:
    ag_id = uuid.uuid4().hex
    s_starter = conv_store.create_conversation(title="Starter session", agent_id=ag_id).id
    s_a = (
        conv_store.create_conversation(title="Mod A", agent_id=ag_id).id
        if fresh_all
        else s_starter
    )
    s_b = conv_store.create_conversation(title="Reviewer B", agent_id=ag_id).id
    s_c = conv_store.create_conversation(title="Security C", agent_id=ag_id).id
    for sid in {s_starter, s_a, s_b, s_c}:
        _grant_owner(perm_store, "alice", sid)
        conv_store.set_runner_id(sid, "runner-1")

    settings = DiscussionSettings(
        seat_sourcing="fresh_all" if fresh_all else "reuse",
        max_rounds=max_rounds,
        max_minutes=max_minutes,
        at_limit="ask",
        summary_to_seats=summary_to_seats,
    )
    did = uuid.uuid4().hex
    disc, _seats = disc_store.create_discussion(
        discussion_id=did,
        starting_session_id=s_starter,
        owner_id="alice",
        question="Should we ship the limit ask card?",
        settings=settings,
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "moderator",
                "origin": "created" if fresh_all else "reused",
                "state": "ready",
                "owes_round": False,
                "focus_required": not fresh_all,
            },
            {
                "letter": "B",
                "session_id": s_b,
                "role": "member",
                "origin": "reused",
                "state": "done",
                "owes_round": False,
                "focus_required": True,
            },
            {
                "letter": "C",
                "session_id": s_c,
                "role": "member",
                "origin": "created",
                "state": "done",
                "owes_round": False,
                "focus_required": False,
            },
        ],
        now_ms=clock.now,
        initial_status=DiscussionStatus.RUNNING,
    )
    limits = hit_limits if hit_limits is not None else {"rounds"}
    gen = disc_store.claim_or_renew_lease(disc.id, owner="test-coord", ttl_s=0, now_ms=clock.now)
    assert gen is not None
    asking = disc_store.apply_coordinator_transition(
        disc.id,
        expected_lease_generation=gen,
        now_ms=clock.now,
        discussion_updates={
            "status": DiscussionStatus.ASKING,
            "round": round_num,
            "clock_checkpoint_s": clock_checkpoint_s,
            "clock_elapsed_ms": clock_checkpoint_s * 1000,
            "last_clock_tick_ms": None,
            "hit_limits": limits,
            "deferred_transition": DeferredTransition.ADVANCE_ROUND,
            "pending_owes": {"B": "follow up", "C": "follow up"},
        },
        open_ask_hit_limits=sorted(limits),
    )
    assert asking is not None and asking.open_ask_id is not None
    return did, s_starter, s_b, s_c


async def test_s4_ask_answered_by_card_inbox_schema_and_first_wins(tmp_path: Path) -> None:
    """Card posts requestedSchema to starter/Inbox, answer wins first, zero model text."""
    clock = _Clock(1_000_000)
    app, disc_store, conv_store, perm_store, coord = _setup_app(tmp_path, clock=clock)
    did, s_starter, _s_b, _s_c = _make_asking_discussion(
        disc_store, conv_store, perm_store, clock=clock, hit_limits={"rounds"}
    )

    # Tick transitions open ask into a live detached card on starting_session_id.
    await coord.tick_discussion(did)
    disc_asking = disc_store.get_discussion(did)
    assert disc_asking is not None and disc_asking.open_ask_id is not None
    ask = disc_store.get_ask(did, disc_asking.open_ask_id)
    assert ask is not None and ask.card_elicitation_id is not None
    eid = ask.card_elicitation_id

    # Verify durable DetachedCard row uses kind="discussion_ask".
    cards = conv_store.list_detached_cards()
    assert len(cards) == 1
    assert cards[0].kind == DISCUSSION_ASK_CARD_KIND
    assert cards[0].session_id == s_starter

    # Verify starting session snapshot and Inbox session list carry requestedSchema for D8.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        sess_snap = await client.get(f"/v1/sessions/{s_starter}", headers={"X-Test-User": "alice"})
        assert sess_snap.status_code == 200
        pe = sess_snap.json()["pending_elicitations"]
        assert len(pe) == 1
        assert pe[0]["elicitation_id"] == eid
        params = pe[0]["params"]
        assert params["phase"] == DISCUSSION_ASK_PHASE
        assert params["async_kind"] == "discussion_ask"
        schema = params["requestedSchema"]
        assert schema["type"] == "object"
        props = schema["properties"]
        assert props["choice"]["enum"] == ["extend_rounds", "custom", "wrap_up"]
        assert props["choice"]["enumNames"] == ["+1 round", "Custom amount", "Wrap up"]
        assert props["rounds"]["type"] == "integer"
        assert props["minutes"]["type"] == "integer"
        assert schema["required"] == ["choice"]

        sess_list = await client.get("/v1/sessions", headers={"X-Test-User": "alice"})
        assert sess_list.status_code == 200
        starter_row = next(r for r in sess_list.json()["data"] if r["id"] == s_starter)
        assert eid in starter_row["pending_approval_ids"]

        disc_before = await client.get(f"/v1/discussions/{did}", headers={"X-Test-User": "alice"})
        assert disc_before.status_code == 200
        assert disc_before.json()["open_ask"]["card_elicitation_id"] == eid

        # Answer through the card resolve URL; forged _meta actor must be replaced by auth user.
        res_card = await client.post(
            f"/v1/sessions/{s_starter}/elicitations/{eid}/resolve",
            headers={"X-Test-User": "alice"},
            json={
                "action": "accept",
                "content": {"choice": "extend_rounds"},
                "_meta": {"omnigent_discussion_actor": "mallory"},
            },
        )
        assert res_card.status_code == 202

        # Discussion resumed, advanced to round 3, card/open_ask retired, zero model messages.
        disc_after = disc_store.get_discussion(did)
        assert disc_after is not None
        assert disc_after.extensions[-1]["by"] == "alice"
        assert disc_after.status == DiscussionStatus.RUNNING
        assert disc_after.max_rounds == 3
        assert disc_after.round == 3
        assert disc_after.open_ask_id is None
        assert pending_elicitations.snapshot_for(s_starter) == []
        assert conv_store.list_detached_cards() == []
        assert conv_store.list_items(s_starter).data == []

        disc_view = await client.get(f"/v1/discussions/{did}", headers={"X-Test-User": "alice"})
        assert disc_view.status_code == 200
        assert disc_view.json()["open_ask"] is None

        # Competing action answer on the same ask_id is idempotent (first wins, stays running).
        res_action = await client.post(
            f"/v1/discussions/{did}/actions",
            headers={"X-Test-User": "alice"},
            json={"action": "answer_ask", "ask_id": ask.ask_id, "choice": "wrap_up"},
        )
        assert res_action.status_code == 200
        assert res_action.json()["ask_status"] == "answered"
        assert disc_store.get_discussion(did).status == DiscussionStatus.RUNNING  # type: ignore[union-attr]


async def test_s4_ask_answered_by_action_retires_card_and_end_supersedes(tmp_path: Path) -> None:
    """Answering via /actions retires the card; stale card resolve cannot override it."""
    clock = _Clock(2_000_000)
    app, disc_store, conv_store, perm_store, coord = _setup_app(tmp_path, clock=clock)
    did, s_starter, _s_b, _s_c = _make_asking_discussion(
        disc_store,
        conv_store,
        perm_store,
        clock=clock,
        max_rounds=2,
        round_num=2,
        max_minutes=5,
        clock_checkpoint_s=300,
        hit_limits={"rounds", "time"},
    )
    await coord.tick_discussion(did)
    disc_asking = disc_store.get_discussion(did)
    assert disc_asking is not None and disc_asking.open_ask_id is not None
    ask_id = disc_asking.open_ask_id
    ask = disc_store.get_ask(did, ask_id)
    assert ask is not None and ask.card_elicitation_id is not None
    eid = ask.card_elicitation_id
    assert len(pending_elicitations.snapshot_for(s_starter)) == 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        act = await client.post(
            f"/v1/discussions/{did}/actions",
            headers={"X-Test-User": "alice"},
            json={
                "action": "answer_ask",
                "ask_id": ask_id,
                "choice": "custom",
                "rounds": 2,
                "minutes": 3,
            },
        )
        assert act.status_code == 200
        body = act.json()
        assert body["status"] == "running"
        assert body["hit_limits"] == []

        # Card surface retired immediately.
        assert pending_elicitations.snapshot_for(s_starter) == []
        assert conv_store.list_detached_cards() == []
        updated = disc_store.get_discussion(did)
        assert updated is not None
        assert updated.max_rounds == 4
        assert updated.max_time_s == 480
        assert updated.round == 3

        # Stale card resolve with wrap_up is a harmless no-op (first wins).
        stale = await client.post(
            f"/v1/sessions/{s_starter}/elicitations/{eid}/resolve",
            headers={"X-Test-User": "alice"},
            json={"action": "accept", "content": {"choice": "wrap_up"}},
        )
        assert stale.status_code == 202
        assert disc_store.get_discussion(did).status == DiscussionStatus.RUNNING  # type: ignore[union-attr]

        # Re-enter ASKING and verify `end` supersedes ask + retires the open card.
        gen2 = disc_store.claim_or_renew_lease(
            did, owner=coord._worker_id, ttl_s=0, now_ms=clock.now
        )
        assert gen2 is not None
        disc_store.apply_coordinator_transition(
            did,
            expected_lease_generation=gen2,
            now_ms=clock.now,
            discussion_updates={"status": DiscussionStatus.ASKING, "hit_limits": {"rounds"}},
            open_ask_hit_limits=["rounds"],
        )
        await coord.tick_discussion(did)
        disc2 = disc_store.get_discussion(did)
        assert disc2 is not None
        ask2_id = disc2.open_ask_id
        assert ask2_id is not None
        assert len(pending_elicitations.snapshot_for(s_starter)) == 1

        # Stale-generation _enter_closing CAS conflict must leave the live card intact.
        conflicted = await coord._enter_closing(disc2, gen=0, reason="stale_cas", now_ms=clock.now)
        assert conflicted.status == DiscussionStatus.ASKING
        assert len(pending_elicitations.snapshot_for(s_starter)) == 1
        assert len(conv_store.list_detached_cards()) == 1

        end_resp = await client.post(
            f"/v1/discussions/{did}/actions",
            headers={"X-Test-User": "alice"},
            json={"action": "end"},
        )
        assert end_resp.status_code == 200
        assert pending_elicitations.snapshot_for(s_starter) == []
        assert conv_store.list_detached_cards() == []
        ask2 = disc_store.get_ask(did, ask2_id)
        assert ask2 is not None and ask2.status == AskStatus.SUPERSEDED


async def test_s4_custom_validation_overshoot_schema_and_dual_limit_card(tmp_path: Path) -> None:
    """Custom numbers must lift a hit limit and clear overshoot; invalid card keeps card open."""
    clock = _Clock(3_000_000)
    app, disc_store, conv_store, perm_store, coord = _setup_app(tmp_path, clock=clock)

    # 1) Rounds-only hit limit: custom(0, 5) does not lift rounds -> 400 on both action and card.
    did1, s_starter1, _, _ = _make_asking_discussion(
        disc_store,
        conv_store,
        perm_store,
        clock=clock,
        max_rounds=2,
        round_num=2,
        hit_limits={"rounds"},
    )
    await coord.tick_discussion(did1)
    d1 = disc_store.get_discussion(did1)
    assert d1 is not None and d1.open_ask_id is not None
    ask1 = disc_store.get_ask(did1, d1.open_ask_id)
    assert ask1 is not None and ask1.card_elicitation_id is not None
    eid1 = ask1.card_elicitation_id

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for bad_action in (
            {"choice": "custom", "rounds": 0, "minutes": 0},
            {"choice": "custom", "rounds": 0, "minutes": 5},
            {"choice": "extend_minutes"},
            {"choice": "custom", "rounds": True, "minutes": 0},
        ):
            r = await client.post(
                f"/v1/discussions/{did1}/actions",
                headers={"X-Test-User": "alice"},
                json={"action": "answer_ask", "ask_id": ask1.ask_id, **bad_action},
            )
            assert r.status_code in (400, 422), bad_action

        # Card reject on invalid custom leaves card still pending so user can fix input.
        bad_card = await client.post(
            f"/v1/sessions/{s_starter1}/elicitations/{eid1}/resolve",
            headers={"X-Test-User": "alice"},
            json={"action": "accept", "content": {"choice": "custom", "rounds": 0, "minutes": 5}},
        )
        assert bad_card.status_code == 400
        assert len(pending_elicitations.snapshot_for(s_starter1)) == 1
        assert disc_store.get_discussion(did1).status == DiscussionStatus.ASKING  # type: ignore[union-attr]

        # Retry with valid custom(rounds=1, minutes=0) via card succeeds.
        ok_card = await client.post(
            f"/v1/sessions/{s_starter1}/elicitations/{eid1}/resolve",
            headers={"X-Test-User": "alice"},
            json={"action": "accept", "content": {"choice": "custom", "rounds": 1, "minutes": 0}},
        )
        assert ok_card.status_code == 202
        assert disc_store.get_discussion(did1).status == DiscussionStatus.RUNNING  # type: ignore[union-attr]

        # 2) Overshoot omits unworkable +5 min one-click from schema; dual limit re-posts card 2.
        did2, s_starter2, _, _ = _make_asking_discussion(
            disc_store,
            conv_store,
            perm_store,
            clock=clock,
            max_rounds=2,
            round_num=2,
            max_minutes=5,
            clock_checkpoint_s=700,  # 300 + 5*60 = 600 <= 700, so +5 min cannot lift overshoot
            hit_limits={"rounds", "time"},
        )
        await coord.tick_discussion(did2)
        d2 = disc_store.get_discussion(did2)
        assert d2 is not None and d2.open_ask_id is not None
        ask2 = disc_store.get_ask(did2, d2.open_ask_id)
        assert ask2 is not None and ask2.card_elicitation_id is not None
        schema2, _ = build_discussion_ask_schema(d2, ask2)
        assert schema2["properties"]["choice"]["enum"] == ["extend_rounds", "custom", "wrap_up"]

        # Single-axis extend_rounds via card lifts rounds, stays ASKING, and posts card 2 for time.
        r_rounds = await client.post(
            f"/v1/sessions/{s_starter2}/elicitations/{ask2.card_elicitation_id}/resolve",
            headers={"X-Test-User": "alice"},
            json={"action": "accept", "content": {"choice": "extend_rounds"}},
        )
        assert r_rounds.status_code == 202
        d2_mid = disc_store.get_discussion(did2)
        assert d2_mid is not None
        assert d2_mid.status == DiscussionStatus.ASKING
        assert d2_mid.hit_limits == ("time",)
        assert d2_mid.open_ask_id is not None and d2_mid.open_ask_id != ask2.ask_id
        ask2_next = disc_store.get_ask(did2, d2_mid.open_ask_id)
        assert ask2_next is not None and ask2_next.card_elicitation_id is not None
        assert ask2_next.card_elicitation_id != ask2.card_elicitation_id
        assert len(pending_elicitations.snapshot_for(s_starter2)) == 1

        # Insufficient custom +1 min (300 + 60 = 360 <= 700) returns 400; +7 min (720 > 700) wins.
        bad_min = await client.post(
            f"/v1/sessions/{s_starter2}/elicitations/{ask2_next.card_elicitation_id}/resolve",
            headers={"X-Test-User": "alice"},
            json={"action": "accept", "content": {"choice": "custom", "rounds": 0, "minutes": 1}},
        )
        assert bad_min.status_code == 400
        ok_min = await client.post(
            f"/v1/sessions/{s_starter2}/elicitations/{ask2_next.card_elicitation_id}/resolve",
            headers={"X-Test-User": "alice"},
            json={"action": "accept", "content": {"choice": "custom", "rounds": 0, "minutes": 7}},
        )
        assert ok_min.status_code == 202
        d2_done = disc_store.get_discussion(did2)
        assert d2_done is not None and d2_done.status == DiscussionStatus.RUNNING
        assert d2_done.max_time_s == 720
        assert d2_done.round == 3


async def test_s4_card_never_rendered_as_model_text_and_dismiss_keeps_asking(
    tmp_path: Path,
) -> None:
    """_render_card_verdict returns '', dismiss keeps asking until answered via action."""
    assert (
        routes_hooks._render_card_verdict(
            DISCUSSION_ASK_CARD_KIND,
            {"discussion_id": "d1", "ask_id": "a1"},
            ElicitationResult(action="accept", content={"choice": "extend_rounds"}),
        )
        == ""
    )
    assert (
        routes_hooks._render_card_verdict(
            DISCUSSION_ASK_CARD_KIND,
            {"discussion_id": "d1", "ask_id": "a1"},
            ElicitationResult(action="decline"),
        )
        == ""
    )

    clock = _Clock(4_000_000)
    app, disc_store, conv_store, perm_store, coord = _setup_app(tmp_path, clock=clock)
    did, s_starter, _, _ = _make_asking_discussion(
        disc_store, conv_store, perm_store, clock=clock, hit_limits={"rounds"}
    )
    await coord.tick_discussion(did)
    d = disc_store.get_discussion(did)
    assert d is not None and d.open_ask_id is not None
    ask = disc_store.get_ask(did, d.open_ask_id)
    assert ask is not None and ask.card_elicitation_id is not None
    eid = ask.card_elicitation_id

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Dismiss (decline) keeps discussion asking with inline ask intact and zero model messages.
        dismiss_resp = await client.post(
            f"/v1/sessions/{s_starter}/elicitations/{eid}/resolve",
            headers={"X-Test-User": "alice"},
            json={"action": "decline"},
        )
        assert dismiss_resp.status_code == 202
        assert conv_store.list_items(s_starter).data == []
        assert pending_elicitations.snapshot_for(s_starter) == []
        assert conv_store.list_detached_cards() == []

        d_after = disc_store.get_discussion(did)
        assert d_after is not None and d_after.status == DiscussionStatus.ASKING
        assert d_after.open_ask_id == ask.ask_id

        # Ticks before 24 h do NOT spam a new card after dismiss.
        clock.now += 3_600_000
        await coord.tick_discussion(did)
        assert pending_elicitations.snapshot_for(s_starter) == []

        # User can still answer later via discussion action.
        act = await client.post(
            f"/v1/discussions/{did}/actions",
            headers={"X-Test-User": "alice"},
            json={"action": "answer_ask", "ask_id": ask.ask_id, "choice": "extend_rounds"},
        )
        assert act.status_code == 200
        assert disc_store.get_discussion(did).status == DiscussionStatus.RUNNING  # type: ignore[union-attr]


async def test_s4_card_expiry_repost_clock_controlled_and_restore(tmp_path: Path) -> None:
    """24 h clock-controlled expiry re-posts card; restart restore re-parks pending card."""
    clock = _Clock(5_000_000)
    app, disc_store, conv_store, perm_store, coord = _setup_app(tmp_path, clock=clock)
    did, s_starter, _, _ = _make_asking_discussion(
        disc_store, conv_store, perm_store, clock=clock, hit_limits={"rounds"}
    )
    await coord.tick_discussion(did)
    d = disc_store.get_discussion(did)
    assert d is not None and d.open_ask_id is not None
    ask1 = disc_store.get_ask(did, d.open_ask_id)
    assert ask1 is not None and ask1.card_elicitation_id is not None
    eid1 = ask1.card_elicitation_id

    # Before 24 h: same card stays open.
    clock.now += 86_399_000
    await coord.tick_discussion(did)
    ask_mid = disc_store.get_ask(did, ask1.ask_id)
    assert ask_mid is not None and ask_mid.card_elicitation_id == eid1

    # At 24 h: old card retired and fresh card posted.
    clock.now += 1_000
    await coord.tick_discussion(did)
    ask2 = disc_store.get_ask(did, ask1.ask_id)
    assert ask2 is not None and ask2.card_elicitation_id is not None
    eid2 = ask2.card_elicitation_id
    assert eid2 != eid1
    snap = pending_elicitations.snapshot_for(s_starter)
    assert [ev["elicitation_id"] for ev in snap] == [eid2]

    # Simulate server restart: clear in-memory parks/index while leaving DetachedCard row,
    # then run restore_detached_cards (conv has host_id=None).
    await cancel_detached_elicitation_tasks()
    pending_elicitations.reset_for_tests()
    reset_discussion_ask_runtime_for_tests()
    assert len(conv_store.list_detached_cards()) == 1

    await routes_hooks.restore_detached_cards(conv_store, None, app_state=app.state)
    restored_snap = pending_elicitations.snapshot_for(s_starter)
    assert [ev["elicitation_id"] for ev in restored_snap] == [eid2]

    # Answer restored card -> resumes discussion with zero model text.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        res = await client.post(
            f"/v1/sessions/{s_starter}/elicitations/{eid2}/resolve",
            headers={"X-Test-User": "alice"},
            json={"action": "accept", "content": {"choice": "extend_rounds"}},
        )
        assert res.status_code == 202
    assert disc_store.get_discussion(did).status == DiscussionStatus.RUNNING  # type: ignore[union-attr]
    assert conv_store.list_items(s_starter).data == []


async def test_s4_park_timeout_triggers_ask_card_repost_while_asking(tmp_path: Path) -> None:
    """When detached park expires (result=None) while asking, coordinator re-posts next tick."""
    clock = _Clock(5_500_000)
    app, disc_store, conv_store, perm_store, coord = _setup_app(tmp_path, clock=clock)
    # Use a short park TTL to exercise the natural park-timeout (result=None) path.
    coord._ask_manager._ttl_s = 0.05
    did, s_starter, _, _ = _make_asking_discussion(
        disc_store, conv_store, perm_store, clock=clock, hit_limits={"rounds"}
    )
    await coord.tick_discussion(did)
    d = disc_store.get_discussion(did)
    assert d is not None and d.open_ask_id is not None
    ask1 = disc_store.get_ask(did, d.open_ask_id)
    assert ask1 is not None and ask1.card_elicitation_id is not None
    eid1 = ask1.card_elicitation_id

    # Wait for the 50 ms detached park timeout to settle via consume_discussion_ask_card_result.
    await wait_for_discussion_ask_card_settled(eid1, timeout_s=5.0)
    cleared = disc_store.get_ask(did, ask1.ask_id)
    assert cleared is not None and cleared.card_elicitation_id is None
    assert cleared.card_expires_at is None
    assert disc_store.get_discussion(did).status == DiscussionStatus.ASKING  # type: ignore[union-attr]

    # Next coordinator tick re-posts a fresh ask card.
    await coord.tick_discussion(did)
    reposted = disc_store.get_ask(did, ask1.ask_id)
    assert reposted is not None and reposted.card_elicitation_id is not None
    assert reposted.card_elicitation_id != eid1
    assert [ev["elicitation_id"] for ev in pending_elicitations.snapshot_for(s_starter)] == [
        reposted.card_elicitation_id
    ]
    assert app is not None


async def test_s4_approval_mirror_idempotent_resolve_and_clock_runs(tmp_path: Path) -> None:
    """Approval mirror exposes seat elicitations with provenance; resolve is idempotent."""
    clock = _Clock(6_000_000)
    app, disc_store, conv_store, perm_store, coord = _setup_app(tmp_path, clock=clock)
    s_a = conv_store.create_conversation(title="Mod A").id
    s_b = conv_store.create_conversation(title="Security seat B").id
    s_c = conv_store.create_conversation(title="Private seat C").id
    for sid in (s_a, s_b, s_c):
        _grant_owner(perm_store, "alice", sid)
    perm_store.grant("bob", s_a, LEVEL_OWNER)
    perm_store.grant("bob", s_b, LEVEL_OWNER)
    perm_store.grant("bob", s_c, LEVEL_READ)  # Bob lacks LEVEL_EDIT on C

    did = uuid.uuid4().hex
    disc_store.create_discussion(
        discussion_id=did,
        starting_session_id=s_a,
        owner_id="alice",
        question="Check approval mirror",
        settings=DiscussionSettings(max_rounds=3, max_minutes=5),
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
                "owes_round": False,
                "focus_required": True,
            },
            {
                "letter": "B",
                "session_id": s_b,
                "role": "member",
                "origin": "reused",
                "state": "speaking",
                "owes_round": True,
                "focus_required": True,
            },
            {
                "letter": "C",
                "session_id": s_c,
                "role": "member",
                "origin": "reused",
                "state": "speaking",
                "owes_round": True,
                "focus_required": True,
            },
        ],
        now_ms=clock.now,
        initial_status=DiscussionStatus.RUNNING,
    )

    pub_b = asyncio.Event()
    pub_c = asyncio.Event()
    eid_b = "elicit_seat_b_tool_1"
    eid_c = "elicit_seat_c_tool_1"
    task_b = asyncio.create_task(
        _publish_and_wait_for_harness_elicitation(
            None,
            session_id=s_b,
            params=ElicitationRequestParams(
                mode="form",
                message="Allow Bash check?",
                phase="pre_tool_use",
                policy_name="approve_shell_commands",
            ),
            timeout_s=30.0,
            elicitation_id=eid_b,
            published=pub_b,
        )
    )
    task_c = asyncio.create_task(
        _publish_and_wait_for_harness_elicitation(
            None,
            session_id=s_c,
            params=ElicitationRequestParams(
                mode="form",
                message="Allow private read?",
                phase="pre_tool_use",
                policy_name="approve_file_reads",
            ),
            timeout_s=30.0,
            elicitation_id=eid_c,
            published=pub_c,
        )
    )
    await asyncio.wait_for(asyncio.gather(pub_b.wait(), pub_c.wait()), timeout=5.0)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Alice has edit on B and C -> sees both.
            alice_view = await client.get(
                f"/v1/discussions/{did}", headers={"X-Test-User": "alice"}
            )
            assert alice_view.status_code == 200
            alice_approvals = alice_view.json()["pending_approvals"]
            assert [a["elicitation_id"] for a in alice_approvals] == [eid_b, eid_c]
            assert alice_approvals[0]["provenance_label"] == "Seat B · Security seat B"
            expected_resolve_url = f"/v1/sessions/{s_b}/elicitations/{eid_b}/resolve"
            assert alice_approvals[0]["resolve_url"] == expected_resolve_url

            # Bob only has READ on C -> mirror omits C's approval.
            bob_view = await client.get(f"/v1/discussions/{did}", headers={"X-Test-User": "bob"})
            assert bob_view.status_code == 200
            assert [a["elicitation_id"] for a in bob_view.json()["pending_approvals"]] == [eid_b]

            # D4: clock keeps counting while approval waits (first tick seeds baseline).
            await coord.tick_discussion(did)
            clock.now += 60_000
            await coord.tick_discussion(did)
            assert disc_store.get_discussion(did).clock_checkpoint_s == 60  # type: ignore[union-attr]

            # Resolve B via the mirrored resolve_url, then replay resolve idempotently.
            resolve_url = alice_approvals[0]["resolve_url"]
            first_res = await client.post(
                resolve_url,
                headers={"X-Test-User": "alice"},
                json={"action": "accept"},
            )
            assert first_res.status_code == 202
            second_res = await client.post(
                resolve_url,
                headers={"X-Test-User": "alice"},
                json={"action": "decline"},
            )
            assert second_res.status_code == 202

            verdict_b = await asyncio.wait_for(task_b, timeout=5.0)
            assert verdict_b is not None and verdict_b.action == "accept"

            # B cleared from discussion mirror; C remains until resolved.
            after_b = await client.get(f"/v1/discussions/{did}", headers={"X-Test-User": "alice"})
            assert [a["elicitation_id"] for a in after_b.json()["pending_approvals"]] == [eid_c]

            await client.post(
                f"/v1/sessions/{s_c}/elicitations/{eid_c}/resolve",
                headers={"X-Test-User": "alice"},
                json={"action": "decline"},
            )
            verdict_c = await asyncio.wait_for(task_c, timeout=5.0)
            assert verdict_c is not None and verdict_c.action == "decline"
    finally:
        for t in (task_b, task_c):
            if not t.done():
                t.cancel()
        await asyncio.gather(task_b, task_c, return_exceptions=True)


async def test_s4_blind_offered_visible_and_redacted_for_agents(tmp_path: Path) -> None:
    """Blind+offered seat cards stay visible, non-blind offered stay hidden, agents redacted."""
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER

    clock = _Clock(6_500_000)
    app, disc_store, conv_store, perm_store, _coord = _setup_app(tmp_path, clock=clock)
    s_a = conv_store.create_conversation(title="Mod A").id
    s_b = conv_store.create_conversation(title="Seat B").id
    for sid in (s_a, s_b):
        _grant_owner(perm_store, "alice", sid)

    did = uuid.uuid4().hex
    disc_store.create_discussion(
        discussion_id=did,
        starting_session_id=s_a,
        owner_id="alice",
        question="Check blind offered visibility",
        settings=DiscussionSettings(max_rounds=3, max_minutes=5),
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
                "owes_round": False,
                "focus_required": True,
            },
            {
                "letter": "B",
                "session_id": s_b,
                "role": "member",
                "origin": "reused",
                "state": "speaking",
                "owes_round": True,
                "focus_required": True,
            },
        ],
        now_ms=clock.now,
        initial_status=DiscussionStatus.RUNNING,
    )

    secret_val = "example_blind_secret_1234"
    eids = (
        "elicit_blind_flag",
        "elicit_blind_src",
        "elicit_blind_sts",
        "elicit_parent_owned",
    )
    events = [
        {
            "type": "response.elicitation_request",
            "elicitation_id": eids[0],
            "params": {
                "mode": "form",
                "message": f"Blind flag {secret_val}",
                "content_preview": f"TOKEN={secret_val}",
                "phase": "pre_tool_use",
                "approval_blind": True,
                "approval_advice": {"source": "blind", "status": "blind"},
                "triage": {
                    "offer_id": "off-bf",
                    "root_session_id": s_a,
                    "mode": "answer",
                    "state": "offered",
                },
            },
        },
        {
            "type": "response.elicitation_request",
            "elicitation_id": eids[1],
            "params": {
                "mode": "form",
                "message": f"Blind src {secret_val}",
                "content_preview": f"TOKEN={secret_val}",
                "phase": "pre_tool_use",
                "approval_advice": {"source": "blind", "explanation": secret_val},
                "triage": {
                    "offer_id": "off-bs",
                    "root_session_id": s_a,
                    "mode": "answer",
                    "state": "offered",
                },
            },
        },
        {
            "type": "response.elicitation_request",
            "elicitation_id": eids[2],
            "params": {
                "mode": "form",
                "message": f"Blind sts {secret_val}",
                "phase": "pre_tool_use",
                "approval_advice": {"status": "blind"},
                "triage": {
                    "offer_id": "off-bt",
                    "root_session_id": s_a,
                    "mode": "answer",
                    "state": "offered",
                },
            },
        },
        {
            "type": "response.elicitation_request",
            "elicitation_id": eids[3],
            "params": {
                "mode": "form",
                "message": "Non-blind parent owned",
                "phase": "pre_tool_use",
                "triage": {
                    "offer_id": "off-po",
                    "root_session_id": s_a,
                    "mode": "answer",
                    "state": "offered",
                },
            },
        },
    ]
    for ev in events:
        pending_elicitations.record_publish(s_b, ev)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            human_view = await client.get(
                f"/v1/discussions/{did}", headers={"X-Test-User": "alice"}
            )
            assert human_view.status_code == 200
            human_approvals = human_view.json()["pending_approvals"]
            assert [a["elicitation_id"] for a in human_approvals] == list(eids[:3])
            assert all(secret_val in a["event"]["params"]["message"] for a in human_approvals)

            agent_view = await client.get(
                f"/v1/discussions/{did}",
                headers={
                    "X-Test-User": "alice",
                    RUNNER_TUNNEL_TOKEN_HEADER: "tok_test_runner",
                },
            )
            assert agent_view.status_code == 200
            agent_approvals = agent_view.json()["pending_approvals"]
            assert [a["elicitation_id"] for a in agent_approvals] == list(eids[:3])
            for item in agent_approvals:
                assert secret_val not in json.dumps(item)
                assert "created_at" not in item["event"]
                params = item["event"]["params"]
                assert params["approval_blind"] is True
                assert "content_preview" not in params
                assert "triage" not in params
    finally:
        for eid in eids:
            pending_elicitations.resolve(s_b, eid)


async def test_s4_summary_routing_starter_toggle_and_fresh_all(tmp_path: Path) -> None:
    """Summary card routes to starter, optionally to seats, and always to starter on fresh_all."""
    clock = _Clock(7_000_000)

    async def _run_closing(
        *,
        summary_to_seats: bool,
        fresh_all: bool,
        auto_close: bool,
    ) -> tuple[SqlAlchemyDiscussionStore, SqlAlchemyConversationStore, str, str, str, str, str]:
        sub_dir = tmp_path / f"case_{summary_to_seats}_{fresh_all}_{auto_close}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        db_uri = f"sqlite:///{sub_dir / 'test.db'}"
        artifacts = LocalArtifactStore(str(sub_dir / "artifacts"))
        disc_store = SqlAlchemyDiscussionStore(db_uri, artifact_store=artifacts)
        conv_store = SqlAlchemyConversationStore(db_uri)
        perm_store = SqlAlchemyPermissionStore(db_uri)

        s_starter = conv_store.create_conversation(title="Starter").id
        s_a = conv_store.create_conversation(title="Mod A").id if fresh_all else s_starter
        s_b = conv_store.create_conversation(title="Seat B").id
        s_c = conv_store.create_conversation(title="Seat C").id
        for sid in {s_starter, s_a, s_b, s_c}:
            _grant_owner(perm_store, "alice", sid)
            conv_store.set_runner_id(sid, "runner-1")

        async def fake_post(
            request: Any, session_id: str, body: Any, *, acting_user_id: str | None = None
        ) -> dict[str, Any]:
            del request, session_id, body, acting_user_id
            return {
                "queued": True,
                "forwarded": True,
                "item_id": _uid(),
                "response_id": f"resp_{_uid()}",
                "turn_id": f"turn_{_uid()}",
            }

        async def fake_interrupt(*args: Any, **kwargs: Any) -> dict[str, Any]:
            del args, kwargs
            return {"interrupted": True}

        dispatcher = DiscussionWakeDispatcher(
            discussion_store=disc_store,
            conversation_store=conv_store,
            permission_store=perm_store,
            post_event_fn=fake_post,
            interrupt_fn=fake_interrupt,
        )
        coord = DiscussionCoordinator(
            store=disc_store,
            conversation_store=conv_store,
            dispatcher=dispatcher,
            permission_store=perm_store,
            clock_ms=clock,
        )
        did = uuid.uuid4().hex
        disc_store.create_discussion(
            discussion_id=did,
            starting_session_id=s_starter,
            owner_id="alice",
            question="Summarize findings",
            settings=DiscussionSettings(
                seat_sourcing="fresh_all" if fresh_all else "reuse",
                summary_to_seats=summary_to_seats,
            ),
            seats=[
                {
                    "letter": "A",
                    "session_id": s_a,
                    "role": "moderator",
                    "origin": "created" if fresh_all else "reused",
                    "state": "ready",
                    "owes_round": False,
                    "focus_required": not fresh_all,
                },
                {
                    "letter": "B",
                    "session_id": s_b,
                    "role": "member",
                    "origin": "reused",
                    "state": "done",
                    "owes_round": False,
                    "focus_required": True,
                },
                {
                    "letter": "C",
                    "session_id": s_c,
                    "role": "member",
                    "origin": "created",
                    "state": "done",
                    "owes_round": False,
                    "focus_required": False,
                },
            ],
            now_ms=clock.now,
            initial_status=DiscussionStatus.RUNNING,
        )
        # Save evidence from private seat B and verify summary card contains E1 ID only (#3).
        disc_store.save_evidence(
            discussion_id=did,
            starting_session_id=s_starter,
            source_session_id=s_b,
            kind="search",
            title="Private evidence",
            excerpt="PRIVATE_SECRET_EXCERPT_NEVER_INLINE",
            full_text_bytes=b"PRIVATE_SECRET_FULL_TEXT",
            redacted=False,
            source="grep",
            host="host-a",
            by_seat="B",
            round_num=1,
            source_item_id="item_1",
            source_response_id="resp_1",
            now_ms=clock.now,
        )

        # Subscribe to starter live stream before closing.
        live_events: list[dict[str, Any]] = []
        sub_ready = asyncio.Event()

        async def _collect_one() -> None:
            async def _on_sub() -> tuple[dict[str, Any], ...]:
                sub_ready.set()
                return ()

            async for ev in session_stream.subscribe(s_starter, on_subscribed=_on_sub):
                if ev.get("type") == "response.output_item.done":
                    live_events.append(ev)
                    return

        sub_task = asyncio.create_task(_collect_one())
        await asyncio.wait_for(sub_ready.wait(), timeout=3.0)

        try:
            await coord.end(did)
            if auto_close:
                w1 = disc_store.get_live_wake_for_session(s_a)
                assert w1 is not None and w1.turn_phase == WakeTurnPhase.CLOSING
                clock.now += 350_000
                await coord.tick_discussion(did)
                clock.now += 350_000
                await coord.tick_discussion(did)
            else:
                w_close = disc_store.get_live_wake_for_session(s_a)
                assert w_close is not None and w_close.turn_phase == WakeTurnPhase.CLOSING
                await coord.handle_moderate(
                    discussion_id=did,
                    session_id=s_a,
                    turn_token=w_close.turn_token,
                    wake_id=w_close.wake_id,
                    phase="closing",
                    closing_summary={
                        "settled_points": [
                            {
                                "id": "P1",
                                "text": "Agreed",
                                "cites": ["E1"],
                                "excerpt": "PRIVATE_SECRET_EXCERPT_NEVER_INLINE",
                                "nested": {"full_text": "PRIVATE_SECRET_FULL_TEXT"},
                            }
                        ],
                        "gaps": [
                            {
                                "seat": "B",
                                "reason": "partial",
                                "excerpt": "PRIVATE_SECRET_EXCERPT_NEVER_INLINE",
                            }
                        ],
                        "follow_ups": [{"title": "Follow up work"}],
                        "stats": {
                            "rounds": 1,
                            "debug": {
                                "excerpt": "PRIVATE_SECRET_EXCERPT_NEVER_INLINE",
                                "full_text": "PRIVATE_SECRET_FULL_TEXT",
                            },
                        },
                    },
                )
            await asyncio.wait_for(sub_task, timeout=3.0)
        finally:
            if not sub_task.done():
                sub_task.cancel()
            await asyncio.gather(sub_task, return_exceptions=True)

        assert len(live_events) == 1
        assert live_events[0]["item"]["event_type"] == SUMMARY_EVENT_TYPE
        live_json = json.dumps(live_events[0])
        assert "PRIVATE_SECRET_EXCERPT_NEVER_INLINE" not in live_json
        assert "PRIVATE_SECRET_FULL_TEXT" not in live_json
        return disc_store, conv_store, did, s_starter, s_a, s_b, s_c

    def _uid() -> str:
        return uuid.uuid4().hex

    # Case 1: default summary_to_seats=False -> starter only, no inline excerpt/full_text anywhere.
    d1, c1, did1, st1, _a1, b1, c_seat1 = await _run_closing(
        summary_to_seats=False, fresh_all=False, auto_close=False
    )
    disc1 = d1.get_discussion(did1)
    assert disc1 is not None and disc1.summary is not None
    assert "PRIVATE_SECRET_EXCERPT_NEVER_INLINE" not in json.dumps(disc1.summary)
    assert "PRIVATE_SECRET_FULL_TEXT" not in json.dumps(disc1.summary)
    st1_items = [it for it in c1.list_items(st1).data if it.type == "resource_event"]
    assert len(st1_items) == 1
    assert st1_items[0].data.event_type == SUMMARY_EVENT_TYPE  # type: ignore[union-attr]
    assert st1_items[0].data.resource_type == SUMMARY_RESOURCE_TYPE  # type: ignore[union-attr]
    res1 = st1_items[0].data.resource  # type: ignore[union-attr]
    assert res1 is not None and res1["evidence_ids"] == ["E1"]
    assert res1["record_url"] == f"/v1/discussions/{did1}"
    assert "PRIVATE_SECRET_EXCERPT_NEVER_INLINE" not in json.dumps(res1)
    assert "PRIVATE_SECRET_FULL_TEXT" not in json.dumps(res1)
    assert c1.list_items(b1).data == []
    assert c1.list_items(c_seat1).data == []

    # Case 2: summary_to_seats=True + fresh_all + auto_assembled -> starter + all seats get 1.
    _d2, c2, did2, st2, a2, b2, c_seat2 = await _run_closing(
        summary_to_seats=True, fresh_all=True, auto_close=True
    )
    for sid in (st2, a2, b2, c_seat2):
        items = [it for it in c2.list_items(sid).data if it.type == "resource_event"]
        assert len(items) == 1, f"expected 1 summary card on {sid}, got {len(items)}"
        assert items[0].data.resource["auto_assembled"] is True  # type: ignore[union-attr]
        assert items[0].data.resource["evidence_ids"] == ["E1"]  # type: ignore[union-attr]

    # Re-routing summary cards for the same discussion deduplicates cleanly via stable_id.
    sub2 = tmp_path / "case_True_True_True"
    store2 = SqlAlchemyDiscussionStore(
        f"sqlite:///{sub2 / 'test.db'}", artifact_store=LocalArtifactStore(str(sub2 / "artifacts"))
    )
    disc2 = store2.get_discussion(did2)
    seats2 = store2.list_seats(did2)
    assert disc2 is not None and disc2.summary is not None
    await route_summary_cards(disc2, seats2, disc2.summary, conversation_store=c2)
    for sid in (st2, a2, b2, c_seat2):
        assert len([it for it in c2.list_items(sid).data if it.type == "resource_event"]) == 1


async def test_s4_starter_archive_during_asking_supersedes_ask_and_retires_card(
    tmp_path: Path,
) -> None:
    """Archiving starter while in ASKING supersedes open ask and retires its detached card."""
    clock = _Clock(1_000_000)
    app, disc_store, conv_store, perm_store, coord = _setup_app(tmp_path, clock=clock)
    did, s_starter, _s_b, _s_c = _make_asking_discussion(
        disc_store, conv_store, perm_store, clock=clock, hit_limits={"rounds"}
    )
    await coord.tick_discussion(did)
    disc_asking = disc_store.get_discussion(did)
    assert disc_asking is not None and disc_asking.open_ask_id is not None
    ask_id = disc_asking.open_ask_id
    ask_before = disc_store.get_ask(did, ask_id)
    assert ask_before is not None and ask_before.card_elicitation_id is not None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        arch = await client.patch(
            f"/v1/sessions/{s_starter}",
            headers={"X-Test-User": "alice"},
            json={"archived": True},
        )
        assert arch.status_code == 200, arch.text
        sess_snap = await client.get(f"/v1/sessions/{s_starter}", headers={"X-Test-User": "alice"})
        assert sess_snap.status_code == 200
        assert sess_snap.json()["pending_elicitations"] == []

    disc_after = disc_store.get_discussion(did)
    ask_after = disc_store.get_ask(did, ask_id)
    assert disc_after is not None and disc_after.status == DiscussionStatus.ADJOURNED
    assert disc_after.open_ask_id is None
    assert ask_after is not None and ask_after.status == AskStatus.SUPERSEDED
    assert conv_store.list_detached_cards() == []
