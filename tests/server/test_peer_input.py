"""Exercise queue handoffs without launching a runner or reading a real user's settings."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.db.utils import now_epoch
from omnigent.entities import SessionPeerMessage
from omnigent.entities.conversation import PeerInputOrigin, StartupInputOptions
from omnigent.errors import OmnigentError
from omnigent.runtime import pending_inputs
from omnigent.sdk_peer_delivery import sdk_attempt_reason
from omnigent.server.peer_input import (
    bind_peer_input,
    confirmed_dispatch,
    defer_input,
    legacy_discussion_input,
    require_first_task_reach,
    require_input_reach,
    resume_input,
    settle_input,
)
from omnigent.server.peer_reach import visible_reply
from tests.server.test_peer_sweeper import _conv, _FakePeerStore


def _context() -> tuple[Any, Any]:
    sessions = {key: _conv(key) for key in ("source", "dest", "root")}
    sessions["source"].parent_conversation_id = "root"
    conversations = Mock()
    conversations.get_conversation.side_effect = sessions.get
    state = SimpleNamespace(feature_flags=Mock(), user_preferences_store=Mock())
    state.user_preferences_store.get.return_value = {"settings": {"session_collab": {}}}
    return conversations, state


def test_ordinary_and_first_task_recheck_stored_source() -> None:
    conversations, state = _context()
    for first in (True, False):
        origin = PeerInputOrigin(source_id="source", first_task=first)
        state.user_preferences_store.get.return_value = {"settings": {"session_collab": {}}}
        require_input_reach(origin, "dest", state, conversations, None, None)
        encoded = StartupInputOptions(peer_origin=origin.model_dump()).model_dump_json()
        replayed = StartupInputOptions.model_validate_json(encoded).restored_peer_origin()
        assert replayed == origin
        state.user_preferences_store.get.return_value = {
            "settings": {"session_collab": {"crossTreeInitiator": "parent"}}
        }
        with pytest.raises(OmnigentError, match="outside_message_reach"):
            require_input_reach(replayed, "dest", state, conversations, None, None)
        require_input_reach(replayed, "root", state, conversations, None, None)
        with pytest.raises(OmnigentError, match="outside_message_reach"):
            require_first_task_reach("source", "owner", state, conversations)
        require_first_task_reach("root", "owner", state, conversations)


@pytest.mark.parametrize(
    "outcome", [None, "queued", "buffered", "unconfirmed", "started", "steered"]
)
def test_only_runner_acceptance_can_confirm_a_synchronous_dispatch(outcome: str | None) -> None:
    response = {"forwarded": True, "delivery_outcome": outcome}
    assert confirmed_dispatch(response) == (outcome == "steered")
    for field in ("held", "denied", "pending_id", "startup_held", "native_receipt_pending"):
        assert not confirmed_dispatch({**response, field: True})
    assert not confirmed_dispatch({**response, "reason": "subtree_cancelled"})


def test_replay_checks_transport_before_ordinary_followup(monkeypatch: pytest.MonkeyPatch) -> None:
    conversations, state = _context()
    origin = PeerInputOrigin(source_id="source", orchestration_user="owner")
    monkeypatch.setattr(
        "omnigent.server.sharing_settings.peer_session_messaging_enabled", lambda _: False
    )
    with pytest.raises(OmnigentError, match="Messaging other sessions is disabled"):
        require_input_reach(origin, "dest", state, conversations, Mock(), None)
    origin.first_task = True
    state.feature_flags.enabled.return_value = False
    with pytest.raises(OmnigentError, match="orchestration is disabled"):
        require_input_reach(origin, "dest", state, conversations, Mock(), None)


def test_native_ordinary_origin_remains_server_owned_until_consumption() -> None:
    origin = PeerInputOrigin(source_id="source", orchestration_user="owner", first_task=True)
    pending = pending_inputs.record(
        "dest", [{"type": "input_text", "text": "hello"}], peer_origin=origin
    )
    try:
        assert pending_inputs.claim_runner_input("dest", pending, "claim")
        assert pending_inputs.peer_origin_for("dest", pending) == origin
        assert "peer_origin" not in pending_inputs.snapshot_for("dest")[0]
    finally:
        pending_inputs.resolve("dest", pending)
    assert pending_inputs.peer_origin_for("dest", pending) is None


def test_replay_moves_newly_held_input_back_to_receiver_review() -> None:
    conversations, state = _context()
    peers = _FakePeerStore()
    record = peers.create(
        SessionPeerMessage(
            id="a" * 32,
            sender_session_id="source",
            receiver_session_id="dest",
            text="question",
            ref="topic",
            state="delivering",
            expires_at=now_epoch() + 60,
        )
    )
    origin = bind_peer_input(peers, "dest", record.id)
    conversations.get_conversation("dest").labels["peer_inbound"] = "hold"
    with pytest.raises(OmnigentError, match="receiver_holds"):
        require_input_reach(origin, "dest", state, conversations, None, peers)
    settle_input(peers, "dest", origin, refusal="peer_input_refused")
    assert record.state == "held" and record.accepted_at is None


def test_discussion_then_startup_then_confirmed_reply() -> None:
    conversations, state = _context()
    peers = _FakePeerStore()
    now = now_epoch()
    question = peers.create(
        SessionPeerMessage(
            id="a" * 32,
            sender_session_id="dest",
            receiver_session_id="source",
            text="question",
            ref="topic",
            state="delivered",
            created_at=now - 2,
            accepted_at=now - 1,
            expires_at=now + 60,
        )
    )
    answer = peers.create(
        SessionPeerMessage(
            id="b" * 32,
            sender_session_id="source",
            receiver_session_id="dest",
            text="answer",
            ref="topic",
            state="delivering",
            created_at=now,
            expires_at=now + 60,
            in_reply_to=question.id,
        )
    )
    origin = bind_peer_input(peers, "dest", answer.id)
    for pending in ("c" * 32, "d" * 32):
        saved_origin = origin.model_copy()
        defer_input(peers, "dest", origin, pending)
        assert question.reply_peer_id is None
        data: dict[str, Any] = {}
        with pytest.raises(OmnigentError):
            resume_input(peers, "dest", origin, "e" * 32, data)
        resume_input(peers, "dest", origin, pending, data)
        resume_input(peers, "dest", saved_origin, pending, data)
        assert saved_origin == origin
        assert data["peer_message_id"] == answer.id
        require_input_reach(origin, "dest", state, conversations, None, peers)
    assert not visible_reply(
        question, conversations, None, state.user_preferences_store, peers, now
    )
    settle_input(peers, "dest", origin)
    assert question.reply_peer_id == answer.id
    assert (
        visible_reply(question, conversations, None, state.user_preferences_store, peers, now)
        == answer
    )
    state.user_preferences_store.get.return_value = {
        "settings": {"session_collab": {"crossTreeInitiator": "none"}}
    }
    assert not visible_reply(
        question, conversations, None, state.user_preferences_store, peers, now
    )


def test_legacy_discussion_drain_never_creates_a_receipt() -> None:
    peers = _FakePeerStore()
    record = peers.create(
        SessionPeerMessage(
            id="a" * 32,
            sender_session_id="source",
            receiver_session_id="dest",
            text="question",
            ref="topic",
            state="delivered",
            reason="held_discussion:old",
            expires_at=now_epoch() + 60,
        )
    )
    assert legacy_discussion_input(peers, "dest", record.id, "old")
    assert not legacy_discussion_input(peers, "dest", record.id, "new")
    assert not legacy_discussion_input(peers, "other", record.id, "old")
    assert record.accepted_at is None


def test_sdk_handoff_requires_a_real_receipt() -> None:
    peers = _FakePeerStore()
    record = peers.create(
        SessionPeerMessage(
            id="a" * 32,
            sender_session_id="source",
            receiver_session_id="dest",
            text="question",
            ref="topic",
            state="delivering",
            reason=sdk_attempt_reason("b" * 32, "wait"),
            expires_at=now_epoch() + 60,
        )
    )
    origin = bind_peer_input(peers, "dest", record.id)
    defer_input(peers, "dest", origin, "c" * 32)
    data: dict[str, Any] = {}
    resume_input(peers, "dest", origin, "c" * 32, data)
    assert data["peer_delivery"] == {"peer_id": record.id, "attempt_id": "b" * 32}
    settle_input(peers, "dest", origin)
    assert record.state == "delivering" and record.accepted_at is None
    settle_input(peers, "dest", origin, refusal="cancelled")
    assert record.state == "failed" and record.accepted_at is None
