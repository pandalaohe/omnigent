"""Codex RPC receipts must reach live and reconnecting clients before the mirror."""

from unittest.mock import Mock

import pytest

from omnigent.runtime import pending_inputs
from omnigent.server.routes._sessions.orchestration import _record_native_input_lifecycle


@pytest.mark.parametrize("case", ["accepted", "wrong_attempt", "interrupted", "claude"])
def test_only_matching_codex_acceptance_stops_sending_without_a_paste_claim(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish = Mock()
    monkeypatch.setattr("omnigent.runtime.session_stream.publish", publish)
    session = "conv_codex_receipt"
    pending_id = pending_inputs.record(
        session,
        [{"type": "input_text", "text": "first"}],
        native_harness="claude-native" if case == "claude" else "codex-native",
        stable_id="a" * 32,
    )
    try:
        attrs = pending_inputs.delivery_attributes_for(session, pending_id)
        pending_inputs.mark_delivery_stage(session, pending_id, "forward_accepted")
        _record_native_input_lifecycle(session, {"type": "response.completed", **attrs})
        publish.assert_not_called()
        assert "received" not in pending_inputs.snapshot_for(session)[0]
        if case == "wrong_attempt":
            attrs = {**attrs, "delivery_attempt_id": "b" * 32}
        if case == "interrupted":
            pending_inputs.mark_interrupted(session, [pending_id])
        _record_native_input_lifecycle(
            session, {"type": "response.completed", "input_received": True, **attrs}
        )
        if case != "accepted":
            publish.assert_not_called()
            assert pending_inputs.agent_received(session, pending_id) is None
            return
        publish.assert_called_once()
        event = publish.call_args.args[1]
        assert event["type"] == "session.input.sending"
        assert event["pending_id"] == pending_id and event["stable_id"] == "a" * 32
        assert event.get("received") is True
        [pending] = pending_inputs.snapshot_for(session)
        assert pending["received"] is True
        assert pending["pending_id"] == pending_id
        # Acceptance changes the bubble, but the transcript still owns settlement.
        assert pending_inputs.resolve_matching_text(session, "first").matched is not None
        assert pending_inputs.snapshot_for(session) == []
    finally:
        pending_inputs.resolve(session, pending_id)
