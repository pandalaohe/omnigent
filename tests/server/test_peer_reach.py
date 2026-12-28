"""Behavior of the relationship gate shared by fresh sends and deferred delivery."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnigent.entities import Conversation, SessionPeerMessage
from omnigent.server.peer_reach import Endpoint, PeerReach, can_initiate, check_peer_reach
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY, SUCCEEDS_LABEL_KEY


@pytest.mark.parametrize("children", ["none", "tree", "project", "owner"])
@pytest.mark.parametrize("direction", ["none", "parent", "child", "both"])
def test_independent_selectors(children: str, direction: str) -> None:
    settings = PeerReach.parse({"childPeerReach": children, "crossTreeInitiator": direction})
    parent = Endpoint("A", (), "one")
    first = Endpoint("a", ("A",), "one")
    sibling = Endpoint("b", ("A",), "one")
    other = Endpoint("c", ("B",), "one")
    distant = Endpoint("d", ("C",), "two")
    assert can_initiate(first, sibling, settings) == (children != "none")
    assert can_initiate(first, other, settings) == (children in ("project", "owner"))
    assert can_initiate(first, distant, settings) == (children == "owner")
    assert can_initiate(parent, distant, settings) == (direction in ("parent", "both"))
    assert can_initiate(distant, parent, settings) == (direction in ("child", "both"))
    assert can_initiate(first, parent, settings)
    assert can_initiate(parent, first, settings)
    assert can_initiate(parent, Endpoint("B", (), "two"), settings)
    assert can_initiate(first, Endpoint("nested", ("a", "A"), "one"), settings)


def test_legacy_and_invalid_settings() -> None:
    assert PeerReach.parse({}) == PeerReach("owner", "both")
    assert PeerReach.parse({"childPeerReach": "none"}) == PeerReach("none", "both")
    for field in ("childPeerReach", "crossTreeInitiator"):
        for value in (True, None, 0, [], "unknown"):
            with pytest.raises(ValueError):
                PeerReach.parse({field: value})


def _session(name: str, parent: str | None = None) -> Conversation:
    return Conversation(
        id=name,
        created_at=0,
        updated_at=0,
        root_conversation_id=parent or name,
        parent_conversation_id=parent,
    )


def test_live_project_and_broken_parent_chain() -> None:
    sender, receiver = _session("a", "A"), _session("b", "B")
    roots = {key: _session(key) for key in ("A", "B")}
    store = Mock()
    store.get_conversation.side_effect = roots.get

    def refused() -> bool:
        return (
            check_peer_reach(
                sender, receiver, store, PeerReach("project"), peers=None, now=10, lifetime=30
            ).refusal
            is not None
        )

    assert refused()
    roots["A"].project_id = roots["B"].project_id = "same"
    assert not refused()
    roots["B"].project_id = "new"
    assert refused()
    roots["B"].parent_conversation_id = receiver.id
    assert refused()
    del roots["B"]
    assert refused()


def test_only_confirmed_current_opposite_message_allows_a_reply() -> None:
    parent, child = _session("parent"), _session("child", "other")
    sessions = {s.id: s for s in (parent, child, _session("other"))}
    store, peers = Mock(), Mock()
    store.get_conversation.side_effect = sessions.get
    original = SessionPeerMessage(
        id="a" * 32,
        sender_session_id=parent.id,
        receiver_session_id=child.id,
        ref="topic",
        text="question",
        state="delivered",
        created_at=5,
        accepted_at=6,
        expires_at=25,
    )
    policy = PeerReach(cross_tree="parent")

    def decide(*, reach: PeerReach = policy, exact: bool = False, refuses: bool = False):
        return check_peer_reach(
            child,
            parent,
            store,
            reach,
            peers=peers,
            now=20,
            lifetime=20,
            correlation_id="topic",
            in_reply_to=original.id if exact else None,
            refuses_inbound=refuses,
            same_owner=lambda session: session.id != "foreign",
        )

    peers.find_origins.return_value = []
    assert decide().refusal == "outside_message_reach"
    peers.find_origins.return_value = [original]
    assert decide().origin_id == original.id
    assert decide(reach=PeerReach(cross_tree="none")).refusal
    peers.find_origins.return_value = [original, replace(original, id="b" * 32)]
    assert decide().refusal
    peers.get.return_value = original
    assert decide(exact=True).origin_id == original.id
    for invalid in (
        replace(original, state="pending"),
        replace(original, state="queued"),
        replace(original, state="failed"),
        replace(original, state="held"),
        replace(original, accepted_at=None),
        replace(original, reason="held_discussion:pending", accepted_at=None),
        replace(original, state="delivering"),
        replace(original, ref="other"),
        replace(original, receiver_session_id="other"),
        replace(original, expires_at=20),
        replace(original, in_reply_to="c" * 32),
    ):
        peers.get.return_value = invalid
        peers.find_origins.return_value = [invalid]
        assert decide(exact=True).refusal == "invalid_reply"
        assert decide(reach=PeerReach(), refuses=True).refusal == "receiver_refuses"

    old = _session("previous")
    sessions[old.id] = old
    parent.labels[SUCCEEDS_LABEL_KEY] = old.id
    old.labels[SUCCEEDED_BY_LABEL_KEY] = parent.id
    peers.get.return_value = replace(original, sender_session_id=old.id)
    store.get_succession.return_value = None
    assert decide(exact=True).refusal
    store.get_succession.return_value = SimpleNamespace(phase="done")
    assert decide(exact=True).origin_id == original.id
    assert decide(reach=PeerReach(cross_tree="none"), exact=True).refusal
    old.labels.clear()
    assert decide(exact=True).refusal
