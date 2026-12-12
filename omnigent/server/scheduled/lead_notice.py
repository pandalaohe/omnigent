"""Queue completion notices with the run's terminal state."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from omnigent.db.utils import now_epoch
from omnigent.entities import SessionPeerMessage
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.user_preferences_store import read_collab_settings
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_PLACEMENT_LABEL_KEY,
)
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from omnigent.entities import ScheduledTaskRun
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
    from omnigent.stores.permission_store import PermissionStore


def queue_lead_notice(
    session: Session,
    run: ScheduledTaskRun,
    task_name: str,
    task_owner: str | None,
    *,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    preferences: SqlAlchemyUserPreferencesStore | None,
    peers: SqlAlchemyPeerMessageStore,
) -> None:
    """Insert one peer record for a finished scheduled child of an open lead."""
    if run.conversation_id is None:
        return
    child = conversations.get_conversation(run.conversation_id)
    if (
        child is None
        or child.parent_conversation_id is None
        or child.labels.get(SCHEDULED_TASK_PLACEMENT_LABEL_KEY) != "under_lead"
        or child.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY) != run.scheduled_task_id
        or child.labels.get(SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY) != run.id
    ):
        return
    lead = conversations.get_conversation(child.parent_conversation_id)
    if (
        lead is None
        or lead.parent_conversation_id is not None
        or lead.archived
        or is_session_closed(lead.labels, lead.title)
    ):
        return
    owner = task_owner or RESERVED_USER_LOCAL
    if permissions is not None:
        for conversation in (lead, child):
            grant = permissions.get_direct(owner, conversation.id)
            if grant is None or grant.level < LEVEL_OWNER:
                return
    settings = read_collab_settings(preferences, owner)
    if not settings.enabled:
        return

    peer_id = uuid5(NAMESPACE_URL, f"omnigent:scheduled-run-finished:{run.id}").hex
    status = f"{run.status}: {run.error_code}" if run.error_code else run.status
    name = " ".join(task_name.split())
    now = now_epoch()
    not_before = now + 60
    peers.enqueue_in_transaction(
        session,
        SessionPeerMessage(
            id=peer_id,
            ref=peer_id,
            sender_session_id=child.id,
            receiver_session_id=lead.id,
            text=f'[automation run finished] Automation "{name}" {status} in this child session. '
            "Read its result here.",
            state="pending",
            created_at=now,
            not_before=not_before,
            expires_at=not_before + settings.undelivered_ttl_s,
        ),
    )
