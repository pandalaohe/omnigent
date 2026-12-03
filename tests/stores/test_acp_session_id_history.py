"""An ACP harness's rotated session ids stay resolvable after the label moves on.

``omnigent.acp.session_id`` is overwritten on every ACP ``session/new`` (in-place
``/clear`` included), so the pre-clear id a tool recorded is gone once agy opens
a new thread. Keeping each observed id in a per-session history is what lets a
read-only lookup answer "which Omnigent session was this old ACP thread?".
"""

from __future__ import annotations

import pytest

from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.sdk_permission_modes import ACP_SESSION_ID_LABEL_KEY
from omnigent.stores.conversation_store import (
    _ACP_HISTORY_ID_MAX_LEN,
    _ACP_HISTORY_VALUE_MAX_LEN,
    ACP_SESSION_ID_HISTORY_LABEL_KEY,
    ACP_SESSION_ID_HISTORY_MAX_IDS,
    ACP_SESSION_ID_HISTORY_SEPARATOR,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)


def test_history_key_is_the_live_key_plus_a_suffix() -> None:
    """The history key is namespaced under the live one, so a label wipe takes both."""
    assert ACP_SESSION_ID_HISTORY_LABEL_KEY.startswith(f"{ACP_SESSION_ID_LABEL_KEY}.")


def test_recording_keeps_every_observed_id_in_order(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Two rotations leave both ids readable, oldest first."""
    conv = conversation_store.create_conversation()

    conversation_store.record_acp_session_id(conv.id, "vendor-thread-1")
    conversation_store.record_acp_session_id(conv.id, "vendor-thread-2")

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    history = fetched.labels[ACP_SESSION_ID_HISTORY_LABEL_KEY]
    assert history == "vendor-thread-1,vendor-thread-2"


def test_recording_the_same_id_twice_is_idempotent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A re-reported live thread must not duplicate in the history."""
    conv = conversation_store.create_conversation()

    conversation_store.record_acp_session_id(conv.id, "vendor-thread-1")
    conversation_store.record_acp_session_id(conv.id, "vendor-thread-1")

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert fetched.labels[ACP_SESSION_ID_HISTORY_LABEL_KEY] == "vendor-thread-1"


def test_a_full_history_of_real_dashed_uuids_still_fits_the_label_column(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The whole list shares one label column: real ids must never overflow it.

    A vendor UUID is 36 characters; sizing the entry bound against the short
    ids the other tests use is what would let a real session's history raise on
    write rather than degrade.
    """
    conv = conversation_store.create_conversation()
    # Shaped like a real dashes UUID but longer, so the bound is exercised too.
    ids = [f"68caaeac-1f2b-4c3d-9e8f-{index:012d}-v1" for index in range(10)]
    for acp_session_id in ids:
        conversation_store.record_acp_session_id(conv.id, acp_session_id)

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    history = fetched.labels[ACP_SESSION_ID_HISTORY_LABEL_KEY]
    kept = history.split(ACP_SESSION_ID_HISTORY_SEPARATOR)
    assert len(history) <= LABEL_VALUE_MAX_LEN
    assert len(kept) == ACP_SESSION_ID_HISTORY_MAX_IDS
    # The oldest reported id is gone; a lookup for it is a clean miss.
    assert conversation_store.find_conversation_by_acp_session_id(ids[0]) is None


def test_a_whitespace_only_id_is_not_an_id(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Nothing to record; the same answer as an empty id."""
    conv = conversation_store.create_conversation()
    conversation_store.record_acp_session_id(conv.id, "   ")

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert ACP_SESSION_ID_HISTORY_LABEL_KEY not in fetched.labels


def test_an_id_is_stored_verbatim_not_trimmed(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Trimming would make "thread " and "thread" the same id.

    A caller handing over the id its harness reported must get that session or
    nothing — never a session whose id merely trims to it.
    """
    conv = conversation_store.create_conversation()
    conversation_store.record_acp_session_id(conv.id, "vendor thread ")

    assert conversation_store.find_conversation_by_acp_session_id("vendor thread ") == conv.id
    assert conversation_store.find_conversation_by_acp_session_id("vendor thread") is None


def test_an_over_long_reported_id_is_neither_stored_nor_aliased(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """An id that cannot be stored exactly is not stored at all.

    Trimming it would make its prefix resolve to this session, i.e. hand a caller
    a different thread's session with no way to notice.
    """
    conv = conversation_store.create_conversation()
    over_long = "v" * (_ACP_HISTORY_ID_MAX_LEN + 1)
    conversation_store.record_acp_session_id(conv.id, over_long)

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert ACP_SESSION_ID_HISTORY_LABEL_KEY not in fetched.labels
    assert conversation_store.find_conversation_by_acp_session_id(over_long) is None
    # Its prefix must not resolve either: that would be the alias this avoids.
    assert conversation_store.find_conversation_by_acp_session_id(over_long[:39]) is None


def test_a_max_length_id_is_stored_exactly(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The bound is inclusive, and the stored entry round-trips unchanged."""
    conv = conversation_store.create_conversation()
    exact = "v" * _ACP_HISTORY_ID_MAX_LEN
    conversation_store.record_acp_session_id(conv.id, exact)

    assert conversation_store.find_conversation_by_acp_session_id(exact) == conv.id
    assert conversation_store.find_conversation_by_acp_session_id(exact[:-1]) is None


def test_an_id_containing_the_separator_round_trips(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A delimiter-bearing id is escaped, not split into two wrong ids."""
    conv = conversation_store.create_conversation()
    conversation_store.record_acp_session_id(conv.id, "thread,part-two")

    assert conversation_store.find_conversation_by_acp_session_id("thread,part-two") == conv.id
    assert conversation_store.find_conversation_by_acp_session_id("thread") is None
    assert conversation_store.find_conversation_by_acp_session_id("part-two") is None


def test_the_stored_value_never_exceeds_the_label_column(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The column is a hard ceiling; the history drops entries rather than fail.

    Long ids are the case that makes count and length budgets differ: an entry
    that fits alone still cannot share the column with a sibling, so whole
    entries go, oldest first.
    """
    conv = conversation_store.create_conversation()
    ids = [
        f"{index:02d}" + "x" * (_ACP_HISTORY_ID_MAX_LEN - 2)
        for index in range(ACP_SESSION_ID_HISTORY_MAX_IDS)
    ]
    for acp_session_id in ids:
        conversation_store.record_acp_session_id(conv.id, acp_session_id)

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    value = fetched.labels[ACP_SESSION_ID_HISTORY_LABEL_KEY]
    assert len(value) <= LABEL_VALUE_MAX_LEN
    assert len(value) <= _ACP_HISTORY_VALUE_MAX_LEN
    # The newest id survives whole; the oldest went whole.
    assert conversation_store.find_conversation_by_acp_session_id(ids[-1]) == conv.id
    assert conversation_store.find_conversation_by_acp_session_id(ids[0]) is None


def test_history_is_bounded_and_drops_the_oldest(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A long-lived session cannot grow one label without bound."""
    conv = conversation_store.create_conversation()
    for index in range(12):
        conversation_store.record_acp_session_id(conv.id, f"vendor-thread-{index}")

    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    ids = fetched.labels[ACP_SESSION_ID_HISTORY_LABEL_KEY].split(ACP_SESSION_ID_HISTORY_SEPARATOR)
    assert len(ids) == ACP_SESSION_ID_HISTORY_MAX_IDS
    assert ids[-1] == "vendor-thread-11"
    assert "vendor-thread-0" not in ids


def test_history_rejects_a_blank_id(conversation_store: SqlAlchemyConversationStore) -> None:
    """An empty report is a no-op, never an empty history slot."""
    conv = conversation_store.create_conversation()
    conversation_store.record_acp_session_id(conv.id, "   ")
    fetched = conversation_store.get_conversation(conv.id)
    assert fetched is not None
    assert ACP_SESSION_ID_HISTORY_LABEL_KEY not in fetched.labels


def test_finding_by_a_historical_acp_id(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The lookup entry point resolves a rotated-away id to the session."""
    conv = conversation_store.create_conversation()
    conversation_store.record_acp_session_id(conv.id, "vendor-thread-1")
    conversation_store.record_acp_session_id(conv.id, "vendor-thread-2")

    assert conversation_store.find_conversation_by_acp_session_id("vendor-thread-1") == conv.id
    assert conversation_store.find_conversation_by_acp_session_id("vendor-thread-2") == conv.id
    assert conversation_store.find_conversation_by_acp_session_id("vendor-thread-3") is None


def test_finding_by_the_live_acp_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The current thread lives in the live label, not yet in the history.

    Callers hand over whatever id they recorded, so one entry point must cover
    both places an ACP thread id lands.
    """
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {ACP_SESSION_ID_LABEL_KEY: "vendor-live"})

    assert conversation_store.find_conversation_by_acp_session_id("vendor-live") == conv.id


def test_a_id_in_one_sessions_live_label_and_anothers_history_is_ambiguous(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Both sources feed one answer, so ambiguity across them is still a miss."""
    first = conversation_store.create_conversation()
    second = conversation_store.create_conversation()
    conversation_store.set_labels(first.id, {ACP_SESSION_ID_LABEL_KEY: "vendor-shared"})
    conversation_store.record_acp_session_id(second.id, "vendor-shared")

    assert conversation_store.find_conversation_by_acp_session_id("vendor-shared") is None


def test_the_history_is_instance_scoped_so_a_fork_does_not_inherit_it() -> None:
    """A fork opens its own thread; a copied history id would resolve to two."""
    from omnigent.stores.conversation_store import _INSTANCE_SCOPED_LABEL_KEYS

    assert ACP_SESSION_ID_HISTORY_LABEL_KEY in _INSTANCE_SCOPED_LABEL_KEYS


def test_a_id_shared_by_two_sessions_is_refused(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """An ambiguous id must not silently resolve to whichever row sorted first."""
    first = conversation_store.create_conversation()
    second = conversation_store.create_conversation()
    conversation_store.record_acp_session_id(first.id, "vendor-shared")
    conversation_store.record_acp_session_id(second.id, "vendor-shared")

    assert conversation_store.find_conversation_by_acp_session_id("vendor-shared") is None


@pytest.mark.parametrize(
    ("hand_built", "found"),
    [
        ("", False),
        ("   ", False),
        ("vendor-thread-1,,vendor-thread-1", True),
        ("vendor-thread-1", True),
        ("vendor-thread-10", False),
    ],
)
def test_matching_tolerates_a_hand_written_or_duplicated_history(
    conversation_store: SqlAlchemyConversationStore, hand_built: str, found: bool
) -> None:
    """A hand-written history tokenizes cleanly, with no prefix false positive."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {ACP_SESSION_ID_HISTORY_LABEL_KEY: hand_built})

    assert conversation_store.find_conversation_by_acp_session_id("vendor-thread-1") == (
        conv.id if found else None
    )
