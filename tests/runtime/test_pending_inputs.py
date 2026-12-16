"""
Unit tests for :mod:`omnigent.runtime.pending_inputs`.

The pending-inputs index holds web-composer user messages on
native-terminal sessions that haven't yet round-tripped back through
the transcript forwarder. It backs the optimistic "queued message"
bubble across a client re-bind by replaying un-consumed messages into
the session snapshot. Tests here pin its core invariants directly:

* :func:`record` assigns a unique id and :func:`snapshot_for` replays
  entries in FIFO (insertion) order with their content verbatim.
* :func:`resolve_oldest` drains the oldest entry (FIFO) and returns its
  id, regardless of the persisted message's text — the transcript
  reformats text (reply quotes, attachment markers), so order is the
  only reliable correlation signal. Returns ``None`` when empty.
* :func:`resolve` removes an entry by id (the forward-failed rollback
  path) and is idempotent.
* Stale entries are evicted after :data:`pending_inputs._TTL_S` — the
  ghost-cleanup backstop for a message the TUI never accepted.

The wire-up between the route layer and the index (record on POST,
drain at persist, replay in the snapshot) is covered by the server
route tests; this file tests the module in isolation.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from omnigent.runtime import pending_inputs


@pytest.mark.parametrize("pasted", [False, True])
@pytest.mark.parametrize("hold", [False, True])
def test_recorded_prefix_matches_without_changing_the_users_words(
    pasted: bool, hold: bool
) -> None:
    prefix = "[System: shell] The user opened bash · user-shell.\n\n"
    original = prefix + "my own words" if pasted else "my own words"
    content = [_text_block(original)]
    pending = pending_inputs.record("conv", content, injected_prefix=prefix)
    assert pending_inputs.snapshot_for("conv")[0]["content"] == content
    matched = pending_inputs.resolve_matching_text("conv", prefix + original, hold=hold)
    assert matched.match_method == "injected_prefix_text"
    assert matched.matched is not None
    assert matched.matched.pending_id == pending
    assert matched.matched.content == content
    pending_inputs.restore("conv", matched.matched)
    rematched = pending_inputs.resolve_matching_text("conv", prefix + original)
    assert rematched.match_method == "injected_prefix_text"
    assert not pending_inputs.has_pending("conv")


def test_plain_exact_match_wins_over_a_recorded_prefix() -> None:
    prefix = "[System: shell] Some words\n\n"
    first = pending_inputs.record("conv", [_text_block("hello")], injected_prefix=prefix)
    second = pending_inputs.record("conv", [_text_block(prefix + "hello")])
    matched = pending_inputs.resolve_matching_text("conv", prefix + "hello")
    assert matched.match_method == "normalized_text"
    assert matched.matched is not None and matched.matched.pending_id == second
    assert matched.skipped[0].pending_id == first


@pytest.mark.parametrize("attachment_first", [False, True])
@pytest.mark.parametrize("kind", ["input_image", "input_file"])
def test_recorded_prefix_and_attachment_markers_preserve_content_order(
    attachment_first: bool, kind: str
) -> None:
    prefix = "[System: shell] The user opened bash · shell.\n\n"
    text = _text_block("[Attached: /opt/work/pasted.png] my pasted words")
    attachment = {"type": kind, "file_id": "image", "filename": "image.png"}
    blocks = [attachment, text] if attachment_first else [text, attachment]
    pending_inputs.record("conv", blocks, injected_prefix=prefix)
    marker = "[Attached: /opt/work/materialized.png]"
    mirror = prefix + "\n\n".join(
        [marker, text["text"]] if attachment_first else [text["text"], marker]
    )
    matched = pending_inputs.resolve_matching_text("conv", mirror)
    assert matched.match_method == "injected_prefix_text"
    assert matched.matched is not None and matched.matched.content == blocks
    assert not pending_inputs.has_pending("conv")


def test_unknown_delivery_stage_is_observable_without_overwriting_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=pending_inputs.__name__)
    pending_id = pending_inputs.record("conv", [_text_block("hello")])
    pending_inputs.mark_delivery_stage("conv", pending_id, "typo")  # type: ignore[arg-type]
    assert (
        pending_inputs.delivery_attributes_for("conv", pending_id)["last_delivery_stage"]
        == "server_queued"
    )
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "native_input_invalid_delivery_stage"
    ]
    assert record.attributes["pending_id"] == pending_id


@pytest.mark.parametrize("hold", [True, False])
@pytest.mark.parametrize("interrupted", [True, False])
def test_delivery_identity_and_original_enqueue_time_survive_retry_and_restore(
    hold: bool, interrupted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(
        pending_inputs, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now)
    )
    first = pending_inputs.record("conv", [_text_block("private first")], stable_id="a" * 32)
    original = pending_inputs.delivery_attributes_for("conv", first)
    now = 101.0
    assert (
        pending_inputs.record("conv", [_text_block("private first")], stable_id="a" * 32) == first
    )
    pending_inputs.mark_delivery_stage("conv", first, "forward_accepted")
    if interrupted:
        pending_inputs.mark_interrupted("conv", [first])
    pending_inputs.record("conv", [_text_block("second")], stable_id="b" * 32)
    match = pending_inputs.resolve_matching_text("conv", " second  ", hold=hold)
    assert match.match_method == "normalized_text"
    [skipped] = match.uncertain if interrupted else match.skipped
    assert skipped.pending_id == first
    assert skipped.interrupted is interrupted
    now = 105.0
    pending_inputs.restore("conv", skipped)
    restored = pending_inputs.delivery_attributes_for("conv", first)
    assert restored == {
        **original,
        "pending_age_ms": 5000,
        "last_delivery_stage": "forward_accepted",
    }
    assert restored["input_enqueued_at_ms"] == 100000
    assert "private first" not in repr(restored)
    redrained = pending_inputs.resolve("conv", first)
    assert redrained is not None and redrained.interrupted is interrupted


def test_completed_lifecycle_classifies_a_later_skip_by_stable_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(
        pending_inputs, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now)
    )
    first = pending_inputs.record("conv", [_text_block("first")], stable_id="a" * 32)
    pending_inputs.mark_lifecycle(
        "conv",
        "a" * 32,
        stage="native_turn_completed",
        reason_code="response_completed",
        lifecycle_response_id="resp_first",
    )
    pending_inputs.mark_delivery_stage("conv", first, "forward_accepted")
    now = 105.0
    pending_inputs.record("conv", [_text_block("second")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text("conv", "second")
    [skipped] = match.skipped
    classified = pending_inputs.classify_missing_native_record(skipped)

    assert classified.pending_id == first
    assert pending_inputs.delivery_attributes(classified) == {
        "input_stable_id": "a" * 32,
        "pending_id": first,
        "delivery_attempt_id": skipped.delivery_attempt_id,
        "input_enqueued_at_ms": skipped.input_enqueued_at_ms,
        "last_delivery_stage": "native_turn_completed",
        "pending_age_ms": 5000,
        "cause_class": "accepted_missing_native_record",
        "reason_code": "completed_without_native_record",
        "lifecycle_response_id": "resp_first",
    }


def test_cancelled_lifecycle_is_drained_as_interrupted_not_missing() -> None:
    first = pending_inputs.record("conv", [_text_block("first")], stable_id="a" * 32)
    assert (
        pending_inputs.mark_lifecycle(
            "conv",
            "a" * 32,
            stage="native_turn_cancelled",
            cause_class="interrupted_or_lifecycle",
            reason_code="response_cancelled",
        )
        == first
    )
    pending_inputs.mark_interrupted("conv", [first])
    pending_inputs.record("conv", [_text_block("second")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text("conv", "second")

    assert match.skipped == []
    [interrupted] = match.uncertain
    assert interrupted.pending_id == first
    assert interrupted.cause_class == "interrupted_or_lifecycle"
    assert interrupted.reason_code == "response_cancelled"


@pytest.mark.parametrize("mismatch", [None, "session", "pending", "attempt", "stable", "missing"])
def test_lifecycle_without_client_id_requires_its_exact_delivery_attempt(
    mismatch: str | None,
) -> None:
    first = pending_inputs.record("conv", [_text_block("first")])
    second = pending_inputs.record("conv", [_text_block("second")])
    identity = pending_inputs.delivery_attributes_for("conv", first)
    attempt = str(identity["delivery_attempt_id"])

    matched = pending_inputs.mark_lifecycle(
        "other" if mismatch == "session" else "conv",
        "a" * 32 if mismatch == "stable" else None,
        pending_id=second if mismatch == "pending" else first,
        delivery_attempt_id=(
            "b" * 32 if mismatch == "attempt" else None if mismatch == "missing" else attempt
        ),
        stage="native_turn_completed",
    )

    assert matched == (first if mismatch is None else None)
    assert pending_inputs.delivery_attributes_for("conv", first)["last_delivery_stage"] == (
        "native_turn_completed" if mismatch is None else "server_queued"
    )
    assert (
        pending_inputs.delivery_attributes_for("conv", second)["last_delivery_stage"]
        == "server_queued"
    )


def test_only_the_claiming_attempts_submit_evidence_marks_an_input_received() -> None:
    pending_id = pending_inputs.record(
        "conv", [_text_block("steer")], stable_id="a" * 32, runner_managed=True
    )
    attempt = str(
        pending_inputs.delivery_attributes_for("conv", pending_id)["delivery_attempt_id"]
    )

    def mark(stage: str, *, received: bool, attempt_id: str | None = attempt) -> None:
        pending_inputs.mark_lifecycle(
            "conv",
            "a" * 32,
            pending_id=pending_id,
            delivery_attempt_id=attempt_id,
            stage=stage,  # type: ignore[arg-type]
            input_received=received,
        )

    def received() -> bool:
        [entry] = pending_inputs.snapshot_for("conv")
        return entry.get("received", False)

    # Unclaimed: no paste happened under a claim.
    mark("native_turn_completed", received=True)
    assert not received()
    assert pending_inputs.claim_runner_input("conv", pending_id, "paste")
    # A successful terminal without submit evidence (a blind Enter).
    mark("native_turn_completed", received=False)
    assert not received()
    # Evidence that names no attempt cannot be tied to this paste.
    mark("native_turn_completed", received=True, attempt_id=None)
    assert not received()
    mark("native_turn_completed", received=True)
    assert received()
    # A later lifecycle edge for the same attempt does not undo the receipt.
    mark("native_turn_incomplete", received=False)
    assert received()
    assert pending_inputs.agent_received("conv", pending_id) is not None


@pytest.fixture(autouse=True)
def _clean_pending_inputs_index() -> Iterator[None]:
    """
    Reset the module-global pending-inputs dict between tests.

    The index is process-global; without this fixture a leaked entry
    would change the snapshot/match behavior of every later test.
    """
    pending_inputs.reset_for_tests()
    yield
    pending_inputs.reset_for_tests()


def _text_block(text: str) -> dict[str, object]:
    """
    Build a minimal ``input_text`` content block.

    :param text: The message text, e.g. ``"hello"``.
    :returns: A content block dict, e.g.
        ``{"type": "input_text", "text": "hello"}``.
    """
    return {"type": "input_text", "text": text}


def test_claimed_input_cap_refuses_before_paste_and_releases_a_settled_slot() -> None:
    ids = [
        pending_inputs.record("conv", [_text_block(f"Message {index}")], runner_managed=True)
        for index in range(65)
    ]
    for pending_id in ids[:-1]:
        assert pending_inputs.claim_runner_input("conv", pending_id, pending_id)

    assert not pending_inputs.claim_runner_input("conv", ids[-1], "extra")
    assert pending_inputs.claim_runner_input("conv", ids[0], ids[0])
    assert pending_inputs.pending_ids("conv") == ids

    assert pending_inputs.resolve("conv", ids[0]) is not None
    assert pending_inputs.claim_runner_input("conv", ids[-1], "extra")


def test_record_then_snapshot_preserves_order_and_content() -> None:
    """
    Snapshot replays recorded messages FIFO with content verbatim.

    Proves a (re)connecting client re-hydrates exactly what it posted,
    in submission order. A failure here means the snapshot lost an
    entry, reordered them, or mangled the content blocks — the bubble
    would render wrong or vanish on re-bind.
    """
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    snap = pending_inputs.snapshot_for("conv_a")
    # Two distinct ids in insertion order — not deduped, not reordered.
    assert [e["pending_id"] for e in snap] == [first, second]
    assert first != second
    # Content round-trips verbatim (real file ids / text survive replay).
    assert snap[0]["content"] == [_text_block("first")]
    assert snap[1]["content"] == [_text_block("second")]


@pytest.mark.parametrize("content_source", ["enqueue", "snapshot", "held_drain"])
def test_snapshot_returns_deep_copies(content_source: str) -> None:
    """
    Mutating caller-owned or returned content must not corrupt the queue.

    The snapshot is serialized onto the wire; a shallow copy would let
    a caller's mutation leak back into the index and poison a later
    replay. Asserts the stored content is unchanged after mutation.
    """
    content = [_text_block("orig"), {"type": "input_image", "file_id": "file_original"}]
    pending_id = pending_inputs.record("conv_a", content)
    if content_source == "snapshot":
        content = pending_inputs.snapshot_for("conv_a")[0]["content"]
    elif content_source == "held_drain":
        pending = pending_inputs.resolve_oldest("conv_a", hold=True)
        assert pending is not None
        content = pending.content
    content[0]["text"] = "mutated"
    content[1]["file_id"] = "file_replaced"
    content.append(_text_block("added later"))

    # Re-read: the index still holds the original text, not "mutated".
    expected = [_text_block("orig"), {"type": "input_image", "file_id": "file_original"}]
    assert pending_inputs.snapshot_for("conv_a")[0]["content"] == expected
    drained = pending_inputs.resolve("conv_a", pending_id)
    assert drained is not None and drained.content == expected


def test_resolve_oldest_drains_fifo_and_returns_entry() -> None:
    """
    A persisted message drains the oldest pending entry (FIFO).

    This is the dedupe that stops the now-committed item from
    double-rendering next to its stale optimistic bubble. Per-session
    SSE ordering means the i-th persisted user message is the i-th
    queued one, so draining is oldest-first. Asserts the first recorded
    entry drains first (with its id + content) and the second remains.
    """
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    drained = pending_inputs.resolve_oldest("conv_a")
    # Oldest entry drains first; its id is echoed back so the client can
    # drop that bubble by id, and its content lets the caller fold file
    # blocks into the durable item.
    assert drained is not None
    assert drained.pending_id == first
    assert drained.content == [_text_block("first")]
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [second]
    # Then the next-oldest.
    assert pending_inputs.resolve_oldest("conv_a").pending_id == second  # type: ignore[union-attr]
    assert pending_inputs.snapshot_for("conv_a") == []


def test_resolve_oldest_returns_none_when_empty() -> None:
    """
    Draining with nothing pending returns ``None``.

    A message typed directly in the TUI on a session with no queued web
    messages has no pending entry; the caller then renders it as a plain
    committed item (``cleared_pending_id`` is ``None``).
    """
    assert pending_inputs.resolve_oldest("conv_a") is None


def test_resolve_oldest_drains_regardless_of_reformatted_text() -> None:
    """
    Regression: a queued message drains even when the transcript
    reformats its text (reply-quote / attachment markers / whitespace).

    The bug: matching the pending entry to the persisted item *by text*
    broke when the native transcript reformatted the message — e.g. a
    reply-quote POSTed as ``"> quoted\\n\\nmy question"`` round-tripped
    back as differently-formatted text. The text match then failed, the
    entry never drained, and the message double-rendered (committed
    bubble + stranded pending bubble) and survived reload until the TTL.

    FIFO draining is immune: it ignores the content entirely. Here the
    stored content (with blockquote markers) is drained by order even
    though the persisted text it corresponds to looks nothing like it.
    """
    quoted = [_text_block("> modeling a crash where set_offline never ran)\n\nIs this the only?")]
    pid = pending_inputs.record("conv_a", quoted)

    # The persisted/round-tripped text is irrelevant to draining — order
    # is the only signal. The entry drains and is gone (no ghost).
    drained = pending_inputs.resolve_oldest("conv_a")
    assert drained is not None and drained.pending_id == pid
    assert pending_inputs.snapshot_for("conv_a") == []


def test_resolve_oldest_returns_content_with_file_blocks() -> None:
    """
    The drained entry carries its file blocks for durable merge.

    Native transcript items are text-only, so the persist site folds the
    drained entry's image/file blocks into the durable item to keep the
    image in history. That only works if :func:`resolve_oldest` hands
    back the original content (with real ``file_id``s), not just the id.
    """
    content = [
        {"type": "input_image", "file_id": "file_real", "filename": "a.png"},
        _text_block("look"),
    ]
    pending_inputs.record("conv_a", content)

    drained = pending_inputs.resolve_oldest("conv_a")
    assert drained is not None
    # The image block survives the drain so the caller can re-attach it.
    assert drained.content == content


def test_attachment_pending_does_not_consume_unrelated_terminal_text() -> None:
    """Direct terminal input cannot steal an attachment-bearing web entry."""
    content = [
        _text_block("before after"),
        {"type": "input_image", "file_id": "file_real", "filename": "a.png"},
    ]
    pending_id = pending_inputs.record("conv_a", content)

    assert pending_inputs.resolve_oldest_for_mirrored_text("conv_a", "typed in terminal") is None
    assert pending_inputs.snapshot_for("conv_a")[0]["pending_id"] == pending_id


def test_attachment_pending_matches_after_materialized_marker_is_removed() -> None:
    """The native attachment marker does not prevent the real FIFO match."""
    content = [
        _text_block("before after"),
        {"type": "input_image", "file_id": "file_real", "filename": "a.png"},
    ]
    pending_id = pending_inputs.record("conv_a", content)

    drained = pending_inputs.resolve_oldest_for_mirrored_text(
        "conv_a",
        "[Attached: /tmp/uploads/a.png]\n\nbefore after",
    )
    assert drained is not None and drained.pending_id == pending_id


def test_mirrored_text_head_skips_an_interrupted_entry() -> None:
    """A Stop-cancelled head must not absorb a later mirror's fallback drain.

    :func:`resolve_oldest_for_mirrored_text` guesses the entry behind a mirror
    that matched nothing by text; draining the cancelled head would hand its
    attachments and author to a later message.
    """
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    live = pending_inputs.record("conv_a", [_text_block("later")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained = pending_inputs.resolve_oldest_for_mirrored_text("conv_a", "unmatched mirror")

    assert drained is not None and drained.pending_id == live
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_resolve_matching_text_skips_older_unmatched_entries() -> None:
    """Kiro can match the accepted prompt and identify older failed inputs."""
    first = pending_inputs.record(
        "conv_a", [_text_block("!!!! XOXOX !!!!")], created_by="alice@example.com"
    )
    second = pending_inputs.record("conv_a", [_text_block("tell me a joke")])

    drained = pending_inputs.resolve_matching_text("conv_a", "tell me a joke")

    assert drained.matched is not None
    assert drained.matched.pending_id == second
    assert drained.matched.content == [_text_block("tell me a joke")]
    assert [entry.pending_id for entry in drained.skipped] == [first]
    assert drained.skipped[0].content == [_text_block("!!!! XOXOX !!!!")]
    assert drained.skipped[0].created_by == "alice@example.com"
    assert pending_inputs.snapshot_for("conv_a") == []


def test_resolve_matching_text_leaves_entries_when_no_text_matches() -> None:
    """A direct Kiro TUI prompt must not consume unrelated web pending entries."""
    first = pending_inputs.record("conv_a", [_text_block("web input")])

    drained = pending_inputs.resolve_matching_text("conv_a", "typed in terminal")

    assert drained.matched is None
    assert drained.skipped == []
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [first]


def test_resolve_matching_text_does_not_match_on_unanchored_suffix() -> None:
    """A short pending entry must not be matched by an unrelated prompt that
    merely ends with its text (e.g. queued "ok" vs. an accepted "...still ok"),
    or that entry's file attachments would be merged into the wrong message."""
    short_entry = pending_inputs.record(
        "conv_a", [_text_block("ok"), {"type": "input_image", "url": "img://1"}]
    )

    drained = pending_inputs.resolve_matching_text("conv_a", "Let's continue - ok")

    assert drained.matched is None
    assert drained.skipped == []
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [
        short_entry
    ]


def test_resolve_removes_entry_idempotently() -> None:
    """
    :func:`resolve` drops an entry by id (forward-failed rollback).

    When the runner forward fails the route rolls back the record so a
    never-delivered message leaves no ghost bubble. Asserts the entry
    is removed and a second resolve of the same id is a harmless no-op.
    """
    keep = pending_inputs.record("conv_a", [_text_block("keep")])
    drop = pending_inputs.record("conv_a", [_text_block("drop")])

    dropped = pending_inputs.resolve("conv_a", drop)
    assert dropped is not None
    assert (dropped.pending_id, dropped.content) == (drop, [_text_block("drop")])
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [keep]
    # Idempotent — resolving an already-removed id does nothing and returns None.
    assert pending_inputs.resolve("conv_a", drop) is None
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [keep]


def test_entries_are_scoped_per_conversation() -> None:
    """
    One conversation's pending messages never leak into another's.

    A multi-user server holds many sessions in the same process; a
    snapshot for conv B must never replay conv A's queued bubble.
    """
    a = pending_inputs.record("conv_a", [_text_block("for a")])
    pending_inputs.record("conv_b", [_text_block("for b")])

    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [a]
    # conv_b's snapshot doesn't contain conv_a's entry.
    assert all(e["pending_id"] != a for e in pending_inputs.snapshot_for("conv_b"))


def test_created_by_round_trips_through_drain() -> None:
    """
    :func:`resolve_oldest` returns the ``created_by`` stored at record time.

    The persist site applies the drained author to the ``NewConversationItem``
    so ``session.input.consumed`` broadcasts the correct identity to all
    clients. A failure here means collaborators (who never saw the optimistic
    bubble) receive ``created_by=None`` and the author label never appears for
    them on the committed message.
    """
    pending_inputs.record(
        "conv_a", [_text_block("alice's message")], created_by="alice@example.com"
    )

    drained = pending_inputs.resolve_oldest("conv_a")
    assert drained is not None
    assert drained.created_by == "alice@example.com"


def test_created_by_none_when_not_provided() -> None:
    """
    Entries recorded without ``created_by`` drain with ``None``.

    Covers callers that don't provide an author (e.g. pre-attribution
    code or unknown actor). The persist site guards on ``drained.created_by
    is not None`` before applying it, so ``None`` is a safe no-op.
    """
    pending_inputs.record("conv_a", [_text_block("anonymous")])

    drained = pending_inputs.resolve_oldest("conv_a")
    assert drained is not None
    assert drained.created_by is None


def test_created_by_in_snapshot() -> None:
    """
    :func:`snapshot_for` includes ``created_by`` when present.

    A collaborator who reconnects while a message is still in-flight
    re-hydrates the optimistic bubble from the snapshot. Without
    ``created_by`` in the snapshot payload the frontend cannot stamp
    the correct author on the bubble; the collaborator would either see
    their own email (wrong) or no label at all.
    """
    pending_inputs.record("conv_a", [_text_block("hi")], created_by="alice@example.com")

    snap = pending_inputs.snapshot_for("conv_a")
    assert len(snap) == 1
    assert snap[0]["created_by"] == "alice@example.com"


def test_created_by_absent_from_snapshot_when_none() -> None:
    """
    ``created_by`` is omitted from the snapshot dict when not set.

    Keeps the wire payload backward-compatible: clients that pre-date
    this field see no unknown key rather than an explicit ``null``.
    """
    pending_inputs.record("conv_a", [_text_block("hi")])

    snap = pending_inputs.snapshot_for("conv_a")
    assert "created_by" not in snap[0]


def test_stale_entries_evicted_after_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A never-drained entry is evicted once it ages past the TTL.

    This is the ghost-cleanup backstop for a message the vendor TUI
    never accepted (runner crash, dropped keystrokes): with no matching
    persist to drain it, it must not replay forever. Drive the clock via
    the ``_now`` seam so no real sleep is needed.

    Asserts the entry is present just under the TTL and gone just over
    it. A failure means eviction never fires (permanent ghost bubble)
    or fires too eagerly (a slow-but-valid round-trip loses its bubble).
    """
    clock = {"t": 1000.0}
    # Patch the module's own _now seam (not time.monotonic globally) so
    # only this index sees the advanced clock — see testing rule 14.
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])

    pid = pending_inputs.record("conv_a", [_text_block("ghost")])

    # Just under the TTL: a slow transcript round-trip still finds it.
    clock["t"] = 1000.0 + pending_inputs._TTL_S - 0.1
    assert [e["pending_id"] for e in pending_inputs.snapshot_for("conv_a")] == [pid]

    # Past the TTL: the lazy sweep on the next access evicts the ghost.
    clock["t"] = 1000.0 + pending_inputs._TTL_S + 0.1
    assert pending_inputs.snapshot_for("conv_a") == []
    assert pending_inputs.matches_unconfirmed_input_text("conv_a", "ghost")


@pytest.mark.parametrize(
    "text,stage,interrupted,retained",
    [
        ("!ls", "forward_accepted", False, True),
        ("!ls", "native_turn_started", False, True),
        ("!ls", "native_turn_completed", False, True),
        ("!ls", "native_turn_failed", False, True),
        ("!ls", "native_turn_cancelled", False, False),
        ("!ls", "forward_requested", False, False),
        ("plain prompt", "forward_accepted", False, False),
        ("!ls", "forward_accepted", True, False),
    ],
)
def test_only_forwarded_uncancelled_shells_survive_pending_ttl(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    stage: str,
    interrupted: bool,
    retained: bool,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    pid = pending_inputs.record("conv_a", [_text_block(text)], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", pid, "forward_requested")
    if stage == "forward_accepted":
        pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
    elif stage.startswith("native_turn_"):
        pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage=stage)  # type: ignore[arg-type]
    if interrupted:
        pending_inputs.mark_interrupted("conv_a", [pid])
    now[0] += pending_inputs._TTL_S + 1
    assert pending_inputs.pending_id_for_stable_id("conv_a", "a" * 32) == (
        pid if retained else None
    )
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    assert pending_inputs.pending_ids("conv_a") == []
    assert pending_inputs.resolve_oldest("conv_a") is None
    if retained:
        # A later prompt must not drain correlation retained for a shell mirror.
        later = pending_inputs.record("conv_a", [_text_block("next prompt")])
        matched = pending_inputs.resolve_matching_text("conv_a", "next prompt")
        assert matched.matched is not None and matched.matched.pending_id == later
        assert matched.skipped == [] and matched.uncertain == []
        assert pending_inputs.pending_id_for_stable_id("conv_a", "a" * 32) == pid
        # A retry remains the same logical submission even after its active lease.
        assert pending_inputs.record("conv_a", [_text_block(text)], stable_id="a" * 32) == pid
        shell = pending_inputs.resolve_shell_command("conv_a", "ls")
        assert shell is not None and shell.pending_id == pid


@pytest.mark.parametrize("hold", [False, True])
def test_shell_failure_and_rollback_do_not_reactivate_retained_correlation(
    monkeypatch: pytest.MonkeyPatch,
    hold: bool,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    first = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    second = pending_inputs.record("conv_a", [_text_block("!pwd")], stable_id="b" * 32)
    pending_inputs.mark_delivery_stage("conv_a", first, "forward_accepted")
    pending_inputs.mark_delivery_stage("conv_a", second, "forward_accepted")
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_failed")
    assert pending_inputs.has_pending("conv_a")
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]
    assert pending_inputs.pending_ids("conv_a") == [second]
    # A delayed progress/acceptance report cannot undo terminal evidence.
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_started")
    pending_inputs.mark_delivery_stage("conv_a", first, "forward_accepted")
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]
    drained = pending_inputs.resolve_shell_command("conv_a", "ls", hold=hold)
    assert drained is not None and drained.pending_id == first
    now[0] += pending_inputs._TTL_S + 1
    pending_inputs.restore("conv_a", drained)
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    assert pending_inputs.pending_ids("conv_a") == []
    assert pending_inputs.resolve_oldest("conv_a") is None
    replay = pending_inputs.resolve_shell_command("conv_a", "ls")
    assert replay is not None and replay.pending_id == first


@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize("intervening_prompt", [False, True])
@pytest.mark.parametrize("elapsed_s", [0.0, 601.0])
def test_retired_shell_yields_to_live_identical_send(
    monkeypatch: pytest.MonkeyPatch,
    hold: bool,
    intervening_prompt: bool,
    elapsed_s: float,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    retired = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", retired, "forward_accepted")
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_failed")
    now[0] += elapsed_s
    prompt = (
        pending_inputs.record("conv_a", [_text_block("next prompt")])
        if intervening_prompt
        else None
    )
    live = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="b" * 32)
    pending_inputs.mark_delivery_stage("conv_a", live, "forward_accepted")

    matched = pending_inputs.resolve_matching_text("conv_a", "ls", shell_command=True, hold=hold)
    assert matched.matched is not None and matched.matched.pending_id == live
    assert matched.skipped == [] and matched.uncertain == []
    if hold:
        # An append in progress must not expose retired fallback to another mirror.
        assert pending_inputs.resolve_shell_command("conv_a", "ls") is None
        pending_inputs.restore("conv_a", matched.matched)
        replay = pending_inputs.resolve_shell_command("conv_a", "ls", hold=True)
        assert replay is not None and replay.pending_id == live
        pending_inputs.release("conv_a", replay)

    expected_pending = [prompt] if prompt is not None else []
    assert pending_inputs.pending_ids("conv_a") == expected_pending
    assert [
        entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")
    ] == expected_pending
    assert pending_inputs.has_pending("conv_a") is intervening_prompt
    assert pending_inputs.pending_id_for_stable_id("conv_a", "a" * 32) == retired
    delayed = pending_inputs.resolve_shell_command("conv_a", "ls")
    assert delayed is not None and delayed.pending_id == retired
    assert pending_inputs.pending_ids("conv_a") == expected_pending


@pytest.mark.parametrize("hold", [False, True])
def test_restoring_expired_shell_preserves_its_active_lease(
    monkeypatch: pytest.MonkeyPatch,
    hold: bool,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    pid = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
    drained = pending_inputs.resolve_shell_command("conv_a", "ls", hold=hold)
    assert drained is not None
    now[0] += pending_inputs._TTL_S + 1
    pending_inputs.restore("conv_a", drained)
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    assert pending_inputs.pending_id_for_stable_id("conv_a", "a" * 32) == pid


def test_shell_failure_during_held_append_survives_restore() -> None:
    pid = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
    drained = pending_inputs.resolve_shell_command("conv_a", "ls", hold=True)
    assert drained is not None
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_failed")
    pending_inputs.restore("conv_a", drained)
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    mirrored = pending_inputs.resolve_shell_command("conv_a", "ls")
    assert mirrored is not None and mirrored.pending_id == pid


def test_shell_turn_completion_only_confirms_terminal_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    pid = pending_inputs.record("conv_a", [_text_block("!ls")], stable_id="a" * 32)
    pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
    # Claude completes the runner turn after typing, before queued execution.
    pending_inputs.mark_lifecycle("conv_a", "a" * 32, stage="native_turn_completed")
    assert pending_inputs.has_pending("conv_a")
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [pid]
    now[0] += pending_inputs._TTL_S + 1
    assert not pending_inputs.has_pending("conv_a")
    assert pending_inputs.snapshot_for("conv_a") == []
    mirrored = pending_inputs.resolve_shell_command("conv_a", "ls")
    assert mirrored is not None and mirrored.pending_id == pid


def test_restore_returns_a_drained_entry_to_the_front() -> None:
    """A restored entry reclaims the head of the FIFO.

    Compensation for a drain whose persist deduplicated (the entry
    belongs to the NEXT user message): the entry was the oldest when
    drained, so it must come back ahead of everything queued after it.
    """
    first = pending_inputs.record("conv_r", [_text_block("first")], origin="loop")
    second = pending_inputs.record("conv_r", [_text_block("second")])

    drained = pending_inputs.resolve_oldest("conv_r")
    assert drained is not None and drained.pending_id == first

    pending_inputs.restore("conv_r", drained)
    order = [e["pending_id"] for e in pending_inputs.snapshot_for("conv_r")]
    assert order == [first, second]

    # The restored entry drains again as the oldest, with what sent it intact.
    redrained = pending_inputs.resolve_oldest("conv_r")
    assert redrained is not None and (redrained.pending_id, redrained.origin) == (first, "loop")


def test_interrupted_flag_survives_nonheld_resolve_and_restore() -> None:
    """A removed interrupted entry remains hidden after compensation restores it."""
    cancelled = pending_inputs.record("conv_restore", [_text_block("cancelled")])
    pending_inputs.mark_interrupted("conv_restore", [cancelled])

    drained = pending_inputs.resolve("conv_restore", cancelled)
    assert drained is not None and drained.interrupted is True

    pending_inputs.restore("conv_restore", drained)

    assert pending_inputs.snapshot_for("conv_restore") == []
    assert pending_inputs.has_pending("conv_restore") is False
    later = pending_inputs.record("conv_restore", [_text_block("later")])
    matched = pending_inputs.resolve_matching_text("conv_restore", "later")
    assert matched.matched is not None and matched.matched.pending_id == later
    assert matched.skipped == []
    assert [entry.pending_id for entry in matched.uncertain] == [cancelled]


def test_interrupted_flag_survives_ttl_eviction_of_held_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TTL-evicted held interrupted entry stays hidden when reconstructed."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])

    cancelled = pending_inputs.record("conv_ttl_restore", [_text_block("cancelled")])
    pending_inputs.mark_interrupted("conv_ttl_restore", [cancelled])
    held = pending_inputs.resolve_matching_text("conv_ttl_restore", "cancelled", hold=True)
    assert held.matched is not None and held.matched.interrupted is True

    clock["t"] += pending_inputs._TTL_S + 0.1
    assert pending_inputs.snapshot_for("conv_ttl_restore") == []

    pending_inputs.restore("conv_ttl_restore", held.matched)

    assert pending_inputs.snapshot_for("conv_ttl_restore") == []
    assert pending_inputs.has_pending("conv_ttl_restore") is False
    later = pending_inputs.record("conv_ttl_restore", [_text_block("later")])
    matched = pending_inputs.resolve_matching_text("conv_ttl_restore", "later")
    assert matched.matched is not None and matched.matched.pending_id == later
    assert matched.skipped == []
    assert [entry.pending_id for entry in matched.uncertain] == [cancelled]


@pytest.mark.parametrize("outcome", ["confirmed", "unconfirmed", "failed"])
def test_ttl_eviction_of_a_held_entry_leaves_its_record_to_the_persist(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Expiry during a persist writes no same-text record; the persist's outcome decides."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])

    first = pending_inputs.record("conv_ttl_hold", [_text_block("ship it")], stable_id="a" * 32)
    held = pending_inputs.resolve_matching_text("conv_ttl_hold", "ship it", hold=True)
    assert held.matched is not None and held.matched.pending_id == first

    clock["t"] += pending_inputs._TTL_S + 0.1
    assert pending_inputs.snapshot_for("conv_ttl_hold") == []
    assert not pending_inputs.matches_unconfirmed_input_text("conv_ttl_hold", "ship it")

    if outcome == "failed":
        pending_inputs.restore("conv_ttl_hold", held.matched)
    else:
        pending_inputs.release(
            "conv_ttl_hold", held.matched, delivery_confirmed=outcome == "confirmed"
        )
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_ttl_hold")] == (
        [first] if outcome == "failed" else []
    )
    # Only an entry that settled without its own echo blocks a same-text successor.
    assert pending_inputs.matches_unconfirmed_input_text("conv_ttl_hold", "ship it") is (
        outcome == "unconfirmed"
    )


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("matched", [False, True])
def test_title_preference_survives_drain_and_restore(enabled: bool, matched: bool) -> None:
    content = [{"type": "input_text", "text": "investigate timeout"}]
    pending_inputs.record("conv_title", content, background_titles_enabled=enabled)
    drained = (
        pending_inputs.resolve_matching_text("conv_title", "investigate timeout").matched
        if matched
        else pending_inputs.resolve_oldest("conv_title")
    )
    assert drained is not None
    assert drained.background_titles_enabled is enabled
    pending_inputs.restore("conv_title", drained)
    restored = pending_inputs.resolve_oldest("conv_title")
    assert restored is not None
    assert restored.background_titles_enabled is enabled


def test_has_pending_tracks_parked_messages() -> None:
    assert pending_inputs.has_pending("conv_hp") is False
    pending_id = pending_inputs.record("conv_hp", [_text_block("hello")])
    assert pending_inputs.has_pending("conv_hp") is True
    pending_inputs.resolve("conv_hp", pending_id)
    assert pending_inputs.has_pending("conv_hp") is False


def test_record_with_same_stable_id_returns_existing_pending_id() -> None:
    """A retry POST carrying the same stable_id does not create a new entry."""
    stable = "ab" * 16
    first = pending_inputs.record("conv_dedup", [_text_block("hi")], stable_id=stable)
    second = pending_inputs.record("conv_dedup", [_text_block("hi")], stable_id=stable)
    assert first == second
    # Only one entry in the queue — the runner is not re-dispatched.
    assert len(pending_inputs.snapshot_for("conv_dedup")) == 1


def test_record_without_stable_id_always_creates_new_entry() -> None:
    """Messages without stable_id are never deduplicated."""
    first = pending_inputs.record("conv_nodedup", [_text_block("hello")])
    second = pending_inputs.record("conv_nodedup", [_text_block("hello")])
    assert first != second
    assert len(pending_inputs.snapshot_for("conv_nodedup")) == 2


def test_stable_id_dedup_scoped_per_conversation() -> None:
    """Same stable_id in different conversations does not collide."""
    stable = "cd" * 16
    id_a = pending_inputs.record("conv_scope_a", [_text_block("x")], stable_id=stable)
    id_b = pending_inputs.record("conv_scope_b", [_text_block("x")], stable_id=stable)
    assert id_a != id_b


@pytest.mark.parametrize("shell", [False, True])
def test_record_evicts_the_oldest_entry_beyond_the_per_conversation_cap(shell: bool) -> None:
    """The queue is bounded: recording past the cap drops the oldest entry."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    prefix = "!" if shell else ""
    ids = []
    for i in range(cap + 2):
        pid = pending_inputs.record("conv_a", [_text_block(f"{prefix}m{i}")])
        if shell:
            pending_inputs.mark_delivery_stage("conv_a", pid, "forward_accepted")
        ids.append(pid)

    snapshot = pending_inputs.snapshot_for("conv_a")

    assert len(snapshot) == cap
    assert [entry["pending_id"] for entry in snapshot] == ids[2:]
    assert pending_inputs.matches_unconfirmed_input_text("conv_a", f"{prefix}m0")
    assert pending_inputs.matches_unconfirmed_input_text("conv_a", f"{prefix}m1")
    assert not pending_inputs.matches_unconfirmed_input_text("conv_a", f"{prefix}m2")


def test_non_hold_mirror_drains_remember_unconfirmed_text() -> None:
    session_id = "conv_non_hold"
    oldest_id = pending_inputs.record(session_id, [_text_block("first input")])
    oldest = pending_inputs.resolve_oldest_for_mirrored_text(session_id, "reformatted input")
    assert oldest is not None and oldest.pending_id == oldest_id
    assert pending_inputs.matches_unconfirmed_input_text(session_id, "first input")

    skipped_id = pending_inputs.record(session_id, [_text_block("skipped input")])
    matched_id = pending_inputs.record(session_id, [_text_block("matched input")])
    drain = pending_inputs.resolve_matching_text(session_id, "matched input")
    assert drain.matched is not None and drain.matched.pending_id == matched_id
    assert [entry.pending_id for entry in drain.skipped] == [skipped_id]
    assert pending_inputs.matches_unconfirmed_input_text(session_id, "skipped input")
    assert pending_inputs.matches_unconfirmed_input_text(session_id, "matched input")


def test_held_entries_keep_their_slot_while_the_queue_refills() -> None:
    """A drain with ``hold`` leaves the entry in place; refilling evicts unheld ones only."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    ids = [pending_inputs.record("conv_a", [_text_block(f"m{i}")]) for i in range(cap)]

    held = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert held is not None and held.pending_id == ids[0]
    # Other drains skip the held entry.
    assert pending_inputs.resolve_matching_text("conv_a", "m0").matched is None
    newer = [pending_inputs.record("conv_a", [_text_block(f"n{i}")]) for i in range(2)]
    # Only unheld entries count against the cap: one refill fits, the second
    # evicts the oldest UNHELD entry; the held head is still first.
    after_refill = [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")]
    assert after_refill == [ids[0], *ids[2:], *newer]
    assert len(after_refill) == cap + 1

    pending_inputs.restore("conv_a", held)

    restored = [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")]
    assert restored == after_refill
    assert pending_inputs.resolve_oldest("conv_a") is not None  # unheld again


def test_release_drops_a_held_entry() -> None:
    """Settling a held entry removes it; releasing twice is harmless."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    held = pending_inputs.resolve_matching_text("conv_a", "first", hold=True)
    assert held.matched is not None and held.matched.pending_id == first
    pending_inputs.release("conv_a", held.matched)
    pending_inputs.release("conv_a", held.matched)

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]


def test_resolve_matching_text_drops_only_generated_leading_markers() -> None:
    """A message with a file block matches behind its generated marker; typed text is kept."""
    with_image = pending_inputs.record(
        "conv_a", [{"type": "input_image", "url": "img://1"}, _text_block("look at this")]
    )
    literal = pending_inputs.record("conv_a", [_text_block("explain [Attached: example]")])

    first = pending_inputs.resolve_matching_text(
        "conv_a", "[Attached: /tmp/x.png]\n\nlook at this"
    )
    second = pending_inputs.resolve_matching_text("conv_a", "explain [Attached: example]")

    assert first.matched is not None and first.matched.pending_id == with_image
    assert first.skipped == []
    assert second.matched is not None and second.matched.pending_id == literal
    assert second.skipped == []
    assert pending_inputs.snapshot_for("conv_a") == []


@pytest.mark.parametrize("shell_command", [False, True])
def test_claimed_claude_inline_attachment_rejects_command_text_echo(shell_command: bool) -> None:
    command = "echo" if shell_command else "/review"
    prefix = f"!{command}" if shell_command else command
    pending_id = pending_inputs.record(
        "conv_a",
        [_text_block(prefix), {"type": "input_image", "file_id": "file_image"}, _text_block("ok")],
        runner_managed=True,
    )
    assert pending_inputs.claim_runner_input("conv_a", pending_id, "claim")

    matched = pending_inputs.resolve_matching_text(
        "conv_a", f"{command} ok", shell_command=shell_command
    )

    assert matched.matched is None
    assert pending_inputs.pending_ids("conv_a") == [pending_id]


@pytest.mark.parametrize("path_prefix", ["/opt/work/attachments/", "C:\\work\\attachments\\"])
def test_claude_attachment_echo_requires_current_claim_and_complete_ordered_paths(
    path_prefix: str,
) -> None:
    content = [
        {"type": "input_image", "file_id": "file_one", "filename": "image.png"},
        {"type": "input_image", "file_id": "file_two", "filename": "image.png"},
    ]
    pending_id = pending_inputs.record("conv_a", content, runner_managed=True)
    attempt_id = pending_inputs.delivery_attributes_for("conv_a", pending_id)[
        "delivery_attempt_id"
    ]
    separator = path_prefix[-1]
    cache = f"{path_prefix}{'d' * 32}{separator}"
    first = f"[Attached: {cache}omnigent-upload-{attempt_id}-0-image.png]"
    second = f"[Attached: {cache}omnigent-upload-{attempt_id}-1-image.png]"
    complete = f"{first}\n\n{second}"

    assert (
        pending_inputs.resolve_matching_text("conv_a", complete, claude_commands=True).matched
        is None
    )
    assert pending_inputs.claim_runner_input("conv_a", pending_id, "claim")
    for text in (first, f"{first}\n\n{first}", f"{second}\n\n{first}"):
        assert (
            pending_inputs.resolve_matching_text("conv_a", text, claude_commands=True).matched
            is None
        )
    assert pending_inputs.resolve_matching_text("conv_a", complete).matched is None

    result = pending_inputs.resolve_matching_text("conv_a", complete, claude_commands=True)
    assert result.matched is not None and result.matched.pending_id == pending_id
    assert result.matched.content == content
    assert result.skipped == []


def test_record_keeps_a_new_entry_when_every_other_entry_is_held() -> None:
    """A fresh record is never the eviction victim, even with the whole cap held."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    ids = [pending_inputs.record("conv_a", [_text_block(f"m{i}")]) for i in range(cap)]
    held = pending_inputs.resolve_matching_text("conv_a", f"m{cap - 1}", hold=True)
    assert held.matched is not None and len(held.skipped) == cap - 1

    newest = pending_inputs.record("conv_a", [_text_block("newest")])

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [
        *ids,
        newest,
    ]
    found = pending_inputs.resolve_matching_text("conv_a", "newest")
    assert found.matched is not None and found.matched.pending_id == newest


def test_resolve_matching_text_prefers_an_exact_match_over_marker_stripping() -> None:
    """Two messages differing only in a typed leading marker stay distinct."""
    first = pending_inputs.record("conv_a", [_text_block("[Attached: literal-a] same")])
    second = pending_inputs.record("conv_a", [_text_block("[Attached: literal-b] same")])

    drained = pending_inputs.resolve_matching_text("conv_a", "[Attached: literal-b] same")

    assert drained.matched is not None and drained.matched.pending_id == second
    assert [entry.pending_id for entry in drained.skipped] == [first]


def test_resolve_matching_text_keeps_a_typed_marker_distinct_from_a_generated_one() -> None:
    """A typed ``[Attached: …]`` phrase never stands in for the executor's marker line."""
    typed = pending_inputs.record("conv_a", [_text_block("[Attached: literal] same")])
    with_image = pending_inputs.record(
        "conv_a", [{"type": "input_image", "url": "img://1"}, _text_block("same")]
    )

    drained = pending_inputs.resolve_matching_text("conv_a", "[Attached: /tmp/x.png]\n\nsame")

    assert drained.matched is not None and drained.matched.pending_id == with_image
    assert [entry.pending_id for entry in drained.skipped] == [typed]


def test_resolve_matching_text_identical_texts_drain_in_queue_order() -> None:
    """Identical texts are indistinguishable, so the oldest one takes the mirror."""
    first = pending_inputs.record("conv_a", [_text_block("yes")])
    second = pending_inputs.record("conv_a", [_text_block("yes")])

    drained = pending_inputs.resolve_matching_text("conv_a", "yes")

    assert drained.matched is not None and drained.matched.pending_id == first
    assert drained.skipped == []
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]


def test_resolve_matching_text_reports_at_most_a_cap_of_skipped_entries() -> None:
    """A drain surfaces at most a cap's worth of skipped entries and leaves the rest queued."""
    cap = pending_inputs._MAX_ENTRIES_PER_CONVERSATION
    first_wave = [pending_inputs.record("conv_a", [_text_block(f"a{i}")]) for i in range(cap)]
    held = pending_inputs.resolve_matching_text("conv_a", f"a{cap - 1}", hold=True)
    assert held.matched is not None
    second_wave = [pending_inputs.record("conv_a", [_text_block(f"b{i}")]) for i in range(cap)]
    # The append failed: everything is unheld again, twice the cap in queue order.
    for entry in [*held.skipped, held.matched]:
        pending_inputs.restore("conv_a", entry)
    assert len(pending_inputs.snapshot_for("conv_a")) == 2 * cap

    drained = pending_inputs.resolve_matching_text("conv_a", f"b{cap - 1}")

    assert drained.matched is not None and drained.matched.pending_id == second_wave[-1]
    assert [entry.pending_id for entry in drained.skipped] == first_wave
    remaining = [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")]
    assert remaining == second_wave[:-1]


def test_pending_id_for_stable_id_finds_only_live_entries() -> None:
    """
    A queued entry is found by the web client's stable id so a resend can be
    answered without a second forward; a settled or unknown id finds nothing.
    """
    stable_id = "7f3a9c1e5b2d4f6a8c0e1d2b3a4f5c6d"
    content = [{"type": "input_text", "text": "hello"}]
    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) is None

    pending_id = pending_inputs.record("conv_a", content, stable_id=stable_id)
    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) == pending_id
    # Scoped to the conversation and to entries that carry a stable id.
    assert pending_inputs.pending_id_for_stable_id("conv_b", stable_id) is None
    pending_inputs.record("conv_a", content)
    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) == pending_id

    pending_inputs.resolve("conv_a", pending_id)
    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) is None


def test_mark_uncertain_keeps_jumped_over_entries_out_of_the_undelivered_set() -> None:
    """Entries queued during a positional drain are later drained as uncertain, not skipped."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    # A reformatted mirror matched nothing and drained the oldest entry.
    drained = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert drained is not None and drained.pending_id == first
    pending_inputs.mark_uncertain("conv_a")
    pending_inputs.release("conv_a", drained)
    third = pending_inputs.record("conv_a", [_text_block("third")])

    matched = pending_inputs.resolve_matching_text("conv_a", "third")

    assert matched.matched is not None and matched.matched.pending_id == third
    assert matched.skipped == []
    assert [entry.pending_id for entry in matched.uncertain] == [second]
    assert pending_inputs.snapshot_for("conv_a") == []


@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize("uncertain", [False, True])
def test_restoring_a_removed_entry_preserves_its_missing_record_disposition(
    hold: bool, uncertain: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An eviction or non-held drain must not turn an ambiguous receipt into a loss."""
    now = [100.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: now[0])
    first = pending_inputs.record("conv_a", [_text_block("first")])
    if uncertain:
        pending_inputs.mark_uncertain("conv_a")
    drained = pending_inputs.resolve_oldest("conv_a", hold=hold)
    assert drained is not None
    if hold:
        now[0] += pending_inputs._TTL_S + 1
    assert pending_inputs.snapshot_for("conv_a") == []

    pending_inputs.restore("conv_a", drained)
    later = pending_inputs.record("conv_a", [_text_block("later")])
    matched = pending_inputs.resolve_matching_text("conv_a", "later")

    assert matched.matched is not None and matched.matched.pending_id == later
    assert [entry.pending_id for entry in matched.uncertain] == ([first] if uncertain else [])
    assert [entry.pending_id for entry in matched.skipped] == ([] if uncertain else [first])
    assert pending_inputs.snapshot_for("conv_a") == []


def test_pending_ids_lists_queued_unheld_entries_in_queue_order() -> None:
    """The interrupt route reads the queue before it forwards the Stop."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])
    assert pending_inputs.pending_ids("conv_a") == [first, second]
    assert pending_inputs.pending_ids("conv_other") == []

    # An entry a persist in progress holds is already being mirrored.
    held = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert held is not None and held.pending_id == first
    assert pending_inputs.pending_ids("conv_a") == [second]


def test_interrupted_entry_jumped_over_by_a_later_match_is_uncertain_not_skipped() -> None:
    """A message the person cancelled with Stop must not be recorded as undelivered.

    The agent may never record it, so the next match that jumps over it would
    turn it into a ``native_prompt_not_recorded`` error. It drains quietly in
    ``uncertain`` instead; an unflagged lost message still comes back ``skipped``.
    """
    lost = pending_inputs.record("conv_a", [_text_block("lost")], created_by="a@example.com")
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    later = pending_inputs.record("conv_a", [_text_block("later")])

    pending_inputs.mark_interrupted("conv_a", [cancelled])
    matched = pending_inputs.resolve_matching_text("conv_a", "later")

    assert matched.matched is not None and matched.matched.pending_id == later
    assert [entry.pending_id for entry in matched.skipped] == [lost]
    assert [entry.pending_id for entry in matched.uncertain] == [cancelled]
    assert matched.uncertain[0].content == [_text_block("cancelled")]
    assert pending_inputs.pending_ids("conv_a") == []


def test_interrupted_entry_matched_by_its_own_text_drains_as_matched() -> None:
    """The race where the agent did record the message before the Stop landed.

    An exact text match on the flagged entry itself is the message arriving, so
    it drains like any other and the receipt names it.
    """
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")], stable_id="ab" * 16)
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained = pending_inputs.resolve_matching_text("conv_a", "cancelled")

    assert drained.matched is not None and drained.matched.pending_id == cancelled
    assert drained.matched.stable_id == "ab" * 16
    assert drained.skipped == []
    assert drained.uncertain == []
    assert pending_inputs.pending_ids("conv_a") == []


def test_resolve_matching_text_prefers_a_live_resend_over_an_interrupted_twin() -> None:
    """Stop, then resend the same text: the resend takes the mirror.

    The agent recorded the resend, not the cancelled copy. Matching the cancelled
    one first would leave the resend queued, to be called lost at the next match.
    """
    cancelled = pending_inputs.record("conv_a", [_text_block("continue")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])
    resend = pending_inputs.record("conv_a", [_text_block("continue")])

    drained = pending_inputs.resolve_matching_text("conv_a", "continue")

    assert drained.matched is not None and drained.matched.pending_id == resend
    # The cancelled twin drains quietly without shadowing the live resend.
    assert [entry.pending_id for entry in drained.uncertain] == [cancelled]
    assert drained.skipped == []
    assert pending_inputs.pending_ids("conv_a") == []


def test_late_claim_does_not_shadow_same_text_resend_after_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late old claim waits for its attempt evidence while a resend settles."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])

    original = pending_inputs.record("conv_a", [_text_block("continue")], runner_managed=True)
    assert pending_inputs.claim_runner_input("conv_a", original, "claim-a")
    pending_inputs.mark_interrupted("conv_a", [original])

    clock["t"] += pending_inputs._CLAIMED_TEXT_MATCH_TIMEOUT_S + 1.0
    resend = pending_inputs.record("conv_a", [_text_block("continue")], runner_managed=True)
    assert pending_inputs.claim_runner_input("conv_a", resend, "claim-b")

    matched = pending_inputs.resolve_matching_text("conv_a", "continue")

    assert matched.matched is not None and matched.matched.pending_id == resend
    assert matched.skipped == [] and matched.uncertain == []
    assert pending_inputs.pending_ids("conv_a") == [original]


def test_late_claim_is_excluded_from_request_dedup_and_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retained old claim cannot stand in for a different native request."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])

    pending_id = pending_inputs.record(
        "conv_a",
        [_text_block("old request")],
        admission_id="admission-old",
        runner_managed=True,
    )
    assert pending_inputs.claim_runner_input("conv_a", pending_id, "claim-old")
    clock["t"] += pending_inputs._CLAIMED_TEXT_MATCH_TIMEOUT_S + 1.0

    # The snapshot still carries the old bubble for late attempt-linked proof.
    assert pending_inputs.snapshot_for("conv_a")
    assert not pending_inputs.has_request_phase_pending("conv_a")
    assert pending_inputs.oldest_admission_id("conv_a") is None


def test_held_entry_still_counts_as_request_phase_pending() -> None:
    pending_id = pending_inputs.record("conv_a", [_text_block("held request")])
    held = pending_inputs.resolve_matching_text("conv_a", "held request", hold=True)

    assert held.matched is not None and held.matched.pending_id == pending_id
    assert pending_inputs.has_request_phase_pending("conv_a")


@pytest.mark.parametrize("with_attachment", [False, True])
def test_delayed_interrupted_echo_does_not_skip_a_live_message_before_a_resend(
    with_attachment: bool,
) -> None:
    content = [_text_block("continue")]
    mirror = "continue"
    if with_attachment:
        content.insert(0, {"type": "input_image", "url": "img://1"})
        mirror = "[Attached: /tmp/x.png]\n\ncontinue"
    cancelled = pending_inputs.record("conv_a", content)
    pending_inputs.mark_interrupted("conv_a", [cancelled])
    other = pending_inputs.record("conv_a", [_text_block("something else")])
    resend = pending_inputs.record("conv_a", content)

    delayed = pending_inputs.resolve_matching_text("conv_a", mirror)

    assert delayed.matched is not None and delayed.matched.pending_id == cancelled
    assert delayed.skipped == [] and delayed.uncertain == []
    assert pending_inputs.pending_ids("conv_a") == [other, resend]
    intervening = pending_inputs.resolve_matching_text("conv_a", "something else")
    assert intervening.matched is not None and intervening.matched.pending_id == other
    assert intervening.skipped == []
    latest = pending_inputs.resolve_matching_text("conv_a", mirror)
    assert latest.matched is not None and latest.matched.pending_id == resend
    assert latest.skipped == []
    assert pending_inputs.pending_ids("conv_a") == []


def test_resolve_matching_text_keeps_queue_order_when_the_first_twin_is_live() -> None:
    """The preference only reaches past a cancelled entry, not past a live one."""
    live = pending_inputs.record("conv_a", [_text_block("yes")])
    cancelled = pending_inputs.record("conv_a", [_text_block("yes")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained = pending_inputs.resolve_matching_text("conv_a", "yes")

    assert drained.matched is not None and drained.matched.pending_id == live
    assert drained.skipped == [] and drained.uncertain == []
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_resolve_matching_text_prefers_a_live_resend_behind_attachment_markers() -> None:
    """The marker-stripping pass makes the same choice as the exact pass."""
    image = {"type": "input_image", "url": "img://1"}
    mirror = "[Attached: /tmp/x.png]\n\nlook at this"
    cancelled = pending_inputs.record("conv_a", [image, _text_block("look at this")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])
    resend = pending_inputs.record("conv_a", [image, _text_block("look at this")])
    alone = pending_inputs.record("conv_b", [image, _text_block("look at this")])
    pending_inputs.mark_interrupted("conv_b", [alone])

    drained = pending_inputs.resolve_matching_text("conv_a", mirror)
    without_twin = pending_inputs.resolve_matching_text("conv_b", mirror)

    assert drained.matched is not None and drained.matched.pending_id == resend
    assert drained.skipped == []
    assert [entry.pending_id for entry in drained.uncertain] == [cancelled]
    # A cancelled entry with no live twin still matches: the agent did record it.
    assert without_twin.matched is not None and without_twin.matched.pending_id == alone


def test_mark_interrupted_leaves_entries_recorded_after_the_snapshot_alone() -> None:
    """A message sent right after Stop is a live one, not a cancelled one."""
    before_stop = pending_inputs.record("conv_a", [_text_block("before stop")])
    queued_at_stop = pending_inputs.pending_ids("conv_a")
    after_stop = pending_inputs.record("conv_a", [_text_block("after stop")])
    newest = pending_inputs.record("conv_a", [_text_block("newest")])

    pending_inputs.mark_interrupted("conv_a", queued_at_stop)

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [
        after_stop,
        newest,
    ]
    matched = pending_inputs.resolve_matching_text("conv_a", "newest")
    assert matched.matched is not None and matched.matched.pending_id == newest
    # The post-Stop message is still reported lost if the agent never records it.
    assert [entry.pending_id for entry in matched.skipped] == [after_stop]
    assert [entry.pending_id for entry in matched.uncertain] == [before_stop]


def test_mark_interrupted_skips_held_and_unknown_entries() -> None:
    """Only entries still queued and unheld are flagged; anything else is ignored."""
    held = pending_inputs.record("conv_a", [_text_block("held")])
    queued = pending_inputs.record("conv_a", [_text_block("queued")])
    drained = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert drained is not None and drained.pending_id == held

    pending_inputs.mark_interrupted("conv_a", [held, queued, "pending_unknown"])
    pending_inputs.mark_interrupted("conv_unknown", [held, queued])
    # The held entry is being mirrored, so the Stop did not cancel it: if its
    # persist is rolled back it returns to the queue as an ordinary entry.
    pending_inputs.restore("conv_a", drained)

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [held]
    assert pending_inputs.pending_ids("conv_a") == [held, queued]


def test_has_pending_and_snapshot_ignore_interrupted_entries() -> None:
    """A cancelled message neither keeps the session "working" nor redraws on reload."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    second = pending_inputs.record("conv_a", [_text_block("second")])

    pending_inputs.mark_interrupted("conv_a", [first])
    assert pending_inputs.has_pending("conv_a") is True
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [second]

    pending_inputs.mark_interrupted("conv_a", [second])
    assert pending_inputs.has_pending("conv_a") is False
    assert pending_inputs.snapshot_for("conv_a") == []
    # Neither is dropped: both are still queued for a later match to settle.
    assert pending_inputs.pending_ids("conv_a") == [first, second]


def test_interrupted_flag_survives_a_held_drain_that_is_restored() -> None:
    """A persist that does not land puts the flagged entries back still flagged."""
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    later = pending_inputs.record("conv_a", [_text_block("later")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    held = pending_inputs.resolve_matching_text("conv_a", "later", hold=True)
    assert held.matched is not None and held.matched.pending_id == later
    assert [entry.pending_id for entry in held.uncertain] == [cancelled]
    for entry in reversed([*held.uncertain, held.matched]):
        pending_inputs.restore("conv_a", entry)

    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv_a")] == [later]
    again = pending_inputs.resolve_matching_text("conv_a", "later")
    assert again.skipped == []
    assert [entry.pending_id for entry in again.uncertain] == [cancelled]


def test_interrupted_entry_still_answers_a_stable_id_retry() -> None:
    """A client retry of a cancelled send is answered with its queued entry.

    A second forward would run the prompt the person cancelled.
    """
    stable_id = "cd" * 16
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")], stable_id=stable_id)
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    assert pending_inputs.pending_id_for_stable_id("conv_a", stable_id) == cancelled
    assert pending_inputs.record("conv_a", [_text_block("cancelled")], stable_id=stable_id) == (
        cancelled
    )
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_resolve_oldest_skips_interrupted_entries() -> None:
    """A positional drain hands the mirror to a live entry, never to a cancelled one.

    Otherwise a message typed in the TUI would inherit the cancelled entry's
    attachments and author.
    """
    cancelled = pending_inputs.record(
        "conv_a", [_text_block("cancelled")], created_by="alice@example.com"
    )
    live = pending_inputs.record("conv_a", [_text_block("go on")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained = pending_inputs.resolve_oldest("conv_a", hold=True)

    assert drained is not None and drained.pending_id == live
    assert drained.created_by is None
    pending_inputs.release("conv_a", drained)
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_resolve_oldest_returns_none_when_only_interrupted_or_held_entries_remain() -> None:
    """With nothing live to guess at, the mirror is a plain committed message."""
    assert pending_inputs.resolve_oldest("conv_a") is None
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    live = pending_inputs.record("conv_a", [_text_block("live")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])
    taken = pending_inputs.resolve_oldest("conv_a", hold=True)
    assert taken is not None and taken.pending_id == live

    assert pending_inputs.resolve_oldest("conv_a") is None
    assert pending_inputs.resolve_oldest("conv_a", hold=True) is None
    # Nothing was dropped: a failed persist puts the held entry back.
    pending_inputs.restore("conv_a", taken)
    again = pending_inputs.resolve_oldest("conv_a")
    assert again is not None and again.pending_id == live
    assert pending_inputs.pending_ids("conv_a") == [cancelled]


def test_draining_until_none_settles_live_entries_and_leaves_interrupted_ones() -> None:
    """The ``/clear`` loop ends at the cancelled entries, which stay hidden until the TTL."""
    first = pending_inputs.record("conv_a", [_text_block("first")])
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    last = pending_inputs.record("conv_a", [_text_block("/clear")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    drained: list[str] = []
    while (entry := pending_inputs.resolve_oldest("conv_a")) is not None:
        drained.append(entry.pending_id)

    assert drained == [first, last]
    assert pending_inputs.pending_ids("conv_a") == [cancelled]
    assert pending_inputs.has_pending("conv_a") is False
    assert pending_inputs.snapshot_for("conv_a") == []


def test_interrupted_entries_expire_with_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled message nobody ever follows does not linger past the TTL."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])
    cancelled = pending_inputs.record("conv_a", [_text_block("cancelled")])
    pending_inputs.mark_interrupted("conv_a", [cancelled])

    clock["t"] = 1000.0 + pending_inputs._TTL_S - 0.1
    assert pending_inputs.pending_ids("conv_a") == [cancelled]

    clock["t"] = 1000.0 + pending_inputs._TTL_S + 0.1
    assert pending_inputs.pending_ids("conv_a") == []


@pytest.mark.parametrize("command", ["/probe-cmd", "!git status", "exit", "QUIT", ":wq"])
def test_queued_command_recorded_after_a_plain_follow_up_is_not_lost(command: str) -> None:
    """
    A command queued before a plain prompt can be recorded after it, or never.

    Claude folds the plain prompt in at the next tool call but holds a "/" or
    "!" command until the turn ends; an exit word quits without a record. So
    the older entry is not known lost.
    """
    pending_inputs.record("conv", [_text_block(command)], stable_id="a" * 32)
    pending_inputs.record("conv", [_text_block("plain follow-up")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text("conv", "plain follow-up", claude_commands=True)

    assert match.matched is not None
    assert match.skipped == []
    [uncertain] = match.uncertain
    assert uncertain.content == [_text_block(command)]


@pytest.mark.parametrize(
    ("older", "claude_commands"),
    [
        ("first plain", True),
        ("exit the loop early", True),
        # Only Claude Code runs these itself; another harness records them in order.
        ("!git status", False),
        ("exit", False),
    ],
)
def test_queued_plain_prompt_recorded_after_a_later_one_is_still_lost(
    older: str, claude_commands: bool
) -> None:
    """A plain older entry jumped over is still reported as lost."""
    pending_inputs.record("conv", [_text_block(older)], stable_id="a" * 32)
    pending_inputs.record("conv", [_text_block("second plain")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text(
        "conv", "second plain", claude_commands=claude_commands
    )

    [skipped] = match.skipped
    assert skipped.content == [_text_block(older)]
    assert match.uncertain == []


def test_skipped_runtime_notice_is_drained_as_uncertain_and_tracked_retired() -> None:
    """Skipped internal notices drain quietly and remember their retired identity."""
    notice_id = pending_inputs.record(
        "conv",
        [_text_block("[System: sub-agent worker finished (completed) — 1 result waiting.]")],
        stable_id="a" * 32,
        runtime_notice=True,
    )
    notice_attempt = str(
        pending_inputs.delivery_attributes_for("conv", notice_id)["delivery_attempt_id"]
    )
    # Reconstructing an evicted/removed runtime notice via restore preserves its flag.
    removed = pending_inputs.resolve("conv", notice_id, hold=False)
    assert removed is not None and removed.runtime_notice is True
    pending_inputs.reset_for_tests()
    pending_inputs.restore("conv", removed)
    assert pending_inputs.pending_ids("conv") == [notice_id]
    assert pending_inputs.snapshot_for("conv") == []

    peer_id = pending_inputs.record(
        "conv",
        [_text_block("[Peer message from session s1] check build")],
        peer_message_id="peer_1",
        runtime_notice=True,
    )
    peer_attempt = str(
        pending_inputs.delivery_attributes_for("conv", peer_id)["delivery_attempt_id"]
    )
    user_id = pending_inputs.record("conv", [_text_block("plain user prompt")])
    user_attempt = str(
        pending_inputs.delivery_attributes_for("conv", user_id)["delivery_attempt_id"]
    )
    pending_inputs.record("conv", [_text_block("later prompt")], stable_id="b" * 32)

    match = pending_inputs.resolve_matching_text("conv", "later prompt", claude_commands=True)

    assert match.matched is not None
    assert [entry.pending_id for entry in match.uncertain] == [notice_id]
    assert [entry.pending_id for entry in match.skipped] == [peer_id, user_id]
    assert pending_inputs.was_retired_runtime_notice(
        "conv", pending_id=notice_id, attempt_id=notice_attempt
    )
    assert pending_inputs.was_retired_runtime_notice("conv", stable_id="a" * 32)
    # A different attempt reusing the same stable_id must not inherit retirement.
    assert not pending_inputs.was_retired_runtime_notice(
        "conv", pending_id=notice_id, attempt_id="f" * 32, stable_id="a" * 32
    )
    assert not pending_inputs.was_retired_runtime_notice(
        "conv", pending_id=peer_id, attempt_id=peer_attempt
    )
    assert not pending_inputs.was_retired_runtime_notice(
        "conv", pending_id=user_id, attempt_id=user_attempt
    )


def _record_received_queue_input(
    conversation_id: str, content: list[dict], *, created_by: str | None = None
) -> str:
    pending_id = pending_inputs.record(
        conversation_id, content, created_by=created_by, native_harness="claude-native"
    )
    assert pending_inputs.claim_runner_input(conversation_id, pending_id, "claim")
    attempt = pending_inputs.delivery_attributes_for(conversation_id, pending_id)
    pending_inputs.mark_lifecycle(
        conversation_id,
        pending_id=pending_id,
        delivery_attempt_id=str(attempt["delivery_attempt_id"]),
        stage="native_turn_completed",
        input_received=True,
    )
    return pending_id


def _queue_ops(*records: tuple[str, str, str]) -> list[pending_inputs.QueueOperation]:
    return [
        pending_inputs.QueueOperation(operation=operation, content=content, timestamp=timestamp)
        for operation, content, timestamp in records
    ]


def test_terminal_edit_of_a_queued_message_replaces_its_text() -> None:
    first = _record_received_queue_input("conv", [_text_block("Then summarize")])

    [edit] = pending_inputs.apply_queue_operations(
        "conv",
        _queue_ops(("popAll", "Then summarize", "t1"), ("enqueue", "Then summarize logs", "t2")),
    )

    assert edit == pending_inputs.QueueEdit(first, [_text_block("Then summarize logs")])
    assert pending_inputs.snapshot_for("conv")[0]["content"] == [
        _text_block("Then summarize logs")
    ]
    assert pending_inputs.resolve_matching_text("conv", "Then summarize logs").matched is not None


@pytest.mark.parametrize("second_pop_at", ["t1", "t1.001"], ids=["same-ms", "next-ms"])
def test_terminal_edit_of_two_queued_messages_merges_them_into_the_first(
    second_pop_at: str,
) -> None:
    first = _record_received_queue_input("conv", [_text_block("first")])
    second = _record_received_queue_input("conv", [_text_block("second")])

    [edit] = pending_inputs.apply_queue_operations(
        "conv",
        _queue_ops(
            ("popAll", "first", "t1"),
            ("popAll", "second", second_pop_at),
            ("enqueue", "first\nsecond!", "t2"),
        ),
    )

    assert edit.pending_id == first
    assert edit.merged_pending_ids == [second]
    assert pending_inputs.pending_ids("conv") == [first]


@pytest.mark.parametrize("kept", ["first", "second"])
def test_terminal_draft_cut_to_one_queued_message_retires_the_others(kept: str) -> None:
    ids = {
        text: _record_received_queue_input("conv", [_text_block(text)])
        for text in ("first", "second")
    }
    [deleted] = [text for text in ids if text != kept]

    [edit] = pending_inputs.apply_queue_operations(
        "conv",
        _queue_ops(("popAll", "first", "t1"), ("popAll", "second", "t1"), ("enqueue", kept, "t2")),
    )

    assert edit == pending_inputs.QueueEdit(ids[kept], [_text_block(kept)], [ids[deleted]])
    later = _queue_ops(("enqueue", "typed later", "t3"))
    assert pending_inputs.apply_queue_operations("conv", later) == []
    match = pending_inputs.resolve_matching_text("conv", kept)
    assert match.matched is not None
    assert match.matched.pending_id == ids[kept]
    assert match.skipped == []


def test_a_later_up_press_forgets_prompts_left_from_an_earlier_one() -> None:
    first = _record_received_queue_input("conv", [_text_block("first")])
    second = _record_received_queue_input("conv", [_text_block("second")])
    assert pending_inputs.apply_queue_operations(
        "conv",
        _queue_ops(
            ("popAll", "first", "t1"), ("popAll", "second", "t1"), ("enqueue", "second", "t2")
        ),
    ) == [pending_inputs.QueueEdit(second, [_text_block("second")], [first])]
    assert pending_inputs.pending_ids("conv") == [second]

    [edit] = pending_inputs.apply_queue_operations(
        "conv", _queue_ops(("popAll", "second", "t3"), ("enqueue", "second!", "t4"))
    )

    assert edit == pending_inputs.QueueEdit(second, [_text_block("second!")])


@pytest.mark.parametrize("marker", ["", "[Attached: /tmp/x.png]\n\n"], ids=["bare", "marked"])
def test_terminal_edit_keeps_the_queued_messages_attachments(marker: str) -> None:
    image = {"type": "input_image", "image_url": "data:image/png;base64,AA=="}
    _record_received_queue_input("conv", [image, _text_block("describe")])

    [edit] = pending_inputs.apply_queue_operations(
        "conv",
        _queue_ops(
            ("popAll", f"{marker}describe", "t1"), ("enqueue", f"{marker}describe it", "t2")
        ),
    )

    assert edit.content == [image, _text_block("describe it")]


@pytest.mark.parametrize(
    "records",
    [
        [("popAll", "queued", "t1"), ("enqueue", "queued", "t2")],
        [("enqueue", "typed in the terminal", "t1")],
        [("popAll", "typed in the terminal", "t1"), ("enqueue", "typed and edited", "t2")],
    ],
    ids=["requeued-unchanged", "new-terminal-prompt", "terminal-prompt-edited"],
)
def test_queue_records_without_an_edited_web_message_change_nothing(
    records: list[tuple[str, str, str]],
) -> None:
    _record_received_queue_input("conv", [_text_block("queued")])

    assert pending_inputs.apply_queue_operations("conv", _queue_ops(*records)) == []
    assert pending_inputs.snapshot_for("conv")[0]["content"] == [_text_block("queued")]


def test_queue_records_reported_twice_apply_once() -> None:
    _record_received_queue_input("conv", [_text_block("one")])
    records = _queue_ops(("popAll", "one", "t1"), ("enqueue", "two", "t2"))
    pending_inputs.apply_queue_operations("conv", records)

    assert pending_inputs.apply_queue_operations("conv", records) == []
    assert pending_inputs.snapshot_for("conv")[0]["content"] == [_text_block("two")]


@pytest.mark.parametrize("plan_state", ["unsettled", "confirmed", "expired"])
def test_web_edit_resubmitted_one_by_one_edits_only_its_message(
    monkeypatch: pytest.MonkeyPatch, plan_state: str
) -> None:
    """Late records still edit only the planned message once its edit is settled or stale."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock["t"])
    first = _record_received_queue_input("conv", [_text_block("first")])
    second = _record_received_queue_input("conv", [_text_block("second")])
    third = _record_received_queue_input("conv", [_text_block("third")])
    assert (
        pending_inputs.plan_queued_edit(
            "conv", second, "second edited", author=None, attempt_id="edit-1"
        )
        == "second"
    )
    edits: list[pending_inputs.QueueEdit | None] = []
    if plan_state == "confirmed":
        edits.append(pending_inputs.confirm_queued_edit("conv", second, attempt_id="edit-1"))
    elif plan_state == "expired":
        clock["t"] += pending_inputs._PLANNED_EDIT_TTL_S + 1

    edits += pending_inputs.apply_queue_operations(
        "conv",
        _queue_ops(
            ("popAll", "first", "t1"),
            ("popAll", "second", "t1"),
            ("popAll", "third", "t1"),
            ("enqueue", "first", "t2"),
            ("enqueue", "second edited", "t3"),
            ("enqueue", "third", "t4"),
        ),
    )

    assert edits == [pending_inputs.QueueEdit(second, [_text_block("second edited")])]
    assert pending_inputs.pending_ids("conv") == [first, second, third]
    assert pending_inputs.confirm_queued_edit("conv", second, attempt_id="edit-1") is None


def test_a_settled_web_edit_can_be_planned_again() -> None:
    queued = _record_received_queue_input("conv", [_text_block("first")])
    pending_inputs.plan_queued_edit(
        "conv", queued, "first edited", author=None, attempt_id="edit-1"
    )

    with pytest.raises(pending_inputs.QueuedEditInProgress):
        pending_inputs.plan_queued_edit(
            "conv", queued, "first edited again", author=None, attempt_id="edit-1"
        )
    pending_inputs.cancel_queued_edit("conv", queued, attempt_id="edit-1")

    assert (
        pending_inputs.plan_queued_edit(
            "conv", queued, "first edited again", author=None, attempt_id="edit-2"
        )
        == "first"
    )
    assert pending_inputs.confirm_queued_edit("conv", queued, attempt_id="edit-1") is None
    pending_inputs.cancel_queued_edit("conv", queued, attempt_id="edit-1")
    assert pending_inputs.confirm_queued_edit(
        "conv", queued, attempt_id="edit-2"
    ) == pending_inputs.QueueEdit(queued, [_text_block("first edited again")])


def test_confirmed_web_edit_applies_before_its_queue_records_arrive_and_only_once() -> None:
    queued = _record_received_queue_input("conv", [_text_block("first")])
    pending_inputs.plan_queued_edit(
        "conv", queued, "first edited", author=None, attempt_id="edit-1"
    )

    edit = pending_inputs.confirm_queued_edit("conv", queued, attempt_id="edit-1")

    assert edit == pending_inputs.QueueEdit(queued, [_text_block("first edited")])
    late_records = _queue_ops(("popAll", "first", "t1"), ("enqueue", "first edited", "t2"))
    assert pending_inputs.apply_queue_operations("conv", late_records) == []
    assert pending_inputs.snapshot_for("conv")[0]["content"] == [_text_block("first edited")]


def test_web_edit_is_refused_for_a_missing_or_attachment_message_and_cancellable() -> None:
    image = {"type": "input_image", "image_url": "data:image/png;base64,AA=="}
    with_image = _record_received_queue_input("conv", [image, _text_block("describe")])
    plain = _record_received_queue_input("conv", [_text_block("plain")])

    assert (
        pending_inputs.plan_queued_edit(
            "conv", "pending_missing", "x", author=None, attempt_id="edit-1"
        )
        is None
    )
    assert (
        pending_inputs.plan_queued_edit("conv", with_image, "x", author=None, attempt_id="edit-1")
        is None
    )
    assert (
        pending_inputs.plan_queued_edit(
            "conv", plain, "plain edited", author=None, attempt_id="edit-1"
        )
        == "plain"
    )
    pending_inputs.cancel_queued_edit("conv", plain, attempt_id="edit-1")
    assert pending_inputs.confirm_queued_edit("conv", plain, attempt_id="edit-1") is None


def test_web_edit_is_refused_for_someone_elses_message() -> None:
    owners = _record_received_queue_input(
        "conv", [_text_block("first")], created_by="alice@example.com"
    )

    for editor in ("bob@example.com", None):
        with pytest.raises(pending_inputs.QueuedEditForbidden):
            pending_inputs.plan_queued_edit(
                "conv", owners, "first edited", author=editor, attempt_id="edit-1"
            )

    assert (
        pending_inputs.plan_queued_edit(
            "conv", owners, "first edited", author="alice@example.com", attempt_id="edit-1"
        )
        == "first"
    )


def test_web_edit_is_refused_while_another_queued_message_has_the_same_text() -> None:
    earlier = _record_received_queue_input("conv", [_text_block("Then  summarize")])
    later = _record_received_queue_input("conv", [_text_block("Then summarize")])

    with pytest.raises(pending_inputs.QueuedEditAmbiguous):
        pending_inputs.plan_queued_edit(
            "conv", later, "Then summarize the logs", author=None, attempt_id="edit-1"
        )
    pending_inputs.resolve("conv", earlier)

    assert (
        pending_inputs.plan_queued_edit(
            "conv", later, "Then summarize the logs", author=None, attempt_id="edit-1"
        )
        == "Then summarize"
    )


def test_queue_recovery_candidates_includes_acknowledged_runtime_notices() -> None:
    followup_id = _record_received_queue_input("conv", [_text_block("Run tests")])
    followup_attempt = str(
        pending_inputs.delivery_attributes_for("conv", followup_id)["delivery_attempt_id"]
    )
    runtime_only_id = pending_inputs.record(
        "conv",
        [_text_block("[runtime notice only]")],
        native_harness="claude-native",
        runtime_notice=True,
        notice_item=False,
    )
    notice_only_id = pending_inputs.record(
        "conv",
        [_text_block("[notice item only]")],
        native_harness="claude-native",
        runtime_notice=False,
        notice_item=True,
    )
    for pid in (runtime_only_id, notice_only_id):
        assert pending_inputs.claim_runner_input("conv", pid, "claim")
        attempt = str(pending_inputs.delivery_attributes_for("conv", pid)["delivery_attempt_id"])
        pending_inputs.mark_lifecycle(
            "conv",
            pending_id=pid,
            delivery_attempt_id=attempt,
            stage="native_turn_completed",
            input_received=True,
        )
    runtime_attempt = str(
        pending_inputs.delivery_attributes_for("conv", runtime_only_id)["delivery_attempt_id"]
    )
    notice_attempt = str(
        pending_inputs.delivery_attributes_for("conv", notice_only_id)["delivery_attempt_id"]
    )

    visible = pending_inputs.snapshot_for("conv")
    assert [entry["pending_id"] for entry in visible] == [followup_id]
    for pid in (runtime_only_id, notice_only_id):
        assert (
            pending_inputs.plan_queued_edit(
                "conv", pid, "edited", author=None, attempt_id="edit-1"
            )
            is None
        )

    recoverable = pending_inputs.queue_recovery_candidates("conv")
    assert recoverable[pending_inputs.queue_prompt_fingerprint("Run tests")] == (
        followup_id,
        followup_attempt,
    )
    assert recoverable[pending_inputs.queue_prompt_fingerprint("[runtime notice only]")] == (
        runtime_only_id,
        runtime_attempt,
    )
    assert recoverable[pending_inputs.queue_prompt_fingerprint("[notice item only]")] == (
        notice_only_id,
        notice_attempt,
    )
