"""Bulk retirement reads must match individual reads without a query per session."""

from unittest.mock import Mock

import pytest

from omnigent.db.db_models import SqlConversationLabel, workspace_scope
from omnigent.session_recovery import RECOVERY_LABEL_PREFIX, SessionRecovery
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements


@pytest.mark.parametrize("fixture", ["conversation_store", "split_db_conversation_store"])
def test_bulk_recovery_is_scoped_and_skips_incomplete_labels(
    request: pytest.FixtureRequest, fixture: str
) -> None:
    store: SqlAlchemyConversationStore = request.getfixturevalue(fixture)
    first, broken, last = [store.create_conversation().id for _ in range(3)]
    pending = SessionRecovery("a" * 32, "runner", 100)
    failed = SessionRecovery("b" * 32, "other", 200, phase="failed", attempts=3)
    assert store.replace_session_recovery(first, None, pending)
    assert store.replace_session_recovery(last, None, failed)
    with store._conv_session("seed_incomplete") as session:
        session.add(
            SqlConversationLabel(
                workspace_id=0,
                conversation_id=broken,
                key=RECOVERY_LABEL_PREFIX + "phase",
                value="legacy text",
                updated_at=100,
            )
        )
    ids = [last, broken, first, last]
    assert store.get_session_recovery(broken) is None
    assert store.get_session_recoveries(ids) == {first: pending, last: failed}
    with workspace_scope(42):
        assert store.get_session_recoveries(ids) == {}


def test_bulk_recovery_bounds_queries(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    store = conversation_store
    session_id = store.create_conversation().id
    intent = SessionRecovery("a" * 32, "old", 100)
    assert store.replace_session_recovery(session_id, None, intent)
    ids = [f"{i:032x}" for i in range(499)] + [session_id]
    with recorded_statements(db_uri, own_work_only=True) as statements:
        assert store.get_session_recoveries([]) == {}
        assert not statements
        assert store.get_session_recoveries(ids) == {session_id: intent}
    reads = [sql for sql in statements if "conversation_labels" in sql.lower()]
    assert 1 <= len(reads) <= 10


def test_bulk_recovery_honors_custom_reader(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = SessionRecovery("a" * 32, "custom", 100)
    read = Mock(side_effect=[None, intent])
    monkeypatch.setattr(conversation_store, "get_session_recovery", read)
    assert conversation_store.get_session_recoveries(["absent", "mapped"]) == {"mapped": intent}
