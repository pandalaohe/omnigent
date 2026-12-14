"""Persistence contracts used by scheduled children."""

from uuid import uuid4

import pytest

from omnigent.server.scheduled.lead_session import resolve_lead_session
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_PLACEMENT_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


@pytest.mark.parametrize("split", [False, True])
def test_lead_listing_does_not_limit_before_filtering(db_uri, tmp_path, split):
    conversation_db = f"sqlite:///{tmp_path / 'ap.db'}" if split else None
    store = SqlAlchemyConversationStore(db_uri, conversation_db)
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(uuid4().hex, "Ops", None)
    other_project = projects.create(uuid4().hex, "Elsewhere", None)
    preferred_host, other_host = uuid4().hex, uuid4().hex

    def parent(host_id, project_id, **labels):
        lead = store.create_conversation(
            project_id=project_id, host_id=host_id, workspace="/opt/work", labels=labels
        )
        child = store.create_conversation(parent_conversation_id=lead.id, kind="sub_agent")
        store.update_conversation(child.id, archived=True)
        return lead

    preferred = parent(preferred_host, project.id)
    other = parent(other_host, project.id)
    parent(preferred_host, other_project.id)
    parent(preferred_host, project.id, **{SCHEDULED_TASK_ORIGIN_LABEL_KEY: "task_1"})
    parent(preferred_host, project.id, **{"omnigent.side_chat": "1"})
    parent(preferred_host, project.id, **{"omnigent.closed": "true"})
    for _ in range(52):
        store.create_conversation(
            project_id=project.id, host_id=preferred_host, workspace="/opt/work"
        )
    for host, expected in ((preferred_host, preferred), (other_host, other)):
        lead = resolve_lead_session(
            store, None, owner="local", project_id=project.id, prefer_host=host
        )
        assert lead is not None and lead.id == expected.id

    scheduled = store.create_conversation(
        parent_conversation_id=preferred.id,
        kind="sub_agent",
        labels={SCHEDULED_TASK_PLACEMENT_LABEL_KEY: "under_lead"},
    )
    assert store.count_counted_children(preferred.id) == 0
    regular = store.create_conversation(parent_conversation_id=preferred.id, kind="sub_agent")
    assert store.count_counted_children(preferred.id) == 1
    store.update_conversation(regular.id, archived=True)
    assert store.count_counted_children(preferred.id) == 0
    assert not store.get_conversation(scheduled.id).archived


def test_lead_survives_repeated_handover_without_live_children(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Ops", None)
    first = store.create_conversation(project_id=project.id)
    child = store.create_conversation(parent_conversation_id=first.id, kind="sub_agent")
    store.update_conversation(child.id, archived=True)

    # One rotation leaves only archived children behind. The next has no child rows at all.
    successor = store.create_conversation(project_id=project.id)
    store.reassign_live_children(first.id, successor.id, uuid4().hex, allow_empty=True)
    final = store.create_conversation(project_id=project.id)
    store.reassign_live_children(successor.id, final.id, uuid4().hex, allow_empty=True)

    lead = resolve_lead_session(
        store, None, owner="local", project_id=project.id, prefer_host=None
    )
    assert lead is not None and lead.id == final.id
