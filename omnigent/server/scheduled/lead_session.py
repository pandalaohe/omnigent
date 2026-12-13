"""Resolve an owner-only automation's parent at fire time."""

from omnigent.entities import Conversation
from omnigent.errors import StaleCursorError
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.session_lifecycle import is_session_closed


def lead_is_eligible(
    lead: Conversation,
    permission_store: PermissionStore | None,
    *,
    owner: str,
    project_id: str,
) -> bool:
    if (
        lead.project_id != project_id
        or lead.parent_conversation_id is not None
        or lead.archived
        or is_session_closed(lead.labels, lead.title)
        or lead.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
        or SIDE_CHAT_SOURCE_LABEL_KEY in lead.labels
        or SCHEDULED_TASK_ORIGIN_LABEL_KEY in lead.labels
        or SUCCEEDED_BY_LABEL_KEY in lead.labels
    ):
        return False
    if permission_store is None:
        return True
    # Children inherit the parent's audience. A shared lead would expose this run
    # to people who would have no grant on an equivalent top-level run.
    grants, more = permission_store.list_direct_for_session(lead.id, limit=2)
    return (
        more is None
        and len(grants) == 1
        and grants[0].user_id == owner
        and grants[0].level >= LEVEL_OWNER
    )


def resolve_lead_session(
    store: ConversationStore,
    permission_store: PermissionStore | None,
    *,
    owner: str,
    project_id: str,
    prefer_host: str | None,
) -> Conversation | None:
    """Find the newest eligible lead, checking the run's host first."""
    host_filters = (prefer_host, None) if prefer_host is not None else (None,)
    for host_id in host_filters:
        after = None
        while True:
            try:
                page = store.list_conversations(
                    limit=50,
                    after=after,
                    project_id=project_id,
                    has_child_history=True,
                    owned_by=owner if permission_store is not None else None,
                    host_id=host_id,
                    sort_by="updated_at",
                )
            except StaleCursorError:
                return None
            for lead in page.data:
                if lead_is_eligible(lead, permission_store, owner=owner, project_id=project_id):
                    return lead
            if not page.has_more:
                break
            after = page.last_id
    return None
