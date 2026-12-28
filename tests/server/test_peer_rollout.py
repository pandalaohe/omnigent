"""Readiness inventory remains conservative across all durable queues."""

from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from omnigent.server.peer_rollout import legacy_queues_empty


def _engine(*rows: object) -> tuple[MagicMock, MagicMock]:
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    connection.execute.side_effect = [MagicMock(first=MagicMock(return_value=row)) for row in rows]
    return engine, connection


def test_empty_inventory_checks_all_queue_types_across_workspaces() -> None:
    conversation, conv_connection = _engine(None, None)
    discussion, disc_connection = _engine(None)
    assert legacy_queues_empty(conversation, discussion)
    startup, holds = (str(call.args[0]) for call in conv_connection.execute.call_args_list)
    held = str(disc_connection.execute.call_args.args[0])
    assert "conversation_items" in startup and "response_id" in startup
    assert "conversation_labels" in holds and "value" in holds
    assert "discussion_held_inputs" in held and "replay_state" in held
    assert all("LIMIT" in query.upper() for query in (startup, holds, held))
    assert all("workspace_id =" not in query for query in (startup, holds, held))


@pytest.mark.parametrize("queue", ["startup", "hold", "discussion"])
def test_any_unresolved_work_blocks_activation(queue: str) -> None:
    conversation, _ = _engine(
        ("pending",) if queue == "startup" else None,
        ("held",) if queue == "hold" else None,
    )
    discussion, _ = _engine(("held",) if queue == "discussion" else None)
    assert not legacy_queues_empty(conversation, discussion)


def test_missing_or_failed_inventory_is_not_ready() -> None:
    assert not legacy_queues_empty(None, None)
    conversation = MagicMock()
    conversation.connect.side_effect = SQLAlchemyError("unavailable")
    assert not legacy_queues_empty(conversation, MagicMock())
