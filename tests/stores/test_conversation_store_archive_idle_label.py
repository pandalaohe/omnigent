"""Archive idle-deferral label is written atomically with the archive transition.

The label names the archive revision whose teardown waits for the session
tree to go idle. It must be committed in the same transaction as the
transition so recovery can never observe an archive without its deferral,
and a later transition (unarchive, or an archive without the flag) must
void it.
"""

from __future__ import annotations

from omnigent.stores.conversation_store import (
    ARCHIVE_DELETE_WORKTREE_LABEL_KEY,
    ARCHIVE_KEEP_WORKTREE_LABEL_KEY,
    ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY,
    ARCHIVE_WORKTREE_MODE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)


def test_archive_transition_writes_the_deferral_label_in_the_same_call(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``archive_stop_when_idle`` stamps the new revision atomically."""
    conv = conversation_store.create_conversation()

    archived = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        archive_stop_when_idle=True,
    )

    assert archived is not None
    assert archived.archive_revision == 1
    assert archived.labels[ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY] == "1"
    stored = conversation_store.get_conversation(conv.id)
    assert stored is not None
    assert stored.labels[ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY] == "1"


def test_unarchive_deletes_the_deferral_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The unarchive transition voids and removes the label."""
    conv = conversation_store.create_conversation()
    conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        archive_stop_when_idle=True,
    )

    unarchived = conversation_store.update_conversation(conv.id, archived=False)

    assert unarchived is not None
    assert unarchived.archive_revision == 2
    assert ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY not in unarchived.labels
    stored = conversation_store.get_conversation(conv.id)
    assert stored is not None
    assert ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY not in stored.labels


def test_archive_without_the_flag_removes_a_stale_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A plain re-archive drops a label left by an earlier revision."""
    conv = conversation_store.create_conversation()
    conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        archive_stop_when_idle=True,
    )
    conversation_store.update_conversation(conv.id, archived=False)
    conversation_store.set_labels(conv.id, {ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY: "1"})

    archived = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
    )

    assert archived is not None
    assert archived.archive_revision == 3
    assert ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY not in archived.labels


def test_same_value_archive_leaves_the_label_untouched(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """No transition means no label write, even with the flag set."""
    conv = conversation_store.create_conversation()
    conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        archive_stop_when_idle=True,
    )

    same_value = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        archive_stop_when_idle=False,
    )

    assert same_value is not None
    assert same_value.archive_revision == 1
    assert same_value.labels[ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY] == "1"


def test_flag_without_a_close_request_writes_no_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Without ``close_cli_on_archive`` there is no teardown to defer."""
    conv = conversation_store.create_conversation()

    archived = conversation_store.update_conversation(
        conv.id,
        archived=True,
        archive_stop_when_idle=True,
    )

    assert archived is not None
    assert archived.archive_close_requested_revision is None
    assert ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY not in archived.labels


def test_archive_transition_writes_the_worktree_delete_label_in_the_same_call(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """``delete_worktree`` stamps the new revision and close request atomically."""
    conv = conversation_store.create_conversation()

    archived = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        delete_worktree=True,
    )

    assert archived is not None
    assert archived.archive_revision == 1
    assert archived.archive_close_requested_revision == 1
    assert archived.labels[ARCHIVE_DELETE_WORKTREE_LABEL_KEY] == "1"
    stored = conversation_store.get_conversation(conv.id)
    assert stored is not None
    assert stored.labels[ARCHIVE_DELETE_WORKTREE_LABEL_KEY] == "1"


def test_unarchive_deletes_the_worktree_delete_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The unarchive transition voids and removes the delete intent."""
    conv = conversation_store.create_conversation()
    conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        delete_worktree=True,
    )

    unarchived = conversation_store.update_conversation(conv.id, archived=False)

    assert unarchived is not None
    assert unarchived.archive_revision == 2
    assert ARCHIVE_DELETE_WORKTREE_LABEL_KEY not in unarchived.labels
    stored = conversation_store.get_conversation(conv.id)
    assert stored is not None
    assert ARCHIVE_DELETE_WORKTREE_LABEL_KEY not in stored.labels


def test_archive_without_delete_removes_a_stale_worktree_delete_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A plain re-archive drops a delete intent left by an earlier revision."""
    conv = conversation_store.create_conversation()
    conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        delete_worktree=True,
    )
    conversation_store.update_conversation(conv.id, archived=False)
    conversation_store.set_labels(conv.id, {ARCHIVE_DELETE_WORKTREE_LABEL_KEY: "1"})

    archived = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
    )

    assert archived is not None
    assert archived.archive_revision == 3
    assert ARCHIVE_DELETE_WORKTREE_LABEL_KEY not in archived.labels


def test_delete_worktree_on_an_archived_session_reopens_the_close(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A delete-only request keeps the revision and re-arms the close."""
    conv = conversation_store.create_conversation()
    archived = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
    )
    assert archived is not None
    revision = archived.archive_revision
    assert (
        conversation_store.claim_archive_close(
            conv.id,
            revision,
            "worker",
            claimed_at=100,
            stale_before=0,
        )
        == "claimed"
    )
    assert conversation_store.complete_archive_close(conv.id, revision, "worker")

    re_requested = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        delete_worktree=True,
    )

    assert re_requested is not None
    assert re_requested.archive_revision == revision
    assert re_requested.archive_close_requested_revision == revision
    assert re_requested.archive_close_completed_revision is None
    assert re_requested.labels[ARCHIVE_DELETE_WORKTREE_LABEL_KEY] == str(revision)


def test_later_owner_delete_request_supersedes_previous_keep_for_same_revision(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()
    kept = conversation_store.update_conversation(
        conv.id,
        archived=True,
        keep_worktree=True,
    )
    assert kept is not None
    assert kept.labels[ARCHIVE_KEEP_WORKTREE_LABEL_KEY] == str(kept.archive_revision)

    retry = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        delete_worktree=True,
        worktree_archive_mode="yellow_too",
    )
    assert retry is not None
    assert retry.labels[ARCHIVE_KEEP_WORKTREE_LABEL_KEY] == str(retry.archive_revision)

    delete = conversation_store.update_conversation(
        conv.id,
        archived=True,
        close_cli_on_archive=True,
        delete_worktree=True,
        worktree_archive_mode="green_only",
        override_keep_worktree=True,
    )
    assert delete is not None
    assert ARCHIVE_KEEP_WORKTREE_LABEL_KEY not in delete.labels
    assert delete.labels[ARCHIVE_DELETE_WORKTREE_LABEL_KEY] == str(delete.archive_revision)
    assert delete.labels[ARCHIVE_WORKTREE_MODE_LABEL_KEY] == (
        f"{delete.archive_revision}:green_only"
    )


def test_archive_drops_wait_labels_on_the_root_and_cascade_targets(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A cascade archive drops every wait label on the root and its descendants
    in the same transaction, and unarchiving never revives them.

    A wait spec names a process/file the archived tree no longer runs, so a
    surviving spec would keep probing a dead session.
    """
    from omnigent.child_checkin import CHECKIN_LABEL_PREFIX
    from omnigent.session_wait import (
        WAIT_LABEL_PREFIX,
        WAIT_META_KEY,
        WAIT_SPEC_KEY,
        WAIT_STATE_KEY,
    )

    def waits() -> dict[str, str]:
        return {
            WAIT_SPEC_KEY: '{"kind":"process","pid":1}',
            f"{WAIT_SPEC_KEY}.0": "spec chunk",
            WAIT_META_KEY: '{"label":"waiting"}',
            WAIT_STATE_KEY: '{"status":"waiting"}',
            f"{CHECKIN_LABEL_PREFIX}followup.aaaaaaaa": "check me",
        }

    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(parent_conversation_id=root.id, title="child")
    conversation_store.set_labels(root.id, waits() | {"kept": "root"})
    conversation_store.set_labels(child.id, waits() | {"kept": "child"})

    archived = conversation_store.update_conversation(root.id, archived=True)

    assert archived is not None
    assert archived.archived is True
    for session_id, kept in ((root.id, "root"), (child.id, "child")):
        stored = conversation_store.get_conversation(session_id)
        assert stored is not None
        assert stored.archived is True
        assert not any(key.startswith(WAIT_LABEL_PREFIX) for key in stored.labels)
        # Only the wait family is dropped; the rest of the check-in state stays.
        assert stored.labels["kept"] == kept
        assert stored.labels[f"{CHECKIN_LABEL_PREFIX}followup.aaaaaaaa"] == "check me"

    conversation_store.update_conversation(root.id, archived=False)

    for session_id in (root.id, child.id):
        restored = conversation_store.get_conversation(session_id)
        assert restored is not None
        assert not any(key.startswith(WAIT_LABEL_PREFIX) for key in restored.labels)
