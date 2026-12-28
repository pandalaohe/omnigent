"""One-time conservative inventory for peer-reach activation."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import or_, select

from omnigent.db.db_models import SqlConversationItem, SqlConversationLabel
from omnigent.db.discussion_models import SqlDiscussionHeldInput
from omnigent.db.enum_codecs import ITEM_STATUS
from omnigent.server.discussions.types import HeldReplayState
from omnigent.server.host_load_queue import LABEL
from omnigent.server.session_choice import SLOT_LABEL
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

logger = logging.getLogger(__name__)


def legacy_queues_empty(conversation_engine: Any, discussion_engine: Any) -> bool:
    """Probe all workspaces once; errors or missing engines never establish readiness.

    The result is deliberately conservative: any unresolved startup input,
    host/slot hold or discussion replay blocks the entire deployment. This is
    not a marker-based classification and does not inspect message contents.
    Each query returns at most one row; absence may require a table scan.
    """
    if conversation_engine is None or discussion_engine is None:
        return False
    startup = (
        select(SqlConversationItem.id)
        .where(
            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
            SqlConversationItem.status != ITEM_STATUS["completed"],
        )
        .limit(1)
    )
    holds = (
        select(SqlConversationLabel.conversation_id)
        .where(
            SqlConversationLabel.key.in_((LABEL, SLOT_LABEL)),
            or_(
                SqlConversationLabel.value.startswith("queued@"),
                SqlConversationLabel.value.startswith("releasing@"),
            ),
        )
        .limit(1)
    )
    discussions = (
        select(SqlDiscussionHeldInput.session_id)
        .where(
            SqlDiscussionHeldInput.replay_state.in_(
                tuple(
                    int(state)
                    for state in (
                        HeldReplayState.HELD,
                        HeldReplayState.DISPATCHING,
                        HeldReplayState.UNCERTAIN,
                    )
                )
            )
        )
        .limit(1)
    )
    try:
        with conversation_engine.connect() as connection:
            if connection.execute(startup).first() is not None:
                return False
            if connection.execute(holds).first() is not None:
                return False
        with discussion_engine.connect() as connection:
            return connection.execute(discussions).first() is None
    except Exception:
        logger.warning("Peer reach rollout inventory unavailable", exc_info=True)
        return False
