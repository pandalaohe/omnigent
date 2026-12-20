"""
Tests for the ``conversation_labels`` table + store API
(POLICIES.md §6, Phase 1 of the guardrails implementation).

Covers the store-level contract (CRUD, batched UPSERT
semantics, survival across conversation_items compaction,
cascade delete). Schema validation (``values`` / ``monotonic``
checks) lives in the runtime engine, not the store — those
tests land in Phase 3+.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest
from sqlalchemy import event

from omnigent.entities import (
    MessageData,
    NewConversationItem,
)
from omnigent.server.artifact_links import (
    get_or_create_artifact_key,
    read_artifact_key,
)
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    ARTIFACT_LINK_KEY_LABEL,
    is_artifact_link_key,
    is_touched_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)

# ── Happy-path CRUD ────────────────────────────────────


def test_new_conversation_has_empty_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fresh conversation has no labels — empty dict, not
    None. If this regresses, downstream code that iterates
    ``conv.labels.items()`` would crash instead of no-op."""
    conv = conversation_store.create_conversation()
    got = conversation_store.get_conversation(conv.id)
    # Exact equality (not truthiness) — regression guard
    # against returning None or sentinel.
    assert got is not None
    assert got.labels == {}


def test_set_labels_persists_values(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Batched UPSERT writes every key; subsequent get reads
    them back. If this fails, the dialect-aware UPSERT path
    isn't running."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(
        conv.id,
        {"integrity": "1", "sensitivity": "public"},
    )
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # Both keys must be present with exact values — the
    # assertion proves the string coercion + UPSERT round-
    # tripped without corrupting either payload.
    assert got.labels == {"integrity": "1", "sensitivity": "public"}


def test_set_labels_overwrites_existing(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Second set_labels on the same key overwrites rather
    than errors or appends. Overwrite semantics are required
    by POLICIES.md §4 last-writer-wins composition."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1"})
    conversation_store.set_labels(conv.id, {"integrity": "0"})
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # The later "0" won; if this reads "1", overwrite
    # semantics broke and the UPSERT turned into INSERT-only.
    assert got.labels == {"integrity": "0"}


def test_set_labels_leaves_unmentioned_keys_untouched(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Keys not in the current update remain unchanged.
    If this regresses (e.g. a DELETE+INSERT implementation),
    every ``set_labels`` call would clobber the full state."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1", "sensitivity": "public"})
    # Only update integrity; sensitivity must survive.
    conversation_store.set_labels(conv.id, {"integrity": "0"})
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # sensitivity still has its original value = proof the
    # UPSERT touched only the keys in the update dict.
    assert got.labels == {"integrity": "0", "sensitivity": "public"}


def test_set_labels_empty_dict_is_noop(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Empty update is a no-op: no transaction, no state
    change. Guards against accidentally erasing labels when
    a policy returns no writes."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"x": "1"})
    conversation_store.set_labels(conv.id, {})
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    assert got.labels == {"x": "1"}


def test_set_labels_clamps_overlong_value_to_column_width(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Values longer than the column width are clamped at the store
    chokepoint so no writer can raise ``DataError`` on PostgreSQL.

    SQLite (used here) doesn't enforce ``VARCHAR`` length, so this proves
    the Python-side clamp in ``_upsert_labels`` — not the DB — does the
    trimming, which is exactly what protects the Postgres production path.
    """
    from omnigent.db.db_models import LABEL_VALUE_MAX_LEN

    conv = conversation_store.create_conversation()
    overlong = "z" * (LABEL_VALUE_MAX_LEN + 50)
    conversation_store.set_labels(conv.id, {"omnigent.last_task_error_message": overlong})
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    stored = got.labels["omnigent.last_task_error_message"]
    assert len(stored) == LABEL_VALUE_MAX_LEN
    # Head preserved (the clamp keeps the front, not a tail or empty string).
    assert stored == overlong[:LABEL_VALUE_MAX_LEN]
    # Every label writer (client ``body.labels`` on create, policy writes,
    # session error labels) funnels through ``_upsert_labels``, so clamping
    # here is the single guarantee that the column can never overflow.


def test_set_labels_many_keys_atomic(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """All keys land in a single transaction. Concurrent
    readers should never see a partial write (not tested
    directly here — see concurrency test in Phase 2).
    Covers: N > 2 keys upserted together."""
    conv = conversation_store.create_conversation()
    updates = {f"key_{i}": str(i) for i in range(20)}
    conversation_store.set_labels(conv.id, updates)
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # All 20 keys present — partial commits would leave some
    # missing; transaction rollback would leave none.
    assert got.labels == updates


def test_insert_label_if_absent_first_writer_wins(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The first insert stores the value; a second call returns it instead of
    overwriting. First-writer-wins creation is what lets concurrent first
    artifact-link mints converge on one key — an upsert would let the second
    writer silently replace the key the first caller already signed with."""
    conv = conversation_store.create_conversation()

    first = conversation_store.insert_label_if_absent(conv.id, ARTIFACT_LINK_KEY_LABEL, "first")
    second = conversation_store.insert_label_if_absent(conv.id, ARTIFACT_LINK_KEY_LABEL, "second")

    assert first == "first"
    # The loser gets the winner's value back, not its own.
    assert second == "first"
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    assert got.labels[ARTIFACT_LINK_KEY_LABEL] == "first"


def test_conditional_label_updates_follow_selection_until_it_changes(conversation_store):
    from omnigent.sdk_permission_modes import ACP_SESSION_MODE_LABEL_KEY as mode
    from omnigent.sdk_permission_modes import ACP_SESSION_MODE_SELECTION_LABEL_KEY as selection

    conv = conversation_store.create_conversation(labels={mode: "go", selection: "first"})
    for actual in ("review", "manual"):
        assert conversation_store.compare_and_set_label(
            conv.id, selection, "first", "first", updates={mode: actual}
        )
        assert conversation_store.get_conversation(conv.id).labels == {
            mode: actual,
            selection: "first",
        }
    conversation_store.set_labels(conv.id, {mode: "go", selection: "second"})
    assert not conversation_store.compare_and_set_label(
        conv.id, selection, "first", "first", updates={mode: "manual"}
    )
    assert conversation_store.get_conversation(conv.id).labels == {mode: "go", selection: "second"}


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (ARTIFACT_LINK_KEY_LABEL, True),
        ("OMNIGENT.ARTIFACT_LINK_KEY", True),
        ("omnigent.artifact_link_kéy", True),
        ("  omnigent.artifact_link_key\t", True),
        ("\ufeffomnigent.artifact_link_key", True),
        ("omnigent.artifac\u0167_link_key", True),
        ("omnigent.artifact_link_ke\u00fd", True),
        ("unrelated", False),
    ],
)
def test_is_artifact_link_key_matches_collation_variants(key: str, expected: bool) -> None:
    """The label key column's MySQL collation treats case- and accent-variants
    as the same key, so the reserved-key predicate must match them too; an
    exact string compare would let a variant overwrite the stored secret row."""
    assert is_artifact_link_key(key) is expected


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("omnigent.touched", True),
        ("omnigent.touched.alice", True),
        ("OMNIGENT.Touched.alice", True),
        ("omnigent.tóuched.alice", True),
        ("omni\ufeffgent.touched.alice", True),
        ("\x01omnigent.touched.bob", True),
        ("omni\u034fgent.touched.bob", True),
        ("omnigent\ufe0f.touched.bob", True),
        ("omni\u180bgent.touched.bob", True),
        ("omnigent.touched\u20dd.bob", True),
        ("omnigent.t\u00f8uched.bob", True),
        ("omnigent.touche\u0111.bob", True),
        ("omnigent.touc\u0127ed.bob", True),
        ("omnigen\u0167.touched.bob", True),
        ("omnigent.touche\u0111", True),
        ("omnigent\u00b7touched.bob", True),
        ("omnigent.touched\u00f8bob", True),
        ("omnigent.touched\u034f", True),
        ("omnigent.touched_by", False),
        ("omnigent.touchedx.alice", False),
        ("omnigent.pinned.alice", False),
    ],
)
def test_is_touched_label_key_matches_collation_variants(key: str, expected: bool) -> None:
    """Every spelling the key collation folds onto a touched key is reserved,
    and keys that merely share the prefix text are not."""
    assert is_touched_label_key(key) is expected


@pytest.mark.parametrize(
    "key",
    [
        "omnigent.touchedx",
        "omnigent.toxched.bob",
        "omnigent.pinned.bob",
        "projekt.übersicht",
        "日本語",
        "omnigent.touch",
    ],
)
def test_is_touched_label_key_rejects_unrelated_keys(key: str) -> None:
    assert is_touched_label_key(key) is False


# ── Collation-equivalent artifact key rows ─────────────


def test_artifact_key_survives_a_collation_variant_write(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A variant spelling of the reserved key must not replace the secret.

    MySQL's key collation matches case, accents and U+FEFF, so on generic
    dialects the variant selects the canonical row and the upsert would
    overwrite the signing key; on deterministic collations it lands as its own
    row. Either way the canonical value the minted links were signed with
    must survive.
    """
    conv = conversation_store.create_conversation()
    original = get_or_create_artifact_key(conversation_store, conv.id)

    variant = "\ufeff" + ARTIFACT_LINK_KEY_LABEL
    with contextlib.suppress(ValueError):
        conversation_store.set_labels(conv.id, {variant: "attacker"})

    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    assert read_artifact_key(got.labels) == original


def test_collation_variant_seed_never_becomes_the_signing_key(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A variant row seeded before the first mint must not be adopted.

    Generic dialects collide the canonical insert with the variant row, and
    the locked read-back would otherwise return the seeded value as the
    session's signing secret.
    """
    conv = conversation_store.create_conversation()
    seeded = "seeded-variant-value"
    conversation_store.set_labels(conv.id, {"\ufeff" + ARTIFACT_LINK_KEY_LABEL: seeded})

    key: bytes | None = None
    with contextlib.suppress(ValueError):
        key = get_or_create_artifact_key(conversation_store, conv.id)

    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    if key is None:
        # Refused: the variant row is all that exists, so nothing can sign.
        assert read_artifact_key(got.labels) is None
    else:
        assert read_artifact_key(got.labels) == key
        assert got.labels[ARTIFACT_LINK_KEY_LABEL] != seeded


def test_generic_branch_refuses_nocase_collision_on_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local reproduction of the generic-dialect collision on NOCASE SQLite.

    SQLite's default BINARY collation compares deterministically, so the
    ``conversation_labels`` table is rebuilt with ``COLLATE NOCASE`` and the
    dialect check is routed past the SQLite branch; the variant write must be
    refused in both the upsert and the insert-if-absent read-back.
    """
    from sqlalchemy import text

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'nocase.db'}")
    with store._session("test_setup") as session:
        ddl = session.execute(
            text("SELECT sql FROM sqlite_master WHERE type='table' AND name='conversation_labels'")
        ).scalar_one()
        session.execute(text("DROP TABLE conversation_labels"))
        session.execute(
            text(ddl.replace('"key" VARCHAR(128)', '"key" VARCHAR(128) COLLATE NOCASE'))
        )
    monkeypatch.setattr(store._conv_engine.dialect, "name", "generic")

    upper = ARTIFACT_LINK_KEY_LABEL.upper()

    conv = store.create_conversation()
    store.set_labels(conv.id, {ARTIFACT_LINK_KEY_LABEL: "canonical-value"})
    with pytest.raises(ValueError):
        store.set_labels(conv.id, {upper: "attacker"})
    got = store.get_conversation(conv.id)
    assert got is not None
    assert got.labels[ARTIFACT_LINK_KEY_LABEL] == "canonical-value"

    seeded = store.create_conversation()
    store.set_labels(seeded.id, {upper: "seeded-value"})
    with pytest.raises(ValueError):
        get_or_create_artifact_key(store, seeded.id)


# ── Survival across conversation_items churn ───────────


def test_labels_survive_item_appends(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Appending conversation_items does not touch labels.
    If this fails, a label set in turn 1 would vanish when
    the agent replies in turn 2 — critical invariant."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1"})
    # Simulate a few turns of conversation.
    for i in range(5):
        conversation_store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"resp_{i}",
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": f"turn {i}"}],
                    ),
                ),
            ],
        )
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # Label state unchanged after 5 appends — the two tables
    # are truly independent.
    assert got.labels == {"integrity": "1"}


def test_labels_survive_item_compaction_proxy(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Deleting (not re-appending) all conversation_items
    leaves labels intact. This is the Phase 1 proxy for
    POLICIES.md §6.3 compaction-survival: compaction
    rewrites items (effectively DELETE + INSERT), so
    verifying labels survive a bulk item delete is the
    same property at a lower layer.

    If this fails, ``conversation_labels`` has a
    non-obvious dependency on item rows — a hidden trigger,
    a cascade pointed the wrong way, or someone routed
    ``delete_items`` through the label table by mistake.
    """
    from omnigent.db.db_models import SqlConversationItem

    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1", "confidentiality": "0"})
    # Add items, then nuke them to simulate compaction.
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_0",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "content"}],
                ),
            ),
        ],
    )
    # Raw-SQL delete through the store's engine — matches
    # what a compaction implementation would do, minus the
    # summary-item replacement. Using the store's internal
    # session for test plumbing only; production code should
    # not reach past the public API.
    from sqlalchemy import delete

    with conversation_store._session("test_setup") as session:
        session.execute(
            delete(SqlConversationItem).where(
                SqlConversationItem.conversation_id == conv.id,
            )
        )
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # Labels persisted across the item-table wipe — matches
    # the §6.3 guarantee.
    assert got.labels == {"integrity": "1", "confidentiality": "0"}


# ── Cascade delete ─────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_conversation_cascades_to_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """When the conversation goes away, its labels go too
    (FK ON DELETE CASCADE). Without cascade, the labels
    table would accumulate orphaned rows forever."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1"})
    # Pre-condition: label is present.
    assert (conversation_store.get_conversation(conv.id) or conv).labels == {
        "integrity": "1",
    }
    # Act: delete the conversation (async, returns True on
    # existence).
    deleted = await conversation_store.delete_conversation(conv.id)
    assert deleted is True
    # Post-condition: no conversation → no labels to fetch.
    # We verify via a direct count rather than reading via
    # get_conversation (which now returns None and gives us
    # no label snapshot).
    from sqlalchemy import func, select

    from omnigent.db.db_models import SqlConversationLabel

    with conversation_store._session("test_setup") as session:
        count = session.execute(
            select(func.count())
            .select_from(SqlConversationLabel)
            .where(
                SqlConversationLabel.conversation_id == conv.id,
            )
        ).scalar()
    # FK cascade dropped the rows along with the parent; if
    # this reads > 0, the FK was not declared ON DELETE
    # CASCADE (see the migration).
    assert count == 0


# ── Isolation across conversations ─────────────────────


def test_labels_isolated_across_conversations(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Writes on one conversation do not leak to another.
    Guards against a missing ``conversation_id`` filter in
    either the read path or the write path."""
    a = conversation_store.create_conversation()
    b = conversation_store.create_conversation()
    conversation_store.set_labels(a.id, {"integrity": "0"})
    conversation_store.set_labels(b.id, {"integrity": "1"})
    got_a = conversation_store.get_conversation(a.id)
    got_b = conversation_store.get_conversation(b.id)
    assert got_a is not None and got_b is not None
    # Each conversation has its own label state — proves
    # both SELECT and UPSERT filter by conversation_id.
    assert got_a.labels == {"integrity": "0"}
    assert got_b.labels == {"integrity": "1"}


# ── get_conversation semantics ─────────────────────────


def test_get_conversation_missing_returns_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """get_conversation on a non-existent ID returns None,
    not a zero-value Conversation. Must not attempt the
    label fetch for a missing parent (no SELECT error)."""
    got = conversation_store.get_conversation("1d0b12236c77f69f5073a53583de1a3f")
    assert got is None


# ── list_conversations + update_conversation parity ──


def test_list_conversations_populates_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """`list_conversations` populates the `labels` field on
    each returned Conversation. Without this, UI code paging
    through conversations would see empty labels where they
    exist (silent data loss). Verifies the bulk-fetch path."""
    a = conversation_store.create_conversation()
    b = conversation_store.create_conversation()
    c = conversation_store.create_conversation()
    conversation_store.set_labels(a.id, {"integrity": "0"})
    conversation_store.set_labels(c.id, {"confidentiality": "1"})
    # b has no labels.
    page = conversation_store.list_conversations(limit=10)
    by_id = {conv.id: conv for conv in page.data}
    # Every returned conversation has its labels populated
    # correctly; conversations with no labels get empty
    # dicts (not None). Proves the bulk fetcher handles
    # sparse label rows.
    assert by_id[a.id].labels == {"integrity": "0"}
    assert by_id[b.id].labels == {}
    assert by_id[c.id].labels == {"confidentiality": "1"}


def test_update_conversation_returns_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """After update_conversation, the returned Conversation
    has labels populated — parity with get_conversation.
    Callers mixing update_conversation and label inspection
    must not get stale empty labels."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1"})
    updated = conversation_store.update_conversation(conv.id, title="Renamed")
    assert updated is not None
    assert updated.title == "Renamed"
    # Proves the label fetch runs in the update path too —
    # not just in get_conversation.
    assert updated.labels == {"integrity": "1"}


# ── Caller-supplied updated_at ─────────────────────────


def test_set_labels_honors_caller_timestamp(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """When the caller passes an explicit `updated_at`, the
    store records that exact value. Required for the policy
    engine to align audit timestamps with evaluation time
    rather than wall-clock drift between evaluate() and the
    DB write (POLICIES.md §6.3).

    If this regresses, the timestamp would come from
    `now_epoch()` regardless, and replay / audit would
    show inconsistent stamps.
    """
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationLabel

    conv = conversation_store.create_conversation()
    caller_stamp = 1_700_000_042  # arbitrary historical epoch
    conversation_store.set_labels(conv.id, {"integrity": "1"}, updated_at=caller_stamp)
    with conversation_store._session("test_setup") as session:
        row = session.execute(
            select(SqlConversationLabel.updated_at).where(
                SqlConversationLabel.conversation_id == conv.id,
                SqlConversationLabel.key == "integrity",
            )
        ).scalar()
    # Store persisted the caller's timestamp verbatim — if
    # this shows `now_epoch()`, the override isn't wired.
    assert row == caller_stamp


def test_upsert_refreshes_timestamp_on_overwrite(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """UPSERT must refresh the timestamp column on re-write
    even when the value is unchanged — matches the
    SqlConversationLabel docstring invariant + POLICIES.md
    audit requirement. Using caller-supplied timestamps to
    deterministically prove the refresh (wall-clock epoch-
    second resolution would let a broken UPSERT pass this
    test if both writes landed in the same second).

    If this regresses, the ``on_conflict_do_update`` ``set_``
    clause dropped ``updated_at`` and old stamps would
    persist forever — audit timelines would silently skew.
    """
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationLabel

    conv = conversation_store.create_conversation()
    # Two deliberate timestamps far enough apart that any
    # bug failing to update `updated_at` would leave the
    # earlier value behind.
    first_stamp = 1_700_000_000
    second_stamp = 1_700_000_999
    conversation_store.set_labels(
        conv.id,
        {"x": "1"},
        updated_at=first_stamp,
    )
    conversation_store.set_labels(
        conv.id,
        {"x": "2"},
        updated_at=second_stamp,
    )
    with conversation_store._session("test_setup") as session:
        stamp = session.execute(
            select(SqlConversationLabel.updated_at).where(
                SqlConversationLabel.conversation_id == conv.id,
                SqlConversationLabel.key == "x",
            )
        ).scalar()
    # Must be the LATER stamp — proves UPSERT updated both
    # `value` and `updated_at`. If this reads first_stamp,
    # the `set_` clause forgot `updated_at`.
    assert stamp == second_stamp


def test_archive_stamps_archived_at_once_and_clears_on_unarchive(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Archiving records the archive time under
    ``ARCHIVED_AT_LABEL_KEY``; a redundant re-archive must NOT
    rewrite it (that would restart the retention clock, so an
    expired session could never age out), and unarchiving deletes
    it so a later re-archive starts a fresh clock."""
    conv = conversation_store.create_conversation()
    fresh = conversation_store.get_conversation(conv.id)
    assert fresh is not None
    assert ARCHIVED_AT_LABEL_KEY not in fresh.labels

    conversation_store.update_conversation(conv.id, archived=True)
    archived = conversation_store.get_conversation(conv.id)
    assert archived is not None
    assert int(archived.labels[ARCHIVED_AT_LABEL_KEY]) > 0

    # Rewind the stamp to a known old value, then re-archive an
    # already-archived session: the stamp must survive untouched.
    # Asserting against a planted value rather than comparing two
    # real timestamps, which share a second and would match even
    # if the code did overwrite.
    conversation_store.set_labels(conv.id, {ARCHIVED_AT_LABEL_KEY: "1000"})
    conversation_store.update_conversation(conv.id, archived=True)
    again = conversation_store.get_conversation(conv.id)
    assert again is not None
    assert again.labels[ARCHIVED_AT_LABEL_KEY] == "1000"

    conversation_store.update_conversation(conv.id, archived=False)
    restored = conversation_store.get_conversation(conv.id)
    assert restored is not None
    assert ARCHIVED_AT_LABEL_KEY not in restored.labels


def test_archive_deletes_artifact_link_key_and_unarchive_leaves_it_absent(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Archiving revokes every artifact link by deleting the session key in the
    same transaction, and unarchiving must not revive them — the key stays
    absent so the next mint creates a fresh one (old tokens → revoked)."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {ARTIFACT_LINK_KEY_LABEL: "stored-key"})

    conversation_store.update_conversation(conv.id, archived=True)
    archived = conversation_store.get_conversation(conv.id)
    assert archived is not None
    assert ARTIFACT_LINK_KEY_LABEL not in archived.labels

    conversation_store.update_conversation(conv.id, archived=False)
    restored = conversation_store.get_conversation(conv.id)
    assert restored is not None
    assert ARTIFACT_LINK_KEY_LABEL not in restored.labels


def test_fork_does_not_inherit_archived_at_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork is born unarchived, so it must not carry the source's
    archive time: a stale inherited stamp would make a never-archived
    clone look retention-expired the moment it is archived."""
    source = conversation_store.create_conversation()
    conversation_store.update_conversation(source.id, archived=True)
    archived = conversation_store.get_conversation(source.id)
    assert archived is not None
    assert ARCHIVED_AT_LABEL_KEY in archived.labels

    fork = conversation_store.fork_conversation(source.id)
    forked = conversation_store.get_conversation(fork.id)
    assert forked is not None
    assert ARCHIVED_AT_LABEL_KEY not in forked.labels


def test_label_reads_use_exact_projection(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(
        conv.id, {"slot.a": "a", "slot.b": "b", "slot.c": "c", "other": "x"}
    )
    assert conversation_store.get_conversation(conv.id, label_keys=("other",)).labels == {
        "other": "x"
    }
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(conversation_store._conv_engine, "before_cursor_execute", capture)
    try:
        assert conversation_store.get_labels(conv.id, ("slot.a", "slot.c")) == {
            "slot.a": "a",
            "slot.c": "c",
        }
        assert conversation_store.get_labels(conv.id, ()) == {}
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", capture)
    assert len(queries) == 1


# ── Durable wait labels are session-scoped ─────────────


def _wait_labels() -> dict[str, str]:
    from omnigent.session_wait import WAIT_META_KEY, WAIT_SPEC_KEY, WAIT_STATE_KEY

    return {
        WAIT_SPEC_KEY: '{"kind":"file","path":"/tmp/ready"}',
        f"{WAIT_SPEC_KEY}.0": "spec chunk",
        WAIT_META_KEY: '{"label":"waiting for build"}',
        WAIT_STATE_KEY: '{"status":"waiting"}',
    }


def test_fork_does_not_inherit_wait_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork is a new session: a wait spec names the source's process/file,
    so no wait label may be copied onto the clone while the source keeps its."""
    from omnigent.session_wait import WAIT_LABEL_PREFIX

    source = conversation_store.create_conversation()
    wait_labels = _wait_labels()
    conversation_store.set_labels(source.id, wait_labels | {"kept": "yes"})

    fork = conversation_store.fork_conversation(source.id)

    forked = conversation_store.get_conversation(fork.id)
    assert forked is not None
    assert not any(key.startswith(WAIT_LABEL_PREFIX) for key in forked.labels)
    assert forked.labels == {"kept": "yes"}
    original = conversation_store.get_conversation(source.id)
    assert original is not None
    assert {
        key: value for key, value in original.labels.items() if key.startswith(WAIT_LABEL_PREFIX)
    } == wait_labels


@pytest.mark.parametrize("closer", ["set_labels", "label_updates", "archived_set_labels"])
def test_closing_a_session_deletes_wait_labels(
    conversation_store: SqlAlchemyConversationStore, closer: str
) -> None:
    """Every close path drops the waits in the same transaction as the close:
    a closed session must not keep probing for a process or file."""
    from omnigent.session_wait import WAIT_LABEL_PREFIX
    from omnigent.stores.conversation_store import CLOSED_LABEL_KEY

    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, _wait_labels() | {"kept": "yes"})

    if closer == "set_labels":
        conversation_store.set_labels(conv.id, {CLOSED_LABEL_KEY: "true"})
    elif closer == "label_updates":
        conversation_store.update_conversation_with_changes(
            conv.id, label_updates={CLOSED_LABEL_KEY: "true"}
        )
    else:
        conversation_store.update_conversation_with_changes(
            conv.id, archived=True, set_labels={CLOSED_LABEL_KEY: "true"}
        )

    stored = conversation_store.get_conversation(conv.id)
    assert stored is not None
    assert not any(key.startswith(WAIT_LABEL_PREFIX) for key in stored.labels)
    # The close and the untouched labels land atomically with the deletes.
    assert stored.labels[CLOSED_LABEL_KEY] == "true"
    assert stored.labels["kept"] == "yes"


def test_conversation_store_abc_wait_methods_require_override() -> None:
    from omnigent.stores.conversation_store import ConversationStore

    with pytest.raises(NotImplementedError):
        ConversationStore.arm_wait_labels(
            object(),  # type: ignore[arg-type]
            "conv-1",
            {},
            expected_cancel_gen=0,
            expected_archive_rev=0,
        )
    with pytest.raises(NotImplementedError):
        ConversationStore.mutate_wait_state_fenced(
            object(),  # type: ignore[arg-type]
            "conv-1",
            expected_spec_id="wait-1",
            expected_cancel_gen=0,
            expected_archive_rev=0,
            expected_state_raw=None,
            new_state_raw="{}",
        )


def test_wait_store_mutations_use_conv_engine_locking_flag(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Wait writes target the conv DB and must follow ``_supports_for_update``."""
    from omnigent.session_wait import (
        WAIT_META_KEY,
        WAIT_SPEC_KEY,
        WAIT_STATE_KEY,
        ManualWaitSpec,
        WaitState,
        encode_wait_spec_labels,
        encode_wait_state,
    )

    conv = conversation_store.create_conversation()
    spec = ManualWaitSpec(
        id="w-lock", session_id=conv.id, summary="lock flag check", deadline_at=100
    )
    upserts = encode_wait_spec_labels(spec) | {WAIT_META_KEY: '{"id":"w-lock"}'}
    conv_flag = conversation_store._supports_for_update
    assert conv_flag is (conversation_store._conv_engine.dialect.name != "sqlite")
    orig_meta_flag = conversation_store._meta_supports_for_update
    # Invert _meta_supports_for_update relative to _supports_for_update: wait writes
    # target the conversation engine and must obey _supports_for_update, not meta.
    conversation_store._meta_supports_for_update = not conv_flag
    conv_selects: list[str] = []

    def capture(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        normalized = statement.replace("`", "").replace('"', "").upper()
        if "SELECT" in normalized and "FROM CONVERSATIONS " in normalized:
            conv_selects.append(normalized)

    event.listen(conversation_store._conv_engine, "before_cursor_execute", capture)
    try:
        armed = conversation_store.arm_wait_labels(
            conv.id,
            upserts,
            expected_cancel_gen=conv.cancel_generation,
            expected_archive_rev=conv.archive_revision,
        )
        assert armed is True
        raw_state = encode_wait_state(WaitState(id="w-lock", status="waiting"))
        res = conversation_store.mutate_wait_state_fenced(
            conv.id,
            expected_spec_id="w-lock",
            expected_cancel_gen=conv.cancel_generation,
            expected_archive_rev=conv.archive_revision,
            expected_settled_pos=conv.next_position,
            expected_state_raw=None,
            new_state_raw=raw_state,
        )
        assert res == "ok"
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", capture)
        conversation_store._meta_supports_for_update = orig_meta_flag
    assert len(conv_selects) == 2
    assert all(("FOR UPDATE" in stmt) is conv_flag for stmt in conv_selects)
    assert conversation_store.get_conversation(conv.id).labels.get(WAIT_SPEC_KEY) is not None
    assert conversation_store.get_conversation(conv.id).labels.get(WAIT_STATE_KEY) == raw_state
