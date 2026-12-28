"""In-process index of un-consumed web-composer user messages.

Automatic retry entries are settled by their admitted input identity and do
not participate in ordinary text/FIFO matching.

Backs the optimistic "queued message" bubble for native-terminal
sessions (claude-native / codex-native) so it survives a client
re-bind. Ordinary native sends are forwarded into the vendor TUI before
the transcript forwarder mirrors them as history (see
``_dispatch_session_event_to_runner``). This index retains their pending
bubbles until that round-trip completes. Managed-startup inputs are also
saved in the conversation store; after restart, the server restores their
receipt matching here without submitting them again.

This index closes that window with the same shape the codebase already
uses for transient recovery state (:mod:`pending_elicitations`,
:mod:`inflight_text`):

* populated by the route layer on a native web message POST (via
  :func:`record`, before the runner forward), so the message is known
  server-side immediately;
* replayed into the cold-load snapshot (``GET /v1/sessions/{id}``) via
  :func:`snapshot_for`, so a (re)connecting client re-hydrates the
  bubble instead of showing nothing;
* drained when the transcript forwarder persists the matching user
  message (via :func:`resolve_matching_text`, falling back to
  :func:`resolve_oldest`), so the now-committed item doesn't
  double-render alongside a stale pending entry.

Unlike :mod:`pending_elicitations` / :mod:`inflight_text`, this index
is NOT populated through the :func:`session_stream.publish` chokepoint:
recording needs to return the new entry id to the POST handler (so the
sender can adopt it and dedupe cleanly), and draining needs to run at
the persist site so the ``session.input.consumed`` event can carry the
cleared id. Both are caller-driven, so the access is explicit.

Draining matches the mirrored text to its entry first and falls back to
FIFO order (oldest first). Native gives no id channel back through the
TUI to correlate the forwarded POST with the mirrored transcript item.
Position alone is not safe either: a pasted message the TUI never
recorded (a host that died mid-paste, a hook that failed closed) leaves
its entry at the head of the queue, and every later message would then
drain the wrong entry — the receipt names the previous message, clients
settle the wrong bubble, and the new message renders twice. So the
persist site drains the oldest entry whose text equals the mirror
(whitespace collapsed; for a message with attachments, the executor's
generated marker lines — one per file block — are dropped from the mirror
first) and reports the older entries it skipped, which the caller
persists as undelivered. Two queued messages with identical text drain in
queue order while their claims are inside the text-match window. A claim
retained past that window is omitted from text-only settlement and request-phase
lookups, but remains available for its own attempt-linked evidence until the
two-hour proof bound. A late claim that explains the text without a current
claimed match leaves the queue alone. Other text misses can drain the oldest
entry and mark the rest uncertain (:func:`mark_uncertain`): the drained receipt
may really have belonged to one of them, so a later match that jumps over them
drains them quietly instead of recording them as undelivered.

A message the person cancelled with Stop before the agent recorded it would
otherwise be recorded as undelivered at the next match. The interrupt route
flags every entry queued at that moment (:func:`mark_interrupted`): a later
match that jumps over one drains it quietly like an uncertain entry, and it
no longer counts as pending or replays in the snapshot. A mirror carrying its
own text still drains it normally, since the agent did record it after all,
unless a live entry has the same text (a resend after Stop): that one takes
the mirror. The positional drain (:func:`resolve_oldest`) never picks one.

The one imperfect case is interleaving a web-composer message with a
message typed directly in the TUI: the TUI message (which has no pending
entry and matches none) drains the oldest web entry, so that web bubble
briefly disappears and reappears once it persists. It self-heals; the
committed bubble always renders the just-persisted content regardless.

When an attachment-bearing web message is interleaved with direct TUI
input, :func:`resolve_oldest_for_mirrored_text` compares the visible text
after removing materialized attachment markers. A clear mismatch leaves
the web entry pending so its ordered content cannot overwrite the direct
terminal message. Plain text messages retain FIFO matching because native
transcripts may reformat quotes and whitespace.

Limitations (identical to :mod:`pending_elicitations`):

* In-memory only; multi-replica Omnigent deploys would each see their own
  slice. Session events are already process-affine (``session_stream``
  is in-process with no replay, and a session's runner relay + SSE
  subscribers live on one process), so this rides the same affinity.
* Ordinary native entries do not survive a server restart. Durable startup
  entries are restored from conversation items when a transcript arrives.
* :func:`record` caps unheld entries without a runner lease per conversation.
  A persist in progress keeps its held entries so it can restore them if the
  append fails. :func:`claim_runner_input` separately caps outstanding paste
  claims, including interrupted claims still awaiting settlement. A drain
  reports at most a cap's worth of skipped entries to bound each append.
* An image-only message has no text to match, so it drains by position;
  behind a stale head
  entry its image can land on the wrong message. This is the positional
  behavior that predates text matching, kept as a known limitation.

Claude Code lets the person pull queued prompts back into its composer with
Up, edit them, and queue the result again. Its transcript logs those moves as
``queue-operation`` records, which the forwarder reports here
(:func:`apply_queue_operations`) so the matching entry takes the edited text
and its bubble updates instead of keeping the text Claude no longer holds.

A forwarded message the vendor TUI never accepts (runner crash, dropped
keystrokes) is never persisted, so no mirror drains its entry. The next
text-matched mirror skips it (see :func:`resolve_matching_text`) and the
persist site records it as undelivered; :data:`_TTL_S` bounds a ghost no
later message follows: stale entries are evicted lazily on the next
:func:`record` / :func:`snapshot_for` / :func:`resolve_oldest` for the
same conversation.

Forwarded shell commands can wait behind a native turn longer than the TTL.
Their identities remain matchable under the queue cap, but their active pending
lease still expires. Failure, rejection, or cancellation retires its shell input.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from cachetools import LRUCache, TTLCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities.conversation import PeerInputOrigin, message_label
from omnigent.inner.native_attachments import (
    ATTACHMENT_MARKER_STRIP_PATTERN,
    attachment_delivery_identity,
    needs_attachment_attempt,
    strip_attachment_attempt_marker,
)
from omnigent.native.input_diagnostics import input_attributes, log_input_event

# Active pending work expires after ten minutes. Forwarded shell correlation
# survives that lease under the per-conversation cap for delayed mirrors.
_TTL_S: float = 600.0
# After granting the paste, the server cannot infer a read or loss from the
# turn ending, a missing receipt, or a reconnect. Keep the matchable identity
# for a fixed two hours from the claim so a late transcript can settle it.
_CLAIMED_INPUT_TIMEOUT_S = 2 * 60 * 60.0
# Legacy echoes carry text without a delivery identity. Restrict this
# fallback to the original claim timeout; extra time is for linked evidence.
_CLAIMED_TEXT_MATCH_TIMEOUT_S = 12 * 60.0

# Per-conversation cap for unheld entries without a runner lease, and a
# separate cap of the same size for claims awaiting settlement.
_MAX_ENTRIES_PER_CONVERSATION = 64

# One attachment reference line a native executor prepends to a pasted message
# ("[Attached: /tmp/x.png]", "[Attached file: …]", "[Attachment x could not be
# loaded]"), anchored to the start of the text. The matcher removes exactly as
# many of these as the queued message has file blocks, so a marker-like phrase
# the person typed is never mistaken for a generated one.
_ONE_LEADING_ATTACHMENT_MARKER_RE = re.compile(rf"^\s*(?:{ATTACHMENT_MARKER_STRIP_PATTERN})\s*")
_ATTACHMENT_BLOCK_TYPES = frozenset({"input_image", "input_file"})

# Applied queue-operation keys remembered per conversation, so a transcript
# region the forwarder re-reads after a failed post is not applied twice.
_MAX_APPLIED_QUEUE_OPERATIONS = 256

# How long an unsettled web edit blocks another edit of the same message.
_PLANNED_EDIT_TTL_S = 60.0

# Words Claude Code's composer treats as /exit when sent on their own.
_CLAUDE_EXIT_WORDS = frozenset({"exit", "quit", ":q", ":q!", ":wq", ":wq!"})

NativeInputCauseClass = Literal[
    "rejected_before_handoff",
    "rejected_by_native",
    "accepted_missing_native_record",
    "reconciliation_ambiguity",
    "interrupted_or_lifecycle",
    "unknown",
]
NativeInputDeliveryStage = Literal[
    "server_queued",
    "forward_requested",
    "forward_ambiguous",
    "forward_accepted",
    "native_turn_started",
    "native_turn_accepted",
    "native_turn_completed",
    "native_turn_failed",
    "native_turn_cancelled",
    "native_turn_incomplete",
    "rejected_before_handoff",
    "unknown",
]

_CAUSE_CLASSES = frozenset(
    {
        "rejected_before_handoff",
        "rejected_by_native",
        "accepted_missing_native_record",
        "reconciliation_ambiguity",
        "interrupted_or_lifecycle",
        "unknown",
    }
)
_DELIVERY_STAGES = frozenset(
    {
        "server_queued",
        "forward_requested",
        "forward_ambiguous",
        "forward_accepted",
        "native_turn_started",
        "native_turn_accepted",
        "native_turn_completed",
        "native_turn_failed",
        "native_turn_cancelled",
        "native_turn_incomplete",
        "rejected_before_handoff",
        "unknown",
    }
)
_DISPOSITION_CODE_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_DISPOSITION_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,256}")


def _now() -> float:
    """
    Return the current monotonic clock reading for TTL bookkeeping.

    Indirection point (not ``time.monotonic`` directly) so tests can
    advance the clock to exercise stale-entry eviction without a real
    sleep, and so the :class:`_Entry` default factory resolves the
    patched function at call time rather than binding the original.

    :returns: ``time.monotonic()`` seconds.
    """
    return time.monotonic()


@dataclass
class DrainedInput:
    """
    The pending entry drained by :func:`resolve_oldest`.

    :param pending_id: The drained entry's id, e.g. ``"pending_a1b2c3"``
        — echoed to clients as ``cleared_pending_id`` so they drop the
        matching optimistic bubble by id.
    :param content: The drained entry's message content blocks, e.g.
        ``[{"type": "input_image", "file_id": "file_x", "filename":
        "a.png"}, {"type": "input_text", "text": "hi"}]``. The caller
        merges the file blocks into the durably-persisted item, since
        the native transcript round-trip is text-only and would
        otherwise drop the image from history.
    :param created_by: Authenticated identity of the user who posted
        the message, e.g. ``"alice@example.com"``. ``None`` when the
        entry was recorded before this field was introduced or when
        the posting actor was unknown. Applied to the persisted item
        so ``session.input.consumed`` carries the correct author on
        all clients (including collaborators who never saw the
        optimistic bubble).
    :param origin: What sent the message when no human typed it, e.g. ``"loop"``
        for a ``/loop`` run; ``None`` for typed input.
    :param interrupted: Whether the person interrupted the turn while this
        entry was queued. Preserved when the entry is restored so it remains
        hidden and settles quietly as an uncertain entry.
    :param uncertain: Whether a positional drain may already have mirrored
        this entry. Restore must preserve that evidence even after eviction.
    """

    pending_id: str
    content: list[dict[str, Any]]
    created_by: str | None = None
    origin: str | None = None
    stable_id: str | None = None
    background_titles_enabled: bool = True
    interrupted: bool = False
    # Reconstructed entries without original delivery metadata must remain unknown.
    input_enqueued_at_ms: int | None = None
    delivery_attempt_id: str | None = None
    last_delivery_stage: str = "unknown"
    cause_class: NativeInputCauseClass | None = None
    reason_code: str | None = None
    native_turn_id: str | None = None
    lifecycle_response_id: str | None = None
    admission_id: str | None = None
    uncertain: bool = False
    injected_prefix: str | None = None
    last_runner_renewal: float | None = None
    runner_claim_id: str | None = None
    sending_since_ms: int | None = None
    peer_message_id: str | None = None
    peer_origin: PeerInputOrigin | None = None
    runtime_notice: bool = False
    # The persisted mirror is a runtime notice (``MessageData.runtime_notice``).
    notice_item: bool = False
    claim_guard: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    native_harness: str | None = None
    native_handoff_completed: bool = False
    dismissed: bool = False
    agent_received: bool = False
    created_at: float | None = None
    retired: bool = False


@dataclass
class MatchedDrain:
    """
    Result from draining pending inputs up to a text-matched entry.

    :param matched: The entry whose text the mirror carried, or ``None``.
    :param skipped: Older entries the match jumped over that are known to be
        lost: no mirror of theirs can still arrive, so the caller records them
        as undelivered.
    :param uncertain: Older entries the match jumped over that are not known to
        be lost, so they are drained without being declared undelivered. Either
        they were queued when an unmatched mirror drained by position (that
        mirror may have been theirs, see :func:`mark_uncertain`), or the person
        interrupted the turn while they were queued and cancelled them (see
        :func:`mark_interrupted`).
    """

    matched: DrainedInput | None
    skipped: list[DrainedInput]
    uncertain: list[DrainedInput] = field(default_factory=list)
    match_method: str | None = None
    shared_text: bool = False
    same_text_successors: frozenset[str] = frozenset()


@dataclass
class _Entry:
    """
    One un-consumed web-composer user message.

    :param pending_id: Index-assigned id for this entry, e.g.
        ``"pending_a1b2c3"``. Returned by :func:`record`, surfaced in
        :func:`snapshot_for`, and echoed back as the cleared id by
        :func:`resolve_oldest` so the client can drop the bubble by
        id.
    :param content: The message content blocks exactly as POSTed, e.g.
        ``[{"type": "input_text", "text": "hi"}]`` (file blocks carry
        real ``file_id``s, since the client uploads before POSTing).
        Replayed verbatim into the snapshot.
    :param created_by: Authenticated identity of the posting actor,
        e.g. ``"alice@example.com"``. ``None`` when unknown. Persisted
        through to the committed item so ``session.input.consumed``
        carries the correct author on all clients.
    :param origin: What sent the message when no human typed it, e.g. ``"loop"``
        for a ``/loop`` run. Restored onto the committed item like ``created_by``.
    :param created_at: ``time.monotonic()`` timestamp at record time,
        used only for TTL eviction.
    :param held: ``True`` while a persist in progress has drained this entry
        with ``hold=True``: it keeps its slot and order, other drains skip
        it, and cap eviction leaves it alone until :func:`restore` (the
        persist did not land) or :func:`release` (it did) settles it.
    :param uncertain: ``True`` once an unmatched mirror drained by position
        while this entry was queued. That mirror may have been this entry's
        own, so a later match that jumps over it must not call it undelivered.
    :param interrupted: ``True`` once the person interrupted the session's turn
        while this entry was queued, so they cancelled it. It stops counting as
        pending, is left out of the snapshot, and a later match that jumps over
        it must not call it undelivered. A mirror of its own text still drains
        it normally: the agent did record it.
    """

    pending_id: str
    content: list[dict[str, Any]]
    created_by: str | None = None
    origin: str | None = None
    stable_id: str | None = None
    background_titles_enabled: bool = True
    # Lambda (not ``_now`` directly) so a monkeypatched ``_now`` is
    # resolved at construction time rather than bound at class def.
    created_at: float = field(default_factory=lambda: _now())
    held: bool = False
    last_runner_renewal: float | None = None
    runner_claim_id: str | None = None
    sending_since_ms: int | None = None
    uncertain: bool = False
    interrupted: bool = False
    input_enqueued_at_ms: int | None = field(default_factory=lambda: int(time.time() * 1000))
    delivery_attempt_id: str | None = field(default_factory=lambda: uuid.uuid4().hex)
    last_delivery_stage: str = "server_queued"
    cause_class: NativeInputCauseClass | None = None
    reason_code: str | None = None
    native_turn_id: str | None = None
    lifecycle_response_id: str | None = None
    admission_id: str | None = None
    injected_prefix: str | None = None
    peer_message_id: str | None = None
    peer_origin: PeerInputOrigin | None = None
    runtime_notice: bool = False
    notice_item: bool = False
    claim_guard: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    # A claimed paste or Codex's turn RPC confirmed this exact attempt.
    agent_received: bool = False
    native_harness: str | None = None
    native_handoff_completed: bool = False
    dismissed: bool = False
    retired: bool = False
    live_preview_published: bool = False


# Per-conversation mapping conversation_id → {pending_id: entry}. The
# inner dict is insertion-ordered (FIFO), which :func:`resolve_oldest`
# relies on to drain the oldest matching message first. Empty inner
# dicts are popped eagerly so the index doesn't accrete stale keys.
_pending: WorkspaceScopedCache[str, dict[str, _Entry]] = WorkspaceScopedCache()
_evicted_live_dismissals: WorkspaceScopedCache[tuple[str, str], bool] = WorkspaceScopedCache(
    lambda: TTLCache(maxsize=4096, ttl=_TTL_S, timer=_now)
)


@dataclass
class _WebMirror:
    """A transcript match alone does not prove Codex accepted the web send."""

    item_id: str
    attempt_id: str
    received: bool
    content_digest: bytes
    retry_waiting: bool = False


_web_mirrors: WorkspaceScopedCache[tuple[str, str], _WebMirror] = WorkspaceScopedCache(
    lambda: TTLCache(maxsize=4096, ttl=_TTL_S, timer=_now)
)


# The value lists already-queued successors eligible for legacy source-less
# matching. An empty set blocks text-only attribution for every successor.
_unconfirmed_input_texts: WorkspaceScopedCache[tuple[str, str], frozenset[str]] = (
    WorkspaceScopedCache(lambda: TTLCache(maxsize=4096, ttl=_TTL_S, timer=_now))
)
# Recently retired internal runtime notices, so late or replayed runner
# failure events (including 24h prompt-wait expiries from older runners)
# do not fall through into user-facing delivery error cards.
_RETIRED_RUNTIME_NOTICE_TTL_S = 48 * 60 * 60.0
_retired_runtime_notices: WorkspaceScopedCache[tuple[str, str, str, str], bool] = (
    WorkspaceScopedCache(
        lambda: TTLCache(maxsize=8192, ttl=_RETIRED_RUNTIME_NOTICE_TTL_S, timer=_now)
    )
)
_lock = threading.Lock()


@dataclass(frozen=True)
class QueueOperation:
    """
    One Claude Code prompt-queue record reported by the transcript forwarder.

    :param operation: ``"enqueue"``, ``"popAll"`` or ``"popOne"``.
    :param content: The queued prompt text, e.g. ``"Then summarize"``.
    :param timestamp: Claude's ISO timestamp for the record, e.g.
        ``"2026-11-05T09:45:15.794Z"``. Up pops every queued prompt in one
        batch that shares a timestamp.
    """

    operation: str
    content: str
    timestamp: str = ""


@dataclass(frozen=True)
class QueueEdit:
    """
    A pending entry whose text changed because the queued prompt was edited.

    :param pending_id: The edited entry's id, e.g. ``"pending_a1b2c3"``.
    :param content: The entry's new content blocks.
    :param merged_pending_ids: Entries folded into this one, e.g. when Up
        pulled two queued prompts into one draft. They are no longer pending.
    """

    pending_id: str
    content: list[dict[str, Any]]
    merged_pending_ids: list[str] = field(default_factory=list)


class QueuedEditInProgress(RuntimeError):
    """An earlier web edit of the same queued message is still waiting on the pane."""


class QueuedEditForbidden(RuntimeError):
    """Someone other than the queued message's sender asked to edit it."""


class QueuedEditAmbiguous(RuntimeError):
    """Another queued message has the same text, so the pane edit could change either."""


@dataclass
class _QueueMirror:
    """Per-conversation view of the prompts Up moved out of Claude's queue."""

    # (whitespace-collapsed text, pending id or None for a prompt typed in the TUI)
    popped: list[tuple[str, str | None]] = field(default_factory=list)
    # Whether the last applied record was a popAll, i.e. one Up press is still popping
    popping: bool = False
    applied: deque[tuple[str, str, str, int]] = field(default_factory=deque)
    # pending id -> latest web edit text, kept while the entry is queued to attribute late records
    planned_edits: dict[str, str] = field(default_factory=dict)
    # pending id -> identity and start time of its current web edit
    edits_in_flight: dict[str, tuple[str, float]] = field(default_factory=dict)
    recovery: dict[str, tuple[str, dict[str, tuple[str, str]]]] = field(default_factory=dict)
    # Whether the current Up batch is a web edit's, which queues each popped prompt again
    web_batch: bool = False
    # When a web edit was confirmed before its Up records were reported
    unreported_web_edit_at: float | None = None


_queue_mirrors: WorkspaceScopedCache[str, _QueueMirror] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)


def _is_late_claimed_entry(entry: _Entry, now: float) -> bool:
    """Whether a claimed entry is retained only for attempt-linked proof."""
    return entry.runner_claim_id is not None and (
        entry.last_runner_renewal is None
        or now - entry.last_runner_renewal >= _CLAIMED_TEXT_MATCH_TIMEOUT_S
    )


def _awaits_shell_mirror(entry: _Entry) -> bool:
    """Expiry cannot recall a shell already queued behind a native turn."""
    return (
        not entry.interrupted
        and bool(_shell_command_text(entry.content))
        and entry.last_delivery_stage
        in {
            "forward_accepted",
            "native_turn_started",
            "native_turn_accepted",
            "native_turn_completed",
            "native_turn_failed",
        }
        and entry.cause_class not in {"rejected_before_handoff", "rejected_by_native"}
    )


def _active_entries(entries: dict[str, _Entry], now: float) -> Iterable[tuple[str, _Entry]]:
    """Apply the visibility lease while claimed prompts await settlement."""
    return (
        (pending_id, entry)
        for pending_id, entry in entries.items()
        if not entry.retired
        and (
            now - entry.created_at <= _TTL_S
            or (entry.runner_claim_id is not None and not _shell_command_text(entry.content))
            # A runner-owned input stays visible while the runner keeps renewing its lease.
            or (
                entry.last_runner_renewal is not None
                and now - entry.last_runner_renewal < _TTL_S
                and not _shell_command_text(entry.content)
            )
        )
    )


def _record_evicted_live_preview(
    conversation_id: str,
    pending_id: str,
    entry: _Entry | None,
    evicted_live_ids: list[str] | None,
) -> None:
    if entry is None or not entry.live_preview_published:
        return
    if evicted_live_ids is not None:
        evicted_live_ids.append(pending_id)
    else:
        _evicted_live_dismissals[(conversation_id, pending_id)] = True


def _evict_stale_locked(
    conversation_id: str,
    now: float,
    *,
    evicted_live_ids: list[str] | None = None,
) -> None:
    """
    Drop expired entries, except forwarded shells still awaiting their mirror.

    Caller must hold :data:`_lock`. Pops the conversation key entirely
    once its last entry is evicted so :func:`snapshot_for` returns an
    empty list cleanly.

    :param conversation_id: Conversation/session id to sweep,
        e.g. ``"conv_abc123"``.
    :param now: Current ``time.monotonic()`` value to compare against.
    :param evicted_live_ids: Optional list collecting evicted entries whose
        live preview was published.
    """
    entries = _pending.get(conversation_id)
    if entries is None:
        return
    # Runner-owned entries and forwarded shells awaiting their mirror are settled elsewhere.
    stale = [
        pid
        for pid, entry in entries.items()
        if (
            entry.last_runner_renewal is None
            or (entry.interrupted and entry.runner_claim_id is None)
        )
        and now - entry.created_at > _TTL_S
        and not _awaits_shell_mirror(entry)
    ]
    for pid in stale:
        entry = entries[pid]
        _record_evicted_live_preview(conversation_id, pid, entry, evicted_live_ids)
        # A held entry's persist writes its same-text record (see release).
        _settle_locked(conversation_id, entries, pid, delivery_confirmed=entry.held)


def make_pending_id(conversation_id: str, stable_id: str | None = None) -> str:
    """Give durable and transient copies of one input the same session-scoped id."""
    identifier = (
        uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent:pending-input:{conversation_id}:{stable_id}")
        if stable_id is not None
        else uuid.uuid4()
    )
    return f"pending_{identifier.hex}"


def record(
    conversation_id: str,
    content: list[dict[str, Any]],
    created_by: str | None = None,
    stable_id: str | None = None,
    *,
    background_titles_enabled: bool = True,
    admission_id: str | None = None,
    injected_prefix: str | None = None,
    runner_managed: bool = False,
    native_harness: str | None = None,
    peer_message_id: str | None = None,
    peer_origin: PeerInputOrigin | None = None,
    runtime_notice: bool = False,
    notice_item: bool = False,
    claim_guard: Callable[[], bool] | None = None,
    origin: str | None = None,
    evicted_live_ids: list[str] | None = None,
) -> str:
    """
    Record an un-consumed web-composer user message.

    Called by the route layer for a native-terminal session's web
    message POST, before forwarding to the runner, so the message is
    known server-side immediately and a (re)connecting client can
    replay it via :func:`snapshot_for`. Roll back with :func:`resolve`
    if the forward fails.

    :param conversation_id: Conversation/session id the message was
        posted to, e.g. ``"conv_abc123"``.
    :param content: Message content blocks as POSTed, e.g.
        ``[{"type": "input_text", "text": "hi"}]``.
    :param created_by: Authenticated identity of the posting actor,
        e.g. ``"alice@example.com"``. ``None`` when unknown. Stored
        so :func:`resolve_oldest` can apply it to the persisted item
        and broadcast it via ``session.input.consumed``.
    :param stable_id: Stable 32-char hex id assigned by the web client to this
        logical message submit. When set, the transcript forwarder uses it
        directly as the persisted item's id so the store-level append is
        idempotent across client retries. ``None`` for clients that do not
        send one.
    :param notice_item: The message is a runtime notice; a text-matched
        mirror persists with ``MessageData.runtime_notice``.
    :param origin: What sent the message when no human typed it, e.g. ``"loop"``
        for a ``/loop`` run, kept so the committed item carries it. A malformed
        one is dropped, as on a stored message.
    :returns: The index-assigned pending id, e.g. ``"pending_a1b2c3"``.

    Beyond :data:`_MAX_ENTRIES_PER_CONVERSATION` unheld entries without a
    runner lease, evict the oldest of those entries. Held entries and entries
    with a runner lease settle through their respective owners.
    """
    with _lock:
        _evict_stale_locked(conversation_id, _now(), evicted_live_ids=evicted_live_ids)
        # If a live entry already carries this stable_id, return its pending_id
        # without creating a new entry — the runner already received this message
        # and re-dispatching it would duplicate the turn.
        if stable_id is not None:
            for existing in _pending.get(conversation_id, {}).values():
                if existing.stable_id == stable_id:
                    return existing.pending_id
        pending_id = make_pending_id(conversation_id, stable_id)
        entry = _Entry(
            pending_id=pending_id,
            content=copy.deepcopy(content),
            created_by=created_by,
            # The mirror copies this onto the stored message past its validator.
            origin=message_label(origin),
            stable_id=stable_id,
            background_titles_enabled=background_titles_enabled,
            admission_id=admission_id,
            injected_prefix=injected_prefix,
            last_runner_renewal=_now() if runner_managed else None,
            native_harness=native_harness,
            peer_message_id=peer_message_id,
            peer_origin=peer_origin,
            runtime_notice=runtime_notice,
            notice_item=notice_item,
            claim_guard=claim_guard,
        )
        entries = _pending.setdefault(conversation_id, {})
        entries[pending_id] = entry
        _evict_beyond_cap(conversation_id, entries, evicted_live_ids=evicted_live_ids)
    return pending_id


def runner_accepted_ids(conversation_id: str) -> set[str]:
    """Capture already-forwarded ids before opening a runner stream."""
    with _lock:
        return {
            entry.pending_id
            for entry in _pending.get(conversation_id, {}).values()
            if entry.last_runner_renewal is not None
            and not entry.interrupted
            and (
                entry.last_delivery_stage not in {"server_queued", "forward_requested"}
                or entry.runner_claim_id is not None
            )
            and (
                entry.runner_claim_id is None
                or (entry.runtime_notice and entry.native_harness is None)
            )
        }


def enable_runner_lease(conversation_id: str, pending_id: str) -> None:
    """Activate lease settlement after a claim-capable runner accepts the forward."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is not None and not entry.held and not entry.interrupted:
            if entry.last_runner_renewal is None:
                entry.last_runner_renewal = entry.created_at


def claim_runner_input(
    conversation_id: str,
    pending_id: str,
    claim_id: str,
    *,
    expected_attempt_id: str | None = None,
) -> bool:
    """Grant one runner attempt the right to paste while its lease is live."""
    # Policy reads use the store, never hold the pending-input lock during I/O.
    with _lock:
        observed = _pending.get(conversation_id, {}).get(pending_id)
        if observed is None or (
            expected_attempt_id is not None and observed.delivery_attempt_id != expected_attempt_id
        ):
            return False
    if observed.claim_guard is not None and not observed.claim_guard():
        return False
    with _lock:
        entries = _pending.get(conversation_id, {})
        entry = entries.get(pending_id)
        if entry is None or entry is not observed or entry.held or entry.interrupted:
            return False
        if expected_attempt_id is not None and entry.delivery_attempt_id != expected_attempt_id:
            return False
        now = _now()
        last_renewal = entry.last_runner_renewal
        if last_renewal is None:
            last_renewal = entry.created_at
        if entry.runner_claim_id is not None:
            return (
                entry.runner_claim_id == claim_id and now - last_renewal < _CLAIMED_INPUT_TIMEOUT_S
            )
        if now - last_renewal >= _TTL_S:
            return False
        # Refuse before pasting rather than evict a claim that may still have
        # a delayed transcript receipt. Duplicate claims use their existing slot.
        outstanding_claims = sum(other.runner_claim_id is not None for other in entries.values())
        if outstanding_claims >= _MAX_ENTRIES_PER_CONVERSATION:
            return False
        entry.runner_claim_id = claim_id
        entry.last_runner_renewal = now
        entry.sending_since_ms = entry.input_enqueued_at_ms
        return True


def runner_input_is_claimed(conversation_id: str, pending_id: str) -> bool:
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        return entry is not None and entry.runner_claim_id is not None


def _agent_received(entry: _Entry) -> bool:
    # A running turn may keep a received input queued until its next step,
    # when the mirror lands; later lifecycle stages do not undo the receipt.
    return entry.agent_received


def agent_received(conversation_id: str, pending_id: str) -> DrainedInput | None:
    """Return an input once its native agent confirmed handoff, else ``None``."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        return _drained_input(entry) if entry is not None and _agent_received(entry) else None


def _can_dismiss(entry: _Entry) -> bool:
    return (
        (entry.agent_received or entry.native_handoff_completed)
        and not entry.interrupted
        and not entry.dismissed
        and not entry.runtime_notice
        and entry.peer_message_id is None
    )


def dismissible_input(conversation_id: str, pending_id: str) -> DrainedInput | None:
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        return _drained_input(entry) if entry is not None and _can_dismiss(entry) else None


def dismiss_from_chat(
    conversation_id: str, pending_id: str
) -> Literal["dismissed", "absent", "waiting"]:
    """Hide a handed-off bubble while retaining its metadata for the native mirror."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is None or entry.dismissed:
            return "absent"
        if not _can_dismiss(entry):
            return "waiting"
        entry.dismissed = True
        return "dismissed"


def holds_peer_message(conversation_id: str, peer_message_id: str) -> bool:
    """Whether a live queued entry still carries this peer message to its runner."""
    with _lock:
        return any(
            entry.peer_message_id == peer_message_id
            and not entry.interrupted
            and (entry.held or entry.last_runner_renewal is not None)
            for entry in _pending.get(conversation_id, {}).values()
        )


def peer_origin_for(conversation_id: str, pending_id: str) -> PeerInputOrigin | None:
    """Keep the authenticated ordinary sender through a native runner wait."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        return entry.peer_origin if entry is not None else None


def peer_message_id_for(conversation_id: str, pending_id: str) -> str | None:
    """Return the peer record a queued entry carries, if any."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        return entry.peer_message_id if entry is not None else None


def unclaim_runner_input(conversation_id: str, pending_id: str, claim_id: str) -> None:
    """Withdraw a paste grant that was never answered to the runner."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is not None and entry.runner_claim_id == claim_id:
            entry.runner_claim_id = None


def renew_runner_inputs(
    conversation_id: str, held_ids: set[str], active_ids: set[str]
) -> dict[str, int | None]:
    """Renew the runner's live inputs and return their current sending timestamps."""
    now = _now()
    sending: dict[str, int | None] = {}
    with _lock:
        entries = _pending.get(conversation_id, {})
        for pending_id in held_ids:
            entry = entries.get(pending_id)
            if (
                entry is None
                or entry.held
                or entry.interrupted
                or entry.last_runner_renewal is None
            ):
                continue
            if entry.runner_claim_id is not None:
                sending[pending_id] = entry.sending_since_ms
                continue
            if now - entry.last_runner_renewal >= _TTL_S:
                continue
            entry.last_runner_renewal = now
            entry.sending_since_ms = (
                entry.input_enqueued_at_ms if pending_id in active_ids else None
            )
            sending[pending_id] = entry.sending_since_ms
    return sending


def runner_lease_remaining(conversation_id: str, pending_id: str) -> float | None:
    """Seconds until settlement. Stop still requires an outcome for claimed inputs."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if (
            entry is None
            or (entry.interrupted and entry.runner_claim_id is None)
            or entry.last_runner_renewal is None
        ):
            return None
        timeout = _CLAIMED_INPUT_TIMEOUT_S if entry.runner_claim_id is not None else _TTL_S
        return entry.last_runner_renewal + timeout - _now()


def set_injected_prefix(conversation_id: str, pending_id: str, prefix: str) -> bool:
    """Record the actual forwarded prefix without re-admitting a stable input."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is None or entry.held:
            return False
        entry.injected_prefix = prefix
        return True


def _evict_beyond_cap(
    conversation_id: str,
    entries: dict[str, _Entry],
    *,
    evicted_live_ids: list[str] | None = None,
) -> None:
    """
    Drop the oldest unheld entries until at most the cap remain unheld.

    Caller must hold :data:`_lock`. Insertion order is age order, so the first
    unheld keys go first and the entry just recorded (the newest) is never the
    victim, even when every other entry is held. Held entries belong to a
    persist in progress and keep their slot: discarding one would break the
    rollback that puts it back. They are a transient overlay of at most one
    persist's drain, so the queue never exceeds twice the cap.

    :param conversation_id: Session whose queue is capped.
    :param entries: One conversation's ``{pending_id: entry}`` map.
    :param evicted_live_ids: Optional list collecting evicted entries whose
        live preview was published.
    """
    unheld = [
        pid
        for pid, entry in entries.items()
        if not entry.held and entry.last_runner_renewal is None
    ]
    excess = len(unheld) - _MAX_ENTRIES_PER_CONVERSATION
    if excess <= 0:
        return
    for pending_id in unheld[:excess]:
        _record_evicted_live_preview(
            conversation_id, pending_id, entries.get(pending_id), evicted_live_ids
        )
        _settle_locked(conversation_id, entries, pending_id)


def consume_evicted_live_dismissal(conversation_id: str, pending_id: str) -> bool:
    """Consume an unnotified eviction mark for ``pending_id`` so rollback can dismiss it."""
    with _lock:
        return _evicted_live_dismissals.pop((conversation_id, pending_id), False)


def pending_id_for_stable_id(conversation_id: str, stable_id: str) -> str | None:
    """
    Return a recorded pending id, including retained shell correlation.

    Called by the native message route before it records a send. A stable id
    that is already queued is a client retry of a message the runner already
    received (the first response was lost in flight); forwarding it again
    would run the prompt twice, so the route answers with the queued entry.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param stable_id: The client's stable 32-char hex message id.
    :returns: The matching entry's pending id, or ``None`` when the message
        is not queued (never sent, already mirrored, or settled after a failure).
    """
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        for entry in _pending.get(conversation_id, {}).values():
            if entry.stable_id == stable_id:
                return entry.pending_id
    return None


def _content_digest(content: list[dict[str, Any]]) -> bytes:
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).digest()


def mirrored_web_retry(
    conversation_id: str, stable_id: str, content: list[dict[str, Any]]
) -> tuple[str, bool] | None:
    """Fence an exact retry even if the transcript beat the RPC receipt."""
    with _lock:
        mirror = _web_mirrors.get((conversation_id, stable_id))
    if mirror is None or mirror.content_digest != _content_digest(content):
        return None
    with _lock:
        if _web_mirrors.get((conversation_id, stable_id)) is not mirror:
            return None
        mirror.retry_waiting = not mirror.received
        return mirror.item_id, mirror.received


def settle_mirrored_retry(
    conversation_id: str, stable_id: str, attempt_id: str, *, received: bool
) -> bool:
    """Record a late verdict. Notify an outstanding retry only on actual acceptance."""
    with _lock:
        key = (conversation_id, stable_id)
        mirror = _web_mirrors.get(key)
        if mirror is None or mirror.attempt_id != attempt_id or mirror.received:
            return False
        if not received:
            _web_mirrors.pop(key)
            return False
        mirror.received = True
        return mirror.retry_waiting


def is_sdk_runtime_notice(conversation_id: str, pending_id: str) -> bool:
    """Whether ``pending_id`` tracks an SDK runtime notice awaiting turn completion."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        return entry is not None and entry.runtime_notice and entry.native_harness is None


def runtime_notice_is_queued(conversation_id: str, stable_id: str) -> bool:
    """Whether an internal runtime notice with ``stable_id`` is still queued."""
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        for entry in _pending.get(conversation_id, {}).values():
            if entry.stable_id == stable_id:
                return entry.runtime_notice and not entry.interrupted and not entry.dismissed
    return False


def retire_runtime_notice(conversation_id: str, stable_id: str) -> bool:
    """Drop an internal runtime notice from active queue and record it retired."""
    with _lock:
        entries = _pending.get(conversation_id)
        if not entries:
            return False
        matching = [
            entry.pending_id
            for entry in entries.values()
            if entry.runtime_notice
            and entry.peer_message_id is None
            and entry.stable_id == stable_id
        ]
        if not matching:
            return False
        for pending_id in matching:
            entry = entries.pop(pending_id, None)
            if entry is not None:
                _record_retired_runtime_notice_locked(conversation_id, entry)
        if not entries:
            _pending.pop(conversation_id, None)
        return True


def oldest_admission_id(conversation_id: str) -> str | None:
    """The admission carried by the oldest current native web input."""
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        return next(
            (
                entry.admission_id
                for entry in _pending.get(conversation_id, {}).values()
                if not entry.interrupted
                and not entry.held
                and not _is_late_claimed_entry(entry, now)
            ),
            None,
        )


def has_request_phase_pending(conversation_id: str) -> bool:
    """Whether a current web input should deduplicate a native request hook.

    A claimed entry beyond the text-only matching window remains in the index
    for its original attempt evidence, but it no longer represents the native
    request currently being evaluated.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        return any(
            not entry.interrupted and not _is_late_claimed_entry(entry, now)
            for entry in _pending.get(conversation_id, {}).values()
        )


def delivery_attributes(entry: DrainedInput | _Entry) -> dict[str, object]:
    """Return correlation and age without exposing the queued content or author."""
    attrs: dict[str, object] = dict(
        input_attributes(
            {
                "input_stable_id": entry.stable_id,
                "pending_id": entry.pending_id,
                "delivery_attempt_id": entry.delivery_attempt_id,
                "input_enqueued_at_ms": entry.input_enqueued_at_ms,
            }
        )
    )
    attrs["last_delivery_stage"] = entry.last_delivery_stage
    for key in ("cause_class", "reason_code", "native_turn_id", "lifecycle_response_id"):
        value = getattr(entry, key)
        if value is not None:
            attrs[key] = value
    if entry.input_enqueued_at_ms is not None:
        attrs["pending_age_ms"] = max(0, int(time.time() * 1000) - entry.input_enqueued_at_ms)
    return attrs


def delivery_attributes_for(conversation_id: str, pending_id: str) -> dict[str, object]:
    """Read one pending input's diagnostics without draining or changing its TTL."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        snapshot = copy.copy(entry) if entry is not None else None
    return delivery_attributes(snapshot) if snapshot is not None else {}


def mark_delivery_stage(
    conversation_id: str,
    pending_id: str,
    stage: Literal["forward_requested", "forward_ambiguous", "forward_accepted"],
) -> None:
    """Remember the latest server-observed stage while an input is still pending."""
    if stage not in {"forward_requested", "forward_ambiguous", "forward_accepted"}:
        log_input_event(
            logging.getLogger(__name__),
            "native_input_invalid_delivery_stage",
            session_id=conversation_id,
            attributes={"pending_id": pending_id},
        )
        return
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if entry is not None and entry.last_delivery_stage in {
            "server_queued",
            "forward_requested",
            "forward_ambiguous",
            "forward_accepted",
        }:
            entry.last_delivery_stage = stage


def mark_lifecycle(
    conversation_id: str,
    stable_id: str | None = None,
    *,
    pending_id: str | None = None,
    delivery_attempt_id: str | None = None,
    stage: NativeInputDeliveryStage,
    cause_class: NativeInputCauseClass | None = None,
    reason_code: str | None = None,
    native_turn_id: str | None = None,
    lifecycle_response_id: str | None = None,
    input_received: bool = False,
) -> str | None:
    """
    Attach one identity-linked runner lifecycle edge to a queued input.

    ``input_received`` records a native handoff for the named delivery attempt.
    Claude's paste receipt also requires a live claim.
    """
    identity = {
        key: value
        for key, value in {
            "input_stable_id": stable_id,
            "pending_id": pending_id,
            "delivery_attempt_id": delivery_attempt_id,
        }.items()
        if value is not None
    }
    if input_attributes(identity) != identity or stage not in _DELIVERY_STAGES:
        return None
    if stable_id is None and (pending_id is None or delivery_attempt_id is None):
        return None
    if cause_class is not None and cause_class not in _CAUSE_CLASSES:
        cause_class = None
    if reason_code is not None and not _DISPOSITION_CODE_RE.fullmatch(reason_code):
        reason_code = None
    if native_turn_id is not None and not _DISPOSITION_ID_RE.fullmatch(native_turn_id):
        native_turn_id = None
    if lifecycle_response_id is not None and not _DISPOSITION_ID_RE.fullmatch(
        lifecycle_response_id
    ):
        lifecycle_response_id = None
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        for entry in _pending.get(conversation_id, {}).values():
            if stable_id is not None and entry.stable_id != stable_id:
                continue
            if pending_id is not None and entry.pending_id != pending_id:
                continue
            if (
                delivery_attempt_id is not None
                and entry.delivery_attempt_id != delivery_attempt_id
            ):
                continue
            entry.last_delivery_stage = stage
            if _shell_command_text(entry.content) and stage in {
                "native_turn_failed",
                "native_turn_cancelled",
                "native_turn_incomplete",
                "rejected_before_handoff",
            }:
                entry.retired = True
            if cause_class is not None:
                entry.cause_class = cause_class
            if reason_code is not None:
                entry.reason_code = reason_code
            if native_turn_id is not None:
                entry.native_turn_id = native_turn_id
            if lifecycle_response_id is not None:
                entry.lifecycle_response_id = lifecycle_response_id
            if (
                input_received
                and delivery_attempt_id is not None
                and entry.runner_claim_id is not None
                and not entry.interrupted
                and entry.last_runner_renewal is not None
                # A lapsed claim waits for its cleanup to settle it as uncertain.
                and _now() - entry.last_runner_renewal < _CLAIMED_INPUT_TIMEOUT_S
            ):
                entry.agent_received = True
            if (
                stage == "native_turn_completed"
                and input_received
                and delivery_attempt_id is not None
                and entry.native_harness not in (None, "claude-native")
            ):
                entry.native_handoff_completed = True
                # Codex acknowledges turn/start or turn/steer directly, without
                # a paste claim. Its transcript mirror still settles the input.
                if (
                    entry.native_harness == "codex-native"
                    and not entry.interrupted
                    and not entry.dismissed
                    and not entry.retired
                    and not entry.runtime_notice
                    and not entry.notice_item
                    and entry.peer_message_id is None
                ):
                    entry.agent_received = True
            return entry.pending_id
    return None


def classify_missing_native_record(entry: DrainedInput) -> DrainedInput:
    """Classify a skipped input from its strongest identity-linked evidence."""
    if entry.cause_class is not None:
        return entry
    if entry.interrupted or entry.last_delivery_stage in {
        "native_turn_cancelled",
        "native_turn_incomplete",
    }:
        return replace(
            entry,
            cause_class="interrupted_or_lifecycle",
            reason_code=entry.reason_code or "turn_interrupted",
        )
    if entry.last_delivery_stage in {"native_turn_accepted", "native_turn_completed"}:
        return replace(
            entry,
            cause_class="accepted_missing_native_record",
            reason_code="completed_without_native_record",
        )
    if entry.reason_code is not None:
        reason_code = entry.reason_code
    elif entry.last_delivery_stage == "native_turn_started":
        reason_code = "native_turn_started_without_outcome"
    elif entry.last_delivery_stage == "native_turn_failed":
        reason_code = "native_turn_failed_without_record"
    elif entry.last_delivery_stage in {
        "forward_requested",
        "forward_ambiguous",
        "forward_accepted",
    }:
        reason_code = "no_identity_linked_lifecycle"
    else:
        reason_code = "missing_delivery_evidence"
    return replace(entry, cause_class="unknown", reason_code=reason_code)


def resolve(conversation_id: str, pending_id: str, *, hold: bool = False) -> DrainedInput | None:
    """
    Drop a pending entry by id and return it.

    Called to roll back a :func:`record` whose runner forward failed (so a
    never-delivered message doesn't replay as a ghost bubble), and to settle
    the exact entry a failed native turn named. Idempotent: dropping an
    unknown id is a no-op.

    :param conversation_id: Conversation/session id, e.g.
        ``"conv_abc123"``.
    :param pending_id: The id returned by :func:`record`, e.g.
        ``"pending_a1b2c3"``.
    :param hold: Keep the entry held for a subsequent settlement. An immediate
        removal records its text as unconfirmed.
    :returns: The dropped entry, or ``None`` when no entry had that id.
    """
    with _lock:
        entries = _pending.get(conversation_id)
        if entries is None:
            return None
        entry = entries.get(pending_id)
        if entry is None:
            return None
        if hold:
            if entry.held:
                return None
            entry.held = True
        else:
            _settle_locked(conversation_id, entries, pending_id)
        return _drained_input(entry)


def discard_refused_notice(conversation_id: str, pending_id: str, attempt_id: str) -> None:
    """Retire the named server notice before its lease can create a send error."""
    with _lock:
        entries = _pending.get(conversation_id, {})
        entry = entries.get(pending_id)
        if (
            entry is not None
            and entry.runtime_notice
            and entry.delivery_attempt_id == attempt_id
            and not entry.held
            and entry.runner_claim_id is None
            and not entry.agent_received
        ):
            _settle_locked(conversation_id, entries, pending_id)


def resolve_oldest(conversation_id: str, *, hold: bool = False) -> DrainedInput | None:
    """
    Drain the oldest pending entry (FIFO) and return it.

    Called at the persist site when a native user message mirrored back
    from the transcript matches no entry by text (see
    :func:`resolve_matching_text`): the transcript can reformat text in
    ways the match does not normalize, and leaving such a message pending
    would double-render it alongside its stale entry. Draining here is by
    insertion order — the oldest entry is the best remaining guess.

    Returns the drained entry (id + content) so the caller can echo the
    id to clients AND merge its file blocks into the durable item — the
    transcript is text-only, so the image would otherwise vanish from
    history. Returns ``None`` when nothing is pending — e.g. a message
    typed directly in the TUI on a session with no queued web messages;
    the caller then renders it as a plain committed item.

    An entry the person cancelled by interrupting (see
    :func:`mark_interrupted`) is never the guess: it would hand its
    attachments and author to a later message, or take the place of the
    entry a ``/clear`` means to settle.

    :param conversation_id: Conversation/session id the message was
        persisted on, e.g. ``"conv_abc123"``.
    :param hold: Keep the entry in place, marked held, instead of removing it;
        the caller settles it with :func:`release` once the persist landed or
        :func:`restore` if it did not. Entries already held are skipped.
    :returns: The drained :class:`DrainedInput`, or ``None`` when no
        entry was pending, or only held or interrupted ones remain.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id)
        if entries is None:
            return None
        # Insertion order = FIFO; the first live, unheld key is the oldest entry.
        oldest_id = next(
            (
                pid
                for pid, entry in _active_entries(entries, now)
                if not entry.held and not entry.interrupted
            ),
            None,
        )
        if oldest_id is None:
            return None
        entry = entries[oldest_id]
        if hold:
            entry.held = True
        else:
            _settle_locked(conversation_id, entries, oldest_id)
        return _drained_input(entry)


def mark_uncertain(conversation_id: str) -> None:
    """
    Flag every queued, unheld entry as possibly already mirrored.

    Called right after a mirror that matched no entry drained the oldest one
    by position. The mirror's true owner may be any entry still queued (its
    text was reformatted beyond what matching normalizes), so those entries
    can no longer be declared undelivered with confidence: a later match that
    jumps over them drains them as ``uncertain`` instead of ``skipped``.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    """
    with _lock:
        for entry in _pending.get(conversation_id, {}).values():
            if not entry.held:
                entry.uncertain = True


def resolve_oldest_for_mirrored_text(
    conversation_id: str,
    mirrored_text: str,
    *,
    hold: bool = False,
) -> DrainedInput | None:
    """Drain the FIFO head unless an attachment-bearing head clearly differs.

    Native terminals provide no correlation id. Plain pending messages retain
    the established FIFO behavior because transcript formatting may change
    them. Attachment-bearing messages need a stricter guard: merging their
    complete ordered content into unrelated direct-terminal text would replace
    that message. Materialized ``[Attached: ...]`` lines are removed before the
    comparison because the pending content already represents those files.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param mirrored_text: User-message text mirrored from the native
        transcript.
    :param hold: Keep the entry in place, marked held, instead of removing it;
        the caller settles it with :func:`release` once the persist landed or
        :func:`restore` if it did not. Entries already held are skipped.
    :returns: The drained :class:`DrainedInput`, or ``None`` when no entry
        was pending, only held or interrupted ones remain, or the
        attachment-bearing head clearly mismatched.
    """
    with _lock:
        _evict_stale_locked(conversation_id, _now())
        entries = _pending.get(conversation_id)
        if entries is None:
            return None
        # Insertion order = FIFO; the first live, unheld key is the oldest entry.
        oldest_id = next(
            (
                pid
                for pid, entry in entries.items()
                if not entry.held
                and not entry.interrupted
                and not entry.dismissed
                and entry.last_runner_renewal is None
                and not (
                    entry.injected_prefix
                    and entry.last_delivery_stage == "forward_ambiguous"
                    and not matches_injected_prefix_text(entry.injected_prefix, mirrored_text)
                )
            ),
            None,
        )
        if oldest_id is None:
            return None
        entry = entries[oldest_id]
        has_files = any(
            isinstance(block, dict) and block.get("type") in ("input_image", "input_file")
            for block in entry.content
        )
        if has_files:
            pending_text = _collapse_whitespace(_content_text(entry.content))
            observed_text = _collapse_whitespace(
                re.sub(ATTACHMENT_MARKER_STRIP_PATTERN, "", mirrored_text)
            )
            if pending_text != observed_text:
                return None
        if hold:
            entry.held = True
        else:
            _settle_locked(conversation_id, entries, oldest_id)
        return _drained_input(entry)


def pending_ids(conversation_id: str) -> list[str]:
    """
    Return the ids of the session's queued, unheld entries, oldest first.

    Lets the interrupt route note which messages were queued at the moment of
    the Stop, before it forwards the interrupt (see :func:`mark_interrupted`).

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :returns: Pending ids such as ``["pending_a1b2c3"]``; empty when nothing
        is queued.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        return [
            pending_id
            for pending_id, entry in _active_entries(_pending.get(conversation_id, {}), now)
            if not entry.held
        ]


def mark_interrupted(conversation_id: str, ids: Iterable[str]) -> None:
    """
    Flag entries the person cancelled by interrupting the session's turn.

    The agent may never record a message cancelled before it reached the
    transcript, so a later match that jumps over one drains it quietly instead
    of recording it as undelivered. Only entries still queued and unheld are
    flagged: one a mirror already took is settled, and one recorded after the
    ids were read (a message sent right after Stop) is not a cancelled one.
    Marking is per process, like the entries themselves.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param ids: Ids read with :func:`pending_ids` before the interrupt was
        forwarded, e.g. ``["pending_a1b2c3"]``.
    """
    with _lock:
        entries = _pending.get(conversation_id, {})
        for pending_id in ids:
            entry = entries.get(pending_id)
            if entry is not None and not entry.held:
                entry.interrupted = True


def restore(conversation_id: str, drained: DrainedInput) -> None:
    """
    Put a drained entry back into the pending queue.

    Compensation for a drain whose persist did not land (a deduplicated
    retry, or an append that raised): the entry belongs to a LATER mirror.
    An entry drained with ``hold=True`` never left the queue, so it is
    simply unheld in place, keeping its slot and order. One that is gone
    (drained without ``hold``, or evicted by the TTL meanwhile) returns to
    the FRONT, since it was the oldest when drained. Compensation never
    evicts: a queue that refilled meanwhile may exceed the cap by the
    restored entries until the next :func:`record` trims unheld ones.
    A reconstructed entry keeps its uncertainty so a later mirror cannot
    declare a possibly recorded message undelivered.

    :param conversation_id: Conversation/session id, e.g.
        ``"conv_abc123"``.
    :param drained: The entry returned by :func:`resolve_oldest` or
        :func:`resolve_matching_text`.
    """
    entry = _Entry(
        pending_id=drained.pending_id,
        content=copy.deepcopy(drained.content),
        created_by=drained.created_by,
        origin=drained.origin,
        stable_id=drained.stable_id,
        background_titles_enabled=drained.background_titles_enabled,
        interrupted=drained.interrupted,
        uncertain=drained.uncertain,
        input_enqueued_at_ms=drained.input_enqueued_at_ms,
        delivery_attempt_id=drained.delivery_attempt_id,
        last_delivery_stage=drained.last_delivery_stage,
        cause_class=drained.cause_class,
        reason_code=drained.reason_code,
        native_turn_id=drained.native_turn_id,
        lifecycle_response_id=drained.lifecycle_response_id,
        admission_id=drained.admission_id,
        injected_prefix=drained.injected_prefix,
        last_runner_renewal=drained.last_runner_renewal,
        runner_claim_id=drained.runner_claim_id,
        sending_since_ms=drained.sending_since_ms,
        peer_message_id=drained.peer_message_id,
        peer_origin=drained.peer_origin,
        runtime_notice=drained.runtime_notice,
        notice_item=drained.notice_item,
        claim_guard=drained.claim_guard,
        native_harness=drained.native_harness,
        native_handoff_completed=drained.native_handoff_completed,
        dismissed=drained.dismissed,
        agent_received=drained.agent_received,
        created_at=(
            drained.created_at
            if _shell_command_text(drained.content) and drained.created_at is not None
            else _now()
        ),
        retired=drained.retired,
    )
    with _lock:
        entries = _pending.get(conversation_id, {})
        current = entries.get(drained.pending_id)
        if current is not None:
            current.held = False
            return
        _pending[conversation_id] = {drained.pending_id: entry, **entries}


def _record_retired_runtime_notice_locked(conversation_id: str, entry: _Entry) -> None:
    if not entry.runtime_notice or entry.peer_message_id is not None:
        return
    if entry.delivery_attempt_id is not None:
        _retired_runtime_notices[
            (conversation_id, "attempt", entry.pending_id, entry.delivery_attempt_id)
        ] = True
    if entry.stable_id is not None:
        _retired_runtime_notices[(conversation_id, "stable", entry.stable_id, "")] = True


def was_retired_runtime_notice(
    conversation_id: str,
    *,
    pending_id: str | None = None,
    attempt_id: str | None = None,
    stable_id: str | None = None,
) -> bool:
    """Whether this delivery identity belongs to an already-retired runtime notice."""
    with _lock:
        if attempt_id is not None:
            return pending_id is not None and bool(
                _retired_runtime_notices.get((conversation_id, "attempt", pending_id, attempt_id))
            )
        if stable_id is not None:
            return bool(_retired_runtime_notices.get((conversation_id, "stable", stable_id, "")))
        return False


def _settle_locked(
    conversation_id: str,
    entries: dict[str, _Entry],
    pending_id: str,
    *,
    delivery_confirmed: bool = False,
    source_less_successors: frozenset[str] = frozenset(),
) -> None:
    entry = entries.pop(pending_id, None)
    if entry is not None:
        _record_retired_runtime_notice_locked(conversation_id, entry)
        if not delivery_confirmed:
            _record_unconfirmed_locked(conversation_id, entry.content, source_less_successors)
    if not entries:
        _pending.pop(conversation_id, None)


def _record_unconfirmed_locked(
    conversation_id: str, content: list[dict[str, Any]], source_less_successors: frozenset[str]
) -> None:
    bare_text = _bare_text(_content_text(content))
    if bare_text:
        key = (conversation_id, bare_text)
        previous = _unconfirmed_input_texts.get(key, source_less_successors)
        # An earlier unresolved settlement can only narrow the fallback.
        _unconfirmed_input_texts[key] = previous & source_less_successors


def release(
    conversation_id: str,
    drained: DrainedInput,
    *,
    delivery_confirmed: bool = False,
    confirmed_item_id: str | None = None,
    source_less_successors: frozenset[str] = frozenset(),
) -> None:
    """
    Drop a held entry whose persist landed.

    An entry the TTL evicted meanwhile is gone already; its same-text record,
    which the eviction left to this call, is still written when unconfirmed.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param drained: The entry returned by :func:`resolve_oldest` or
        :func:`resolve_matching_text` with ``hold=True``.
    :param delivery_confirmed: Whether the settlement identified this entry's
        own echo. Otherwise, its text alone cannot identify a later send.
    :param confirmed_item_id: Persisted web mirror to recheck on a late retry.
    :param source_less_successors: Same-text successors already queued when
        a source-less echo was persisted under this entry's stable id.
    """
    mirror = None
    if (
        delivery_confirmed
        and confirmed_item_id is not None
        and drained.native_harness == "codex-native"
        and drained.delivery_attempt_id is not None
        and not (drained.notice_item or drained.runtime_notice or drained.peer_message_id)
    ):
        mirror = _WebMirror(
            confirmed_item_id,
            drained.delivery_attempt_id,
            drained.agent_received,
            _content_digest(drained.content),
        )
    with _lock:
        entries = _pending.get(conversation_id)
        if entries is not None and drained.pending_id in entries:
            entry = entries[drained.pending_id]
            if (
                mirror is not None
                and drained.stable_id is not None
                and not entry.interrupted
                and entry.last_delivery_stage != "rejected_before_handoff"
            ):
                # The receipt may also have arrived during the store append.
                mirror.received |= entry.agent_received
                _web_mirrors[(conversation_id, drained.stable_id)] = mirror
            _settle_locked(
                conversation_id,
                entries,
                drained.pending_id,
                delivery_confirmed=delivery_confirmed,
                source_less_successors=source_less_successors,
            )
        elif not delivery_confirmed:
            _record_unconfirmed_locked(conversation_id, drained.content, source_less_successors)


def matches_unconfirmed_input_text(
    conversation_id: str, text: str, *, source_less_pending_id: str | None = None
) -> bool:
    """Text alone can rule out a reliable match, but cannot establish delivery."""
    with _lock:
        successors = _unconfirmed_input_texts.get((conversation_id, _bare_text(text)))
        return successors is not None and source_less_pending_id not in successors


def resolve_matching_text(
    conversation_id: str,
    text: str,
    *,
    hold: bool = False,
    shell_command: bool = False,
    claude_commands: bool = False,
    echo_spellings: tuple[str, ...] = (),
    expired_receipts: list[list[dict[str, Any]]] | None = None,
) -> MatchedDrain:
    """
    Drain through the first pending entry whose text matches ``text``.

    If an earlier web message was injected but the TUI never recorded it (it
    errored, the host died mid-paste, a hook failed closed), FIFO draining
    would consume that lost entry when the next recorded message is mirrored
    and name it in ``session.input.consumed`` — every client would settle the
    wrong bubble. Matching the mirrored text selects the right entry and
    returns the older skipped entries so the caller can surface them as
    undelivered web messages.

    Identical texts match in queue order, except that an entry the person
    cancelled by interrupting yields to a later live one with the same text
    when no other live input intervenes. Otherwise, a delayed pre-Stop echo
    could incorrectly declare the intervening message lost.
    Shells prefer non-retired matches, including ones held for persistence;
    retired correlation is a fallback only when no such match exists.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param text: User-message text mirrored from the native transcript.
    :param shell_command: Match a command without its ``!`` prefix and leave
        all older inputs queued; shell mirrors cannot establish prompt loss.
    :param claude_commands: The session runs Claude Code, so its own commands
        (``!`` shell commands and bare exit words) are not known lost either
        when a later match jumps over them; see :func:`_is_command_entry`.
    :param echo_spellings: Equivalent command lines to check for late-claim
        ambiguity before settling a match for ``text``.
    :param expired_receipts: Durable content of submissions whose receipts expired.
    :param hold: Keep the matched and skipped entries in place, marked held,
        instead of removing them; the caller settles each with
        :func:`release` or :func:`restore`. Entries already held are skipped.
    :returns: Matched entry plus the older entries it jumped over — at most
        :data:`_MAX_ENTRIES_PER_CONVERSATION` of them, oldest first, split
        into ``skipped`` (known lost) and ``uncertain`` (queued when a
        positional drain happened, see :func:`mark_uncertain`, or cancelled
        by an interrupt, see :func:`mark_interrupted`); any beyond the cap
        stay queued for a later drain — or no match with empty lists when
        nothing carries this text (e.g. it was typed directly in the TUI).
        The matched entry is reported as such even when it was interrupted.
    """
    exact_needle = _collapse_whitespace(text)
    if not exact_needle:
        return MatchedDrain(matched=None, skipped=[])
    attachment_delivery = (
        attachment_delivery_identity(text) if claude_commands and not shell_command else None
    )
    bare_needle = exact_needle if shell_command else _bare_text(text)
    late_claim_needles = [(exact_needle, bare_needle)]
    late_claim_needles.extend(
        (_collapse_whitespace(spelling), _bare_text(spelling))
        for spelling in echo_spellings
        if spelling != text
    )
    expired_echo = any(
        _matches_late_content(content, exact, bare)
        for content in (expired_receipts or ())
        for exact, bare in late_claim_needles
    )
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id)
        if entries is None:
            return MatchedDrain(
                matched=None, skipped=[], match_method="expired_receipt" if expired_echo else None
            )
        candidates = list(entries.items() if shell_command else _active_entries(entries, now))
        if attachment_delivery is not None:
            attempt_id, count = attachment_delivery
            for pending_id, entry in candidates:
                if (
                    entry.delivery_attempt_id == attempt_id
                    and entry.runner_claim_id is not None
                    and not entry.held
                    and _attachment_count(entry.content) > 0
                    and (
                        _matches_forwarded_blocks(
                            entry.content, exact_needle, attempt_id=attempt_id
                        )
                        or _matches_injected_prefix(entry, exact_needle, attempt_id=attempt_id)
                        if _content_text(entry.content).strip()
                        else _attachment_count(entry.content) == count
                    )
                ):
                    if hold:
                        entry.held = True
                    else:
                        _settle_locked(
                            conversation_id, entries, pending_id, delivery_confirmed=True
                        )
                    return MatchedDrain(
                        matched=_drained_input(entry),
                        skipped=[],
                        match_method="attachment_attempt",
                    )
        # This echo may belong to the expired submission. Only the linked
        # attachment receipt above can prove it belongs to a newer one.
        if expired_echo:
            return MatchedDrain(matched=None, skipped=[], match_method="expired_receipt")
        if shell_command and any(
            not entry.retired and _shell_command_text(entry.content) == exact_needle
            for _pid, entry in candidates
        ):
            # Held matches still own their mirrors while persistence is in progress.
            candidates = [(pid, entry) for pid, entry in candidates if not entry.retired]
        # A late claim can explain the echo. Only a current claim can settle
        # from that text because it has already been admitted to paste.
        late_claim_echo = (
            not shell_command
            and attachment_delivery is None
            and any(
                not entry.held
                and _is_late_claimed_entry(entry, now)
                and any(
                    _matches_late_claim_text(entry, exact, bare)
                    for exact, bare in late_claim_needles
                )
                for _pid, entry in candidates
            )
        )
        # Claude is the sender that claims pending prompts before pasting.
        # Its tagged uploads require evidence even for a shell or slash echo.
        ordered = [
            (pid, entry)
            for pid, entry in candidates
            if not entry.held
            and not _is_late_claimed_entry(entry, now)
            and (not late_claim_echo or entry.runner_claim_id is not None)
            and (
                entry.last_runner_renewal is None
                or entry.runner_claim_id is not None
                or (entry.runtime_notice and entry.native_harness != "claude-native")
            )
            and not (
                entry.runner_claim_id is not None
                and entry.delivery_attempt_id is not None
                and _attachment_count(entry.content)
                and needs_attachment_attempt(entry.content, entry.delivery_attempt_id)
            )
        ]
        texts = [
            _shell_command_text(entry.content)
            if shell_command
            else _collapse_whitespace(_content_text(entry.content))
            for _pid, entry in ordered
        ]
        # Try exact text before interpreting anything as a generated marker.
        # Older executors put untagged attachment markers first.
        interrupted = [entry.interrupted for _pid, entry in ordered]
        match_index = _first_match(texts, exact_needle, interrupted)
        match_method = "normalized_text"
        if match_index is None and attachment_delivery is not None:
            # A stale or incomplete echo cannot consume another entry by position.
            return MatchedDrain(matched=None, skipped=[], match_method="attachment_attempt")
        if match_index is None and not shell_command:
            candidates = [
                index
                for index, (_pid, entry) in enumerate(ordered)
                if _matches_injected_prefix(entry, exact_needle)
            ]
            match_index = _prefer_live(candidates, interrupted)
            if match_index is not None:
                match_method = "injected_prefix_text"
        marker_matches: list[int] = []
        if match_index is None:
            match_method = "attachment_normalized_text"
            for index, (_pid, entry) in enumerate(ordered):
                attachments = 0 if shell_command else _attachment_count(entry.content)
                if attachments == 0 or not texts[index]:
                    continue
                if (
                    _collapse_whitespace(_strip_generated_markers(text, attachments))
                    == texts[index]
                ):
                    marker_matches.append(index)
            match_index = _prefer_live(marker_matches, interrupted)
        if match_index is None:
            return MatchedDrain(
                matched=None,
                skipped=[],
                match_method="unattributed_claim" if late_claim_echo else None,
            )
        # Look across match tiers. A literal attachment marker or a command's
        # injected prefix can also explain an otherwise exact mirror.
        shared_matches = [
            index
            for index, (_pid, entry) in enumerate(ordered)
            if index != match_index
            and (
                texts[index] == exact_needle
                if shell_command or attachment_delivery is not None
                else _bare_text(_content_text(entry.content)) == bare_needle
                or _matches_injected_prefix(entry, exact_needle)
            )
        ]
        # Bound one drain's work: report at most a cap's worth of skipped
        # entries (oldest first) and leave the rest queued for later drains, so
        # a queue that overflowed after a rolled-back append never yields an
        # unbounded append downstream. The matched entry itself always drains.
        skipped_entries = (
            []
            if shell_command
            else [
                (pid, entry)
                for pid, entry in ordered[:match_index]
                if entry.runner_claim_id is None and not entry.dismissed
            ][:_MAX_ENTRIES_PER_CONVERSATION]
        )
        matched_id, matched_entry = ordered[match_index]
        # A legacy source-less match can advance FIFO only when all other
        # possible matches are still-live exact-text successors.
        same_text_successors = (
            frozenset(ordered[index][0] for index in shared_matches)
            if match_method in ("normalized_text", "attachment_normalized_text")
            and not shell_command
            and all(
                index > match_index
                and (
                    texts[index] == exact_needle
                    if match_method == "normalized_text"
                    else index in marker_matches
                )
                and not (ordered[index][1].uncertain or interrupted[index])
                for index in shared_matches
            )
            else frozenset()
        )
        for pending_id, entry in [*skipped_entries, (matched_id, matched_entry)]:
            if hold:
                entry.held = True
            else:
                _settle_locked(conversation_id, entries, pending_id)
        # An entry a positional drain may have settled, or that the person
        # cancelled with Stop, is drained without an undelivered record.
        lost: list[DrainedInput] = []
        uncertain: list[DrainedInput] = []
        for _pending_id, entry in skipped_entries:
            if (
                entry.uncertain
                or entry.interrupted
                or (entry.runtime_notice and entry.peer_message_id is None)
                or _is_command_entry(entry, claude_commands=claude_commands)
            ):
                uncertain.append(_drained_input(entry))
            else:
                lost.append(_drained_input(entry))
        return MatchedDrain(
            matched=_drained_input(matched_entry),
            match_method=match_method,
            skipped=lost,
            uncertain=uncertain,
            shared_text=bool(shared_matches),
            same_text_successors=same_text_successors,
        )


def has_pending(conversation_id: str, *, include_claimed: bool = True) -> bool:
    """
    Report whether a session still holds an un-consumed message.

    Cheap check for the session list: while a message waits for its runner
    to boot, the session is working even though no turn has started yet.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param include_claimed: Include inputs whose paste was already claimed.
        A retained claim waiting for its mirror does not mean the session is starting.
    :returns: ``True`` iff at least one non-stale pending entry exists that the
        person has not cancelled by interrupting (see :func:`mark_interrupted`).
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        return any(
            not entry.interrupted and (include_claimed or entry.runner_claim_id is None)
            for _pending_id, entry in _active_entries(_pending.get(conversation_id, {}), now)
        )


def _wire_fields(entry: _Entry) -> dict[str, Any]:
    """Optional wire attributes shared between snapshot replay and live SSE previews."""
    return {
        **({"stable_id": entry.stable_id} if entry.stable_id is not None else {}),
        **({"received": True} if _agent_received(entry) else {}),
        **({"can_dismiss": True} if _can_dismiss(entry) else {}),
        **({"created_by": entry.created_by} if entry.created_by is not None else {}),
        **({"origin": entry.origin} if entry.origin is not None else {}),
    }


def live_event_payload(conversation_id: str, pending_id: str) -> dict[str, Any] | None:
    """Return a ``session.input.sending`` preview event for an accepted user send, if showable."""
    with _lock:
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if (
            entry is None
            or entry.interrupted
            or entry.dismissed
            or entry.runtime_notice
            or entry.notice_item
        ):
            return None
        entry.live_preview_published = True
        return {
            "type": "session.input.sending",
            "pending_id": entry.pending_id,
            "since_ms": entry.sending_since_ms,
            "content": copy.deepcopy(entry.content),
            **_wire_fields(entry),
        }


def snapshot_for(conversation_id: str) -> list[dict[str, Any]]:
    """
    Return un-consumed messages for one session, for snapshot replay.

    Read by ``GET /v1/sessions/{id}`` so a client that (re)connects
    after posting a native web message (or after navigating away and
    back) re-hydrates the optimistic bubble. The live SSE stream has no
    replay buffer, so without this the bubble would show nothing until
    the transcript round-trip persists the message.

    Returns deep copies of the stored content so a caller mutating the
    replayed entry cannot poison the index. Interrupted and dismissed inputs
    stay hidden on reload. Internal runtime notices have no live preview;
    their transcript mirror is what belongs in chat history.

    :param conversation_id: Conversation/session id to query, e.g.
        ``"conv_abc123"``.
    :returns: Insertion-ordered list of dicts, each with ``"pending_id"``
        and ``"content"`` keys, plus an optional ``"created_by"`` key
        when the sender identity was recorded at
        :func:`record` time, e.g. ``[{"pending_id": "pending_a1b2c3",
        "content": [{"type": "input_text", "text": "hi"}],
        "created_by": "alice@example.com"}]``.  ``"created_by"`` is
        omitted (not ``null``) when unknown, keeping the wire shape
        backward-compatible with older clients.  Empty list when the
        session has no un-consumed messages.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id)
        if entries is None:
            return []
        return [
            {
                "pending_id": entry.pending_id,
                "content": copy.deepcopy(entry.content),
                **(
                    {"sending_since_ms": entry.sending_since_ms}
                    if entry.sending_since_ms is not None
                    else {}
                ),
                **_wire_fields(entry),
            }
            for _pending_id, entry in _active_entries(entries, now)
            if (
                not entry.interrupted
                and not entry.dismissed
                and not entry.runtime_notice
                and not entry.notice_item
            )
        ]


def is_claude_queue_edit_text(text: str) -> bool:
    """The edit is for a prompt, not a native command or an empty draft."""
    trimmed = text.strip()
    return bool(
        trimmed
        and not trimmed.startswith("!")
        and not re.match(r"^/[A-Za-z0-9][A-Za-z0-9_:-]*(?:\s|$)", trimmed)
        and trimmed.lower() not in _CLAUDE_EXIT_WORDS
    )


def queue_prompt_fingerprint(text: str) -> str:
    """Identify possible recovery targets without returning their text from the runner."""
    return hashlib.sha256(_collapse_whitespace(text).encode("utf-8")).hexdigest()


def queue_recovery_candidates(conversation_id: str) -> dict[str, tuple[str, str]]:
    """Capture identities of uniquely identified Claude prompts before driving Up."""
    with _lock:
        entries = _pending.get(conversation_id, {})
        candidates: dict[str, tuple[str, str]] = {}
        duplicate: set[str] = set()
        for entry in entries.values():
            if (
                entry.native_harness != "claude-native"
                or not _agent_received(entry)
                or entry.held
                or entry.interrupted
                or entry.dismissed
                or entry.retired
                or _attachment_count(entry.content)
                or entry.delivery_attempt_id is None
            ):
                continue
            fingerprint = queue_prompt_fingerprint(_content_text(entry.content))
            if fingerprint in candidates:
                duplicate.add(fingerprint)
            candidates[fingerprint] = (entry.pending_id, entry.delivery_attempt_id)
        for fingerprint in duplicate:
            del candidates[fingerprint]
        return candidates


def remember_queue_recovery(
    conversation_id: str, pending_id: str, attempt_id: str, candidates: dict[str, tuple[str, str]]
) -> None:
    with _lock:
        mirror = _queue_mirrors.get(conversation_id)
        if mirror is not None:
            mirror.recovery[attempt_id] = (pending_id, candidates)
            if len(mirror.recovery) > 256:
                del mirror.recovery[next(iter(mirror.recovery))]


def queue_recovery_by_attempt(
    conversation_id: str, attempt_id: str
) -> tuple[str, dict[str, tuple[str, str]]] | None:
    with _lock:
        mirror = _queue_mirrors.get(conversation_id)
        return mirror.recovery.get(attempt_id) if mirror is not None else None


def forget_queue_recovery(conversation_id: str, attempt_id: str) -> None:
    with _lock:
        mirror = _queue_mirrors.get(conversation_id)
        if mirror is not None:
            mirror.recovery.pop(attempt_id, None)


def plan_queued_edit(
    conversation_id: str, pending_id: str, replacement: str, *, author: str | None, attempt_id: str
) -> str | None:
    """
    Register a web edit of a queued message and return the text to replace.

    The pane edit resubmits every prompt Up pulled out of Claude's queue, so
    :func:`apply_queue_operations` uses this plan to give the replacement to
    this entry alone instead of treating it as a merged draft.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param pending_id: The queued entry to edit, e.g. ``"pending_a1b2c3"``.
    :param replacement: The edited message text.
    :param author: Attributed identity of the editor, e.g.
        ``"alice@example.com"``, or ``None`` for an unattributed local user.
    :returns: The entry's current text, or ``None`` when it is no longer a
        live text-only queued message.
    :raises QueuedEditForbidden: If ``author`` did not send the entry.
    :raises QueuedEditAmbiguous: If another live entry has the same text.
    :raises QueuedEditInProgress: If an earlier edit of this entry is still
        unsettled and younger than :data:`_PLANNED_EDIT_TTL_S`.
    """
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id, {})
        entry = entries.get(pending_id)
        if (
            entry is None
            or entry.held
            or entry.interrupted
            or entry.dismissed
            or entry.retired
            or entry.runtime_notice
            or entry.notice_item
            or entry.native_harness != "claude-native"
            or not _agent_received(entry)
            or _attachment_count(entry.content)
        ):
            return None
        text = _content_text(entry.content)
        if not is_claude_queue_edit_text(text):
            return None
        if entry.created_by != author:
            raise QueuedEditForbidden(pending_id)
        collapsed = _collapse_whitespace(text)
        if any(
            other is not entry
            and not other.held
            and not other.interrupted
            and _collapse_whitespace(_content_text(other.content)) == collapsed
            for other in entries.values()
        ):
            raise QueuedEditAmbiguous(pending_id)
        mirror = _queue_mirrors.get(conversation_id)
        if mirror is None:
            mirror = _QueueMirror()
            _queue_mirrors[conversation_id] = mirror
        in_flight = mirror.edits_in_flight.get(pending_id)
        if in_flight is not None and now - in_flight[1] <= _PLANNED_EDIT_TTL_S:
            raise QueuedEditInProgress(pending_id)
        mirror.planned_edits[pending_id] = replacement
        mirror.edits_in_flight[pending_id] = (attempt_id, now)
        return text


def cancel_queued_edit(conversation_id: str, pending_id: str, *, attempt_id: str) -> None:
    """Release the matching attempt after a definite refusal."""
    with _lock:
        mirror = _queue_mirrors.get(conversation_id)
        attempt = mirror.edits_in_flight.get(pending_id) if mirror is not None else None
        if mirror is not None and attempt is not None and attempt[0] == attempt_id:
            mirror.edits_in_flight.pop(pending_id, None)
            mirror.planned_edits.pop(pending_id, None)
            mirror.recovery.pop(attempt_id, None)


def confirm_queued_edit(
    conversation_id: str, pending_id: str, *, attempt_id: str
) -> QueueEdit | None:
    """
    Apply a planned web edit the pane confirmed, unless its queue records did.

    Covers a forwarder that has not reported the records yet, and a turn that
    ended mid-edit so Claude took the replacement without queueing it.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param pending_id: The edited entry, e.g. ``"pending_a1b2c3"``.
    :returns: The edit to publish, or ``None`` when it was already applied
        or refused, or the entry is gone.
    """
    with _lock:
        mirror = _queue_mirrors.get(conversation_id)
        attempt = mirror.edits_in_flight.get(pending_id) if mirror is not None else None
        if mirror is None or attempt is None or attempt[0] != attempt_id:
            return None
        mirror.edits_in_flight.pop(pending_id, None)
        mirror.recovery.pop(attempt_id, None)
        replacement = mirror.planned_edits.pop(pending_id, None)
        entry = _pending.get(conversation_id, {}).get(pending_id)
        if replacement is None or entry is None:
            return None
        if all(pid != pending_id for _text, pid in mirror.popped):
            mirror.unreported_web_edit_at = _now()
        mirror.popped = [item for item in mirror.popped if item[1] != pending_id]
        entry.content = _with_text(entry.content, replacement)
        return QueueEdit(pending_id=pending_id, content=copy.deepcopy(entry.content))


def apply_queue_operations(
    conversation_id: str, operations: Sequence[QueueOperation]
) -> list[QueueEdit]:
    """
    Mirror Claude Code's queued-prompt edits onto the pending entries.

    Up logs one ``popAll`` per queued prompt it moves into the composer, each
    with its own timestamp, and submitting the draft in the terminal logs one
    ``enqueue`` of the whole draft. An ``enqueue`` equal to a popped entry
    means the other popped prompts were deleted; any other text is the edited
    draft, which the oldest popped entry takes. Either way the other popped
    entries are merged into that one. A web edit (:func:`plan_queued_edit`)
    queues each popped prompt again on its own, so its records edit only the
    planned entry. Records already applied are skipped.

    :param conversation_id: Conversation/session id, e.g. ``"conv_abc123"``.
    :param operations: Queue records in transcript order.
    :returns: The entries whose content changed, in the order they changed.
    """
    edits: list[QueueEdit] = []
    with _lock:
        now = _now()
        _evict_stale_locked(conversation_id, now)
        entries = _pending.get(conversation_id)
        if entries is None:
            _queue_mirrors.pop(conversation_id, None)
            return edits
        mirror = _queue_mirrors.get(conversation_id)
        if mirror is None:
            mirror = _QueueMirror()
            _queue_mirrors[conversation_id] = mirror
        mirror.planned_edits = {
            pid: replacement for pid, replacement in mirror.planned_edits.items() if pid in entries
        }
        mirror.edits_in_flight = {
            pid: started for pid, started in mirror.edits_in_flight.items() if pid in entries
        }
        occurrences: dict[tuple[str, str, str], int] = {}
        for operation in operations:
            triple = (operation.timestamp, operation.operation, operation.content)
            occurrences[triple] = occurrences.get(triple, 0) + 1
            key = (*triple, occurrences[triple])
            text = _collapse_whitespace(operation.content)
            if key in mirror.applied or not text:
                continue
            mirror.applied.append(key)
            if len(mirror.applied) > _MAX_APPLIED_QUEUE_OPERATIONS:
                mirror.applied.popleft()
            if operation.operation == "popAll" and not mirror.popping:
                # Up pops everything queued, so prompts left over from an earlier pop are gone.
                mirror.popped.clear()
                confirmed_at = mirror.unreported_web_edit_at
                mirror.web_batch = (
                    confirmed_at is not None and now - confirmed_at <= _PLANNED_EDIT_TTL_S
                )
                mirror.unreported_web_edit_at = None
            mirror.popping = operation.operation == "popAll"
            popped_ids = {pid for _text, pid in mirror.popped if pid is not None}
            live = [
                entry
                for entry in entries.values()
                if not entry.held
                and not entry.interrupted
                and not entry.dismissed
                and not entry.retired
                and not entry.runtime_notice
                and not entry.notice_item
                and entry.native_harness == "claude-native"
                and _agent_received(entry)
                and entry.pending_id not in popped_ids
            ]
            if operation.operation in {"popAll", "popOne"}:
                match = next((entry for entry in live if _queued_text_matches(entry, text)), None)
                if match is not None and match.pending_id in mirror.planned_edits:
                    mirror.web_batch = True
                mirror.popped.append((text, match.pending_id if match else None))
                continue
            if operation.operation != "enqueue":
                continue
            popped_entries = [pid for _text, pid in mirror.popped if pid in entries]
            returned = next(
                (index for index, (popped, _pid) in enumerate(mirror.popped) if popped == text),
                None,
            )
            # The bridge requeues in pop order. A same-text prompt from another
            # slot cannot attest to a replacement of the current slot.
            first_popped = mirror.popped[0][1] if mirror.popped else None
            planned = (
                first_popped
                if first_popped is not None
                and first_popped in entries
                and returned is None
                and not any(_queued_text_matches(entry, text) for entry in live)
                and _collapse_whitespace(mirror.planned_edits.get(first_popped, "")) == text
                else None
            )
            if planned is not None:
                target, merged = planned, []
                mirror.planned_edits.pop(planned, None)
                mirror.popped = [item for item in mirror.popped if item[1] != planned]
            elif returned is not None and mirror.web_batch:
                mirror.popped.pop(returned)
                continue
            elif returned is None and any(_queued_text_matches(entry, text) for entry in live):
                continue
            elif not popped_entries:
                mirror.popped.clear()
                continue
            else:
                kept = mirror.popped[returned][1] if returned is not None else None
                target = kept if kept is not None and kept in entries else popped_entries[0]
                merged = [pid for pid in popped_entries if pid != target]
                mirror.popped.clear()
                if kept == target and not merged:
                    continue
            entry = entries[target]
            for merged_id in merged:
                merged_entry = entries.pop(merged_id)
                # A prompt deleted from the draft takes its files with it.
                if returned is None:
                    entry.content.extend(
                        block
                        for block in merged_entry.content
                        if isinstance(block, dict) and block.get("type") in _ATTACHMENT_BLOCK_TYPES
                    )
            entry.content = _with_text(entry.content, operation.content)
            edits.append(
                QueueEdit(
                    pending_id=target,
                    content=copy.deepcopy(entry.content),
                    merged_pending_ids=merged,
                )
            )
    return edits


def _queued_text_matches(entry: _Entry, text: str) -> bool:
    """Whether collapsed queue-record ``text`` is this entry's pasted message."""
    own = _collapse_whitespace(_content_text(entry.content))
    if not own:
        return False
    attachments = _attachment_count(entry.content)
    return own == text or (
        attachments > 0
        and _collapse_whitespace(_strip_generated_markers(text, attachments)) == own
    )


def _with_text(content: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """Replace the text blocks of queued content, keeping its file blocks."""
    attachments = _attachment_count(content)
    files = [
        block
        for block in content
        if isinstance(block, dict) and block.get("type") in _ATTACHMENT_BLOCK_TYPES
    ]
    return [*files, {"type": "input_text", "text": _strip_generated_markers(text, attachments)}]


def _drained_input(entry: _Entry) -> DrainedInput:
    """Copy a pending entry into the public drained shape."""
    return DrainedInput(
        last_runner_renewal=entry.last_runner_renewal,
        runner_claim_id=entry.runner_claim_id,
        sending_since_ms=entry.sending_since_ms,
        native_harness=entry.native_harness,
        native_handoff_completed=entry.native_handoff_completed,
        dismissed=entry.dismissed,
        agent_received=entry.agent_received,
        pending_id=entry.pending_id,
        content=copy.deepcopy(entry.content),
        created_by=entry.created_by,
        origin=entry.origin,
        stable_id=entry.stable_id,
        background_titles_enabled=entry.background_titles_enabled,
        interrupted=entry.interrupted,
        uncertain=entry.uncertain,
        input_enqueued_at_ms=entry.input_enqueued_at_ms,
        delivery_attempt_id=entry.delivery_attempt_id,
        last_delivery_stage=entry.last_delivery_stage,
        cause_class=entry.cause_class,
        reason_code=entry.reason_code,
        native_turn_id=entry.native_turn_id,
        lifecycle_response_id=entry.lifecycle_response_id,
        admission_id=entry.admission_id,
        injected_prefix=entry.injected_prefix,
        peer_message_id=entry.peer_message_id,
        peer_origin=entry.peer_origin,
        runtime_notice=entry.runtime_notice,
        notice_item=entry.notice_item,
        claim_guard=entry.claim_guard,
        created_at=entry.created_at,
        retired=entry.retired,
    )


def _content_text(content: list[dict[str, Any]]) -> str:
    """Extract text blocks from a pending-input content list."""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type in {"input_text", "text", "output_text"}:
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _matches_late_claim_text(entry: _Entry, exact_needle: str, bare_needle: str) -> bool:
    return _matches_late_content(
        entry.content, exact_needle, bare_needle
    ) or _matches_injected_prefix(entry, exact_needle)


def _matches_late_content(
    content: list[dict[str, Any]], exact_needle: str, bare_needle: str
) -> bool:
    """Check the raw text when an echo consists entirely of attachment markers."""
    queued_text = _content_text(content)
    return (
        _bare_text(queued_text) == bare_needle
        if bare_needle
        else _collapse_whitespace(queued_text) == exact_needle
    )


def matches_injected_prefix_text(prefix: str | None, mirror_text: str) -> bool:
    """Return True when ``mirror_text`` starts with the collapsed injected prefix."""
    if not prefix:
        return False
    collapsed = _collapse_whitespace(prefix)
    if not collapsed:
        return False
    return _collapse_whitespace(mirror_text).startswith(collapsed + " ")


def _matches_injected_prefix(entry: _Entry, mirror: str, *, attempt_id: str | None = None) -> bool:
    """Match a framework prefix followed by the recorded composer content."""
    if not entry.injected_prefix:
        return False
    prefix = _collapse_whitespace(entry.injected_prefix)
    if not mirror.startswith(prefix + " "):
        return False
    return _matches_forwarded_blocks(
        entry.content, mirror[len(prefix) :].lstrip(), attempt_id=attempt_id
    )


def _matches_forwarded_blocks(
    content: list[dict[str, Any]], remaining: str, *, attempt_id: str | None = None
) -> bool:
    """Match every text span and one generated marker per file in composer order."""
    ordinal = 0
    for block in content:
        if block.get("type") in _ATTACHMENT_BLOCK_TYPES:
            stripped = (
                strip_attachment_attempt_marker(remaining, attempt_id, ordinal)
                if attempt_id is not None
                else _strip_generated_markers(remaining, 1)
            )
            if stripped is None or stripped == remaining:
                return False
            remaining = stripped
            ordinal += 1
        elif block.get("type") in {"input_text", "text", "output_text"}:
            expected = _collapse_whitespace(block.get("text", ""))
            if not expected:
                continue
            if remaining == expected:
                remaining = ""
            elif remaining.startswith(expected + " "):
                remaining = remaining[len(expected) :].lstrip()
            else:
                return False
    return not remaining


def _first_match(texts: list[str], needle: str, interrupted: list[bool]) -> int | None:
    """
    Index of the first non-empty text equal to ``needle``, preferring a live one.

    Equality only: an unanchored suffix check (``"noyes".endswith("yes")``)
    can pick an unrelated queued entry whenever its text happens to trail a
    different accepted prompt, handing that entry's file attachments to the
    wrong persisted message.

    :param texts: Whitespace-collapsed queued entry texts in queue order.
    :param needle: The whitespace-collapsed mirrored text.
    :param interrupted: Per entry, whether the person cancelled it by interrupting.
    :returns: The matching index (see :func:`_prefer_live`), or ``None``.
    """
    if not needle:
        return None
    return _prefer_live(
        [index for index, text in enumerate(texts) if text and text == needle], interrupted
    )


def _prefer_live(candidates: list[int], interrupted: list[bool]) -> int | None:
    """
    Prefer a live resend only when it cannot skip another live input.

    A resend of the same text after Stop leaves a cancelled entry and a live
    one that match the same mirror. Prefer the resend unless another live
    input intervenes: text alone cannot rule out a delayed original echo,
    and choosing the resend would incorrectly mark that intervening input lost.

    :param candidates: Queue indices of the entries that match, oldest first.
    :param interrupted: Per entry, whether the person cancelled it by interrupting.
    :returns: The chosen index, or ``None`` when there are no candidates.
    """
    if not candidates:
        return None
    first = candidates[0]
    for index in candidates:
        if not interrupted[index]:
            return first if any(not flag for flag in interrupted[first:index]) else index
    return first


def _collapse_whitespace(text: str) -> str:
    """Collapse whitespace runs so paste and mirror spacing differences cancel out."""
    return " ".join(text.split())


def _is_command_entry(entry: _Entry, *, claude_commands: bool) -> bool:
    """
    Whether a queued entry is a command the agent runs itself, not a prompt.

    Claude folds a plain prompt queued behind a turn in at the next tool call,
    but holds a ``/`` command or a ``!`` shell command until the turn ends, so
    the older command is recorded after the later prompt. A bare exit word
    quits Claude without recording a prompt at all. Either way, a later match
    jumping over the entry does not show it was lost.

    :param entry: Queued web entry, e.g. one holding ``"!git status"``.
    :param claude_commands: Also count Claude Code's ``!`` shell commands and
        exit words; ``/``-led text counts for every harness.
    :returns: Whether the entry is such a command.
    """
    text = _collapse_whitespace(_content_text(entry.content))
    if text.startswith("/"):
        return True
    return claude_commands and (text.startswith("!") or text.lower() in _CLAUDE_EXIT_WORDS)


def _attachment_count(content: list[dict[str, Any]]) -> int:
    """Number of file blocks in queued content — one generated marker line each."""
    return sum(
        1
        for block in content
        if isinstance(block, dict) and block.get("type") in _ATTACHMENT_BLOCK_TYPES
    )


def _bare_text(text: str) -> str:
    while True:
        stripped, removed = _ONE_LEADING_ATTACHMENT_MARKER_RE.subn("", text, count=1)
        if not removed:
            return _collapse_whitespace(text)
        text = stripped


def _strip_generated_markers(text: str, count: int) -> str:
    """
    Drop up to ``count`` generated attachment marker lines from the front of a mirror.

    Stops early when the text has fewer leading marker lines, so nothing but
    the executor's own prefix is ever removed.

    :param text: Mirrored transcript text, e.g.
        ``"[Attached: /tmp/x.png]\\n\\nlook at this"``.
    :param count: File blocks on the queued message the mirror is compared to.
    :returns: The text behind the generated markers, e.g. ``"look at this"``.
    """
    for _ in range(count):
        stripped, removed = _ONE_LEADING_ATTACHMENT_MARKER_RE.subn("", text, count=1)
        if not removed:
            break
        text = stripped
    return text


def _shell_command_text(content: list[dict[str, Any]]) -> str:
    """Normalize a web shell input by removing one shell-mode prefix."""
    text = _collapse_whitespace(_content_text(content))
    return text[1:].lstrip() if text.startswith("!") else ""


def resolve_shell_command(
    conversation_id: str, command: str, *, hold: bool = False
) -> DrainedInput | None:
    """Settle a web ``!command`` matching a shell input mirror.

    Shell inputs can overtake queued prompts, so they provide no evidence that
    older entries were lost. Output halves and unmatched terminal input must
    not consume a pending prompt.

    :param conversation_id: Session whose pending inputs are searched.
    :param command: Mirrored command without the shell-mode ``!`` prefix.
    :param hold: Keep the entry for rollback until persistence succeeds.
    :returns: The matching entry, or ``None`` without changing the queue.
    """
    return resolve_matching_text(conversation_id, command, hold=hold, shell_command=True).matched


def reset_for_tests() -> None:
    """
    Clear the entire index. For test isolation only.

    The index is process-global; a leaked entry would change the replay
    behavior of a later test. Not for production callers — there is no
    legitimate runtime use case for wiping it.
    """
    with _lock:
        _pending.clear()
        _web_mirrors.clear()
        _unconfirmed_input_texts.clear()
        _retired_runtime_notices.clear()
        _queue_mirrors.clear()
