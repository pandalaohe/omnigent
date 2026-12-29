"""Conversation store — manages conversations and their items."""

import hashlib
import json
import math
import time
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, Literal, TypedDict, TypeVar

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import (
    Agent,
    Conversation,
    ConversationItem,
    NewConversationItem,
    PagedList,
)
from omnigent.session_import import IMPORT_PROVENANCE_LABEL_KEYS
from omnigent.session_recovery import SessionRecovery
from omnigent.session_wait import WAIT_SPEC_KEY
from omnigent.stores.conversation_store.activity_error import (
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY,
)
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY

# Pending inputs share the item store, but are not harness transcript history yet.
PENDING_INPUT_RESPONSE_ID = "pending_input"
STARTUP_LABEL = "omnigent.startup"
MAX_PENDING_INPUTS = 100
# Most sub-agents of one spawn tree read in a single bounded read; a bigger
# tree is read in pages or not at all, depending on the reader.
SPAWN_TREE_READ_CAP = 2000


class ConversationSearchHit(ConversationItem):
    """A search item with its parent session's id."""

    conversation_id: str


if TYPE_CHECKING:
    from omnigent.db.account_authority import AccountAuthority
    from omnigent.stores.usage_project_rollup_store import UsageProjectRollupStore

_UsageUpdateResult = TypeVar("_UsageUpdateResult")

# Label set on a fork of a session that had a working directory, or a
# runner-bound native session whose working-directory metadata was lost.
# Its value is the source session id. Presence marks the (unbound) clone
# as needing a host + working directory before it can run, so the
# online-dot reports it offline until bound and the UI opens the directory
# picker instead of silently dropping the first message. Forks of
# chat-only sources get no label and resume in-process like a brand-new
# chat session. Canonical home is the store layer; the server route and
# the SQLAlchemy store both import it.
FORK_SOURCE_LABEL_KEY = "omnigent.fork.source_id"

# One-shot fork directive: the SOURCE session's runtime-native session id
# (e.g. the source claude-native Claude Code session uuid), stamped on the
# clone at fork time when the source had one. A native harness launching
# the (still-unbound) clone uses it to locate the source's local transcript
# and clone it into the clone's OWN project dir under a freshly assigned
# uuid (rewriting sessionId/cwd), then launch plain ``--resume <our_uuid>``
# (see ``omnigent.harnesses.claude_native.main._clone_claude_transcript`` and the
# fork-resume branch in ``omnigent.runner.app``), so the clone opens with
# the prior history instead of a blank session. Once the clone captures its
# OWN native session id (``external_session_id`` set on first launch), this
# directive is inert — the launch path only consults it while
# ``external_session_id`` is still NULL. Cleared/ignored thereafter.
FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY = "omnigent.fork.source_external_session_id"

# Fork directive: set when the fork binds a NATIVE target harness
# (claude-native / codex-native) whose history should carry over. A native
# CLI ignores the Omnigent transcript, so the runner rebuilds the target's
# on-disk transcript before launch. Two rebuild paths share this directive:
# when the source was a SAME-FAMILY native session its captured
# ``external_session_id`` is also stamped (see
# FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY) and the runner clones that
# transcript; otherwise (an SDK or cross-family source) the runner builds
# the native transcript from the fork's copied Omnigent items
# (``_ensure_local_claude_resume_transcript`` /
# ``_ensure_local_codex_resume_rollout`` — the converters consume Omnigent's
# normalized item shape, so the source harness doesn't matter). Set by the
# route whenever the target is native. Inert once the clone captures its
# own native session id (the launch path consults it only while
# ``external_session_id`` is NULL).
FORK_CARRY_HISTORY_LABEL_KEY = "omnigent.fork.carry_history"

# Opt-in DANGEROUS launch directive for a codex-native session: when set to
# ``"1"`` the runner launches Codex with
# ``--dangerously-bypass-approvals-and-sandbox`` and puts the app-server
# threads into the matching no-approval / no-sandbox stance (see
# ``omnigent.runner.app._codex_native_launch_config`` and
# ``codex_native_app_server.build_codex_remote_args``). Stored as a plain
# conversation label (cheap thread metadata, like the fork directives above)
# so it survives reload without a schema migration. The web UI gates turning
# this on behind a typed confirmation + a persistent red warning banner; any
# value other than ``"1"`` (incl. absent) leaves the session in Codex's
# normal approval/sandbox stance.
CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY = "omnigent.codex_native.bypass_sandbox"

# Receiver-owned readback, scoped to one native session instance.
CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY = "omnigent.codex_native.permission_observation"
# Codex collaboration mode of a codex-native session (``"plan"`` / ``"default"``),
# persisted by the in-session Plan toggle or seeded by the New Session screen.
CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY = "omnigent.codex_native.collaboration_mode"

# Reserved label key that stores a session's sidebar "project" membership
# (implicit collections — a project exists while ≥1 session carries this key).
# Namespaced so it never collides with the user-facing "project" term or other
# reserved keys, and is filtered out of generic label surfaces. Canonical home
# is the store layer; the SQLAlchemy store and the server route both import it,
# and the web client mirrors the literal as ``PROJECT_LABEL_KEY``.
PROJECT_LABEL_KEY = "omni_project"
ARCHIVE_LOCK_LABEL_KEY = "omnigent.archive_locked"
DELETION_CLAIM_STALE_AFTER_S = 15 * 60
DELETION_CLAIM_HEARTBEAT_INTERVAL_S = 60
ARCHIVE_CLOSE_CLAIM_STALE_AFTER_S = 15 * 60
SUBTREE_CANCEL_CLAIM_STALE_AFTER_S = 120
SUBTREE_CANCEL_TERMINAL_STATES: frozenset[str] = frozenset(
    {"confirmed", "owner_resolved", "not_stoppable", "gone", "unconfirmed"}
)
SUBTREE_CANCEL_CLEAN_STATES: frozenset[str] = frozenset({"confirmed", "owner_resolved", "gone"})


@dataclass(frozen=True)
class LabelGroupChange:
    """Label updates and removals computed from one locked group snapshot."""

    upserts: dict[str, str]
    deletes: set[str]
    cancel_pending_inputs: bool = False
    # Check the locked session row as well as labels before starting held work.
    require_unfenced: bool = False


DeletionClaimResult = Literal["claimed", "locked", "busy", "not_found"]
ArchiveLockWriteResult = Literal["updated", "busy", "not_found"]
ArchiveCloseClaimResult = Literal["claimed", "stale", "busy", "not_found"]
# Why an idle auto-archive attempt left a session alone. ``archived`` is the
# only success; every other value is the protection that won.
IdleArchiveOutcome = Literal[
    "archived",
    "not_found",
    "already_archived",
    "not_idle",
    "busy",
    "pending_prompt",
    "scheduled_or_timer",
    "keep_warm",
    "pinned",
    "active_descendant",
]
# Reserved label that opts a session out of idle auto-archive permanently, for
# a session its owner wants kept although nobody pinned it.
RETAIN_LABEL_KEY = "omnigent.retain"


@dataclass(frozen=True)
class IdleArchiveCandidate:
    """One unarchived session old enough for the idle auto-archive sweep."""

    id: str
    title: str
    parent_conversation_id: str | None
    root_conversation_id: str
    updated_at: int
    # Whether this row's parent (or, for a root, nothing) is already archived:
    # the orphans no sidebar view can reach.
    parent_archived: bool

    @property
    def tier(self) -> Literal["top_level", "child"]:
        """Which auto-archive window governs this row."""
        return "child" if self.parent_conversation_id is not None else "top_level"


SubtreeCancelOpState = Literal["active", "completed", "partial"]
SubtreeCancelTargetState = Literal[
    "pending",
    "rejected",
    "confirmed",
    "owner_resolved",
    "not_stoppable",
    "gone",
    "unconfirmed",
]
SubtreeCancelClaimResult = Literal["claimed", "stale", "busy", "not_found"]
NativeSubagentReconcileWriteResult = Literal["corrected", "stale", "unsupported"]


@dataclass(frozen=True)
class SubtreeCancelTarget:
    """Persisted target row for one member of a subtree cascade-cancel."""

    root_id: str
    root_generation: int
    target_id: str
    parent_id: str | None
    depth: int
    target_generation: int
    state: SubtreeCancelTargetState
    attempts: int
    next_attempt_at: int
    last_status: int | None
    last_detail: str | None
    owner_id: str | None
    updated_at: int


@dataclass(frozen=True)
class SubtreeCancelOp:
    """Persisted subtree cascade-cancel operation and its targets."""

    root_id: str
    root_generation: int
    state: SubtreeCancelOpState
    requested_by: str | None
    claim_token: str | None
    claimed_at: int | None
    created_at: int
    settled_at: int | None
    targets: tuple[SubtreeCancelTarget, ...]


@dataclass(frozen=True)
class SubtreeCancelInstallResult:
    """Result of installing or joining an active subtree cancel operation."""

    op: SubtreeCancelOp
    joined: bool


@dataclass(frozen=True)
class NativeSubagentReconcileFingerprint:
    """Frozen server state used to guard one native sub-agent repair.

    The reconciliation endpoint obtains external terminal evidence from the
    already-running native runner. That round trip must not be allowed to
    overwrite a newer relay edge, transcript item, or failure detail that
    arrived while it was in flight. The store therefore compares this full
    fingerprint again inside the same transaction that applies the repair.

    ``label_states`` carries ``(key, value, updated_at)`` triples. Missing
    labels are represented by ``(key, None, None)`` so an insertion during the
    probe is observable too.
    """

    conversation_id: str
    parent_conversation_id: str | None
    runner_id: str | None
    host_id: str | None
    external_session_id: str | None
    live_status: str | None
    latest_item_id: str | None
    label_states: tuple[tuple[str, str | None, int | None], ...]


class DailyCostState(TypedDict):
    """Daily cost state record returned by list_daily_cost_states.

    :param cost_usd: Cumulative spend for this user on this day.
    :param ask_approved_usd: Highest soft-limit checkpoint the user approved.
    :param day_utc: The UTC day as "YYYY-MM-DD".
    :param user_id: The user this record belongs to.
    """

    cost_usd: float
    ask_approved_usd: float
    day_utc: str
    user_id: str


# Reserved label-key PREFIX that records whether a session is "pinned" in the
# sidebar. Pins are PER-USER: the stored key is ``omnigent.pinned.<user_id>``
# (see :func:`pinned_label_key`), so pinning a session shared with others does
# not pin it for them, and either party can pin/unpin independently — matching
# the prior per-user localStorage behaviour. The value is the epoch-ms pin time
# (any non-empty value means pinned; the row is deleted on unpin), which lets
# the sidebar order the Pinned section by pin recency (stable under a new
# message bumping ``updated_at``) and keeps the Cmd+1..0 hotkey slots consistent
# across a user's devices. Server-side persistence lets a pin follow the user
# across devices.
#
# The bare ``omnigent.pinned`` (no user suffix) is the CANONICAL key the web
# client reads/writes; the server rewrites it to the caller's per-user key on
# write and collapses the caller's per-user key back to it on read (see
# ``_build_session_list_item``), so the per-user dimension never crosses the
# API boundary — a viewer never sees another user's pin key. The web client
# mirrors the canonical key as ``PINNED_LABEL_KEY``.
PINNED_LABEL_KEY = "omnigent.pinned"

# A viewer's mute (dimmed row, no notifications). Stored per-user and presented
# under this bare key exactly like ``PINNED_LABEL_KEY``; deleted on unmute.
MUTED_LABEL_KEY = "omnigent.muted"

# Marks a top-level fork created as a side chat. A side chat surfaces only as a
# Workspace-rail tab, so a conversation carrying this label is hidden from the
# left sidebar (the ``GET /v1/sessions`` list filters it out). The fork
# keeps its own transcript and may share its parent's runner.
SIDE_CHAT_LABEL_KEY = "omnigent.side_chat"

# Server-owned routing ancestry; it does not require a workspace or own a runner.
SIDE_CHAT_SOURCE_LABEL_KEY = "omnigent.side_chat.source_id"

# Items a generic side chat copies from its parent get ids starting with the side
# chat's own first 12 id characters, so any device can hide exactly that history.
# A side chat's own items get random ids, which match by chance once in 16**12.
SIDE_CHAT_COPY_ID_PREFIX_LEN = 12

# Single-user / no-auth sentinel for per-user label-key suffixes, mirroring the
# reserved ``"local"`` identity used elsewhere (see ``RESERVED_USER_LOCAL``).
_PER_USER_LABEL_LOCAL_USER = "local"


def _per_user_label_suffix(user_id: str | None, prefix: str) -> str:
    """
    The user suffix for a per-user label key, safe for the key column width.

    ``conversation_labels.key`` is ``String(128)``. User ids are
    ``String(128)`` elsewhere (SSO subject ids can be long), so a raw suffix
    could overflow the key column — Postgres errors, MySQL silently truncates
    (and two long ids could then collide on the truncated key). Normal ids are
    used verbatim for DB readability; an id that does not fit under *prefix*
    is replaced with a fixed-width hash suffix.

    :param user_id: Authenticated user id, e.g. ``"alice@example.com"``, or
        ``None`` in single-user / no-auth mode (→ the ``local`` sentinel).
    :param prefix: The bare label key the suffix is appended to, e.g.
        ``"omnigent.pinned"``.
    :returns: The suffix (the id, or its hash when the id is too long).
    """
    suffix = user_id if user_id is not None else _PER_USER_LABEL_LOCAL_USER
    if len(suffix) > 128 - len(prefix) - 1:  # minus the "." joiner
        # 64 hex chars — well within the budget and collision-safe.
        suffix = "h:" + hashlib.sha256(suffix.encode("utf-8")).hexdigest()
    return suffix


def _scoped_pin_key(prefix: str, user_id: str | None) -> str:
    return prefix + _per_user_label_suffix(user_id, prefix.rstrip("."))


def pinned_label_key(user_id: str | None) -> str:
    """
    The per-user pinned-label key for ``user_id``.

    Deterministic in ``user_id`` (the write path and the ``pinned=True`` filter
    derive the key the same way, so they always match). Normal ids are used
    verbatim for DB readability; an id too long to fit the ``String(128)`` key
    column is replaced with a fixed-width ``sha256`` suffix so it can never
    overflow or collide via silent truncation.

    :param user_id: Authenticated user id, e.g. ``"alice@example.com"``, or
        ``None`` in single-user / no-auth mode (→ the ``local`` sentinel).
    :returns: ``"omnigent.pinned.<suffix>"`` (suffix = the id, or its hash when
        the id is too long).
    """
    return f"{PINNED_LABEL_KEY}.{_per_user_label_suffix(user_id, PINNED_LABEL_KEY)}"


# Reserved label-key PREFIX recording when a user last interacted with a
# session — the "Recent sessions" sidebar section's order. Like pins it is
# PER-USER (``omnigent.touched.<user_id>``, same suffix rule), and the value is
# the interaction time in epoch milliseconds, zero-padded to 13 digits so
# string order is time order. The server writes it on the session's ROOT for
# human-origin user messages, approvals and elicitation resolves; it never
# leaves the server (``drop_server_secret_labels``) and a fork never copies it.
TOUCHED_LABEL_KEY = "omnigent.touched"


def touched_label_key(user_id: str | None) -> str:
    """
    The per-user touched-label key for ``user_id``.

    Deterministic in ``user_id`` (the write path and the recent-sessions
    filter derive the key the same way, so they always match). Uses the same
    suffix rule as :func:`pinned_label_key`: normal ids verbatim, an id too
    long to fit the ``String(128)`` key column replaced with a fixed-width
    ``sha256`` suffix.

    :param user_id: Authenticated user id, e.g. ``"alice@example.com"``, or
        ``None`` in single-user / no-auth mode (→ the ``local`` sentinel).
    :returns: ``"omnigent.touched.<suffix>"``.
    """
    return f"{TOUCHED_LABEL_KEY}.{_per_user_label_suffix(user_id, TOUCHED_LABEL_KEY)}"


def muted_label_key(user_id: str | None) -> str:
    """
    The per-user muted-label key for ``user_id``, derived like :func:`pinned_label_key`.

    :param user_id: Authenticated user id, e.g. ``"alice@example.com"``, or
        ``None`` in single-user / no-auth mode (→ the ``local`` sentinel).
    :returns: ``"omnigent.muted.<suffix>"``.
    """
    return _scoped_pin_key(MUTED_LABEL_KEY + ".", user_id)


def muted_labels(user_id: str | None) -> dict[str, str]:
    """
    The label that mutes a new session for ``user_id``, valued as the web client writes it.

    :param user_id: The user to mute it for, as in :func:`muted_label_key`.
    :returns: ``{"omnigent.muted.<suffix>": "1"}``.
    """
    return {muted_label_key(user_id): "1"}


# Epoch-SECONDS time a session was archived, written on archive and deleted on
# unarchive. A label rather than a ``conversations`` column, so ageing out old
# archived sessions needs no schema migration; readers fall back to
# ``updated_at`` when it is absent. Seconds, not the pin key's epoch-ms, to
# match that fallback's unit.
ARCHIVED_AT_LABEL_KEY = "omnigent.archived_at"

# Server-reserved label whose value is the archive revision whose teardown
# waits for the whole session tree to go idle before it is torn down. It
# matches only its own revision, so unarchive or re-archive voids it.
ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY = "omnigent.archive_stop_when_idle"

# Server-reserved label whose value is the archive revision whose teardown
# should also remove the root's server-created worktree. Keyed to the
# revision so unarchive or re-archive voids it.
ARCHIVE_DELETE_WORKTREE_LABEL_KEY = "omnigent.archive_delete_worktree"
ARCHIVE_KEEP_WORKTREE_LABEL_KEY = "omnigent.archive_keep_worktree"
ARCHIVE_WORKTREE_MODE_LABEL_KEY = "omnigent.archive_worktree_mode"
ARCHIVE_REMOVED_WORKTREE_LABEL_KEY = "omnigent.archive_removed_worktree"
ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY = "omnigent.archive_worktree_admission_fence"
ARCHIVE_WORKTREE_ADMISSION_FENCE_ALIAS_PREFIX = f"{ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY}."
ARCHIVE_CASCADE_LABEL_KEY = "omnigent.archive_cascade"
PROJECT_ARCHIVE_LABEL_KEY = "omnigent.project_archive"


def project_archive_batch_label_key(batch: str) -> str:
    """A project's own provenance survives later archives by other projects."""
    return f"{PROJECT_ARCHIVE_LABEL_KEY}.{batch}"


def archive_cascade_members(conv: Conversation) -> dict[str, int]:
    """Return the child generations archived by this exact root revision."""
    raw = conv.labels.get(ARCHIVE_CASCADE_LABEL_KEY)
    if raw is None:
        return {}
    value = json.loads(raw)
    if value["revision"] != conv.archive_revision:
        return {}
    return json.loads(
        "".join(conv.labels[f"{ARCHIVE_CASCADE_LABEL_KEY}.{i}"] for i in range(value["chunks"]))
    )


def worktree_admission_fingerprint(host_id: str, path: str) -> str:
    """Hash a host/root binding without placing its path in a label."""
    parsed = PureWindowsPath(path) if PureWindowsPath(path).is_absolute() else PurePosixPath(path)
    normalized = (
        str(parsed).replace("\\", "/").lower()
        if isinstance(parsed, PureWindowsPath)
        else str(parsed)
    )
    return hashlib.sha256(f"{host_id}\0{normalized.rstrip('/')}".encode()).hexdigest()


def worktree_admission_ancestor_fingerprints(host_id: str, path: str) -> list[str]:
    """Return removal-fence fingerprints for a path and its parents."""
    parsed = PureWindowsPath(path) if PureWindowsPath(path).is_absolute() else PurePosixPath(path)
    return [
        worktree_admission_fingerprint(host_id, str(ancestor))
        for ancestor in (parsed, *parsed.parents)
    ]


# New-session id an archived session was continued into (``POST
# /v1/sessions/{sid}/continue``). The archived row keeps the pointer so a
# repeat continue returns the same session instead of minting another one.
CONTINUED_TO_LABEL_KEY = "omnigent.continued_to"

# Succession operation labels. The move transaction writes ``succeeded_by``
# (old → new) and ``succeeds`` (new → old); ``handover_item`` and
# ``rotate_requested`` are per-rotation facts a session records for itself.
# They describe ONE operation, but rotation clients copy the old session's
# labels wholesale into every replacement, so the create route strips them
# from any create body instead of letting a copy read as a fresh fact.
SUCCEEDED_BY_LABEL_KEY = "omnigent.succeeded_by"
SUCCEEDS_LABEL_KEY = "omnigent.succeeds"
SUCCESSION_PARENT_HISTORY_LABEL_KEY = "omnigent.succession_parent_history"
HANDOVER_ITEM_LABEL_KEY = "omnigent.handover_item"
ROTATE_REQUESTED_LABEL_KEY = "omnigent.rotate_requested"
ROTATION_SUCCESSOR_LABEL_KEY = "omnigent.rotation_successor"
# In-place /clear replay boundary: cold history loads start strictly after this
# item ID while leaving the full pre-clear transcript visible in the UI.
HISTORY_CLEAR_AFTER_LABEL_KEY = "omnigent.history_clear_after"

# Server-owned: epoch seconds when a host or runner disconnect interrupted this
# session's turn, ``""`` once the run continues. It survives the runner's passive
# reconnect so views can offer to resume a turn that never did.
RUN_INTERRUPTED_AT_LABEL_KEY = "omnigent.run_interrupted_at"
# Server-owned: epoch seconds when quota stop-line enforcement stopped a running
# session; cleared on next turn/output or explicit stop.
QUOTA_STOPPED_AT_LABEL_KEY = "omnigent.quota_stopped_at"
# Server-owned: open interactive auxiliary terminal count reported by the bound
# runner's pending-work heartbeat; ``""`` when 0 or cleared on disconnect.
OPEN_USER_TERMINALS_LABEL_KEY = "omnigent.open_user_terminals"
OPEN_USER_TERMINALS_GEN_LABEL_KEY = "omnigent.open_user_terminals.gen"
# Persisted intent flag on old_id linking a committed succession move receipt to
# an extractive handover summary so resume generates it before opening.
EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY = "omnigent.extractive_handover_requested"

# Every ACP thread id this session has bound, oldest first, comma-separated.
# The live id's own label (``omnigent.acp.session_id``) is overwritten on each
# ACP ``session/new`` — in-place ``/clear`` included — so the pre-clear id a
# tool recorded would otherwise be unrecoverable. This history is what the
# read-only lookup resolves such an id against. Bounded: the oldest ids drop
# off a session that rotates very often, and the live id is always present.
ACP_SESSION_ID_HISTORY_LABEL_KEY = "omnigent.acp.session_id.history"
# Separator and escape for an id that may contain the separator or a space. Ids
# are percent-encoded (``%`` then ``,``) so the split is reversible and every
# stored id is exact: a truncated id would silently alias a sibling prefix.
ACP_SESSION_ID_HISTORY_SEPARATOR = ","
ACP_SESSION_ID_HISTORY_ESCAPE_PREFIX = "%"
# The history shares one label column (see ``LABEL_VALUE_MAX_LEN``); the count is
# a budget only. Entries are dropped whole, newest-last, never cut.
ACP_SESSION_ID_HISTORY_MAX_IDS = 6
#: The label column ceiling (kept as a literal so the store package does not
#: import the DB models just for a bound; ``tests/stores`` pins them together).
_ACP_HISTORY_VALUE_MAX_LEN = 256
#: Longest ESCAPED entry, measured after escaping: a single id that fits the
#: whole column is storable exactly; one that does not is not stored at all.
_ACP_HISTORY_ID_MAX_LEN = _ACP_HISTORY_VALUE_MAX_LEN
SUCCESSION_OPERATION_LABEL_KEYS = frozenset(
    {
        SUCCEEDED_BY_LABEL_KEY,
        SUCCEEDS_LABEL_KEY,
        SUCCESSION_PARENT_HISTORY_LABEL_KEY,
        HANDOVER_ITEM_LABEL_KEY,
        ROTATE_REQUESTED_LABEL_KEY,
        ROTATION_SUCCESSOR_LABEL_KEY,
    }
)


def _encode_acp_history_id(acp_session_id: str) -> str:
    """Escape one ACP thread id for the history label.

    Only the separator (and the escape itself) need escaping, so a plain UUID
    stays byte-identical and the encoding is reversible for any id.

    :param acp_session_id: The exact id as the agent reported it.
    :returns: The id, safe to join on :data:`ACP_SESSION_ID_HISTORY_SEPARATOR`.
    """
    escaped = acp_session_id.replace(
        ACP_SESSION_ID_HISTORY_ESCAPE_PREFIX, ACP_SESSION_ID_HISTORY_ESCAPE_PREFIX * 2
    )
    return escaped.replace(ACP_SESSION_ID_HISTORY_SEPARATOR, "%2C")


def _decode_acp_history_id(encoded: str) -> str:
    """Reverse :func:`_encode_acp_history_id` for one history entry.

    :param encoded: One separator-delimited entry from the history label.
    :returns: The id it was written from (a malformed entry decodes as itself,
        so it matches nothing rather than something wrong).
    """
    out: list[str] = []
    index = 0
    while index < len(encoded):
        char = encoded[index]
        if char != ACP_SESSION_ID_HISTORY_ESCAPE_PREFIX:
            out.append(char)
            index += 1
            continue
        if encoded[index : index + 3] == "%2C":
            out.append(ACP_SESSION_ID_HISTORY_SEPARATOR)
            index += 3
            continue
        if encoded[index : index + 2] == "%" * 2:
            out.append(ACP_SESSION_ID_HISTORY_ESCAPE_PREFIX)
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


# Per-session secret keying artifact-link tokens; server-internal (never
# client-settable, never shown to viewers). Deleting or rotating it revokes
# every link of the session.
ARTIFACT_LINK_KEY_LABEL = "omnigent.artifact_link_key"


def is_artifact_link_key(key: str) -> bool:
    """
    Return whether ``key`` is the server-reserved artifact-link key.

    :param key: A label key to test.
    :returns: ``True`` for :data:`ARTIFACT_LINK_KEY_LABEL` and every
        collation look-alike.
    """
    return _may_collate_to(key, ARTIFACT_LINK_KEY_LABEL, prefix=False)


@lru_cache(maxsize=8192)
def _may_collate_to(key: str, target: str, *, prefix: bool) -> bool:
    # MySQL's accent-insensitive collation equates characters a skeleton
    # cannot list. Over-approximating only refuses a look-alike key on a
    # false positive.
    positions = {0}
    for ch in unicodedata.normalize("NFKD", key.strip()).casefold():
        if prefix and len(target) in positions:
            return True
        if ch.isascii() and ch.isprintable():
            positions = {pos + 1 for pos in positions if pos < len(target) and target[pos] == ch}
        else:
            positions = {
                pos + advance
                for pos in positions
                for advance in range(4)
                if pos + advance <= len(target)
            }
        if not positions:
            return False
    return len(target) in positions


def is_codex_permission_observation_label_key(key: str) -> bool:
    """Return whether a key can collate to the server-owned Codex observation."""
    return _may_collate_to(key, CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY, prefix=False)


def is_touched_label_key(key: str) -> bool:
    """
    Return whether ``key`` belongs to the per-user ``omnigent.touched`` family.

    :param key: A label key to test.
    :returns: ``True`` for the bare prefix, every ``omnigent.touched.<user>``
        key, and every collation look-alike.
    """
    return _may_collate_to(key, TOUCHED_LABEL_KEY, prefix=False) or _may_collate_to(
        key, TOUCHED_LABEL_KEY + ".", prefix=True
    )


def is_wait_spec_label_key(key: str) -> bool:
    """Return whether ``key`` names an executable durable-wait spec or a chunk.

    The spec says how to probe a process/file/command, so it must stay on the
    server. The display metadata and the state record (``WAIT_META_KEY`` /
    ``WAIT_STATE_KEY``) are inert and remain visible.

    :param key: A label key to test.
    :returns: ``True`` for ``WAIT_SPEC_KEY`` and every ``WAIT_SPEC_KEY.<n>``.
    """
    return key == WAIT_SPEC_KEY or key.startswith(f"{WAIT_SPEC_KEY}.")


def is_server_secret_label_key(key: str) -> bool:
    """
    Return whether ``key`` is a server-owned label that must not leave the server.

    The reserved set is the artifact-link secret, the per-user
    ``omnigent.touched.<user>`` interaction times (bare prefix and suffixed),
    and executable durable-wait specs (including their chunk siblings).

    :param key: A label key to test.
    :returns: ``True`` for every server-secret key.
    """
    return is_artifact_link_key(key) or is_touched_label_key(key) or is_wait_spec_label_key(key)


def drop_server_secret_labels(labels: dict[str, str]) -> dict[str, str]:
    """
    Remove server-secret label keys from a label map headed elsewhere.

    ``ARTIFACT_LINK_KEY_LABEL`` is the per-session secret that signs artifact
    capability URLs: any holder of the value can forge links for the session,
    so it must never leave the server — not in a session payload, a label
    response, a runner init snapshot, or a policy's label view. Per-user
    ``omnigent.touched.<user>`` interaction times are private the same way, and
    an executable wait spec says how to probe a process/file/command, so only
    its display metadata and state record may cross the boundary.

    :param labels: The stored conversation labels.
    :returns: A copy with every server-secret key removed.
    """
    return {key: value for key, value in labels.items() if not is_server_secret_label_key(key)}


# Server-owned origin, retained when a schedule's run history is deleted.
SCHEDULED_TASK_ORIGIN_LABEL_KEY = "omnigent.scheduled_task_origin"
SCHEDULED_TASK_PLACEMENT_LABEL_KEY = "omnigent.scheduled_task_placement"
SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY = "omnigent.scheduled_task_worktree_source_sha256"
# Server-owned: the automation run this session serves, set before each run's
# prompt is sent. Journal entries the session records are attributed to it.
SCHEDULED_TASK_RUN_LABEL_KEY = "omnigent.scheduled_task_run"
SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY = "omnigent.scheduled_task_initial_run"
SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX = "omnigent.pending_scheduled_run."
# Server-owned: the session's current loop, shared by all editors.
LOOP_TIMER_LABEL_PREFIX = "omnigent.loop_timer."
LOOP_TIMER_LABEL_KEY = LOOP_TIMER_LABEL_PREFIX + "current"
# Server-owned: set once another session supersedes this one (/clear, /rewind). No loop
# arms or fires here afterwards, so one armed as its viewers moved on can't tick unseen.
LOOP_TIMER_SUPERSEDED_LABEL_KEY = LOOP_TIMER_LABEL_PREFIX + "superseded"


class LoopSessionSupersededError(Exception):
    """The source no longer accepts a new loop."""


# Server-owned: marks the discussion a created seat belongs to, and whether
# an existing seat session currently has a discussion focus projection.
DISCUSSION_SEAT_LABEL_KEY = "omnigent.discussion_seat"
DISCUSSION_FOCUS_LABEL_KEY = "omnigent.discussion_focus"

# The run whose agent has appended real activity; copied history never sets it.
SCHEDULED_TASK_ACTIVITY_LABEL_KEY = "omnigent.scheduled_task_activity"

# Server-owned: marks the copy an automation starts each run from (its source
# session). The value is the task id; runs never inherit it.
SCHEDULED_TASK_SOURCE_LABEL_KEY = "omnigent.scheduled_task_source"
# Server-owned: the automation whose run's session tree launched this independent or
# sibling session, directly or through other launches. Forks drop it.
SCHEDULED_TASK_LAUNCH_LABEL_KEY = "omnigent.scheduled_task_launch"

# Compare-and-swap rounds swap_label tries before giving up on a contended label.
_LABEL_SWAP_ATTEMPTS = 5

# Creation provenance only; this does not confer parentage or permissions.
CREATED_BY_SESSION_LABEL_KEY = "omnigent.created_by_session_id"
# Server-owned: the project identity a session was started as. Forks don't copy it.
PROJECT_IDENTITY_LABEL_KEY = "omnigent.project_identity_id"
# Server-owned: creation has reserved the role but can still roll back.
PROJECT_IDENTITY_PENDING_LABEL_KEY = "omnigent.project_identity_pending"
# Server-owned approval provenance, inherited independently of identity binding.
ROLE_APPROVAL_REQUIRED_LABEL_KEY = "omnigent.role_approval_required"
FAMILY_PIN_LABEL_PREFIX = "omnigent.family_pinned."
MAX_SESSION_FAMILY_MEMBERS = 100


def family_pinned_label_key(user_id: str | None) -> str:
    """Derive the caller's family pin key within the label column's length limit."""
    return _scoped_pin_key(FAMILY_PIN_LABEL_PREFIX, user_id)


# Labels that must NOT cross into a new session context — deliberately
# dropped both when forking (not copied to the clone) and on an in-place
# agent switch (deleted from the switched session). Two distinct reasons
# put a key here:
#
#   * Runtime state bound to ONE running instance — the native bridge-id
#     labels would route the new context's terminal + web injection to the
#     SOURCE's claude/codex bridge (whose active-session marker isn't the
#     clone → "session no longer active"); the context-size metrics would
#     display the source's last usage. The bridge-id literals mirror the
#     harness modules' ``*_BRIDGE_ID_LABEL_KEY`` constants; a store test
#     cross-checks them so a rename in those modules fails loudly here.
#
#   * Per-context safety opt-in — the DANGEROUS codex full-bypass directive
#     (:data:`CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY`). Letting it ride into a
#     fork (a new session + workspace) or survive an agent switch would
#     silently re-arm ``--dangerously-bypass-approvals-and-sandbox`` with no
#     typed re-confirmation and no banner, violating the "impossible to
#     enable accidentally" contract (#657). Dropping it forces each session
#     that runs bypass to make its own explicit opt-in.
#
#   * Per-session secret — :data:`ARTIFACT_LINK_KEY_LABEL`. Inheriting it
#     would keep the source's links valid against a new session context whose
#     viewers never held them; the clone mints its own key on first use.
_INSTANCE_SCOPED_LABEL_KEYS = frozenset(
    {
        "omnigent.standing_approval",
        "omnigent.standing_pass",
        "omnigent.claude_native.bridge_id",
        "omnigent.codex_native.bridge_id",
        "omnigent.last_auto_compact_token_limit",
        "omnigent.last_context_tokens",
        "omnigent.last_context_window",
        "omnigent.goal_state",
        "omnigent.child_idle",
        "omnigent.child_idle_batch",
        "omnigent.child_cap",
        "omnigent.child_idle_resume",
        "omnigent.checkin_drift",
        "omnigent.timer_waits",
        "omnigent.aq_idem",
        "omnigent.last_provider_usage_limits",
        "omnigent.startup",
        "omnigent.launched_model",
        "omnigent.acp.session_id",
        # The rotated-away ids belong to THIS session's vendor threads. A fork
        # opens its own thread, so carrying them would make one id resolve to
        # two sessions and stop resolving at all.
        ACP_SESSION_ID_HISTORY_LABEL_KEY,
        "omnigent.auto_title_disabled",
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
        CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY,
        ARTIFACT_LINK_KEY_LABEL,
        ROTATION_SUCCESSOR_LABEL_KEY,
        OPEN_USER_TERMINALS_LABEL_KEY,
        OPEN_USER_TERMINALS_GEN_LABEL_KEY,
        EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY,
    }
)

# Source identity belongs only to the original imported session, and a fork is
# born unarchived so it must not inherit its parent's archive time. The sandbox
# repository records what THIS session's sandbox was built from and a relaunch
# re-clones from it, so a fork that asked for an empty sandbox would otherwise
# have the source's repo re-cloned into it on the first relaunch; the fork's own
# managed launch re-stamps whatever repository it resolves. Unlike runtime
# instance labels, these survive an in-place agent switch but never a fork.
#
# Recorded one label PER repo (``omnigent.sandbox.repo.<index>``), a
# dynamic-suffix family like the per-user pins, so a fork drops the whole family
# by prefix in ``fork_conversation`` (this bare base key still covers any legacy
# single-label session). The literal mirrors the server's
# ``MANAGED_REPO_LABEL_KEY``; a store test cross-checks it so a rename there
# fails loudly here.
_SANDBOX_REPO_LABEL_KEY = "omnigent.sandbox.repo"
# The host id a managed create asked for: a fork launches its own sandbox, so the
# source's id would route the fork to the wrong host. Mirrors the server's
# ``REQUESTED_HOST_ID_LABEL_KEY`` (cross-checked by a store test).
_SANDBOX_REQUESTED_HOST_ID_LABEL_KEY = "omnigent.sandbox.requested_host_id"
_FORK_ONLY_DROPPED_LABEL_KEYS = IMPORT_PROVENANCE_LABEL_KEYS | {
    ARCHIVE_CASCADE_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_PLACEMENT_LABEL_KEY,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    ARCHIVED_AT_LABEL_KEY,
    # A fork of an automation's copy isn't what the automation runs from.
    SCHEDULED_TASK_SOURCE_LABEL_KEY,
    # Nor is a fork of a session a run launched; the automation doesn't share it.
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    # Closing seals only that child (a stopped side chat, a closed sub-agent);
    # forking it is how the user continues it as a session of its own.
    CLOSED_LABEL_KEY,
    DISCUSSION_FOCUS_LABEL_KEY,
    DISCUSSION_SEAT_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    _SANDBOX_REPO_LABEL_KEY,
    _SANDBOX_REQUESTED_HOST_ID_LABEL_KEY,
    # A truncated fork's newest item differs; its next append recomputes it.
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY,
    # The fork's run was not interrupted, quota-stopped, or bound to live PTYs.
    RUN_INTERRUPTED_AT_LABEL_KEY,
    QUOTA_STOPPED_AT_LABEL_KEY,
    OPEN_USER_TERMINALS_LABEL_KEY,
    OPEN_USER_TERMINALS_GEN_LABEL_KEY,
    EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY,
}


@dataclass(frozen=True)
class CreatedSession:
    """
    Result of atomic session and agent creation.

    :param conversation: Newly created session/conversation row.
    :param agent: Newly created session-scoped agent row with
        ``session_id`` pointing at ``conversation.id``.
    """

    conversation: Conversation
    agent: Agent


# Newest compaction items a snapshot aggregate reads. Bounds the work per
# snapshot however long a session has lived; ``count`` saturates here.
COMPACTION_COUNT_CAP = 1000


@dataclass(frozen=True)
class CompactionStats:
    """
    Aggregate view of a conversation's persisted compaction items.

    Returned by :meth:`ConversationStore.get_compaction_stats` so the
    session snapshot can expose a metadata-level compaction signal
    (``compaction_count`` / ``last_compaction_at``) without paging the
    transcript.

    :param count: Compaction items persisted to the conversation, e.g.
        ``2``; ``0`` when none. Exact up to :data:`COMPACTION_COUNT_CAP`,
        which longer histories report instead.
    :param last_compaction_at: Unix epoch seconds of the most recent
        compaction item, or ``None`` when ``count`` is ``0``.
    """

    count: int
    last_compaction_at: int | None


@dataclass(frozen=True)
class SessionTodosUpdate:
    """An accepted native task snapshot and the state it atomically replaced."""

    id: str
    previous: list[dict[str, Any]]


@dataclass(frozen=True)
class ConversationUpdateResult:
    """Result of updating a conversation and its requested model settings.

    :param conversation: The conversation after the update has been persisted.
    :param reasoning_effort_changed: Whether a requested reasoning-effort
        value changed from the value on the locked AP row.
    :param model_override_changed: Whether a requested model override changed
        from the value on the locked AP row.
    """

    conversation: Conversation
    reasoning_effort_changed: bool
    model_override_changed: bool
    archive_outcome: Literal["applied", "already", "conflict"] | None = None


@dataclass(frozen=True)
class SessionConnectivity:
    """
    The minimal session fields the sidebar's online-dot needs.

    Returned by :meth:`ConversationStore.get_session_connectivity` so
    the ``/health`` batch path can decide reachability without an N+1
    fan-out of :meth:`get_conversation` (each of which also fetches
    labels). One row per existing conversation.

    :param runner_id: Runner the session is pinned to, or ``None``
        when no runner has claimed it yet (in-process executor),
        e.g. ``"runner_token_abc123"``.
    :param host_id: Host the session is bound to, or ``None`` for
        CLI-launched / runner-only sessions, e.g. ``"host_abc123"``.
    :param needs_workspace: ``True`` when this is an unbound fork of a
        session that had a working directory (the
        ``omnigent.fork.source_id`` label is set). Forces the online
        dot off while ``runner_id``/``host_id`` are still ``None`` so
        the UI prompts for a host + directory before the clone can run,
        rather than treating it as an in-process session.
    :param imported: ``True`` when this session was imported from a local
        harness transcript (the ``omnigent.import.source`` label is set).
        Like ``needs_workspace``, forces the online dot off while unbound:
        an imported transcript has no live executor anywhere, so it must
        launch a runner on a host before it can run — reporting it offline
        routes the first message into the resume picker.
    :param runner_last_seen: Epoch seconds the bound runner's tunnel was
        last observed alive, written by the replica holding the tunnel.
        ``None`` when never observed (or cleared on graceful disconnect).
        Lets a replica that does NOT hold the tunnel derive
        ``runner_online`` from freshness (see
        :func:`runner_seen_is_fresh`) instead of its own empty registry.
    """

    runner_id: str | None
    host_id: str | None
    needs_workspace: bool
    imported: bool = False
    runner_last_seen: int | None = None


@dataclass(frozen=True)
class ArchivedConversationFacets:
    """Distinct filter values for the caller-visible archived session set."""

    projects: list[str]
    host_ids: list[str]
    agent_ids: list[str]


@dataclass(frozen=True)
class SessionSuccession:
    """One succession receipt with its JSON payloads decoded.

    :param direct_ids: Direct children of the old session moved.
    :param moved_ids: Every session moved — ``direct_ids`` plus all their
        descendants.
    :param opening: Prepared opening payload, or ``None`` before it is built.
    :param opening_item_id: Id of the posted opening item, or ``None``.
    :param dropped: Old session's runtime work that could not move, or ``None``.
    :param questions: Open questions snapshotted before the old card closed,
        or ``None``.
    """

    id: str
    old_id: str
    new_id: str
    phase: str
    direct_ids: list[str]
    moved_ids: list[str]
    opening: dict[str, Any] | None
    opening_item_id: str | None
    dropped: list[dict[str, Any]] | None
    questions: list[dict[str, Any]] | None
    error: str | None
    created_at: int
    updated_at: int

    deferred_runners: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class DetachedCard:
    """One detached card's durable record with its JSON payloads decoded.

    :param kind: ``"approval"`` or ``"question"``.
    :param state: ``"pending"``, ``"answered"`` or ``"settled"``.
    :param mirror: Whether the card is mirrored into ancestor streams.
    :param params: The published ``ElicitationRequestParams`` dump.
    :param payload: What rebuilds the card's verdict text, e.g.
        ``{"aid": "a1b2c3", "action": "Bash(...)"}``.
    :param grant_key: Match key of the re-issued call (approvals only).
    :param verdict: The ``ElicitationResult`` dump once answered.
    :param delivery_text: The ``[System: …]`` message owed to the agent.
    :param expires_at: Epoch seconds the card (or its grant) lapses.
    """

    elicitation_id: str
    session_id: str
    kind: str
    state: str
    mirror: bool
    params: dict[str, Any]
    payload: dict[str, Any]
    grant_key: list[str] | None
    verdict: dict[str, Any] | None
    delivery_text: str | None
    created_at: int
    expires_at: int


@dataclass(frozen=True)
class SpawnTreeUsage:
    """
    One spawn-tree member's place in the tree and its own recorded usage.

    Returned by :meth:`ConversationStore.list_spawn_tree_usage` for cost
    roll-ups that need neither labels nor content.

    :param id: Conversation id.
    :param parent_conversation_id: Parent id, or ``None`` for the root.
    :param session_usage: This conversation's own ``session_usage`` document.
    """

    id: str
    parent_conversation_id: str | None
    session_usage: dict[str, Any]


@dataclass(frozen=True)
class SessionActivity:
    """
    When a session last changed and what it is doing now.

    Returned by :meth:`ConversationStore.get_session_activity` for callers
    that list sessions alongside other records (an automation's runs) and
    need only these fields, not labels or content.

    :param updated_at: Epoch seconds of the session's last update.
    :param live_status: The persisted live status (``"idle"``, ``"running"``,
        ``"waiting"``, ``"failed"``), or ``None`` when none is recorded.
    :param total_cost_usd: Recorded cost for this session, excluding descendants;
        ``None`` when unpriced.
    :param pending_elicitation_count: Current unresolved session approvals/questions;
        ``None`` when not reported.
    :param runner_id: Bound runner, or ``None`` for an in-process session.
    :param archived: Whether the session is archived; ``None`` when the store
        doesn't report it.
    :param current_run_id: The scheduled run the session is attributed to now,
        e.g. ``"run_abc"``; ``None`` when unset or not reported.
    """

    updated_at: int
    live_status: str | None
    total_cost_usd: float | None = None
    pending_elicitation_count: int | None = None
    runner_id: str | None = None
    archived: bool | None = None
    current_run_id: str | None = None


@dataclass(frozen=True)
class SessionListState:
    """Only the child state needed to roll up a session list row."""

    runner_id: str | None
    pending_elicitation_count: int | None
    labels: dict[str, str]


# Freshness window for ``omnigent_conversation_metadata.runner_last_seen``. The tunnel
# replica refreshes live runners every ~30s (the tunnel ping interval),
# so 3 missed refreshes = offline — the same budget the tunnel's own
# keepalive uses and the same shape as ``host_store.HOST_LIVENESS_TTL_S``.
# Level-triggered on purpose: if the runner, its host, or the server
# replica holding the tunnel dies without a graceful disconnect, the
# stale value self-corrects after this window.
RUNNER_LIVENESS_TTL_S = 90


def runner_seen_is_fresh(last_seen: int | None, now: int | None = None) -> bool:
    """
    Return whether a ``runner_last_seen`` stamp is within the liveness TTL.

    :param last_seen: Epoch seconds from ``SessionConnectivity``, or
        ``None`` when the runner was never observed / was cleared.
    :param now: Epoch seconds to measure against; defaults to the
        current time. Pass an explicit value to classify many rows
        against one consistent clock.
    :returns: ``True`` when the stamp exists and is fresh.
    """
    if last_seen is None:
        return False
    ref = now if now is not None else int(time.time())
    return last_seen >= ref - RUNNER_LIVENESS_TTL_S


class NativeReplayConflictError(Exception):
    """A native transcript does not match the next persisted historical item."""


class NativeRecoveryItemSkipped(Exception):
    """Old history omitted this reasoning item; no row or cursor was changed."""


class ConversationNotFoundError(Exception):
    """
    Raised when a required conversation row is missing.

    Store methods use this when absence is not a benign
    no-op and the route layer must return a typed 404.
    """


class ConversationAlreadyExistsError(Exception):
    """Raised when a caller-supplied conversation id is already in use."""


class ConversationLabelConditionFailed(Exception):
    """A conditional append lost its required label before acquiring the row lock."""


class ConversationArchiveClosingError(Exception):
    """Raised when a child create loses to its root archive-close transition."""


class ConversationSubtreeCancelError(Exception):
    """Raised when a child create loses to an active subtree cascade-cancel fence."""


class NameAlreadyExistsError(Exception):
    """
    Raised by ``create_conversation`` when the requested
    ``(parent_conversation_id, title)`` pair already exists.

    Phase 4: the conversations table has a partial unique index
    that enforces sub-agent name uniqueness within a parent.
    SqlAlchemy's ``IntegrityError`` is translated to this exception
    so callers (the ``sys_session_send`` and ``sys_session_send``
    builtins) can surface a clean ``name_already_exists`` tool
    error to the LLM.
    """


class SuccessionRefusedError(ValueError):
    """A child move was refused before any state changed.

    ``code`` names the refusal — ``same_session``, ``not_found``,
    ``not_top_level``, ``target_archived`` or ``title_clash`` — so the
    caller can map it without parsing the message.
    """

    def __init__(self, code: str, message: str, *, successor_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.successor_id = successor_id


def _is_addable_usage_increment(value: Any) -> bool:
    """
    Return whether *value* is a safe additive ``session_usage`` increment.

    Every production caller (the relay ``_accumulate_session_usage`` path)
    only ever adds a finite, non-negative count or cost. A negative or
    non-finite increment is therefore corruption — applied additively it
    would drive a cumulative counter backwards or poison it with ``NaN`` /
    ``inf``, and the relay cost-budget gate reads these very totals — so
    :func:`apply_session_usage_delta` drops it rather than merging it.

    :param value: A flat or ``by_model`` sub-key increment from a delta.
    :returns: ``True`` when *value* is a finite, non-negative, non-bool
        number; ``False`` otherwise.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value >= 0


def apply_session_usage_delta(current: dict[str, Any], delta: dict[str, Any]) -> None:
    """
    Apply a usage *delta* to *current* in place (add semantics, nested-aware).

    Flat numeric keys are summed; ``"by_model"`` sub-dicts are merged by
    model id, summing each model's sub-keys independently. Used by
    :meth:`ConversationStore.increment_session_usage` implementations to
    keep the merge logic in one place.

    Negative and non-finite increments are dropped (see
    :func:`_is_addable_usage_increment`): they can only come from a forged
    runner usage frame and would corrupt the cumulative totals the relay
    cost-budget gate enforces on.

    :param current: Existing ``session_usage`` dict (mutated in place).
    :param delta: Increments to apply (same layout as ``session_usage``).
    """
    for key, value in delta.items():
        if key == "by_model":
            by_model = current.setdefault("by_model", {})
            for model_id, model_delta in value.items():
                bucket = by_model.setdefault(model_id, {})
                for sub_key, sub_value in model_delta.items():
                    if not _is_addable_usage_increment(sub_value):
                        continue
                    bucket[sub_key] = bucket.get(sub_key, 0) + sub_value
        elif _is_addable_usage_increment(value):
            current[key] = current.get(key, 0) + value


@dataclass(frozen=True)
class ProfileHostBinding:
    """Prior binding state checked before a profiled host launch."""

    session_id: str
    host_id: str | None
    workspace: str | None
    git_branch: str | None
    runner_id: str | None
    profile_snapshot: bytes | None
    profile_host_id: str | None
    worktree: str | None = None


class ConversationStore(ABC):
    """
    Abstract base for conversation persistence.

    Manages conversations and their items: creation, lookup,
    paginated listing, appending items, full-text search,
    updates, and deletion.
    """

    project_usage_store: "UsageProjectRollupStore | None" = None

    def list_active_workspace_ids(self) -> list[int]:
        """Return the workspaces with at least one non-archived conversation.

        The default single-workspace implementation names only the caller's
        workspace; multi-workspace stores override it with a real scan.
        """
        return [current_workspace_id()]

    def arm_wait_labels(
        self,
        conversation_id: str,
        upserts: Mapping[str, str],
        *,
        expected_cancel_gen: int,
        expected_archive_rev: int,
    ) -> bool:
        """Atomically replace a session's durable-wait labels under a fence.

        Stores must implement this transactionally under their write lock so
        spec updates cannot race with archive or close transitions.

        :param conversation_id: Session the wait is armed on.
        :param upserts: Spec/meta label values to write.
        :param expected_cancel_gen: Generation the caller observed.
        :param expected_archive_rev: Archive revision the caller observed.
        :returns: ``True`` when the labels were written inside the fence.
        """
        raise NotImplementedError

    def mutate_wait_state_fenced(
        self,
        conversation_id: str,
        *,
        expected_spec_id: str,
        expected_cancel_gen: int,
        expected_archive_rev: int,
        expected_host_id: str | None = None,
        check_host_id: bool = False,
        resolved_host_id: str | None = None,
        expected_settled_pos: int | None = None,
        expected_state_raw: str | None,
        new_state_raw: str | None,
        clear_on_stale: bool = True,
    ) -> Literal["ok", "replaced", "stale", "conflict"]:
        """Compare-and-set a session's wait state record against a moving fence.

        Stores must implement this transactionally under their write lock so
        wait-state updates cannot race with newer specs or turn advancement.

        :returns: ``ok`` after the write, ``replaced`` when another spec won,
            ``stale`` when the session moved past the fence, ``conflict`` when
            the state label changed since it was observed.
        """
        raise NotImplementedError

    def mutate_wait_owner_wake_fenced(
        self,
        conversation_id: str,
        *,
        expected_spec_id: str,
        expected_cancel_gen: int,
        expected_archive_rev: int,
        expected_host_id: str | None = None,
        check_host_id: bool = False,
        resolved_host_id: str | None = None,
        expected_settled_pos: int | None = None,
        expected_owner_wake_raw: str | None,
        new_owner_wake_raw: str | None,
        clear_wait: bool = False,
        clear_on_stale: bool = False,
        allow_terminal_fallback: bool = False,
    ) -> Literal["ok", "replaced", "stale", "conflict"]:
        """Compare-and-set a wait's single-claim owner-wake receipt under row lock."""
        raise NotImplementedError

    def list_pending_inputs_page(
        self,
        conversation_id: str,  # noqa: ARG002
        *,
        after: int | None = None,  # noqa: ARG002
        limit: int = MAX_PENDING_INPUTS,  # noqa: ARG002
    ) -> tuple[list[ConversationItem], int | None]:
        """
        Page the conversation's startup inputs in submission order.

        :param after: The cursor a previous page returned, or ``None`` to start.
        :param limit: Most inputs to return.
        :returns: The inputs and the cursor for the next page, ``None`` at the end.
        """
        return [], None

    def list_pending_inputs(self, conversation_id: str) -> list[ConversationItem]:
        """Return all startup inputs (at most ``MAX_PENDING_INPUTS``) in submission order."""
        items: list[ConversationItem] = []
        after: int | None = None
        while True:
            page, after = self.list_pending_inputs_page(conversation_id, after=after)
            items.extend(page)
            if after is None:
                return items

    def transition_pending_input(
        self,
        conversation_id: str,
        item_id: str,
        *,
        expected: str,
        status: str | None,
        expected_labels: Mapping[str, str | None] | None = None,
        receipt_deadline: float | None = None,
        expected_receipt_deadline: float | Literal["unset"] | None = None,
    ) -> bool:
        """Change delivery state, optionally fencing it by labels or a receipt deadline."""
        raise NotImplementedError

    def settle_pending_inputs(
        self,
        conversation_id: str,
        *,
        cancel: bool = False,
        cancelled_out: list[ConversationItem] | None = None,
    ) -> list[str]:
        """Atomically settle the startup label against current pending rows.

        With *cancel*, delete unsent inputs and retain cancellation for submitted
        inputs. Serialize with input claims, appends, and other settlement calls.
        When *cancelled_out* is given, append deleted pending items after commit.
        Return the submitted input IDs that remain after settlement.
        """
        raise NotImplementedError

    supports_session_recovery = False

    def admit_session_recovery(self, conversation_id: str, expected: SessionRecovery) -> bool:
        """Order turn admission against new input and the current host/runner binding."""
        del conversation_id, expected
        return False

    def get_session_recovery(self, conversation_id: str) -> SessionRecovery | None:
        """Read private recovery intent; unsupported stores do not opt in."""
        del conversation_id
        return None

    def get_session_recoveries(self, conversation_ids: list[str]) -> dict[str, SessionRecovery]:
        """Read recovery intent for many sessions, omitting sessions without one."""
        return {
            conversation_id: recovery
            for conversation_id in dict.fromkeys(conversation_ids)
            if (recovery := self.get_session_recovery(conversation_id)) is not None
        }

    def get_session_interruption_time(self, conversation_id: str) -> int | None:
        """Original disconnect-error timestamp, or None when unavailable."""
        del conversation_id
        return None

    def replace_session_recovery(
        self,
        conversation_id: str,
        expected: SessionRecovery | None,
        recovery: SessionRecovery | None,
        *,
        expected_conversation: Conversation | None = None,
    ) -> bool:
        """Compare and replace recovery intent under the conversation input lock."""
        del conversation_id, expected, recovery, expected_conversation
        return False

    def list_host_conversation_ids(
        self,
        host_id: str,  # noqa: ARG002
        *,
        after: str | None = None,  # noqa: ARG002
        limit: int = 32,  # noqa: ARG002
    ) -> list[str]:
        """Page the sessions assigned to a host, including not-yet-launched sessions."""
        return []

    def __init__(
        self, storage_location: str, conversation_storage_location: str | None = None
    ) -> None:
        """
        Initialize the conversation store.

        :param storage_location: Backend-specific storage URI for the
            Omnigent operational DB, e.g. ``"sqlite:///conversations.db"``.
        :param conversation_storage_location: Optional URI for the Agent Platform DB.
            When ``None`` (default), the AP tables live in the same DB as
            the Omnigent tables.
        """
        self.storage_location = storage_location
        self.conversation_storage_location = conversation_storage_location

    @abstractmethod
    def create_conversation(
        self,
        kind: str = "default",
        title: str | None = None,
        parent_conversation_id: str | None = None,
        agent_id: str | None = None,
        runner_id: str | None = None,
        sub_agent_name: str | None = None,
        host_id: str | None = None,
        workspace: str | None = None,
        git_branch: str | None = None,
        worktree: str | None = None,
        terminal_launch_args: list[str] | None = None,
        conversation_id: str | None = None,
        project_id: str | None = None,
        project_admission: Literal["reject", "inherit"] = "reject",
        project_owner_user_id: str | None = None,
        inference_snapshot: dict[str, Any] | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        model_override: str | None = None,
        cost_control_mode_override: str | None = None,
        subagent_routing_override: str | None = None,
        harness_override: str | None = None,
        side_chat_parent_id: str | None = None,
    ) -> Conversation:
        """
        Create a new conversation. Generates a unique
        conversation_id.

        ``root_conversation_id`` is set automatically: for
        top-level conversations (no ``parent_conversation_id``)
        it equals the new ``id``; for child conversations it is
        inherited from the parent's ``root_conversation_id``
        (which itself ultimately resolves to the top-level
        conversation in the spawn tree).

        :param kind: Conversation type. ``"default"`` for
            user-initiated, ``"sub_agent"`` for sub-agent
            execution conversations.
        :param title: Optional title. Phase 4 named sub-agents
            store ``"<type>:<name>"`` so the partial unique index
            can enforce ``(parent_conversation_id, title)``
            uniqueness within a parent.
        :param parent_conversation_id: Phase 4 — for child
            sub-agent conversations, the owning parent's id.
            ``None`` for top-level conversations.
        :param agent_id: Agent to bind at creation time, e.g.
            ``"ag_abc123"``. ``None`` only for legacy rows or
            callers that cannot bind a conversation.
        :param runner_id: Optional runner binding to persist at
            creation time, e.g. ``"runner_abc123"``. Used when
            creating child sub-agent conversations so they inherit
            the parent session's current runner affinity.
        :param sub_agent_name: For sub-agent sessions, the
            sub-agent type name within the parent's spec tree,
            e.g. ``"summarizer"``. ``None`` for top-level.
        :param host_id: Host that should launch the runner for
            this session, e.g. ``"host_a1b2c3d4..."``. ``None``
            for CLI-initiated sessions.
        :param workspace: Absolute path on disk where the runner
            should start, e.g. ``"/Users/corey/universe/src/foo"``.
            Required when ``host_id`` is set (a DB check constraint
            enforces this); optional otherwise. The caller passes
            the canonicalized realpath returned by ``host.stat``;
            this method does no path expansion. When a git worktree
            was created, this is the worktree directory path.
        :param git_branch: Git branch checked out in the session's
            worktree, e.g. ``"feature/login"``. Set only when the
            session was created with a server-created worktree;
            ``None`` otherwise. See designs/SESSION_GIT_WORKTREE.md.
        :param worktree: The session's working tree when it differs from
            ``workspace`` (its launch directory), e.g. a worktree placed
            inside the project entry. ``None`` for sessions whose launch
            directory is their working tree (the common case).
        :param terminal_launch_args: Optional pass-through CLI args
            for a native terminal wrapper (claude / codex), e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            the column NULL; a list (including ``[]``) is persisted
            so the runner applies it when it auto-launches the
            terminal.
        :param conversation_id: Optional caller-supplied identifier.
            ``None`` generates a new random id. Reserved for flows that
            require database-enforced idempotency.
        :param labels: Initial conversation labels to persist with the
            conversation.
        :param reasoning_effort: Optional per-session reasoning effort.
        :param model_override: Optional per-session model override.
        :param cost_control_mode_override: Optional per-session cost-control mode.
        :param subagent_routing_override: Optional per-session sub-agent routing mode.
        :param harness_override: Optional per-session harness override.
        :param side_chat_parent_id: The session whose Workspace rail lists this
            conversation as a side chat, e.g. ``"conv_abc123"``; ``None`` for
            anything else.
        :returns: The newly created :class:`Conversation`.
        :raises NameAlreadyExistsError: If
            ``parent_conversation_id`` is not ``None`` and a
            sibling with the same ``title`` already exists
            (Phase 4 partial unique index violation).
        :raises ConversationNotFoundError: If
            ``parent_conversation_id`` is set but the parent
            row does not exist (root id can't be inherited).
        :raises ConversationAlreadyExistsError: If a caller-supplied
            ``conversation_id`` is already in use.
        """
        ...

    def create_session_successor(
        self,
        source: Conversation,
        *,
        initial_labels: dict[str, str],
        terminal_launch_args: list[str] | None,
    ) -> Conversation:
        """Create or resume the stable successor for one source incarnation."""
        raise NotImplementedError

    @abstractmethod
    def get_conversation(
        self, conversation_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        """
        Return the conversation, or ``None`` if it does not exist.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param label_keys: Exact label keys to load; ``None`` loads all labels.
        :returns: The :class:`Conversation` if found, otherwise
            ``None``.
        """
        ...

    @abstractmethod
    def find_conversation_by_external_session_id(
        self,
        external_session_id: str,
    ) -> Conversation | None:
        """Find an existing conversation wrapping one external (harness) session id.

        Both an imported transcript and a natively-run session record the
        external id, so import dedup resolves against either through this one
        lookup. When several rows share the id, the earliest-created wins.

        :param external_session_id: Source harness session id.
        :returns: The matching conversation, or ``None``.
        """
        ...

    def find_conversations_by_external_session_ids(
        self, session_ids: set[str]
    ) -> list[Conversation]:
        """Batch session lookup; stores may override this compatibility fallback."""
        return [
            conv
            for session_id in session_ids
            if (conv := self.find_conversation_by_external_session_id(session_id)) is not None
        ]

    @abstractmethod
    def get_runner_ids(self, conversation_ids: list[str]) -> dict[str, str | None]:
        """
        Return ``conversation_id -> runner_id`` for a batch of sessions.

        Bulk variant for the sidebar runner-online dot path. Missing
        ids are omitted; ids without a bound runner map to ``None``.
        """
        ...

    @abstractmethod
    def get_runner_liveness(self, conversation_id: str) -> tuple[str | None, int | None] | None:
        """Return the bound runner ID and heartbeat from the metadata database.

        Reads neither conversation data nor labels, so an unrelated
        conversation backend outage cannot hide a healthy runner.

        :param conversation_id: Session/conversation ID to look up.
        :returns: ``(runner_id, runner_last_seen)``, or ``None`` if the
            metadata row is missing. Either field may be ``None``.
        """
        ...

    @abstractmethod
    def get_session_connectivity(
        self, conversation_ids: list[str]
    ) -> dict[str, SessionConnectivity]:
        """
        Return connectivity fields for a batch of sessions in one query.

        Powers the sidebar's online-dot batch check (``GET /health``)
        without the N+1 fan-out of calling :meth:`get_conversation`
        per id (each of which also issues a second labels query). One
        ``SELECT`` over the conversations table plus one over the
        connectivity-label rows (the fork-source marker). Missing ids
        are omitted from the result.

        :param conversation_ids: Session/conversation IDs to look up,
            e.g. ``["conv_abc123", "conv_def456"]``. Duplicates are
            tolerated.
        :returns: Mapping ``conversation_id -> SessionConnectivity``.
            Ids with no conversation row are absent (callers treat a
            missing id as reachable, mirroring the single-row path).
        """
        ...

    @abstractmethod
    def get_session_activity(self, conversation_ids: list[str]) -> dict[str, SessionActivity]:
        """
        Return each session's last update time, live status and cost in one batch.

        Reads activity, usage and the current scheduled run label per id, so the
        cost is bounded by the id count. Missing ids are omitted from the result.

        :param conversation_ids: Conversation ids, e.g. ``["conv_abc123"]``.
            Duplicates are tolerated; empty input returns ``{}`` without a query.
        :returns: Mapping ``conversation_id -> SessionActivity``.
        """
        ...

    @abstractmethod
    def get_conversations(
        self, conversation_ids: list[str], *, label_keys: tuple[str, ...] | None = None
    ) -> dict[str, Conversation]:
        """
        Fetch a batch of conversations by id in a single round-trip.

        Bulk variant of :meth:`get_conversation` for callers that hold
        a known id set and would otherwise fan out one read per id —
        e.g. the ``WS /v1/sessions/updates`` stream rescanning its
        watch-set every interval. Labels are batched too, so the whole
        call is a small constant number of queries regardless of the id
        count.

        :param conversation_ids: Conversation ids to fetch,
            e.g. ``["conv_abc123", "conv_def456"]``. Duplicates are
            tolerated. Empty input returns an empty map without
            touching the database.
        :param label_keys: Exact label keys to hydrate; ``None`` loads all labels.
        :returns: Mapping ``{conversation_id: Conversation}``. Ids that
            don't resolve to a row are omitted (the caller decides
            whether a missing id is an error), so the result may be
            smaller than the input.
        """
        ...

    def get_session_list_state(
        self, conversation_ids: list[str], *, label_keys: tuple[str, ...] = ()
    ) -> dict[str, SessionListState]:
        """Read rollup fields and selected labels without loading chat or usage state."""
        return {
            cid: SessionListState(
                conv.runner_id,
                conv.pending_elicitation_count,
                {key: value for key, value in conv.labels.items() if key in label_keys},
            )
            for cid, conv in self.get_conversations(conversation_ids).items()
        }

    def get_conversation_labels(
        self, conversation_id: str, *, keys: tuple[str, ...]
    ) -> dict[str, str]:
        """Read selected labels without hydrating the conversation."""
        conv = self.get_conversation(conversation_id)
        return {key: conv.labels[key] for key in keys if key in conv.labels} if conv else {}

    def response_start_position(self, conversation_id: str, response_id: str) -> int | None:
        """Return the durable position of a response's first item."""
        raise NotImplementedError

    @abstractmethod
    def list_child_conversation_ids_by_parent(
        self,
        parent_conversation_ids: list[str],
    ) -> dict[str, list[str]]:
        """
        Return direct sub-agent child ids grouped by parent conversation.

        Batched counterpart to calling :meth:`list_conversations` with
        ``kind="sub_agent"`` and one ``parent_conversation_id`` at a
        time. Callers use this when they only need child identity (for
        example, rolling live child status into parent session rows) and
        should not pay for full child entities or one query per parent.

        :param parent_conversation_ids: Parent conversation ids to
            inspect, e.g. ``["conv_parent1", "conv_parent2"]``.
            Duplicates are tolerated.
        :returns: Mapping from every unique input parent id to the
            matching direct child ids. Parents with no direct sub-agent
            children, or ids that do not exist, map to an empty list.
        """
        ...

    def count_counted_children(self, parent_conversation_id: str) -> int:
        """Count open, unnamed direct children outside scheduled extra slots.

        This fallback keeps alternate store implementations compatible.
        """
        ids = self.list_child_conversation_ids_by_parent([parent_conversation_id]).get(
            parent_conversation_id, []
        )
        return sum(
            child is not None
            and not child.archived
            and child.sub_agent_name is None
            and child.labels.get(SCHEDULED_TASK_PLACEMENT_LABEL_KEY) != "under_lead"
            and DISCUSSION_SEAT_LABEL_KEY not in child.labels
            for child in self.get_conversations(ids).values()
        )

    def has_active_direct_child(self, parent_conversation_id: str) -> bool:
        """Whether an unarchived direct child is durably running or waiting."""
        ids = self.list_child_conversation_ids_by_parent([parent_conversation_id]).get(
            parent_conversation_id, []
        )
        return any(
            not child.archived and child.live_status in ("running", "waiting")
            for child in self.get_conversations(ids).values()
        )

    @abstractmethod
    def list_child_conversation_ids_page(
        self,
        parent_conversation_id: str,
        *,
        after: tuple[int, str] | None = None,
        limit: int = 128,
    ) -> list[tuple[str, int]]:
        """Return one parent's children as (ID, creation time) in descending key order.

        Pass the last row's (creation time, ID) as *after* to continue via
        the workspace/parent/creation-time/ID index.
        """
        ...

    @abstractmethod
    def list_side_chat_ids(
        self,
        parent_id: str,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> list[str]:
        """Return the ids of *parent_id*'s side chats in id order.

        Reads at most *limit* index entries. There is no per-row access check:
        only the owner of the parent's root can start side chats there, and
        the routes list them to that owner alone.

        :param parent_id: Session whose rail lists the side chats, e.g. ``"conv_abc123"``.
        :param after: Cursor: the previous page's last id.
        :param limit: Maximum ids to return.
        :returns: Side-chat ids, e.g. ``["conv_side1"]``.
        """
        ...

    @abstractmethod
    def get_item(self, conversation_id: str, item_id: str) -> ConversationItem | None:
        """
        Fetch one persisted item by id, or ``None`` when absent.

        A bounded point lookup on the item's key, never a scan. Lets the native
        mirror path recognise a forwarder retry of an item it has already
        persisted before it touches the pending-input queue.

        :param conversation_id: The conversation to look in, e.g. ``"conv_abc123"``.
        :param item_id: The item id, e.g. a source-derived ``stable_id``.
        :returns: The item, or ``None``.
        """
        ...

    def transcript_boundary_after_item(self, conversation_id: str, item_id: str) -> int | None:
        """The exclusive transcript position after an observed item, or None if absent."""
        del conversation_id, item_id
        return None

    @abstractmethod
    def list_items(
        self,
        conversation_id: str,
        limit: int = 100,
        after: str | None = None,
        before: str | None = None,
        order: str = "asc",
        type: str | None = None,
        *,
        before_position: int | None = None,
        response_id: str | None = None,
        created_since: int | None = None,
    ) -> PagedList[ConversationItem]:
        """
        Return items in a conversation with cursor-based pagination.

        ``order`` controls the sort direction on ``position``
        (``"asc"`` = chronological, ``"desc"`` = reverse).

        Both ``after`` and ``before`` can be used together to
        select a window. Used by the agent loop
        (``after=last_seen``) to poll for steering items.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param limit: Maximum number of items to return.
        :param after: Cursor item ID; only return items after
            this item in sort order, e.g. ``"msg_xyz789"``.
        :param before: Cursor item ID; only return items before
            this item in sort order.
        :param order: Sort direction, ``"asc"`` or ``"desc"``.
        :param type: Optional item type filter. When provided, only items
            with this type are returned, e.g. ``"compaction"``. ``None``
            means return all types.
        :param before_position: Exclusive transcript position bound captured by a turn event.
        :param created_since: Inclusive creation timestamp bound, independent of position.
        :param response_id: Restrict items to this turn when provided.
        :returns: A :class:`PagedList` of
            :class:`ConversationItem` objects.
        :raises omnigent.errors.StaleCursorError: If the ``after``/``before``
            item no longer exists in this conversation (e.g. deleted
            between two page fetches) — its position is unknowable, and an
            empty page would be indistinguishable from a completed
            enumeration.
        """
        ...

    @abstractmethod
    def get_compaction_stats(self, conversation_id: str) -> CompactionStats:
        """
        Return the compaction aggregate for one conversation.

        Aggregates the newest :data:`COMPACTION_COUNT_CAP` compaction
        items, so the session snapshot can carry ``compaction_count`` /
        ``last_compaction_at`` without paging the transcript and with
        bounded work per call.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :returns: A :class:`CompactionStats`; ``count=0`` with
            ``last_compaction_at=None`` when the conversation has no
            compaction items (or does not exist).
        """
        ...

    @abstractmethod
    def list_latest_message_items_for_conversations(
        self,
        conversation_ids: list[str],
        per_conversation_limit: int = 10,
    ) -> dict[str, list[ConversationItem]]:
        """
        Return newest message items for multiple conversations.

        This is the batched counterpart to calling
        ``list_items(conversation_id, type="message", order="desc")`` once
        per conversation. It preserves newest-first order within each
        conversation and returns at most ``per_conversation_limit`` items per
        conversation.

        :param conversation_ids: Conversation ids to fetch messages for,
            e.g. ``["conv_child1", "conv_child2"]``. Duplicates are tolerated.
        :param per_conversation_limit: Maximum number of message items to
            return per conversation, e.g. ``10``.
        :returns: Mapping ``{conversation_id: [ConversationItem, ...]}``.
            Input ids with no matching messages map to an empty list.
        """
        ...

    @abstractmethod
    def find_idempotent_item(self, conversation_id: str, key: str) -> ConversationItem | None:
        """Find a prior append with this conversation-scoped source key."""
        ...

    @abstractmethod
    def append(
        self,
        conversation_id: str,
        items: list[NewConversationItem],
        *,
        while_label: str | tuple[str, str | None] | None = None,
        claim_absent_label: str | None = None,
    ) -> list[ConversationItem]:
        """
        Append items to a conversation. Assigns a globally unique
        ID and timestamp to each item.

        An item carrying ``stable_id`` appends idempotently: its id is the
        stable id, and when an item with that id already exists the stored
        item is returned in its place — flagged ``deduplicated`` — instead
        of inserting a duplicate. The existence check rides the append's
        own transaction, so idempotency costs no extra query.

        Implementations should fold the inserted items into the
        ``LATEST_ACTIVITY_ERROR_LABEL_KEY`` label with
        :func:`~omnigent.stores.conversation_store.activity_error.fold_activity_error`
        in the same write. The label is maintained on append only.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param items: List of :class:`NewConversationItem` objects
            to persist.
        :param while_label: Require a label, an exact (key, value) pair, or
            (key, None) for absence. Check in the append transaction and raise
            ConversationLabelConditionFailed without saving any item on mismatch.
            An empty list of items checks the condition without writing a message.
        :returns: The persisted :class:`ConversationItem` list
            with store-assigned IDs and timestamps.
        :raises NativeRecoveryItemSkipped: One historical reasoning item was
            omitted by the old projection; no row or recovery cursor changed.
        :raises NativeReplayConflictError: Native history or its source order
            differs from the stored prefix.
        """
        ...

    @abstractmethod
    def list_conversations(
        self,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        kind: str | None = "default",
        parent_conversation_id: str | None = None,
        root_conversation_id: str | None = None,
        agent_id: str | None = None,
        agent_name: str | None = None,
        has_agent_id: bool | None = None,
        order: str = "desc",
        sort_by: str = "created_at",
        search_query: str | None = None,
        search_scope: str = "all",
        include_search_match: bool = True,
        host_id: str | None = None,
        live_only: bool = False,
        created_after: int | None = None,
        created_before: int | None = None,
        updated_after: int | None = None,
        updated_before: int | None = None,
        active_after: int | None = None,
        active_before: int | None = None,
        archived_after: int | None = None,
        archived_before: int | None = None,
        accessible_by: str | None = None,
        owned_by: str | None = None,
        shared_only: bool = False,
        include_archived: bool = False,
        archived_only: bool = False,
        project: str | None = None,
        pinned: bool = False,
        pinned_owner: str | None = None,
        title: str | None = None,
        exclude_labels: Mapping[str, Sequence[str]] | None = None,
        touched_label_key: str | None = None,
        project_id: str | None = None,
        has_child_history: bool = False,
    ) -> PagedList[Conversation]:
        """
        List conversations with cursor-based pagination.

        ``order`` controls the sort direction on the column
        selected by ``sort_by`` (``"desc"`` = newest-first,
        ``"asc"`` = oldest-first).

        :param limit: Maximum number of conversations to return.
        :param after: Cursor conversation ID; return conversations
            appearing after this one in sort order,
            e.g. ``"conv_abc123"``.
        :param before: Cursor conversation ID; return conversations
            appearing before this one in sort order.
        :param kind: Filter to conversations of this kind. Exact
            match. ``"default"`` returns only user-initiated.
            ``"sub_agent"`` returns only sub-agent conversations.
            ``None`` disables the filter and returns all.
        :param parent_conversation_id: Phase 4 — when set, only
            return conversations whose
            ``parent_conversation_id == parent_conversation_id``
            (named sub-agents under the given parent). When
            ``None`` (default), the filter is disabled and all
            parent pointers are accepted. Powers the
            ``sys_session_list`` builtin and the ambient-hint
            injection.
        :param root_conversation_id: When set, only return
            conversations whose
            ``root_conversation_id == root_conversation_id``
            (every conversation in the same spawn tree). Powers
            the tree-scoped guard for ``sys_session_get_history`` /
            ``sys_session_close`` so any agent in a tree can
            address any other by ``conversation_id``. ``None``
            disables the filter.
        :param agent_id: When set, only return conversations
            that have at least one task whose ``agent_id``
            matches. Implementation joins through the ``tasks``
            table on the existing indexed FK. Ordering still
            follows ``sort_by`` + ``order`` on the
            *conversation* columns (``created_at`` /
            ``updated_at``); the agent_id filter does NOT
            re-sort by task timestamps. This matters for
            ``--continue``: "most recent" means the
            conversation whose own ``updated_at`` is newest
            (bumped on every item append), which lines up
            with what users expect from "the conversation I
            most recently *did anything in*". Powers the
            Omnigent mode ``--continue`` flag (resume the
            most-recent conversation for the agent that
            *this YAML* registers as) — see
            ``designs/RUN_OMNIGENT_SESSION_RESUMPTION.md``. ``None``
            disables the filter.
        :param agent_name: When set, only return conversations
            whose bound ``conversations.agent_id`` points at an
            agent row with this name. This is intentionally name-
            based so session-scoped agents created by multipart
            ``POST /v1/sessions`` remain resumable without sharing
            a template ``agent_id``. ``None`` disables the filter.
        :param has_agent_id: When ``True``, only return
            conversations whose ``agent_id`` column is not
            ``None`` — i.e. sessions created via
            ``POST /v1/sessions``. When ``None`` (default), the
            filter is disabled. Powers the ``GET /v1/sessions``
            list endpoint.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :param sort_by: Column to sort on: "created_at", "updated_at",
            "archived_at", "title", or "id" for bounded index reads.
        :param search_query: Case-insensitive substring filter on
            the conversation title OR conversation item content
            (``search_text``). ``None`` or empty string disables
            the filter. A conversation matches if its title
            contains the query OR any of its items' search text
            does. Powers the sidebar's session search on
            ``GET /v1/sessions?search_query=...``.
        :param active_after: Keep conversations whose activity interval ends
            on or after this timestamp. Activity starts at session creation
            and ends at the newest committed conversation item.
        :param active_before: Keep conversations whose activity interval starts
            before this exclusive timestamp.
        :param search_scope: Which ``search_query`` matches to return:
            ``"all"`` (title or content, the default), ``"title"``
            (title matches only), or ``"content"`` (content matches
            whose title does not match). ``"title"`` and ``"content"``
            never overlap, so a search UI can list them as two groups.
            Ignored when ``search_query`` is empty.
        :param accessible_by: When set, filter to sessions the
            user has a direct grant on in ``session_permissions``.
            Public (``"__public__"``) grants are deliberately NOT
            included — a public-only session does not appear in the
            user's own list. ``None`` disables the filter (returns
            all sessions).
        :param owned_by: When set, filter to sessions the user
            *owns* (an ``owner``-level grant), a stricter form of
            ``accessible_by`` that excludes sessions merely shared
            with them. Powers the per-project folder fetch, since
            projects only ever hold the owner's own sessions.
            ``None`` disables the filter.
        :param include_archived: When ``False`` (default), archived
            conversations are excluded. When ``True``, archived and
            non-archived conversations are both returned (the caller
            groups them). Powers the sidebar's "Show archived" toggle.
        :param project: Filter by project NAME, dual-reading the
            first-class projects entity and the legacy ``omni_project``
            label (the sidebar's per-project folder fetch). A non-empty
            string returns sessions that EITHER have a first-class
            membership (``metadata.project_id`` → ``owned_by``'s project of
            this name) OR carry the ``omni_project`` label with this value.
            ``""`` returns sessions with NEITHER (unfiled). ``None`` disables
            the filter. The name→id resolution is owner-scoped (projects are
            owner-private), so pass ``owned_by`` alongside a specific name.
            See ``designs/PROJECTS_PRD.md``.
        :param pinned: When ``True``, only return sessions ``pinned_owner`` has
            pinned (their per-user ``omnigent.pinned.<user>`` label — the
            sidebar's Pinned section). ``False`` (default) disables the filter.
        :param pinned_owner: The user whose pins ``pinned=True`` filters to
            (their per-user key). ``None`` → the single-user ``local`` sentinel.
            Ignored unless ``pinned`` is ``True``.
        :param title: When set, only return conversations whose
            ``title`` matches exactly. ``None`` disables the filter.
            Powers the ``(agent, title)`` child-session lookup in
            ``sys_session_send`` so the server can resolve the target
            in a single indexed query instead of fetching all children.
        :param exclude_labels: When set, drop conversations carrying any
            of the given labels: a conversation is excluded when it has a
            ``key``/``value`` pair matching one of the mapping's entries
            (values are matched exactly, any one match suffices).
            ``None`` or empty disables the filter. Lets callers hide a
            category of children (e.g. harness sub-agent mirrors) without
            the store knowing what the label means.
        :param touched_label_key: When set, order by this label's epoch-ms
            last-interaction time (the caller's per-user
            ``omnigent.touched.<user>`` key), falling back to creation time
            for conversations without it, descending with the store's
            standard tiebreaker. ``None`` uses the normal ``sort_by`` order.
            Cannot be combined with ``after`` / ``before`` (the cursor is
            defined on the ``sort_by`` column, not the label value), which
            raises ``ValueError``.
        :returns: A :class:`PagedList` of :class:`Conversation`
            objects.
        :raises omnigent.errors.StaleCursorError: If the ``after``/``before``
            conversation no longer exists (e.g. deleted between two page
            fetches) — its sort position is unknowable, and an empty page
            would be indistinguishable from a completed enumeration. Also
            raised when ``accessible_by``/``owned_by`` is set and that user
            has no grant on the cursor conversation, so a cursor can't
            reveal where an ungranted session sorts.
        :param project_id: Require exact first-class project membership.
        :param has_child_history: Require a direct child (including archived children)
            or a predecessor that had children.
        :raises ValueError: If ``touched_label_key`` is set together with
            ``after`` or ``before``.
        """
        ...

    @abstractmethod
    def search(
        self,
        query: str,
        conversation_id: str | None = None,
        limit: int = 20,
        *,
        accessible_by: str,
    ) -> list[ConversationSearchHit]:
        """
        Full-text search over conversation items.

        Returns items whose search_text matches the query,
        optionally scoped to a single conversation. Results are
        ranked by relevance.

        :param query: The search query string,
            e.g. ``"deployment error"``.
        :param conversation_id: Optional conversation to scope
            the search to, e.g. ``"conv_abc123"``.
        :param limit: Maximum number of results to return.
        :param accessible_by: Authenticated user whose session permissions
            restrict matches before the result limit.
        :returns: Matching items with their conversation ids, ranked by relevance.
        """
        ...

    @abstractmethod
    def search_visible_items_literal(
        self,
        conversation_id: str,
        query: str,
        limit: int = 20,
    ) -> list[ConversationItem]:
        """Search one transcript by literal user-visible text."""
        ...

    @abstractmethod
    def update_conversation(
        self,
        conversation_id: str,
        title: str | None = None,
        reasoning_effort: str | None = None,
        _unset_reasoning_effort: bool = False,
        model_override: str | None = None,
        _unset_model_override: bool = False,
        cost_control_mode_override: str | None = None,
        _unset_cost_control_mode_override: bool = False,
        subagent_routing_override: str | None = None,
        _unset_subagent_routing_override: bool = False,
        harness_override: str | None = None,
        _unset_harness_override: bool = False,
        share_workspace_files: bool | None = None,
        terminal_launch_args: list[str] | None = None,
        archived: bool | None = None,
        close_cli_on_archive: bool = False,
        archive_stop_when_idle: bool = False,
        delete_worktree: bool = False,
        keep_worktree: bool = False,
        worktree_archive_mode: str | None = None,
        override_keep_worktree: bool = False,
        reported_model: str | None = None,
    ) -> Conversation | None:
        """
        Update mutable fields on a conversation.

        For ``reasoning_effort``, ``model_override``,
        ``cost_control_mode_override``, ``subagent_routing_override``,
        and ``harness_override``,
        ``None`` means "leave unchanged". To explicitly clear them
        back to ``None``, pass
        the matching ``_unset_*`` flag. ``reported_model`` (the model
        the harness last reported, verbatim) has no ``_unset`` variant:
        reports only ever move forward.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param title: New title for the conversation, or ``None``
            to leave unchanged.
        :param reasoning_effort: Per-session reasoning effort hint,
            e.g. ``"high"``. ``None`` leaves unchanged.
        :param _unset_reasoning_effort: When ``True``, set
            ``reasoning_effort`` to ``None`` regardless of the
            ``reasoning_effort`` param value.
        :param model_override: Per-session LLM model override,
            e.g. ``"claude-opus-4-7"``. ``None`` leaves unchanged.
        :param _unset_model_override: When ``True``, set
            ``model_override`` to ``None`` regardless of the
            ``model_override`` param value.
        :param cost_control_mode_override: Per-session cost-control
            switch, ``"on"`` or ``"off"``. ``None`` leaves unchanged.
        :param _unset_cost_control_mode_override: When ``True``, set
            ``cost_control_mode_override`` to ``None`` regardless of
            the ``cost_control_mode_override`` param value.
        :param subagent_routing_override: Per-session subagent-routing
            switch, ``"on"`` or ``"off"``. ``None`` leaves unchanged.
        :param _unset_subagent_routing_override: When ``True``, set
            ``subagent_routing_override`` to ``None`` regardless of the
            ``subagent_routing_override`` param value. Unset reads as
            Default (the switch is two-state; nothing is inherited).
        :param harness_override: Per-session brain-harness override,
            e.g. ``"pi"``. ``None`` leaves unchanged. No ``_unset``
            variant — the override is set once at session create and
            immutable thereafter (the harness process is spawned on
            the first turn).
        :param share_workspace_files: Whether view-level collaborators may
            browse the workspace. ``True`` stores the share, ``False``
            clears it (edit-only again), ``None`` leaves it unchanged.
        :param terminal_launch_args: Per-session native-terminal
            pass-through args, e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            unchanged; a list (including ``[]``) replaces the stored
            value wholesale (resume is last-write-wins, never an
            append).
        :param archived: New archived state. ``True`` archives
            (hides from the default listing), ``False`` unarchives,
            ``None`` leaves unchanged.
        :param close_cli_on_archive: Atomically create a durable teardown
            request when this call transitions ``archived`` to ``True``.
        :param archive_stop_when_idle: When ``True`` alongside
            ``close_cli_on_archive`` on an archive transition, atomically
            stamp the server-reserved idle-deferral label naming the new
            archive revision, so the teardown waits for the tree to settle.
            Deletes any prior label on a transition without it (including
            unarchive). No effect outside a transition.
        :param delete_worktree: When ``True`` alongside
            ``close_cli_on_archive``, atomically stamp the server-reserved
            worktree-delete label naming the archive revision the durable
            teardown must remove the root's recorded worktree for. On a
            transition that is the new revision; on an already-archived
            session it is the current revision and the same call re-opens
            the close (clearing any completed revision) so a delete-only
            teardown runs. Deletes any prior label on a transition without
            it (including unarchive).
        :returns: The updated :class:`Conversation`, or ``None``
            if the conversation does not exist.
        """
        ...

    @abstractmethod
    def reassign_live_children(
        self,
        old_id: str,
        new_id: str,
        receipt_id: str,
        *,
        reverse_of: bool = False,
        allow_empty: bool = False,
        extractive_handover: bool = False,
        require_stopped: bool = False,
    ) -> tuple[list[str], list[str]]:
        """Move old's still-unarchived direct children and their subtrees under new.

        One write transaction: lock ``new`` then ``old``, re-read each direct
        child of ``old`` under its own lock and keep only the unarchived ones,
        reparent them to ``new``, rewrite ``root_conversation_id`` across
        their subtrees, move durable check-in labels (keeping each session's
        own delivery timestamp), and write the succession labels and receipt
        with phase ``moved``. Unless ``allow_empty``, no child kept means nothing is written and
        ``([], [])`` is returned; refusals raise before any write.

        :param old_id: Top-level session whose children move.
        :param new_id: Top-level successor session.
        :param receipt_id: Pre-generated id for the receipt row.
        :param require_stopped: Refuse a board recovery if the source resumed.
        :param allow_empty: Write a receipt even without live children, so
            the caller can finish succession and archive the old session.
        :param reverse_of: When ``True`` this move reverses an existing link
            (``new_id.succeeded_by == old_id``); the forward pair is removed
            in the same transaction, and only once the move is known to
            proceed, so a refusal leaves it intact.
        :returns: ``(direct_ids, moved_ids)`` — the kept direct children and
            every moved session (kept children plus their descendants).
        :raises SuccessionRefusedError: With ``code`` ``same_session``,
            ``not_found``, ``not_top_level``, ``target_archived`` or
            ``title_clash``.
        """
        ...

    @abstractmethod
    def get_succession(self, old_id: str, new_id: str) -> SessionSuccession | None:
        """Return the receipt for one ``(old_id, new_id)`` pair, or ``None``."""
        ...

    @abstractmethod
    def get_succession_by_id(self, receipt_id: str) -> SessionSuccession | None:
        """Return the receipt by id, or ``None``."""
        ...

    @abstractmethod
    def list_unfinished_successions(self, limit: int = 100) -> list[SessionSuccession]:
        """Return nonterminal receipts, oldest first."""
        ...

    @abstractmethod
    def list_deferred_successions(self) -> list[SessionSuccession]:
        """Return non-void receipts still owing runner re-key/release, including done."""
        ...

    @abstractmethod
    def update_succession(
        self,
        receipt_id: str,
        *,
        expected_phase: str,
        **fields: Any,
    ) -> bool:
        """Compare-and-set the receipt's phase and patch the given fields.

        The update applies only while the stored phase still equals
        ``expected_phase``, so two resumers cannot both advance one receipt.
        ``phase`` (the new value), ``opening_item_id`` and ``error`` are
        stored verbatim; ``opening``, ``dropped`` and ``questions`` accept
        Python dicts/lists and are JSON-serialized. ``updated_at`` is always
        refreshed.

        :param receipt_id: Receipt row id.
        :param expected_phase: Phase the receipt must still be in.
        :param fields: Column updates, e.g. ``phase="rekeyed"``.
        :returns: ``True`` when the row was updated, ``False`` when the
            phase no longer matched or the receipt is missing.
        """
        ...

    @abstractmethod
    def add_detached_card(self, card: DetachedCard) -> None:
        """Insert one detached card record; expired records are dropped first."""
        ...

    @abstractmethod
    def list_detached_cards(self) -> list[DetachedCard]:
        """Return every detached card record in the workspace, oldest first."""
        ...

    def get_detached_card(self, elicitation_id: str) -> DetachedCard | None:
        """Read one detached card in the current workspace."""
        return next(
            (card for card in self.list_detached_cards() if card.elicitation_id == elicitation_id),
            None,
        )

    def list_detached_cards_for_session(self, session_id: str) -> list[DetachedCard]:
        """Return detached card records for *session_id*, oldest first."""
        return [card for card in self.list_detached_cards() if card.session_id == session_id]

    @abstractmethod
    def update_detached_card(
        self,
        elicitation_id: str,
        *,
        expected_state: str | None = None,
        expected_verdict: dict[str, Any] | None = None,
        unexpired: bool = False,
        **fields: Any,
    ) -> bool:
        """Patch one record: ``state`` and ``delivery_text`` verbatim,
        ``verdict`` and ``payload`` as dicts, ``expires_at`` in epoch seconds.
        A verdict's server answer_stamp atomically supersedes older answers;
        superseded_ids also removes their not-yet-recorded pending rows.
        Return whether the row was updated. An expected state or verdict must
        match before applying the patch or superseding other rows. With
        ``unexpired``, also refuse a row past its expiry."""
        ...

    @abstractmethod
    def delete_detached_card(
        self,
        elicitation_id: str,
        *,
        expected_verdict: dict[str, Any] | None = None,
        expected_state: str | None = None,
    ) -> bool:
        """Delete one record, optionally only if its live verdict still matches.
        Return whether a record was deleted; a missing record is a no-op."""
        ...

    @abstractmethod
    def delete_detached_grants(self, session_id: str, grant_key: list[str]) -> None:
        """Delete the session's answered or settled records carrying *grant_key*."""
        ...

    @abstractmethod
    def update_conversation_with_changes(
        self,
        conversation_id: str,
        title: str | None = None,
        reasoning_effort: str | None = None,
        _unset_reasoning_effort: bool = False,
        model_override: str | None = None,
        _unset_model_override: bool = False,
        cost_control_mode_override: str | None = None,
        _unset_cost_control_mode_override: bool = False,
        subagent_routing_override: str | None = None,
        _unset_subagent_routing_override: bool = False,
        harness_override: str | None = None,
        _unset_harness_override: bool = False,
        share_workspace_files: bool | None = None,
        terminal_launch_args: list[str] | None = None,
        archived: bool | None = None,
        close_cli_on_archive: bool = False,
        archive_stop_when_idle: bool = False,
        delete_worktree: bool = False,
        keep_worktree: bool = False,
        worktree_archive_mode: str | None = None,
        override_keep_worktree: bool = False,
        reported_model: str | None = None,
        expect_archived: bool | None = None,
        expect_revision: int | None = None,
        set_labels: dict[str, str] | None = None,
        remove_labels: list[str] | None = None,
        project_archive_batch: str | None = None,
        archive_project_id: str | None = None,
        archive_op_id: str | None = None,
        label_updates: dict[str, str] | None = None,
        expected_binding: Conversation | None = None,
        move_to_project: str | None = None,
        expected_archive_family_id: str | None = None,
        family_pin_value: str | None = None,
        family_pin_user_id: str | None = None,
    ) -> ConversationUpdateResult | None:
        """Update a conversation and report requested model-setting changes.

        ``label_updates`` merges labels atomically with model and effort
        settings; omitted labels remain unchanged.
        ``expected_binding`` requires the runner and host to still match.
        ``move_to_project`` files the session or its family during a conditional
        archive. An empty string unfiles it. ``family_pin_value`` changes the
        family pin for ``family_pin_user_id`` in that same archive, with an
        empty string clearing it. The family must match ``expected_archive_family_id``.

        The returned change flags describe only the explicitly requested
        ``reasoning_effort`` and ``model_override`` updates. A request that
        writes the value already stored, including an explicit clear of an
        already-``None`` value, reports ``False``.

        :param close_cli_on_archive: Atomically create a durable teardown
            request when this call transitions ``archived`` to ``True``.
        :param archive_stop_when_idle: When ``True`` alongside
            ``close_cli_on_archive`` on an archive transition, atomically
            stamp the server-reserved idle-deferral label naming the new
            archive revision, so the teardown waits for the tree to settle.
            Deletes any prior label on a transition without it (including
            unarchive). No effect outside a transition.
        :param delete_worktree: When ``True`` alongside
            ``close_cli_on_archive``, atomically stamp the server-reserved
            worktree-delete label naming the archive revision the durable
            teardown must remove the root's recorded worktree for. On a
            transition that is the new revision; on an already-archived
            session it is the current revision and the same call re-opens
            the close (clearing any completed revision) so a delete-only
            teardown runs. Deletes any prior label on a transition without
            it (including unarchive).
        """
        ...

    @abstractmethod
    def list_project_archive_sessions(
        self,
        project_id: str,
        project_name: str,
        user_id: str | None,
        batch: str | None = None,
    ) -> list[Conversation]:
        """List owned project members and descendants, or members tagged by a batch."""
        ...

    @abstractmethod
    def clear_project_archive_labels(
        self, conversation_id: str, project_id: str, op_id: str, batch: str
    ) -> bool:
        """Remove only this batch's markers while its project operation is current."""
        ...

    @abstractmethod
    def restore_session_settings_if_matches(
        self,
        conversation_id: str,
        *,
        previous: Conversation,
        attempted: Conversation,
        restore_effort: bool = True,
        restore_model: bool = False,
    ) -> bool:
        """Restore a refused effort update without overwriting a newer selection.

        Each setting is compared and restored atomically. When ``restore_model``
        is true, also undo the model selection from a combined PATCH that was
        aborted before forwarding its model change. Preserve other overrides.

        :param conversation_id: Conversation whose settings were refused.
        :param previous: Snapshot before persisting the requested settings.
        :param attempted: Snapshot returned by that persistence operation.
        :param restore_effort: Whether the refused effort needs rollback; false when
            a newer write already replaced it.
        :param restore_model: Whether the unforwarded model change also needs rollback.
        :returns: ``True`` when at least one matching setting was restored.
        """
        ...

    @abstractmethod
    def clear_model_override_if_matches(
        self,
        conversation_id: str,
        expected_model_override: str,
    ) -> bool:
        """Clear a model selection only while the stored settings still match.

        :param conversation_id: Conversation to update.
        :param expected_model_override: Model selection that must still be stored.
        :returns: ``True`` when cleared; ``False`` when missing, mismatched,
            or any session override changed concurrently. Other settings and
            metadata remain unchanged.
        """
        ...

    @abstractmethod
    def list_pending_archive_closes(self, *, limit: int = 200) -> list[Conversation]:
        """List archived roots whose durable CLI teardown is incomplete."""
        ...

    @abstractmethod
    def pending_archive_close_workspaces(self) -> set[int]:
        """Return workspace ids containing incomplete archive close requests."""
        ...

    @abstractmethod
    def list_workspace_ids_with_archived_before(self, *, archived_before: int) -> list[int]:
        """Return every workspace id holding a conversation archived before a cutoff.

        Privileged cross-workspace scan for the archive cleanup job, which runs
        in the lifespan's default workspace and must reach every tenant
        partition. Ids are ordered so a sweep is deterministic.

        :param archived_before: Exclusive epoch-seconds cutoff on ``archived_at``.
        :returns: Workspace ids in ascending order.
        """
        ...

    @abstractmethod
    def list_workspace_ids_with_unarchived_before(self, *, updated_before: int) -> list[int]:
        """Return every workspace id holding an unarchived conversation idle before a cutoff.

        Privileged cross-workspace scan for the idle auto-archive sweep, which
        runs in the lifespan's default workspace and must reach every tenant
        partition. Served by ``ix_conversations_archived_updated``; ids are
        ordered so a sweep is deterministic.

        :param updated_before: Exclusive epoch-seconds cutoff on ``updated_at``.
        :returns: Workspace ids in ascending order.
        """
        ...

    @abstractmethod
    def list_idle_archive_candidates(
        self,
        *,
        updated_before: int,
        tier: Literal["top_level", "child"],
        limit: int,
        after: tuple[int, str] | None = None,
        with_parent_state: bool = False,
    ) -> list[IdleArchiveCandidate]:
        """Page unarchived sessions of one tier idle before a cutoff, oldest first.

        The scan seeks ``ix_conversations_archived_updated`` in
        ``(updated_at, id)`` order, so its cost is proportional to the idle
        rows it walks and never to the size of the conversations table.

        :param updated_before: Exclusive epoch-seconds cutoff on ``updated_at``.
        :param tier: ``top_level`` (no parent) or ``child`` rows only.
        :param limit: Page size.
        :param after: Keyset cursor ``(updated_at, id)`` of the previous page.
        :param with_parent_state: Also report whether each row's parent is
            archived; the preview and dry run ask for it, the sweep does not.
        :returns: Candidate rows in ascending ``(updated_at, id)`` order.
        """
        ...

    @abstractmethod
    def idle_archive_blockers(
        self, session_ids: Sequence[str], *, idle_before: int, now: int
    ) -> dict[str, IdleArchiveOutcome]:
        """Classify already-scanned candidates by their database-visible protection.

        Read-only bulk form of the checks :meth:`archive_conversation_if_idle`
        applies under lock, for the preview: a session absent from the result is
        unclassified (it still needs the descendant check and the in-memory
        checks).

        :param session_ids: Candidate ids from :meth:`list_idle_archive_candidates`.
        :param idle_before: Cutoff the rows were scanned with.
        :param now: Epoch seconds to compare pending wake times against.
        :returns: Reason per protected session id.
        """
        ...

    @abstractmethod
    def idle_archive_parent_ids(self, session_ids: Sequence[str]) -> set[str]:
        """Return which of *session_ids* still have a non-archived child.

        Bulk form of the sweep's subtree check for the preview and the dry run:
        a session listed here is skipped this pass because archiving it would
        hide a live descendant. :meth:`archive_conversation_if_idle` still
        rechecks the whole subtree under lock before it writes.

        :param session_ids: Candidate ids.
        :returns: The subset that has at least one unarchived child.
        """
        ...

    @abstractmethod
    def archive_conversation_if_idle(
        self,
        conversation_id: str,
        *,
        idle_before: int,
        now: int | None = None,
        provenance: Mapping[str, str] | None = None,
    ) -> IdleArchiveOutcome:
        """Archive one idle session, or return the protection that kept it.

        Rechecks every exclusion inside the write transaction (metadata row
        first, then the conversation row, in the store's usual lock order), so a
        message, pin, scheduled-task bind or child starting between the sweep's
        read and this call wins. The transition matches an ordinary archive:
        ``archived``/``archived_at``/``archive_revision`` move, the archive
        timestamp label is written, the artifact link is revoked, and the
        caller's ``provenance`` labels land in the same commit. No teardown is
        requested: worktrees, CLIs and pins are never touched.

        :param conversation_id: Session to archive.
        :param idle_before: Epoch seconds the row's ``updated_at`` must be below.
        :param now: Archive timestamp, default: the current epoch second.
        :param provenance: Extra labels to write with the transition.
        :returns: ``archived``, or the reason it was left alone.
        """
        ...

    @abstractmethod
    def claim_archive_close(
        self,
        conversation_id: str,
        revision: int,
        token: str,
        *,
        claimed_at: int,
        stale_before: int,
    ) -> ArchiveCloseClaimResult:
        """Lease one still-current archive teardown request across replicas."""
        ...

    @abstractmethod
    def complete_archive_close(
        self,
        conversation_id: str,
        revision: int,
        token: str,
    ) -> bool:
        """Complete only the claimed, still-current archive revision."""
        ...

    @abstractmethod
    def renew_archive_close_claim(
        self,
        conversation_id: str,
        token: str,
        *,
        claimed_at: int,
    ) -> bool:
        """Refresh one archive-close lease while the opaque token still owns it."""
        ...

    @abstractmethod
    def release_archive_close_claim(
        self,
        conversation_id: str,
        revision: int,
        token: str,
        *,
        error: str | None = None,
    ) -> bool:
        """Release a retryable claim and retain a bounded diagnostic."""
        ...

    @abstractmethod
    def clear_stale_archive_close_claim(
        self,
        conversation_id: str,
        *,
        stale_before: int,
    ) -> bool:
        """Release a dead worker's lease whose close request is no longer current."""
        ...

    @abstractmethod
    def finalize_archive_close(self, conversation_id: str, revision: int) -> bool:
        """Mark a current root request complete after every target completed."""
        ...

    def complete_archive_descendants(self, conversation_id: str, revision: int) -> None:
        """Record resource release for the children in a current cascade."""
        raise NotImplementedError

    @abstractmethod
    def rename_conversation_if_title_matches(
        self,
        conversation_id: str,
        expected_title: str,
        title: str,
    ) -> Conversation | None:
        """Rename a conversation only while its current title matches.

        :param conversation_id: Conversation to update.
        :param expected_title: Title that must still be stored.
        :param title: Replacement title.
        :returns: The updated conversation, or ``None`` when the row is
            missing or its title changed before this call.
        """
        ...

    @abstractmethod
    def set_task_summary(
        self,
        conversation_id: str,
        task_summary: str,
    ) -> Conversation | None:
        """Set a human-readable task summary on a sub-agent conversation.

        :param conversation_id: Conversation to update.
        :param task_summary: Short task-derived label, e.g.
            ``"Investigate auth token refresh"``.
        :returns: The updated conversation, or ``None`` when the row
            does not exist.
        """
        ...

    @abstractmethod
    def set_labels(
        self,
        conversation_id: str,
        updates: dict[str, str],
        updated_at: int | None = None,
    ) -> None:
        """
        Upsert guardrails labels on a conversation.

        Atomic batched UPSERT: either every key in *updates*
        lands, or none of them do (matches POLICIES.md §6.3).
        Overwrites existing rows for the same keys;
        non-mentioned keys are left untouched. The caller is
        responsible for schema validation (``values`` /
        ``monotonic``) — the store persists whatever it's
        given (see POLICIES.md §9.2 + §13 where that
        validation lives in ``PolicyEngine.apply_label_writes``).

        Callers that need "insert only if missing" semantics
        (initial-value seeding — POLICIES.md §10) should check
        ``conversation.labels`` first and filter the updates
        to keys not already present; this method always
        overwrites.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``. If the conversation does
            not exist, behavior is implementation-defined
            (typically raises via the FK constraint).
        :param updates: Mapping from label key to new value.
            Both keys and values must already be strings
            (string coercion happens upstream at spec load).
            Example: ``{"integrity": "0", "sensitivity": "confidential"}``.
            Empty dict is a no-op.
        :param updated_at: Unix epoch seconds to stamp on the
            affected rows. ``None`` (default) → the store
            records the current time. The caller-supplied form
            is there for the policy engine to pass its
            evaluation timestamp (POLICIES.md §6.3), keeping
            audit trails aligned with the enforcement site
            rather than wall-clock drift between evaluate()
            and the actual DB write.
        """
        ...

    def save_runner_permission_readback(
        self,
        expected: Conversation,
        labels: dict[str, str],
        *,
        update_launch_args: Callable[[list[str] | None], list[str]] | None = None,
    ) -> Literal["saved", "binding-changed", "observation-changed"]:
        """Save a readback if its binding and previous stored observation still match."""
        raise NotImplementedError

    def publish_runner_permission_readback(
        self, expected: Conversation, encoded: str, publish: Callable[[], None]
    ) -> bool:
        """Enqueue a committed readback if still current and report whether binding matches."""
        raise NotImplementedError

    @abstractmethod
    def mutate_label_group(
        self,
        conversation_id: str,
        prefix: str,
        change: Callable[[dict[str, str]], LabelGroupChange],
        *,
        cancelled_pending_out: list[ConversationItem] | None = None,
    ) -> dict[str, str]:
        """Read and mutate a label prefix atomically, returning its final values.

        The callback may run again after a transaction retry. Every changed
        key must start with ``prefix`` and values must fit the label column;
        invalid changes raise ``ValueError`` without persisting any changes.
        Upserts take precedence over deletions of the same key.
        When *cancelled_pending_out* is given, append deleted pending items
        after commit. Missing conversations raise ``ConversationNotFoundError``.
        """
        ...

    @abstractmethod
    def list_label_values(self, key: str) -> dict[str, str]:
        """Return conversation ids and values for one key in this workspace."""
        ...

    def record_acp_session_id(self, conversation_id: str, acp_session_id: str) -> None:
        """Append one ACP thread id to the session's bounded history.

        The live id's label is overwritten by every ACP ``session/new``; this
        history is what still answers "which session was this old thread?"
        afterwards. Blank ids are ignored and a repeat is a no-op.

        Stored ids stay exact. The whole list shares one label column, so the
        OLDEST entries drop whole when the count or the length budget is reached;
        an entry is never shortened, because a prefix would resolve for an id it
        does not own. An id too long to store exactly is not stored at all.

        :param conversation_id: Session the thread was bound to.
        :param acp_session_id: Id the ACP agent reported, e.g. a vendor UUID.
        :raises ConversationNotFoundError: If the session does not exist.
        """
        # Kept verbatim: trimming would make "thread " and "thread" the same id,
        # so a lookup for one would answer for the other.
        if not acp_session_id.strip():
            return
        normalized = acp_session_id
        if len(_encode_acp_history_id(normalized)) > _ACP_HISTORY_ID_MAX_LEN:
            # An entry that cannot be stored exactly is not stored at all: a
            # prefix would alias its siblings. The live label still holds the
            # current thread for as long as it is current.
            return
        encoded = _encode_acp_history_id(normalized)

        def change(labels: dict[str, str]) -> LabelGroupChange:
            known = [
                value
                for value in labels.get(ACP_SESSION_ID_HISTORY_LABEL_KEY, "").split(
                    ACP_SESSION_ID_HISTORY_SEPARATOR
                )
                if value
            ]
            if encoded in known:
                return LabelGroupChange({}, set())
            kept = [*known, encoded][-ACP_SESSION_ID_HISTORY_MAX_IDS:]
            # The column is a hard ceiling: drop whole entries, oldest first, until
            # the join fits. Never shorten an entry — that would alias.
            while kept and (
                len(ACP_SESSION_ID_HISTORY_SEPARATOR.join(kept)) > _ACP_HISTORY_VALUE_MAX_LEN
            ):
                kept.pop(0)
            if not kept:
                return LabelGroupChange({}, set())
            return LabelGroupChange(
                {ACP_SESSION_ID_HISTORY_LABEL_KEY: ACP_SESSION_ID_HISTORY_SEPARATOR.join(kept)},
                set(),
            )

        self.mutate_label_group(conversation_id, "omnigent.acp.", change)

    def find_acp_session_id_candidates(self, acp_session_id: str) -> set[str]:
        """Every session that recorded *acp_session_id*, live label or history.

        A set rather than one id so a caller can tell a miss from a collision: an
        ACP thread id is only unique by convention, and a lookup that silently
        picked one of two would name the wrong session.

        One key scan of ``conversation_labels`` per call. An ACP thread id has no
        column of its own, and a lookup is an occasional operator act rather than
        a hot path, so a scan is the right trade against a migration.

        :param acp_session_id: An ACP thread id, live or rotated away.
        :returns: The ids of every session that recorded it (often empty).
        """
        # Matched verbatim, exactly as written: a lookup must never resolve an id
        # the session did not record.
        wanted = acp_session_id
        if not wanted.strip():
            return set()
        from omnigent.sdk_permission_modes import ACP_SESSION_ID_LABEL_KEY

        live = {
            conversation_id
            for conversation_id, value in self.list_label_values(ACP_SESSION_ID_LABEL_KEY).items()
            if value == wanted
        }
        historical = {
            conversation_id
            for conversation_id, history in self.list_label_values(
                ACP_SESSION_ID_HISTORY_LABEL_KEY
            ).items()
            if wanted
            in (
                _decode_acp_history_id(value)
                for value in history.split(ACP_SESSION_ID_HISTORY_SEPARATOR)
            )
        }
        return live | historical

    def find_conversation_by_acp_session_id(self, acp_session_id: str) -> str | None:
        """Return the one session whose ACP history holds *acp_session_id*.

        Ambiguity is a miss, not a guess: if a rotation bug or a copied label
        left one id on two sessions, it must not resolve to whichever row sorted
        first — the caller would then act on the wrong session. A caller that
        needs to tell the two apart uses
        :meth:`find_acp_session_id_candidates`.

        :param acp_session_id: An ACP thread id, live or rotated away.
        :returns: The owning session id, or ``None`` when absent or ambiguous.
        """
        matches = self.find_acp_session_id_candidates(acp_session_id)
        return next(iter(matches)) if len(matches) == 1 else None

    @abstractmethod
    def compare_and_set_label(
        self,
        conversation_id: str,
        key: str,
        expected: str,
        value: str | None,
        *,
        updates: dict[str, str] | None = None,
    ) -> bool:
        """Replace or delete an existing label only while its value matches.

        Returns whether this writer won the conditional change. A missing
        label never matches; use ``insert_label_if_absent`` to seed it.
        ``updates`` upserts accompanying labels in the same winning transaction.
        """
        ...

    @abstractmethod
    def insert_label_if_absent(
        self,
        conversation_id: str,
        key: str,
        value: str,
    ) -> str:
        """
        Insert a label only while its key is absent; return the stored value.

        First-writer-wins creation of a per-session secret (the
        artifact-link key): concurrent first creators each attempt the
        insert, exactly one wins, and every caller signs with the value
        actually stored. An upsert would let the losers overwrite the
        winner, minting links against a key another caller never sees.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param key: The label key to create, e.g.
            ``"omnigent.artifact_link_key"``.
        :param value: Value to store when the key is absent.
        :returns: The stored value — the pre-existing one when another
            writer won the race.
        """
        ...

    @abstractmethod
    def claim_conversation_deletion(
        self,
        conversation_id: str,
        token: str,
        *,
        claimed_at: int,
        stale_before: int,
        retention_guard: Any | None = None,
    ) -> DeletionClaimResult:
        """Atomically claim an unlocked conversation for destructive cleanup.

        A claim blocks archive-lock changes across processes. Claims older than
        ``stale_before`` may be replaced so a process crash cannot strand a
        session permanently.
        """
        ...

    @abstractmethod
    def release_conversation_deletion(self, conversation_id: str, token: str) -> bool:
        """Release only the deletion claim owned by ``token``."""
        ...

    @abstractmethod
    def renew_conversation_deletion(
        self,
        conversation_id: str,
        token: str,
        *,
        claimed_at: int,
    ) -> bool:
        """Refresh an active claim only while ``token`` still owns it."""
        ...

    @abstractmethod
    def set_archive_lock(
        self,
        conversation_id: str,
        locked: bool,
        *,
        updated_at: int,
        stale_before: int,
    ) -> ArchiveLockWriteResult:
        """Atomically change archive protection unless deletion is active."""
        ...

    @abstractmethod
    def delete_label(
        self,
        conversation_id: str,
        key: str,
    ) -> None:
        """
        Delete a single label key from a conversation.

        No-op if the label does not exist. Counterpart to
        :meth:`set_labels` for clearing one key — e.g. removing a
        session from its sidebar project (deleting the
        ``omni_project`` label).

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param key: The label key to remove, e.g. ``"omni_project"``.
        """
        ...

    def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        """
        Read only the named labels of a conversation.

        For callers that check a few fixed keys: the read is bounded by *keys*
        however many labels the conversation carries. This default loads the
        conversation; SQL stores override it to select just those rows.

        :param conversation_id: The conversation to read, e.g. ``"conv_abc123"``.
        :param keys: The exact label keys wanted, e.g.
            ``("omnigent.scheduled_task_run",)``.
        :returns: The labels among *keys* that are set, e.g.
            ``{"omnigent.scheduled_task_run": "run_abc"}``; empty for a missing
            conversation.
        """
        conversation = self.get_conversation(conversation_id)
        if conversation is None:
            return {}
        return {key: conversation.labels[key] for key in keys if key in conversation.labels}

    def replace_label_if(
        self,
        conversation_id: str,
        key: str,
        *,
        expected: str | None,
        value: str | None,
    ) -> bool:
        """
        Change one label only while it still holds *expected*.

        Lets a writer undo its own label without clobbering a later writer's.
        This default reads then writes, which is enough for stores without
        concurrent writers; SQL stores override it with one conditional write.

        :param conversation_id: The conversation to update.
        :param key: The label key, e.g. ``"omnigent.scheduled_task_run"``.
        :param expected: The value the label must still hold, or ``None`` for
            a label that must still be absent.
        :param value: The new value, or ``None`` to delete the label.
        :returns: Whether the label held *expected* and was changed.
        :raises ValueError: If *expected* and *value* are both ``None``.
        """
        if expected is None and value is None:
            raise ValueError("replace_label_if needs an expected value or a new value")
        conversation = self.get_conversation(conversation_id)
        if conversation is None or conversation.labels.get(key) != expected:
            return False
        if value is None:
            self.delete_label(conversation_id, key)
        else:
            self.set_labels(conversation_id, {key: value})
        return True

    def arm_loop(self, conversation_id: str, timer_id: str) -> str | None:
        """Record a loop and return the previous timer ID. Concurrent stores must serialize
        this change with supersession and stop on the same source.
        """
        if self.get_labels(conversation_id, (LOOP_TIMER_SUPERSEDED_LABEL_KEY,)):
            raise LoopSessionSupersededError
        return self.swap_label(conversation_id, LOOP_TIMER_LABEL_KEY, timer_id)

    def swap_label(self, conversation_id: str, key: str, value: str) -> str | None:
        """
        Set one label and return the value it replaced.

        Built on :meth:`replace_label_if`, so the returned value is the one the
        write actually replaced even while other writers change the label.

        :param conversation_id: The conversation to update.
        :param key: The label key, e.g. ``"omnigent.scheduled_task_run"``.
        :param value: The new value.
        :returns: The label's previous value, or ``None`` if it had none.
        :raises RuntimeError: If other writers kept changing the label.
        """
        for _ in range(_LABEL_SWAP_ATTEMPTS):
            previous = self.get_labels(conversation_id, (key,)).get(key)
            if self.replace_label_if(conversation_id, key, expected=previous, value=value):
                return previous
        raise RuntimeError(f"label {key!r} on {conversation_id!r} kept changing")

    def update_scheduled_run_label(
        self,
        conversation_id: str,
        run_id: str,
        *,
        action: Literal["begin", "commit", "rollback"],
    ) -> None:
        """Begin or settle a continued run's tentative session attribution.

        A rollback removes this attempt from the pending chain even if another
        attempt replaced it. A commit retains it as a valid predecessor once
        sending may have begun. Each operation must be atomic across replicas.
        """
        raise NotImplementedError

    def clear_scheduled_run_label(
        self, conversation_id: str, run_id: str, *, pending_run_finished: bool = False
    ) -> bool:
        """End a human's inherited attribution without clearing a newer dispatch.

        A pending dispatch is retained unless its run is terminal or its stamp
        has exceeded the scheduler's stale-run window.
        """
        raise NotImplementedError

    @abstractmethod
    def list_projects(
        self,
        accessible_by: str | None = None,
        owned_by: str | None = None,
    ) -> list[str]:
        """
        Return all distinct sidebar "project" names, ordered ascending.

        Projects are implicit: a project exists while at least one
        *non-archived* conversation carries a
        ``conversation_labels`` row with ``key="omni_project"``
        naming it. Archived sessions keep their project label, but a
        project whose every member is archived drops out of this list
        (so "Delete project" — which archives all members — removes the
        folder, while unarchiving a member restores it).

        :param accessible_by: When set, restrict to projects on
            sessions the user has a permission row for (mirrors the
            ``list_conversations`` ACL filter). ``None`` returns
            projects across all sessions.
        :param owned_by: When set, restrict to projects that contain at
            least one session the user owns (an ``owner``-level grant).
            Projects are a "My sessions"-only surface, so this keeps a
            project owned by someone else — but with a session shared to
            the user — from appearing as one of the user's own folders.
        :returns: List of project names ordered alphabetically.
        """
        ...

    @abstractmethod
    def list_archived_facets(
        self,
        accessible_by: str | None = None,
        *,
        search_query: str | None = None,
        search_scope: str = "title",
        project: str | None = None,
        host_id: str | None = None,
        agent_name: str | None = None,
        created_after: int | None = None,
        created_before: int | None = None,
        active_after: int | None = None,
        active_before: int | None = None,
        archived_after: int | None = None,
        archived_before: int | None = None,
    ) -> ArchivedConversationFacets:
        """Aggregate linked Archive facet values in the storage layer."""
        ...

    @abstractmethod
    def set_session_state(
        self,
        conversation_id: str,
        state: dict[str, Any],
    ) -> None:
        """
        Persist the full session-state snapshot for a conversation.

        Replaces policy-visible state while preserving the internal Plan key
        in the existing conversation metadata JSON. Called by
        :meth:`PolicyEngine.apply_state_updates` after applying
        structured :class:`StateUpdate` operations to the hot
        cache.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param state: The complete session-state dict to persist.
            Serialized as JSON. Empty dict is stored as ``"{}"``.
        """
        ...

    @abstractmethod
    def set_session_usage(
        self,
        conversation_id: str,
        usage: dict[str, Any],
    ) -> None:
        """
        Persist the cumulative LLM token usage for a conversation.

        Overwrites the existing ``session_usage`` JSON column with
        the serialized *usage* dict. Called by
        :meth:`PolicyEngine.record_usage` after incrementing the
        in-memory counters.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param usage: The complete usage dict to persist, e.g.
            ``{"input_tokens": 1500, "output_tokens": 350,
            "total_tokens": 1850}``. May carry a nested ``"by_model"``
            sub-dict (per-model token/cost buckets), hence ``Any``.
        """
        ...

    def set_provider_usage_limits(
        self,
        conversation_id: str,
        snapshot: dict[str, Any] | None,
    ) -> None:
        """Persist the latest provider allowance snapshot for a session.

        Backends that support terminal/native sessions should override this.
        It is intentionally a first-class metadata value: serialized snapshots
        can exceed the 256-character conversation-label limit.

        :param conversation_id: Conversation to update.
        :param snapshot: Sanitized snapshot, or ``None`` to clear it.
        """
        raise NotImplementedError

    def set_session_todos(
        self,
        conversation_id: str,
        todos: list[dict[str, Any]],
    ) -> SessionTodosUpdate | None:
        """Persist the Plan snapshot and return its update; missing metadata returns None."""
        raise NotImplementedError

    def add_new_sibling(
        self, source_id: str, session_id: str, *, user_id: str | None, move_existing: bool = False
    ) -> None:
        """Assign a freshly created session to its source's family before launch."""
        raise NotImplementedError

    def set_session_nest(
        self, session_id: str, source_id: str | None, *, user_id: str | None
    ) -> None:
        """Move one independent session into a nest, or detach it with ``None``."""
        raise NotImplementedError

    def get_session_family(self, session_id: str) -> list[Conversation]:
        """Return family members in stable creation order, including archived members."""
        raise NotImplementedError

    def get_session_families(self, family_ids: list[str]) -> dict[str, list[Conversation]]:
        """Batch-load bounded families in stable creation order, including archived members."""
        raise NotImplementedError

    def set_family_pin(self, session_id: str, value: str, *, user_id: str | None) -> None:
        """Pin a representative's family without changing individual session pins."""
        raise NotImplementedError

    @abstractmethod
    def set_conversation_project(
        self,
        conversation_id: str,
        project_id: str | None,
    ) -> bool:
        """
        File a conversation into a first-class project (or unfile it).

        Sets ``omnigent_conversation_metadata.project_id``; ``None`` unfiles
        the session. The first-class counterpart to moving a session between
        ``omni_project`` labels (see ``designs/PROJECTS_PRD.md``).

        :param conversation_id: The conversation to update, e.g. ``"conv_abc"``.
        :param project_id: The project id to file under, or ``None`` to unfile.
        :returns: ``True`` if a metadata row was updated; ``False`` if the
            conversation has no metadata row.
        """

    @abstractmethod
    def increment_session_usage(
        self,
        conversation_id: str,
        delta: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Atomically apply a usage delta to a conversation's ``session_usage``.

        Reads the current JSON, applies *delta* (adding each key's value to the
        existing value, with ``by_model`` merged recursively), and writes back —
        all within a single database transaction. Concurrent writers are
        serialised via dialect-appropriate locking: ``SELECT FOR UPDATE`` on
        PostgreSQL / MySQL / MariaDB; ``BEGIN IMMEDIATE`` (write lock before
        the first read) on SQLite, which avoids ``SQLITE_BUSY_SNAPSHOT`` that
        a plain deferred ``SELECT``-then-``UPDATE`` would raise under concurrent
        writers. This prevents the read-modify-write
        race that caused concurrent relay completions to silently drop each
        other's cost / token deltas (#9).

        *delta* uses the same key layout as ``session_usage``:
        - flat numeric keys (``"input_tokens"``, ``"total_cost_usd"``, …) are
          added to the existing value (``0`` when absent).
        - ``"by_model"`` is a nested dict ``{model_id: {sub_key: value}}``; each
          model's sub-keys are added independently, creating the bucket on first
          use.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param delta: Usage increments to apply, e.g.
            ``{"input_tokens": 1000, "total_cost_usd": 0.05,
            "by_model": {"claude-sonnet-4-6": {"input_tokens": 1000,
            "total_cost_usd": 0.05}}}``.
        :returns: The updated ``session_usage`` dict after the increment.
        """
        ...

    def increment_session_usage_with_project(
        self,
        conversation_id: str,
        delta: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        """Increment ``session_usage`` and return the conversation's own ``project_id``.

        Row-level transactional atomicity is provided by
        :class:`SqlAlchemyConversationStore`; this default fallback is for
        in-memory test doubles only.
        """
        updated = self.increment_session_usage(conversation_id, delta)
        conv = self.get_conversation(conversation_id)
        return updated, (conv.project_id if conv is not None else None)

    def update_session_usage_atomic(
        self,
        conversation_id: str,
        updater: Callable[[dict[str, Any]], tuple[dict[str, Any], _UsageUpdateResult]],
    ) -> tuple[dict[str, Any], str | None, _UsageUpdateResult] | None:
        """Transform ``session_usage`` and return the conversation's own ``project_id``.

        Row-level transactional atomicity (``SELECT ... FOR UPDATE`` /
        ``BEGIN IMMEDIATE``) is provided by :class:`SqlAlchemyConversationStore`;
        this default fallback is for in-memory test doubles only.
        """
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return None
        current = dict(conv.session_usage) if conv.session_usage else {}
        updated, extra = updater(current)
        self.set_session_usage(conversation_id, updated)
        return updated, conv.project_id, extra

    @abstractmethod
    def add_daily_cost(self, user_id: str, day_utc: str, delta_usd: float) -> None:
        """
        Atomically add *delta_usd* to a user's spend for one UTC day.

        UPSERTs the ``user_daily_cost`` row keyed by
        ``(user_id, day_utc)``: inserts ``delta_usd`` when no row
        exists, otherwise increments the existing ``cost_usd`` by
        ``delta_usd`` in a single atomic statement (no
        read-modify-write, so concurrent turns and replicas don't lose
        updates). Records every priced turn and powers per-user daily
        budget reads, including sessions without a budget policy.

        :param user_id: The user the cost is attributed to (the session
            creator), e.g. ``"alice@example.com"``.
        :param day_utc: UTC calendar day as an ISO date string
            ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        :param delta_usd: USD amount to add. A no-op when ``<= 0`` so a
            zero-cost turn (e.g. pricing unavailable) never creates a
            row.
        """
        ...

    @abstractmethod
    def get_daily_cost(self, user_id: str, day_utc: str) -> float:
        """
        Return a user's accumulated LLM spend for one UTC day.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param day_utc: UTC calendar day as an ISO date string
            ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        :returns: The accumulated ``cost_usd`` for that
            ``(user_id, day_utc)``, or ``0.0`` when no row exists.
        """
        ...

    @abstractmethod
    def sum_daily_cost(self, user_id: str, since_day_utc: str) -> float:
        """
        Sum a user's LLM spend over all UTC days ``>= since_day_utc``.

        Backs the ``omni usage`` rolling-window summary: the daily rollup
        is time-attributed per calendar day, so summing the days in a
        window gives spend that actually happened in that window (a
        weeks-old session touched today no longer dumps its whole cost
        into "today"). Day strings sort lexicographically because they are
        zero-padded ``"YYYY-MM-DD"``, so the ``>=`` range works as a plain
        string comparison.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param since_day_utc: Inclusive lower-bound UTC day as an ISO date
            string ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        :returns: The summed ``cost_usd`` across matching days, or ``0.0``
            when no rows fall in the range.
        """
        ...

    @abstractmethod
    def list_daily_costs(
        self, user_id: str, since_day_utc: str, through_day_utc: str | None = None
    ) -> list[tuple[str, float]]:
        """
        Return per-day cost rows for a user from ``since_day_utc`` onward.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param since_day_utc: Inclusive lower-bound UTC day as ``"YYYY-MM-DD"``.
        :param through_day_utc: Inclusive upper-bound UTC day, or ``None`` for
            every recorded day at or after the lower bound.
        :returns: List of ``(day_utc, cost_usd)`` tuples, ascending by day.
            Days with no spend are omitted.
        """
        ...

    @abstractmethod
    def get_daily_cost_state(self, user_id: str, day_utc: str) -> dict[str, float]:
        """
        Return a user's daily cost rollup state for one UTC day.

        Reads both the accumulated spend and the highest soft
        checkpoint already approved that day, in one lookup — what the
        per-user daily cost-budget policy needs.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param day_utc: UTC calendar day as an ISO date string
            ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        :returns: ``{"cost_usd": <float>, "ask_approved_usd": <float>}``;
            both ``0.0`` when no row exists for ``(user_id, day_utc)``.
        """
        ...

    @abstractmethod
    def set_daily_ask_approved(self, user_id: str, day_utc: str, ask_approved_usd: float) -> None:
        """
        Record the highest approved soft checkpoint for a user+day.

        Sets ``ask_approved_usd`` without altering ``cost_usd`` (insert
        with ``cost_usd = 0`` when no row exists, else update only the
        approval field). Called when a per-user daily cost-budget ASK is
        approved, so an approved checkpoint does not re-prompt that user
        again the same day — including from other sessions.

        :param user_id: The user the approval is for, e.g.
            ``"alice@example.com"``.
        :param day_utc: UTC calendar day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :param ask_approved_usd: The crossed checkpoint value (USD) the
            user approved continuing past, e.g. ``0.05``.
        """
        ...

    @abstractmethod
    def list_daily_cost_states(
        self,
        user_id: str,
        since_day_utc: str,
    ) -> list[DailyCostState]:
        """
        Return daily cost states for a user from since_day_utc onward.

        Reads the full state (cost_usd, ask_approved_usd, day_utc) for
        each day with recorded cost >= since_day_utc. Used by both daily
        and period-based cost-budget policies.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param since_day_utc: Inclusive lower-bound UTC day as ``"YYYY-MM-DD"``.
        :returns: List of :class:`DailyCostState` dicts. Days with no spend
            are omitted. Sorted ascending by day_utc.
        """
        ...

    @abstractmethod
    def get_session_owner(self, conversation_id: str, *, owner_only: bool = False) -> str | None:
        """
        Return the highest-privilege non-public grantee of a session.

        By default, lower-level grants are a fallback when no owner grant exists,
        preserving cost attribution for shared sessions. Use ``owner_only=True``
        for ownership checks; sharing alone does not establish ownership.

        :param conversation_id: The session to look up, e.g. ``"conv_abc123"``.
        :param owner_only: Require an explicit owner-level grant.
        :returns: The grantee's user id, or ``None`` if no qualifying grant exists.
        """
        ...

    @abstractmethod
    def get_session_owner_authority(
        self, conversation_id: str, *, owner_only: bool = False
    ) -> "AccountAuthority | None":
        """Capture the session owner's username and registration in one read.

        Session-attributed writes must retain this snapshot in a target account
        scope until the write validates it under the account lock. A null
        generation represents an external identity, not a future registration.
        """
        ...

    @abstractmethod
    def set_runner_id(
        self,
        conversation_id: str,
        runner_id: str,
        *,
        admission_host_id: str | None = None,
        admission_workspace: str | None = None,
    ) -> bool:
        """
        Atomically pin ``conversations.runner_id`` only if currently NULL.

        Implemented as ``UPDATE ... WHERE id = :id AND runner_id IS NULL``
        so concurrent binders race safely: exactly one transitions the
        row from NULL → ``runner_id`` and gets ``True``; others (or an
        already-bound / missing row) get ``False``. Closes the TOCTOU on
        host-launch binding (see ``resolve_host_launch``).

        :param conversation_id: Conversation to pin, e.g.
            ``"conv_abc123"``.
        :param runner_id: Runner id to bind to, e.g.
            ``"runner_abc123"``.
        :param admission_host_id: Host selected for this launch when it differs
            from the row's old binding.
        :param admission_workspace: Directory selected for this launch before
            the row's worktree binding is persisted.
        :returns: ``True`` if this call won the bind (NULL → runner_id);
            ``False`` if already bound or the row doesn't exist.
        """
        ...

    @abstractmethod
    def touch_runner_liveness(self, runner_ids: list[str], now: int) -> None:
        """
        Stamp ``runner_last_seen`` for every session bound to these runners.

        Called by the replica holding the runner tunnels (on connect and
        on a periodic sweep of the live registry) so any replica can
        derive ``runner_online`` from freshness. One bulk ``UPDATE``;
        must NOT bump ``updated_at`` (it drives sidebar ordering).

        :param runner_ids: Runner ids with a live tunnel,
            e.g. ``["runner_token_abc123"]``. Empty is a no-op.
        :param now: Epoch seconds to stamp.
        """
        ...

    @abstractmethod
    def clear_runner_liveness(self, runner_id: str, not_after: int | None = None) -> None:
        """
        Clear ``runner_last_seen`` for every session bound to a runner.

        Called on a graceful tunnel disconnect so the sidebar flips
        offline immediately instead of waiting out
        :data:`RUNNER_LIVENESS_TTL_S`. Must NOT bump ``updated_at``.

        :param runner_id: The disconnected runner's id.
        :param not_after: When given, only clear a row whose
            ``runner_last_seen`` is ``NULL`` or ``<= not_after`` — the
            runner may have re-tunnelled to another replica, which
            stamps a newer value this clear must not erase. ``None``
            clears unconditionally (the pre-cross-replica behavior).
        """
        ...

    @abstractmethod
    def set_session_live_status(self, conversation_id: str, status: str) -> None:
        """
        Persist the relay-observed turn status for one session.

        Written by the replica whose SSE relay observed the transition
        (idle/running/waiting/failed) so any replica's session list can
        serve it. Must NOT bump ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param status: One of ``enum_codecs.SESSION_LIVE_STATUS``.
        """
        ...

    @abstractmethod
    def settle_intentionally_stopped_session(self, conversation_id: str, runner_id: str) -> bool:
        """Set idle only while this runner still owns a non-failed session.

        Match the current runner binding in the update, without changing labels
        or ``updated_at``. A failed status must survive teardown reconciliation.

        :param conversation_id: Session whose runner was intentionally stopped.
        :param runner_id: The stopped runner, which may have been replaced.
        :returns: Whether the conditional update matched the session.
        """
        ...

    @abstractmethod
    def settle_orphaned_live_status(self, conversation_id: str, stale_before: int) -> bool:
        """Atomically settle a stale running session to idle.

        The update must require a bound runner, ``running``/``waiting`` live
        status, and a missing or older ``runner_last_seen`` stamp. It must not
        bump ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param stale_before: Runner stamps at or after this epoch are fresh.
        :returns: Whether this call performed the transition.
        """
        ...

    @abstractmethod
    def get_native_subagent_reconcile_fingerprint(
        self,
        conversation_id: str,
        label_keys: tuple[str, ...],
    ) -> NativeSubagentReconcileFingerprint | None:
        """Freeze the state needed for a read-only native child probe.

        :param conversation_id: Direct child conversation to inspect.
        :param label_keys: Identity, terminal, unverified, and failure-label
            keys whose values and write timestamps must remain unchanged.
        :returns: A fingerprint, or ``None`` when the child does not exist.
        """
        ...

    @abstractmethod
    def reconcile_native_subagent_status(
        self,
        expected: NativeSubagentReconcileFingerprint,
        *,
        expected_parent: NativeSubagentReconcileFingerprint | None = None,
        live_status: str | None,
        label_updates: dict[str, str],
    ) -> NativeSubagentReconcileWriteResult:
        """Apply a terminal repair only while *expected* still matches.

        The child comparison, optional parent runtime comparison, and writes
        are one transaction. ``None`` preserves the frozen live status.
        Implementations that
        split conversations/labels and Omnigent metadata across independent
        databases must return ``"unsupported"`` instead of weakening the
        compare-and-set guarantee.
        """
        ...

    @abstractmethod
    def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
        """
        Persist the outstanding elicitation count for one session.

        Written on every pending-elicitation publish/resolve so any
        replica's session list shows parked approvals. Must NOT bump
        ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param count: Outstanding elicitations, ``>= 0``.
        """
        ...

    @abstractmethod
    def set_background_work_running(
        self,
        conversation_id: str,
        running: bool,
        *,
        runner_id: str | None = None,
        unseen_since: int | None = None,
        reported_at: int | None = None,
    ) -> None:
        """
        Persist whether a session's background shells outlive its ended turn.

        Every replica's session list reads this value to show the session as
        working. Must NOT bump ``updated_at``. Changing or clearing the
        session's runner resets it.

        :param conversation_id: Session/conversation identifier.
        :param running: ``True`` while a background shell outlives the turn.
        :param runner_id: When set, write only while the session is still bound
            to this runner, so clearing a departed runner's flag cannot erase a
            replacement runner's report.
        :param unseen_since: When set, write only while ``runner_last_seen`` is
            NULL or earlier than this epoch second, so a runner that reconnected
            keeps its report.
        :param reported_at: When the runner decided *running*, in its epoch
            nanoseconds. When set, write only if no newer report is stored, and
            store it with the value.
        """
        ...

    @abstractmethod
    def set_blocked_on(self, conversation_id: str, blocked_on: str | None) -> None:
        """
        Persist why a running session's agent is parked on a terminal prompt.

        Written by the replica that published the session's last status edge
        so any replica's session list can show it as needing input. Must NOT
        bump ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param blocked_on: The reason, at most 128 characters, e.g.
            ``"permission prompt"``, or ``None`` when not parked.
        """
        ...

    @abstractmethod
    def replace_runner_id(
        self,
        conversation_id: str,
        runner_id: str,
        *,
        expected_runner_id: str | None = None,
        expected_binding: Conversation | None = None,
        expected_runner: Conversation | None = None,
    ) -> Conversation:
        """
        Replace ``conversations.runner_id`` for a conversation.

        Atomic last-write-wins write. Public session binding routes
        validate session-scoped agent ownership before calling this
        method; internal sub-agent code also uses it to keep child
        conversations on the parent's current runner.

        Runner/host binding is live state, not conversation activity, so
        this must NOT bump ``updated_at`` (it drives sidebar ordering
        and the unread dot).

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param runner_id: Runner identifier to bind to,
            e.g. ``"runner_abc123"``. Online-ness is validated
            by the route before calling the store.
        :param expected_runner_id: Update only while the old binding matches; otherwise
            return the current conversation unchanged. None means unconditional.
        :param expected_binding: Require its runner and host to match the current binding.
            A mismatch raises ValueError before any write.
        :param expected_runner: Require its runner (``None`` included) to still be the
            current one, whatever the host is now. A mismatch raises ValueError
            before any write.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        """
        ...

    @abstractmethod
    def clear_runner_id(
        self,
        conversation_id: str,
        *,
        expected_binding: Conversation | None = None,
        expected_runner: Conversation | None = None,
    ) -> Conversation:
        """
        Null out ``conversations.runner_id``.

        Counterpart to :meth:`replace_runner_id` when detaching a session.

        Runner/host binding is live state, not conversation activity, so
        this must NOT bump ``updated_at`` (it drives sidebar ordering
        and the unread dot).

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param expected_binding: Require its runner and host to match the current binding.
            A mismatch raises ValueError before any write.
        :param expected_runner: Require its runner (``None`` included) to still be
            the current one, whatever the host is now. A mismatch raises
            ValueError before any write.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        """
        ...

    @abstractmethod
    def clear_host_binding(
        self,
        conversation_id: str,
        *,
        expected_host_id: str | None = None,
        expected_sandbox_id: str | None = None,
        expected_runner_id: str | None = None,
        keep_runner: bool = False,
        clear_profile: bool = False,
    ) -> Conversation:
        """
        Revert a session to fully unbound: NULL ``host_id``,
        ``workspace``, ``worktree``, ``git_branch``, and ``runner_id``
        together.

        Used to undo a failed per-session bind (``POST
        /v1/hosts/{id}/runners``) after the runner was atomically
        bound and the binding fields persisted, but the launch
        failed and any worktree was rolled back. Clearing all five
        fields in one transaction keeps the row consistent with the
        host's actual state (no runner, no worktree) and lets a later
        rebind start from a clean slate. Nulling ``host_id`` and
        ``workspace`` together never violates
        ``ck_conversations_workspace_required_for_host`` (workspace
        is only required while ``host_id`` is set).

        Runner/host binding is live state, not conversation activity, so
        this must NOT bump ``updated_at`` (it drives sidebar ordering
        and the unread dot).

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param expected_host_id: When supplied, clear only if the current host
            still matches this identity; otherwise leave every binding field unchanged.
        :param expected_runner_id: When supplied, clear only if the current
            runner is still this one; otherwise leave every binding field unchanged.
        :param keep_runner: Leave ``runner_id`` in place and clear only the
            host fields, e.g. so a move keeps its claim while it detaches.
        :param clear_profile: Allow detaching a profiled session from a live host.
            When false, that binding is left unchanged. Accepted profile labels are retained.
        :returns: The current :class:`Conversation` after the conditional clear.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        """
        ...

    @abstractmethod
    def list_runner_session_statuses(
        self, runner_id: str, *, after: str | None = None, limit: int = 200
    ) -> list[tuple[str, str | None]]:
        """Read a bounded page of session IDs and live statuses for runner teardown.

        Include archived sessions. Read bindings consistently with runner writes,
        in ascending session-ID order; use the last ID as the next page's cursor.
        A short page ends iteration. Do not hydrate conversation content or labels.

        :param runner_id: The runner being stopped.
        :param after: Exclusive session-ID cursor, or ``None`` for the first page.
        :param limit: Maximum number of rows, between 1 and 1000.
        :returns: ``(session_id, live_status)`` pairs; status can be unknown (``None``).
        """
        ...

    def accept_sandbox_profile(self, conversation_id: str, snapshot: dict[str, Any]) -> None:
        """Accept an immutable provider reference using protected session labels."""
        raise NotImplementedError

    def can_bind_profile_host(self, conversation_id: str, host_id: str) -> bool:
        """Check the session's existing host affinity."""
        raise NotImplementedError

    def get_runner_host_ids(self, runner_id: str) -> list[str]:
        """Find up to two hosts in one bounded snapshot of the existing runner index."""
        raise NotImplementedError

    def touch_profile_runner_liveness(self, runner_id: str, now: int) -> None:
        """Fence profile reconnects with a bounded write; reject overflow before stamping."""
        raise NotImplementedError

    def reassign_runner_with_host(
        self,
        conversation_id: str,
        host_id: str,
        runner_id: str | None,
        *,
        expected_runner_id: str | None,
        keep_hostless: bool = False,
        profile_snapshot: dict[str, Any] | None = None,
    ) -> None:
        """Rotate a runner after accepting its profile, preserving its last host link."""
        raise NotImplementedError

    def get_profile_host_binding(self, conversation_id: str) -> ProfileHostBinding:
        """Read host metadata and canonical profile labels by their complete unique keys."""
        raise NotImplementedError

    def get_profile_labels(self, conversation_ids: list[str]) -> dict[str, dict[str, str]]:
        """Read many sessions' canonical profile labels in one query; unlabeled ones are absent."""
        raise NotImplementedError

    def bind_profiled_host(
        self,
        conversation_id: str,
        host_id: str,
        workspace: str,
        snapshot: dict[str, Any],
        *,
        runner_id: str | None = None,
        git_branch: str | None = None,
        worktree: str | None = None,
        expected_binding: ProfileHostBinding | None = None,
        replace_stale_runner: bool = False,
        expected_runner_id: str | None = None,
    ) -> ProfileHostBinding:
        """
        Bind host/profile; stale replacement requires the expected binding on the same host.

        :param expected_runner_id: Bind only while the session's runner is still this
            one (a sandbox launch's claim) and it has no other host, even a deleted one.
        :raises ValueError: If the binding no longer matches what the caller expected.
        """
        raise NotImplementedError

    def rollback_profiled_host(
        self,
        previous: ProfileHostBinding,
        *,
        expected_host_id: str,
        expected_runner_id: str,
    ) -> bool:
        """Restore the pre-launch state only while this attempt owns the binding."""
        raise NotImplementedError

    def rollback_runner_reassignment(
        self,
        previous: Conversation,
        *,
        expected_runner_id: str,
        expected_host_id: str | None,
    ) -> bool:
        """Restore a failed profile rotation unless its binding changed or is authoritative."""
        raise NotImplementedError

    def list_spawn_tree(self, root_conversation_id: str, *, limit: int) -> PagedList[Conversation]:
        """Read one spawn tree in a single bounded read, to rebuild its hierarchy.

        Returns up to *limit* conversations of the tree rooted at
        *root_conversation_id*: the root and sub-agents at every depth,
        archived included. They are ordered newest first, with timestamp ties
        broken the way :meth:`list_conversations` breaks them, so each
        parent's children appear in the order a one-level listing returns
        them. ``has_more`` means the tree holds more than *limit* rows.

        The default reads in id order (``sort_by="id"``, the root index's
        order in SQL stores, so *limit* bounds the rows examined) and breaks
        ties by id.

        :param root_conversation_id: Root of the spawn tree.
        :param limit: Maximum conversations to return.
        :returns: The tree's conversations in listing order.
        """
        page = self.list_conversations(
            limit=limit,
            kind=None,
            include_archived=True,
            root_conversation_id=root_conversation_id,
            order="asc",
            sort_by="id",
        )
        rows = sorted(page.data, key=lambda c: (c.created_at, c.id), reverse=True)
        return PagedList(
            data=rows,
            first_id=rows[0].id if rows else None,
            last_id=rows[-1].id if rows else None,
            has_more=page.has_more,
        )

    def list_spawn_tree_usage(
        self, root_conversation_id: str, *, limit: int
    ) -> PagedList[SpawnTreeUsage]:
        """Read one spawn tree's hierarchy and usage in a single bounded read.

        Like :meth:`list_spawn_tree` but without labels or other row data, so
        *limit* bounds all the work. ``has_more`` means the tree holds more
        than *limit* rows; rows come in id order.

        :param root_conversation_id: Root of the spawn tree.
        :param limit: Maximum conversations to return.
        :returns: The tree's members with their parent and own usage.
        """
        page = self.list_conversations(
            limit=limit,
            kind=None,
            include_archived=True,
            root_conversation_id=root_conversation_id,
            order="asc",
            sort_by="id",
        )
        return PagedList(
            data=[
                SpawnTreeUsage(c.id, c.parent_conversation_id, c.session_usage) for c in page.data
            ],
            first_id=page.first_id,
            last_id=page.last_id,
            has_more=page.has_more,
        )

    def list_spawn_tree_for_policy_page(
        self,
        root_conversation_id: str,  # noqa: ARG002 — default hook; backends override it
        *,
        full_row_ids: frozenset[str],  # noqa: ARG002
        limit: int,  # noqa: ARG002
        after: str | None = None,  # noqa: ARG002
    ) -> PagedList[Conversation | SpawnTreeUsage] | None:
        """
        Read one page of a spawn tree for building a policy engine.

        The engine takes labels, session state and the model override from the
        evaluated conversation and its tree root, and only each other member's
        place in the tree and usage. So members whose id is in *full_row_ids*
        come back as full :class:`Conversation` rows, and every other member as a
        :class:`SpawnTreeUsage`. Pages must hold exactly the members
        :meth:`list_conversations` returns for ``root_conversation_id`` with
        ``kind=None`` and ``include_archived=True``, as the same caller sees them:
        the engine reads in the caller's request context, so a store whose reads
        depend on the caller applies that caller here too.

        :param root_conversation_id: Root of the spawn tree.
        :param full_row_ids: Members to return as full rows, e.g. the evaluated
            conversation and the tree root.
        :param limit: Maximum members to return.
        :param after: Id of the previous page's last member, or ``None``.
        :returns: A page of members in a stable order, its ``last_id`` the cursor
            for the next page; or ``None`` when the store has no such read, and the
            engine lists full rows with :meth:`list_conversations`. The default
            returns ``None``.
        :raises StaleCursorError: If the store's cursor can go stale and *after* is
            no longer in the tree; the engine then restarts the walk.
        """
        return None

    def list_spawn_tree_usage_page(
        self,
        root_conversation_id: str,  # noqa: ARG002 — default hook; backends override it
        *,
        limit: int,  # noqa: ARG002
        after: str | None = None,  # noqa: ARG002
    ) -> PagedList[SpawnTreeUsage] | None:
        """
        Read one page of a spawn tree's hierarchy and usage for the usage roll-up.

        The roll-up sums the whole tree, so unlike :meth:`list_spawn_tree_usage`
        this pages rather than capping. It serves callers that have already
        authorized the session whose subtree they sum, so members are returned
        without per-member access checks, though still only from the current
        workspace, like every other read. Pages must cover every member the
        full-row listing returns, archived sessions and every kind included, or
        the roll-up undercounts. A store whose listing does per-member work the
        sums don't need (hydrating payloads, checking access) overrides this to
        read ids, parents and usage alone.

        :param root_conversation_id: Root of the spawn tree.
        :param limit: Maximum members to return.
        :param after: Id of the previous page's last member, or ``None``.
        :returns: A page of members in a stable order, or ``None`` when the
            store has no such read for this tree; the roll-up then lists full
            rows with :meth:`list_conversations`. The default returns ``None``.
        :raises StaleCursorError: If *after* is no longer in the tree.
        """
        return None

    @abstractmethod
    def list_conversations_by_runner_id(
        self,
        runner_id: str,
        *,
        limit: int | None = None,
        after: str | None = None,
        label_keys: tuple[str, ...] | None = None,
    ) -> list[Conversation]:
        """
        Return the conversations bound to the given ``runner_id``.

        Used by the runner tunnel's connect/disconnect callbacks to
        find the sessions pinned to a specific runner. Implementations
        must be read-after-write consistent with ``set_runner_id`` /
        ``replace_runner_id``: the connect callback fires seconds after
        a session is bound, so an eventually-consistent source (e.g. a
        search index) misses just-created sessions and the runner's
        claude-native terminal bootstrap silently never fires.

        :param runner_id: Runner identifier, e.g.
            ``"runner_token_a1b2c3d4..."``.
        :param limit: The maximum number of conversations to return, taking the first
            ones by id, in id order, e.g. ``51``. ``None`` returns all of them.
        :param after: Exclusive session-id cursor for bounded recovery scans.
        :param label_keys: Exact label keys to hydrate; ``None`` loads all labels.
        :returns: List of :class:`Conversation` entities with
            ``runner_id`` matching the given value.
        """
        ...

    @abstractmethod
    def set_host_id(
        self,
        conversation_id: str,
        host_id: str,
        workspace: str | None = None,
        git_branch: str | None = None,
        worktree: str | None = None,
        *,
        expected_runner_id: str | None = None,
    ) -> Conversation:
        """
        Set the host that launched (or should launch) the runner.

        Used when the server asks a host to spawn a runner for
        an existing session. Last-write-wins semantics (like
        :meth:`replace_runner_id`) unless *expected_runner_id* is set.

        Runner/host binding is live state, not conversation activity, so
        this must NOT bump ``updated_at`` (it drives sidebar ordering
        and the unread dot).

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param workspace: Optional canonical absolute workspace
            path to set together with ``host_id``, e.g.
            ``"/Users/corey/projects/myapp"``. Required when the
            existing row has ``workspace=NULL`` (DB constraint
            ``ck_conversations_workspace_required_for_host``).
            ``None`` leaves the workspace untouched.
        :param git_branch: Optional git branch checked out in a
            server-created worktree, e.g. ``"feature/login"``. Set
            when binding an existing session to a freshly created
            worktree (the fork resume path). ``None`` preserves the
            branch on the same host/workspace, but clears it when
            the host or an explicitly supplied workspace changes.
        :param expected_runner_id: Bind only while the session's runner is
            still this one and it has no other host, checked atomically with
            the write, e.g. the claim a move holds on the session.
        :param worktree: Optional session working tree when it differs
            from ``workspace``, e.g. a worktree placed inside the
            project entry. ``None`` follows ``git_branch``: kept on the
            same host/workspace, cleared when the binding moves.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        """
        ...

    @abstractmethod
    def set_worktree(
        self,
        conversation_id: str,
        worktree: str | None,
    ) -> Conversation:
        """
        Set (or clear) a session's recorded working tree.

        Used by host-less paths that copy a placement field without a
        host binding — a terminal transfer onto an unbound replacement
        row. A ``host_id``-changing bind goes through
        :meth:`set_host_id` instead.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param worktree: Session working tree path, or ``None`` to
            clear it.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        :raises ValueError: If *expected_runner_id* is set and the session
            has another runner or another host.
        """
        ...

    @abstractmethod
    def set_external_session_id(
        self,
        conversation_id: str,
        value: str,
    ) -> Conversation:
        """
        Set the runtime-native session id this conversation wraps.

        Captured by the wrapper bridge from the underlying runtime
        (Claude Code's session uuid today; Codex / Pi tomorrow) and
        recorded once per conversation so ``--resume`` can recover
        the external session's prior transcript on a fresh runner.

        Idempotent: setting the same value as the existing one is a
        no-op (the wrapper bridge may observe the value across
        multiple hook events). Setting a different value when the
        field is already populated raises ``ValueError`` —
        wrappers should observe exactly one runtime-native session
        id per conversation, and a divergent write signals a bug
        worth surfacing loudly rather than silently overwriting.

        :param conversation_id: Conversation to update, e.g.
            ``"conv_abc123"``.
        :param value: Runtime-native session id captured by the
            wrapper bridge, e.g. a Claude Code session uuid
            ``"a1b2c3d4-..."``.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        :raises ValueError: If
            ``conversation.external_session_id`` is already set
            to a different value.
        """
        ...

    @abstractmethod
    def create_session_with_agent(
        self,
        *,
        agent_id: str,
        agent_name: str,
        agent_bundle_location: str,
        agent_description: str | None,
        title: str | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        model_override: str | None = None,
        workspace: str | None = None,
        worktree: str | None = None,
        git_branch: str | None = None,
        terminal_launch_args: list[str] | None = None,
        parent_conversation_id: str | None = None,
        runner_id: str | None = None,
        project_id: str | None = None,
        project_admission: Literal["reject", "inherit"] = "reject",
        host_id: str | None = None,
        inference_snapshot: dict[str, Any] | None = None,
        created_by: str | None = None,
    ) -> CreatedSession:
        """
        Atomically create a session and its session-scoped agent.

        The conversation row and agent row are written in one
        database transaction. If either insert or any label write
        fails, none of the database rows are committed.

        :param agent_id: Pre-generated agent id, e.g.
            ``"ag_abc123"``.
        :param agent_name: Human-readable agent name from the
            uploaded spec, e.g. ``"code-assistant"``.
        :param agent_bundle_location: Artifact-store key for the
            uploaded bundle, e.g. ``"ag_abc123/a1b2c3d4"``.
        :param agent_description: Optional spec description.
            ``None`` when the spec omits it.
        :param title: Optional session title, e.g.
            ``"debugging auth flow"``.
        :param labels: Optional initial guardrails labels,
            e.g. ``{"env": "test"}``. ``None`` writes no labels.
        :param reasoning_effort: Optional per-session
            reasoning-effort hint, e.g. ``"high"``. ``None``
            means use the agent default.
        :param workspace: Optional starting cwd to record on the
            session, e.g. ``"/Users/corey/projects/myapp"``.
            ``None`` leaves the column NULL.
        :param worktree: Optional working tree when it differs from
            ``workspace``, e.g. a worktree placed inside the project
            entry. ``None`` leaves the column NULL.
        :param git_branch: Optional branch associated with ``workspace``.
        :param terminal_launch_args: Optional pass-through CLI args
            for a native terminal wrapper (claude / codex), e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            the column NULL.
        :param parent_conversation_id: Optional parent conversation
            id, e.g. ``"conv_parent1"``. When set, the new session
            is a sub-agent child of that conversation
            (``kind="sub_agent"``) and inherits its spawn-tree root.
            ``None`` creates a top-level session.
        :param runner_id: Optional runner binding to persist at
            creation time, e.g. ``"runner_abc123"``. Child sessions
            inherit the parent's binding through this field.
        :param host_id: Optional external host the session binds to,
            e.g. ``"host_a1b2c3d4..."``. Requires a non-``None``
            ``workspace``. ``None`` leaves the session unbound.
        :param created_by: Identity of the creating user, recorded on the
            session-scoped agent so its code can only be mutated by the
            owner. ``None`` in single-user mode.
        :returns: The committed conversation and agent entities.
        :raises ConversationNotFoundError: If
            ``parent_conversation_id`` is set but no such
            conversation exists.
        :raises Exception: Backend errors propagate after rollback.
        """
        ...

    @abstractmethod
    def fork_conversation(
        self,
        source_conversation_id: str,
        *,
        title: str | None = None,
        agent_id: str | None = None,
        cloned_agent_name: str | None = None,
        cloned_agent_bundle_location: str | None = None,
        cloned_agent_description: str | None = None,
        copy_model_settings: bool = True,
        copy_terminal_launch_args: bool = True,
        copy_inference_snapshot: bool = True,
        inference_snapshot: dict[str, Any] | None = None,
        override_model_override: str | None = None,
        override_model_override_set: bool = False,
        override_reasoning_effort: str | None = None,
        override_reasoning_effort_set: bool = False,
        override_terminal_launch_args: list[str] | None = None,
        override_terminal_launch_args_set: bool = False,
        dropped_label_keys: frozenset[str] = frozenset(),
        extra_labels: dict[str, str] | None = None,
        carry_history_into_native: bool = False,
        resume_source_native_session: bool = True,
        presentation_labels: dict[str, str] | None = None,
        up_to_response_id: str | None = None,
        before_item_id: str | None = None,
        copy_items: bool = True,
        copy_journal: bool = True,
        continue_source: bool = False,
        project_id: str | None = None,
        project_admission: Literal["reject", "inherit"] = "reject",
        file_id_map: Mapping[str, str] | None = None,
        created_by: str | None = None,
        conversation_id: str | None = None,
        side_chat_parent_id: str | None = None,
    ) -> Conversation:
        """
        Deep-copy a conversation and its items into a new conversation.

        Creates a new top-level conversation
        (``kind="default"``, ``parent_conversation_id=None``)
        with the source's ``reasoning_effort``, then copies every
        item (with fresh IDs) preserving position order,
        ``response_id``, ``type``, ``status``, and ``data``. FTS
        records are inserted for each copied item. The entire
        operation runs in a single transaction for atomicity.
        Source ``workspace_missing`` errors become historical notices and
        matching failure labels are omitted; the fork binds its own workspace.

        :param source_conversation_id: ID of the conversation to
            fork, e.g. ``"conv_abc123"``.
        :param title: Title for the new conversation. When
            ``None``, defaults to ``"Fork of <source_title>"``
            (or ``"Fork of <source_id>"`` when the source has no
            title).
        :param agent_id: Agent ID to bind the fork to. When ``None``,
            the fork inherits the source's ``agent_id``. With
            ``cloned_agent_bundle_location`` set, a fresh agent row is
            created with this id; otherwise it must name an existing
            agent, whose ``session_id`` is repointed at the fork.
        :param cloned_agent_name: Name for the cloned agent row.
            Required when ``cloned_agent_bundle_location`` is set.
        :param cloned_agent_bundle_location: When set, clone this
            bundle into a new session-scoped agent row created
            atomically in the fork transaction, so a fork failure rolls
            it back instead of orphaning a ``session_id IS NULL``
            built-in. ``None`` keeps the legacy bind-existing behavior.
        :param cloned_agent_description: Optional description for the
            cloned agent row. Ignored unless
            ``cloned_agent_bundle_location`` is set.
        :param copy_model_settings: When ``True`` (default), copy the
            source's ``model_override`` / ``reasoning_effort``. When
            ``False``, both are left ``None`` so the fork falls back to
            the bound agent's defaults — used when the fork switches to
            an agent in a different provider family, where the source's
            model id is meaningless (a model is provider-bound).
        :param copy_inference_snapshot: When ``True`` (default), the fork
            keeps the source's saved provider binding. When ``False``, it has
            none and resolves its provider like a new session: used when the
            fork binds another agent, whose provider may differ.
        :param inference_snapshot: Explicit provider binding for the fork,
            taking precedence over source inheritance.
        :param copy_terminal_launch_args: When ``True`` (default), copy the
            source's ``terminal_launch_args``. When ``False``, the fork starts
            with none — used when the fork switches to a different CLI, where
            the source's flags are meaningless or rejected (e.g. Claude Code's
            ``--permission-mode`` would make ``pi`` exit at launch).
        :param override_model_override: Explicit ``model_override`` for the
            fork, applied only when ``override_model_override_set`` — then it
            supersedes the ``copy_model_settings`` copy.
        :param override_model_override_set: Whether the caller chose an
            explicit ``model_override`` (fork dialog's model picker).
        :param override_reasoning_effort: Explicit ``reasoning_effort`` for
            the fork, applied only when ``override_reasoning_effort_set``.
        :param override_reasoning_effort_set: Whether the caller chose an
            explicit ``reasoning_effort``.
        :param override_terminal_launch_args: Explicit
            ``terminal_launch_args`` for the fork (the permission-mode
            selector), applied only when ``override_terminal_launch_args_set``
            — then it supersedes the ``copy_terminal_launch_args`` copy.
        :param override_terminal_launch_args_set: Whether the caller chose
            explicit launch args.
        :param dropped_label_keys: Source labels to NOT copy onto the fork,
            beyond the always-dropped instance-scoped set (e.g. the
            permission-mode / codex-bypass label keys when the dialog picks
            explicit launch args, so a stale copied label can't shadow the
            freshly chosen mode).
        :param extra_labels: Labels stamped on the fork AFTER copy/drop, so a
            deliberate opt-in beats the always-drop rule — e.g. the fork
            dialog re-arming the DANGEROUS ``codex_native.bypass_sandbox``
            label (the only path that sets it; the source's is always dropped).
        :param carry_history_into_native: When ``True``, stamp
            :data:`FORK_CARRY_HISTORY_LABEL_KEY` on the fork so a native
            target harness rebuilds its transcript (clone the source's
            native transcript, or build from the copied Omnigent items) instead
            of starting fresh. Set by the route only for native targets whose
            harness can replay fork history.
        :param resume_source_native_session: When ``True`` (default), a
            full fork of a source with a native session stamps
            :data:`FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY` so the runner
            clones the source's local native transcript. ``False`` when the
            fork switches to an agent in a DIFFERENT provider family: the
            source's native transcript is the wrong format for the target
            harness, so the directive is skipped and the runner builds the
            native transcript from the copied Omnigent items instead.
        :param presentation_labels: When not ``None``, replace the source's
            harness-presentation labels (``omnigent.ui`` /
            ``omnigent.wrapper``) on the clone with these. Used when the
            fork switches agents so the clone's UI mode matches the TARGET
            harness: a native target supplies ``{ui: terminal, wrapper:
            ...}``; an SDK target supplies ``{}`` (drop them → chat mode).
            ``None`` (default, same-agent fork) keeps the copied labels.
        :param up_to_response_id: When set, copy only the items up to and
            including the last item of this response (by position), e.g.
            ``"resp_abc123"`` — a "fork from this response" truncation.
            A truncated fork drops the source's external-session fork
            directive so a native target rebuilds its transcript from the
            truncated items instead of resuming the full source
            transcript; when the response is the source's last one, the
            copy is equivalent to a full fork and the directive is kept.
            ``None`` (default) copies the full history.
        :param before_item_id: When set, copy only the items positioned
            before this item, e.g. ``"msg_abc123"`` — the item and
            everything after it are dropped (the first item keeps nothing,
            as ``/clear`` does). Always a truncation, so the external-session fork
            directive is dropped. Mutually exclusive with
            ``up_to_response_id``.
        :param copy_items: ``False`` copies no items at all, whatever the
            source holds when the fork commits, e.g. for ``/clear``. A
            truncation; exclusive with both cutoffs.
        :param copy_journal: ``False`` leaves the source's journal behind, so
            the fork starts with none, e.g. an automation run's copy of its
            source session, which plans its own work.
        :param continue_source: Also copy the source's host, workspace and
            branch (in the same write that creates the fork), its routing
            switches and its workspace-file sharing, for a same-owner
            continuation of the source's work.
        :param project_id: First-class project to file the fork into
            (``metadata.project_id``), or ``None`` (default) to leave it
            unfiled. The caller resolves whether the fork keeps the
            source's project — projects are owner-private, so the route
            passes the source's id only when the forker owns it.
        :param file_id_map: Source file id → fork-owned file id for the
            session-scoped file resources the caller copies into the fork.
            Copied items that reference a mapped id (message attachment
            blocks, file resource events) are rewritten to the fork's copy,
            so the fork never references files it does not own. ``None`` or
            empty leaves every copied payload verbatim.
        :param created_by: Identity of the forking user, recorded on the
            cloned session-scoped agent so its code can only be mutated by
            the owner. ``None`` in single-user mode or when no clone is made.
        :param conversation_id: Id for the fork, chosen by a caller that must
            be able to remove it even if this call is interrupted; ``None``
            generates one.
        :param side_chat_parent_id: The session whose Workspace rail lists the
            fork as a side chat, e.g. ``"conv_abc123"``; written with the fork's
            metadata. Its copied items get ids starting with the fork's first
            ``SIDE_CHAT_COPY_ID_PREFIX_LEN`` id characters, so the side chat can
            hide them.
        :returns: The newly created :class:`Conversation`.
        :raises LookupError: If no conversation with
            *source_conversation_id* exists.
        :raises ValueError: If *up_to_response_id* is set but no item in
            the source conversation has that ``response_id``, if
            *before_item_id* names no item in the source conversation, or
            if both are set.
        """
        ...

    def list_session_roots_for_agent(self, agent_id: str, limit: int) -> list[str]:
        """
        Up to *limit* distinct spawn-tree roots of sessions that use *agent_id*.

        Forks of one user's sessions share an agent row, so several roots can
        use it. Lets a caller be authorized by READ on any of them. Reads a
        bounded number of rows, so an agent used very widely may return fewer.
        Default: none (stores without the lookup authorize against one root only).

        :param agent_id: Agent id, e.g. ``"0f1a2b3c..."``.
        :param limit: Most roots to return, e.g. ``50``.
        :returns: Distinct root conversation ids, at most *limit*.
        """
        del agent_id, limit
        return []

    def count_sessions_for_agent(self, agent_id: str, cap: int) -> int:
        """
        Count sessions that use *agent_id*, reading at most *cap* of them.

        Any kind, archived included. Default: one bounded conversation page.

        :param agent_id: Agent id, e.g. ``"0f1a2b3c..."``.
        :param cap: Most sessions to count, e.g. ``101``.
        :returns: The count, at most *cap*.
        """
        page = self.list_conversations(
            limit=cap, kind=None, agent_id=agent_id, include_archived=True
        )
        return len(page.data)

    def agent_ids_with_sessions(self, template_label_key: str) -> set[str]:
        """
        Distinct agent ids (and template labels) on at least one session.

        Default: a full paged scan. Stores with an index override it with one
        or two queries. Archived sessions count, matching
        :meth:`count_sessions_for_agent`.

        :param template_label_key: Label key naming the agent template a
            session was started from, e.g. ``"omnigent:agent-template-id"``.
        :returns: Agent ids and template label values, without duplicates.
        """
        ids: set[str] = set()
        after: str | None = None
        while True:
            page = self.list_conversations(
                limit=1000, after=after, kind=None, include_archived=True
            )
            for conversation in page.data:
                if conversation.agent_id:
                    ids.add(conversation.agent_id)
                label = (conversation.labels or {}).get(template_label_key)
                if label:
                    ids.add(label)
            if not page.has_more or page.last_id is None:
                return ids
            after = page.last_id

    def agent_template_labels_with_sessions(self, template_label_key: str) -> dict[str, str]:
        """Map bound agent ids to their session's template label, archived included."""
        labels: dict[str, str] = {}
        after: str | None = None
        while True:
            page = self.list_conversations(
                limit=1000, after=after, kind=None, include_archived=True
            )
            for conversation in page.data:
                label = (conversation.labels or {}).get(template_label_key)
                if conversation.agent_id and label:
                    labels[conversation.agent_id] = label
            if not page.has_more or page.last_id is None:
                return labels
            after = page.last_id

    @abstractmethod
    def has_other_live_session_in_workspace(
        self,
        *,
        host_id: str,
        workspace: str,
        exclude_conversation_id: str,
        include_subdirectories: bool = False,
        include_unclosed_archived: bool = False,
        include_archived: bool = False,
    ) -> bool:
        """
        Does another conversation use this workspace (active only unless ``include_archived``)?

        Sessions routinely share one directory: a fork reusing the source's
        worktree, or several sessions attached to the same existing worktree
        via the picker. Worktree cleanup must not remove a directory a live
        session still runs in, so this is the "is it in use?" gate.

        Each other row is compared by its effective worktree
        ``worktree ?? workspace``: an entry-started session's launch directory
        is the project entry, not the directory being cleaned up, so counting
        it as a sharer would block every worktree cleanup.

        When ``include_unclosed_archived`` is true, an archived session
        counts until its current revision's CLI release is complete. A Host
        policy may keep an archived CLI running.
        Archived sessions count only with ``include_archived=True``. Cleanup uses
        that flag to preserve files needed when an archived session resumes.

        :param host_id: Host owning the worktree, e.g. ``"host_a1b2..."``.
        :param workspace: Absolute worktree path, e.g. ``"/w/feature-login"``.
        :param exclude_conversation_id: The conversation being deleted or
            archived — its own row must not count as "another session".
        :param include_subdirectories: Also protect sessions inside this worktree root.
        :param include_unclosed_archived: Protect archived peers whose CLI
            teardown has not completed for the current revision.
        :returns: ``True`` when at least one other live conversation
            references the pair, else ``False``.
        """
        ...

    @abstractmethod
    async def delete_conversation(
        self,
        conversation_id: str,
        *,
        preserve_host_binding: str | None = None,
        retention_guard: Any | None = None,
        deleted_blob_keys_out: set[str] | None = None,
    ) -> bool:
        """
        Delete a conversation and all its items.

        Async because it may need to cancel in-flight responses
        in the conversation first.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param preserve_host_binding: Keep the root's metadata reservation when
            it is bound to this host, for replacement under the same session id.
        :returns: ``True`` if the conversation existed,
            ``False`` otherwise.
        """
        ...

    def has_active_deletion_claim(self, conversation_id: str, *, stale_before: int) -> bool:
        """Return whether *conversation_id* holds an unexpired deletion claim."""
        del conversation_id, stale_before
        return False

    def install_subtree_cancel(
        self,
        root_id: str,
        *,
        requested_by: str | None = None,
        now: int | None = None,
    ) -> SubtreeCancelInstallResult:
        """Atomically fence *root_id*'s subtree and install or join an active cancel op."""
        del root_id, requested_by, now
        raise NotImplementedError

    def get_subtree_cancel_op(
        self,
        root_id: str,
        root_generation: int,
    ) -> SubtreeCancelOp | None:
        """Return one persisted subtree cancel operation with its targets."""
        del root_id, root_generation
        return None

    def list_active_subtree_cancel_ops(self, *, limit: int = 200) -> list[SubtreeCancelOp]:
        """List active subtree cancel operations in the current workspace."""
        del limit
        return []

    def active_subtree_cancel_workspaces(self) -> set[int]:
        """Return workspace ids holding at least one active subtree cancel operation."""
        return set()

    def claim_subtree_cancel_op(
        self,
        root_id: str,
        root_generation: int,
        token: str,
        *,
        claimed_at: int,
        stale_before: int,
    ) -> SubtreeCancelClaimResult:
        """Acquire or take over the coordinator lease for an active subtree cancel op."""
        del root_id, root_generation, token, claimed_at, stale_before
        raise NotImplementedError

    def renew_subtree_cancel_claim(
        self,
        root_id: str,
        root_generation: int,
        token: str,
        *,
        claimed_at: int,
    ) -> bool:
        """Renew the coordinator lease while *token* still holds it."""
        del root_id, root_generation, token, claimed_at
        return False

    def release_subtree_cancel_claim(
        self,
        root_id: str,
        root_generation: int,
        token: str,
    ) -> bool:
        """Release the coordinator lease when *token* still holds it."""
        del root_id, root_generation, token
        return False

    def update_subtree_cancel_target(
        self,
        root_id: str,
        root_generation: int,
        target_id: str,
        *,
        state: SubtreeCancelTargetState,
        claim_token: str | None = None,
        attempts: int | None = None,
        next_attempt_at: int | None = None,
        last_status: int | None = None,
        last_detail: str | None = None,
        owner_id: str | None = None,
        updated_at: int | None = None,
    ) -> SubtreeCancelTarget | None:
        """Update one target row inside an active subtree cancel operation."""
        del root_id, root_generation, target_id, state, claim_token, attempts
        del next_attempt_at, last_status, last_detail, owner_id, updated_at
        raise NotImplementedError

    def settle_subtree_cancel_op(
        self,
        root_id: str,
        root_generation: int,
        *,
        claim_token: str | None = None,
        now: int | None = None,
    ) -> SubtreeCancelOp | None:
        """Settle an active operation once all targets are terminal and lift uncovered fences."""
        del root_id, root_generation, claim_token, now
        raise NotImplementedError
