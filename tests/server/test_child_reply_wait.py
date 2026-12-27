"""Display-only reply-wait lease lifecycle for child summaries."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.entities.conversation import Conversation
from omnigent.entities.peer_message import SessionPeerMessage
from omnigent.server import child_reply_wait as wait
from omnigent.server.session_live_state import RUNNING_SINCE_LABEL_KEY
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY


def _conv(
    session_id: str,
    *,
    parent: str | None = None,
    root: str | None = None,
    live: str | None = "running",
    runner: str | None = "runner_1",
    labels: dict[str, str] | None = None,
    archived: bool = False,
    cancel_generation: int = 0,
    cancel_fenced_generation: int | None = None,
    archive_revision: int = 0,
) -> Conversation:
    return Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=root or parent or session_id,
        parent_conversation_id=parent,
        runner_id=runner,
        live_status=live,
        labels=dict(labels or {}),
        archived=archived,
        cancel_generation=cancel_generation,
        cancel_fenced_generation=cancel_fenced_generation,
        archive_revision=archive_revision,
    )


def _record(
    peer_id: str,
    sender: Conversation,
    receiver_id: str,
    *,
    state: str = "delivered",
    replied_at: int | None = None,
    reply_peer_id: str | None = None,
    expires_at: int = 0,
) -> SessionPeerMessage:
    return SessionPeerMessage(
        id=peer_id,
        sender_session_id=sender.id,
        receiver_session_id=receiver_id,
        ref=f"ref-{peer_id}",
        text="hello",
        state=state,
        replied_at=replied_at,
        reply_peer_id=reply_peer_id,
        expires_at=expires_at,
    )


def _reset() -> None:
    with wait._LOCK:
        for slot in wait._wait_timers.all_values():
            slot[1].cancel()
        wait._wait_timers.clear()
        wait._wait_entries.clear()
        wait._bindings.clear()


@pytest.fixture(autouse=True)
def _clean_state() -> None:
    _reset()
    yield
    _reset()


@pytest.fixture()
def publishes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, None]]:
    import omnigent.server.routes._sessions.helpers as helpers

    calls: list[tuple[str, None]] = []
    monkeypatch.setattr(
        helpers,
        "_publish_child_status_to_parent",
        lambda session_id, status: calls.append((session_id, status)),
    )
    return calls


def test_reply_wait_classifies_parent_visible_sibling_and_generic_wait(
    publishes: list[tuple[str, None]],
) -> None:
    parent = _conv("conv_parent", root="conv_root")
    sibling = _conv("conv_sibling", parent=parent.id, root=parent.id)
    unrelated = _conv("conv_unrelated", root="conv_unrelated")

    parent_waiter = _conv("conv_parent_waiter", parent=parent.id, root=parent.id)
    wait.note_reply_wait_poll(_record("peer_parent", parent_waiter, parent.id), parent_waiter, 30)
    assert wait.reply_wait_for(parent_waiter) == "parent"

    sibling_waiter = _conv("conv_sibling_waiter", parent=parent.id, root=parent.id)
    wait.note_reply_wait_poll(
        _record("peer_sibling", sibling_waiter, sibling.id), sibling_waiter, 30
    )
    assert wait.reply_wait_for(sibling_waiter) == "waiting"
    assert wait.reply_wait_for(sibling_waiter, {sibling.id: sibling}) == "peer"

    other_waiter = _conv("conv_other_waiter", parent=parent.id, root=parent.id)
    wait.note_reply_wait_poll(_record("peer_other", other_waiter, unrelated.id), other_waiter, 30)
    assert wait.reply_wait_for(other_waiter) == "waiting"

    archived_waiter = _conv("conv_archived_waiter", parent=parent.id, root=parent.id)
    archived_sibling = replace(sibling, archived=True)
    wait.note_reply_wait_poll(
        _record("peer_archived", archived_waiter, archived_sibling.id),
        archived_waiter,
        30,
    )
    assert (
        wait.reply_wait_for(archived_waiter, {archived_sibling.id: archived_sibling}) == "waiting"
    )
    assert [session_id for session_id, _ in publishes] == [
        parent_waiter.id,
        sibling_waiter.id,
        other_waiter.id,
        archived_waiter.id,
    ]


def test_reply_wait_requires_an_active_live_turn(
    publishes: list[tuple[str, None]],
) -> None:
    receiver = _conv("conv_receiver", root="conv_receiver")
    for live in ("idle", "failed", None):
        sender = _conv(f"conv_child_{live}", live=live)
        wait.note_reply_wait_poll(_record(f"peer_{live}", sender, receiver.id), sender, 30)
        assert wait.reply_wait_for(sender) is None

    cancelled = _conv("conv_cancelled", cancel_fenced_generation=0)
    wait.note_reply_wait_poll(_record("peer_cancelled", cancelled, receiver.id), cancelled, 30)
    assert wait.reply_wait_for(cancelled) is None
    assert publishes == []


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"archived": True}, id="archived"),
        pytest.param({"cancel_generation": 1}, id="cancel-generation"),
        pytest.param({"cancel_fenced_generation": 0}, id="cancel-fenced"),
        pytest.param({"runner_id": "runner_2"}, id="runner"),
        pytest.param({"labels": {RUNNING_SINCE_LABEL_KEY: "101"}}, id="turn"),
        pytest.param({"labels": {SUCCEEDED_BY_LABEL_KEY: "conv_next"}}, id="supersession"),
        pytest.param({"live_status": "idle"}, id="turn-ended"),
        pytest.param({"archive_revision": 1}, id="archive-revision"),
    ],
)
def test_every_fence_invalidates_the_display_lease(
    publishes: list[tuple[str, None]], changed: dict[str, object]
) -> None:
    sender = _conv("conv_fenced_child", labels={RUNNING_SINCE_LABEL_KEY: "100"})
    receiver = _conv("conv_fenced_receiver", root="conv_fenced_receiver")
    wait.note_reply_wait_poll(_record("peer_fenced", sender, receiver.id), sender, 30)
    assert wait.reply_wait_for(sender) == "waiting"
    assert wait.reply_wait_for(replace(sender, **changed)) is None


def test_stale_fence_poll_cannot_resurrect_and_supersession_stays_cleared(
    publishes: list[tuple[str, None]],
) -> None:
    sender = _conv("conv_stale_child", labels={RUNNING_SINCE_LABEL_KEY: "100"})
    receiver = _conv("conv_stale_receiver", root="conv_stale_receiver")
    record = _record("peer_stale", sender, receiver.id)
    wait.note_reply_wait_poll(record, sender, 30)
    assert wait.reply_wait_for(sender) == "waiting"

    next_turn = replace(sender, cancel_generation=1)
    wait.note_reply_wait_poll(record, next_turn, 30)
    assert wait.reply_wait_for(sender) is None
    assert wait.reply_wait_for(next_turn) is None
    wait.note_reply_wait_poll(record, next_turn, 30, first_poll=False)
    assert wait.reply_wait_for(next_turn) is None
    assert publishes == [(sender.id, None), (sender.id, None)]

    # Once superseded, repeated polls cannot re-create a display lease.
    superseded = replace(sender, labels={SUCCEEDED_BY_LABEL_KEY: "conv_next"})
    wait.note_reply_wait_poll(record, superseded, 30)
    wait.note_reply_wait_poll(record, superseded, 30)
    assert wait.reply_wait_for(superseded) is None
    assert len(publishes) == 2


def test_refresh_poll_is_silent_and_terminal_failure_clears(
    publishes: list[tuple[str, None]],
) -> None:
    sender = _conv("conv_terminal_child")
    receiver = _conv("conv_terminal_receiver", root="conv_terminal_receiver")
    record = _record("peer_terminal", sender, receiver.id)
    wait.note_reply_wait_poll(record, sender, 30)
    assert publishes == [(sender.id, None)]

    for _ in range(3):
        wait.note_reply_wait_poll(record, sender, 30)
    assert wait.reply_wait_for(sender) == "waiting"
    assert publishes == [(sender.id, None)]

    failed = replace(record, state="failed", reason="closed")
    wait.note_reply_wait_poll(failed, sender, 30)
    assert wait.reply_wait_for(sender) is None
    assert publishes == [(sender.id, None), (sender.id, None)]

    wait.note_reply_wait_poll(failed, sender, 30)
    assert len(publishes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_reply_and_budget_expire_without_rearming(
    publishes: list[tuple[str, None]], monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    sender = _conv("conv_expiry_child")
    receiver = _conv("conv_expiry_receiver")
    record = _record("peer_expiry", sender, receiver.id)
    clock = Mock()
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(wait, "time", clock)
    wait.note_reply_wait_poll(record, sender, 3)
    assert wait.reply_wait_for(sender) == "waiting"
    if answered:
        reply = replace(record, replied_at=2, reply_peer_id="peer_reply")
        wait.note_reply_wait_poll(reply, sender, 3, first_poll=False)
        assert wait.reply_wait_for(sender) == "pending"
        clock.monotonic.return_value += 1
        wait.note_reply_wait_poll(reply, sender, 3, first_poll=False)
    token, handle = wait._wait_timers[sender.id]
    handle.cancel()
    clock.monotonic.return_value = 102 if answered else 103
    wait._on_wait_timer(sender.id, token)
    wait.note_reply_wait_poll(record, sender, 3, first_poll=False)
    assert wait.reply_wait_for(sender) is None
    assert len(publishes) == (3 if answered else 2)


def test_parallel_waits_fail_neutral_and_late_reply_stays_hidden(
    publishes: list[tuple[str, None]],
) -> None:
    parent = _conv("conv_parallel_parent", root="conv_parallel_parent")
    sibling_a = _conv("conv_sibling_a", parent=parent.id, root=parent.id)
    sibling_b = _conv("conv_sibling_b", parent=parent.id, root=parent.id)
    sender = _conv("conv_parallel_child", parent=parent.id, root=parent.id)
    first = _record("peer_first", sender, sibling_a.id)
    second = _record("peer_second", sender, sibling_b.id)

    wait.note_reply_wait_poll(first, sender, 30)
    assert (
        wait.reply_wait_for(sender, {sibling_a.id: sibling_a, sibling_b.id: sibling_b}) == "peer"
    )
    wait.note_reply_wait_poll(second, sender, 30)
    assert wait.reply_wait_for(sender) == "waiting"

    # The first reply arrives late while the second wait is still blocking.
    wait.note_reply_wait_poll(
        replace(first, replied_at=2, reply_peer_id="peer_first_reply"),
        sender,
        30,
    )
    assert (
        wait.reply_wait_for(sender, {sibling_a.id: sibling_a, sibling_b.id: sibling_b}) == "peer"
    )

    # A late answered poll for an unknown wait cannot create pending out of order.
    wait.note_reply_wait_poll(
        replace(_record("peer_unknown", sender, sibling_a.id), replied_at=3, reply_peer_id="x"),
        sender,
        30,
    )
    assert (
        wait.reply_wait_for(sender, {sibling_a.id: sibling_a, sibling_b.id: sibling_b}) == "peer"
    )

    # Once the remaining active wait ends, the first wait's pending lease is visible.
    wait.note_reply_wait_poll(replace(second, state="expired"), sender, 30)
    assert wait.reply_wait_for(sender) == "pending"


def test_fresh_poll_restores_a_lapsed_observation_in_the_same_turn(publishes, monkeypatch):
    sender = _conv("child", parent="parent")
    record = _record("message", sender, "parent")
    clock = Mock()
    clock.monotonic.return_value = 5
    monkeypatch.setattr(wait, "time", clock)
    wait.note_reply_wait_poll(record, sender, 30)
    clock.monotonic.return_value = 11
    assert wait.reply_wait_for(sender) is None
    wait.note_reply_wait_poll(record, sender, 24, first_poll=False)
    assert wait.reply_wait_for(sender) == "parent"
    wait.note_reply_wait_poll(record, replace(sender, cancel_generation=1), 20, first_poll=False)
    assert wait.reply_wait_for(sender) is None


def test_workspace_scope_isolates_reply_wait_entries(
    publishes: list[tuple[str, None]],
) -> None:
    sender = _conv("conv_ws_child")
    receiver = _conv("conv_ws_receiver", root="conv_ws_receiver")
    record = _record("peer_ws", sender, receiver.id)
    with workspace_scope(11):
        wait.note_reply_wait_poll(record, sender, 30)
        assert wait.reply_wait_for(sender) == "waiting"
    with workspace_scope(22):
        assert wait.reply_wait_for(sender) is None
    with workspace_scope(11):
        assert wait.reply_wait_for(sender) == "waiting"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("30", 30.0),
        (" 0.25 ", 0.25),
        ("9999", 600.0),
        ("0", None),
        ("-1", None),
        ("nan", None),
        ("inf", None),
        ("abc", None),
        ("", None),
    ],
)
def test_header_budget_is_bounded_and_positive(raw: str, expected: float | None) -> None:
    assert wait.parse_reply_wait_seconds(raw) == expected
