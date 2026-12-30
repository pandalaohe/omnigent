"""SQLAlchemy-backed conversation store."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, fields, replace
from functools import wraps
from itertools import batched
from pathlib import PureWindowsPath
from typing import Any, ClassVar, Literal, Protocol, TypeVar, cast
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    ColumnElement,
    LargeBinary,
    Select,
    and_,
    asc,
    bindparam,
    case,
    delete,
    desc,
    func,
    insert,
    literal,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import QueryableAttribute, Session, aliased, defer, load_only
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql.selectable import Subquery

from omnigent._wrapper_labels import (
    UI_MODE_LABEL_KEY,
    WRAPPER_LABEL_KEY,
    is_parent_owned_subagent_labels,
)
from omnigent.child_checkin import (
    CHECKIN_LABEL_PREFIX,
    FOLLOWUP_NEXT_KEY,
    FOLLOWUP_PREFIX,
    INSTRUCTIONS_PREFIX,
    LAST_KEY,
    decode_followup,
    next_followup_due,
)
from omnigent.db.account_authority import AccountAuthority, require_active_account
from omnigent.db.compression import encode as compress_text
from omnigent.db.converters import sql_agent_to_entity
from omnigent.db.db_models import (
    LABEL_VALUE_MAX_LEN,
    SqlAgent,
    SqlAnnotationCapture,
    SqlAnnotationGrantOwner,
    SqlAnnotationReceipt,
    SqlConversation,
    SqlConversationItem,
    SqlConversationLabel,
    SqlConversationMetadata,
    SqlDetachedCard,
    SqlDeviceGrant,
    SqlFile,
    SqlHost,
    SqlPreference,
    SqlProject,
    SqlScheduledTask,
    SqlScheduledTaskRun,
    SqlSessionPermission,
    SqlSessionSuccession,
    SqlSubtreeCancelOp,
    SqlSubtreeCancelTarget,
    SqlUser,
    SqlUserDailyCost,
    current_workspace_id,
    uuid_to_bytes,
)
from omnigent.db.enum_codecs import (
    decode_item_status,
    decode_item_type,
    decode_session_live_status,
    encode_agent_kind,
    encode_conversation_kind,
    encode_device_grant_status,
    encode_item_status,
    encode_item_type,
    encode_scheduled_task_run_status,
    encode_scheduled_task_state,
    encode_session_live_status,
)
from omnigent.db.query_context import query_name_scope
from omnigent.db.utils import (
    CLAUDE_COMPACTION_SUMMARY_PREFIX,
    CLAUDE_TASK_NOTIFICATION_MARKERS,
    _supports_fts5,
    build_search_snippet,
    delete_fts_by_conversation_ids,
    ensure_fts_table,
    extract_search_text,
    generate_conversation_id,
    generate_item_id,
    get_or_create_conversation_engine,
    get_or_create_engine,
    insert_fts_bulk,
    is_postgresql_family,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
    shared_read_scope,
    strip_nul_bytes,
)
from omnigent.entities import (
    CompactionData,
    Conversation,
    ConversationItem,
    MessageData,
    NewConversationItem,
    PagedList,
    SlashCommandData,
    parse_item_data,
)
from omnigent.errors import (
    ErrorCode,
    OmnigentError,
    ProjectArchivedError,
    SessionSupersededError,
    StaleCursorError,
)
from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label
from omnigent.native.session_todos import validate_session_todos
from omnigent.sdk_permission_modes import ACP_SESSION_MODE_SELECTION_LABEL_KEY
from omnigent.server.annotation_batch import (
    AnnotationBatch,
    AnnotationFailure,
    canonical_digest,
    capture_digest,
    render_annotation_batch,
)
from omnigent.session_import.models import IMPORT_SOURCE_LABEL_KEY
from omnigent.session_liveness import Liveness, StoredState, derive_liveness
from omnigent.session_recovery import (
    RECOVERY_LABEL_PREFIX,
    SessionRecovery,
    is_native_recovery_echo,
    reject_recovery_labels,
)
from omnigent.session_wait import WAIT_LABEL_PREFIX, WAIT_STATE_KEY, decode_wait_spec
from omnigent.stores.conversation_store import (
    _FORK_ONLY_DROPPED_LABEL_KEYS,
    _INSTANCE_SCOPED_LABEL_KEYS,
    _SANDBOX_REPO_LABEL_KEY,
    ARCHIVE_CASCADE_LABEL_KEY,
    ARCHIVE_DELETE_WORKTREE_LABEL_KEY,
    ARCHIVE_KEEP_WORKTREE_LABEL_KEY,
    ARCHIVE_LOCK_LABEL_KEY,
    ARCHIVE_REMOVED_WORKTREE_LABEL_KEY,
    ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY,
    ARCHIVE_WORKTREE_ADMISSION_FENCE_ALIAS_PREFIX,
    ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY,
    ARCHIVE_WORKTREE_MODE_LABEL_KEY,
    ARCHIVED_AT_LABEL_KEY,
    ARTIFACT_LINK_KEY_LABEL,
    CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY,
    COMPACTION_COUNT_CAP,
    CREATED_BY_SESSION_LABEL_KEY,
    DISCUSSION_SEAT_LABEL_KEY,
    EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY,
    FAMILY_PIN_LABEL_PREFIX,
    FORK_CARRY_HISTORY_LABEL_KEY,
    FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
    LOOP_TIMER_LABEL_KEY,
    LOOP_TIMER_LABEL_PREFIX,
    LOOP_TIMER_SUPERSEDED_LABEL_KEY,
    MAX_PENDING_INPUTS,
    MAX_SESSION_FAMILY_MEMBERS,
    MUTED_LABEL_KEY,
    PENDING_INPUT_RESPONSE_ID,
    PINNED_LABEL_KEY,
    PROJECT_ARCHIVE_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    PROJECT_LABEL_KEY,
    QUOTA_STOPPED_AT_LABEL_KEY,
    RETAIN_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    ROTATION_SUCCESSOR_LABEL_KEY,
    RUN_INTERRUPTED_AT_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX,
    SCHEDULED_TASK_PLACEMENT_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SIDE_CHAT_COPY_ID_PREFIX_LEN,
    SIDE_CHAT_LABEL_KEY,
    STARTUP_LABEL,
    SUBTREE_CANCEL_CLEAN_STATES,
    SUBTREE_CANCEL_TERMINAL_STATES,
    SUCCEEDED_BY_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
    SUCCESSION_PARENT_HISTORY_LABEL_KEY,
    TOUCHED_LABEL_KEY,
    ArchiveCloseClaimResult,
    ArchivedConversationFacets,
    ArchiveLockWriteResult,
    CompactionStats,
    ConversationAlreadyExistsError,
    ConversationArchiveClosingError,
    ConversationNotFoundError,
    ConversationSearchHit,
    ConversationStore,
    ConversationSubtreeCancelError,
    ConversationUpdateResult,
    CreatedSession,
    DailyCostState,
    DeletionClaimResult,
    DetachedCard,
    IdleArchiveCandidate,
    IdleArchiveOutcome,
    LabelGroupChange,
    LoopSessionSupersededError,
    NativeRecoveryItemSkipped,
    NativeReplayConflictError,
    NativeSubagentReconcileFingerprint,
    NativeSubagentReconcileWriteResult,
    ProfileHostBinding,
    SessionActivity,
    SessionConnectivity,
    SessionListState,
    SessionSuccession,
    SessionTodosUpdate,
    SpawnTreeUsage,
    SubtreeCancelClaimResult,
    SubtreeCancelInstallResult,
    SubtreeCancelOp,
    SubtreeCancelOpState,
    SubtreeCancelTarget,
    SubtreeCancelTargetState,
    SuccessionRefusedError,
    family_pinned_label_key,
    pinned_label_key,
    project_archive_batch_label_key,
    runner_seen_is_fresh,
    worktree_admission_ancestor_fingerprints,
    worktree_admission_fingerprint,
)
from omnigent.stores.conversation_store.activity_error import (
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY,
    ActivityErrorSummary,
    fold_activity_error,
)
from omnigent.stores.conversation_store.overrides import (
    decode_session_overrides as _decode_session_overrides,
)
from omnigent.stores.conversation_store.overrides import (
    encode_session_overrides as _encode_session_overrides,
)
from omnigent.stores.host_store import (
    HostStore,
    delete_unused_host_in_session,
    lock_host_for_binding,
)
from omnigent.stores.project_store.sqlalchemy_store import (
    admitted_project_id,
    assert_project_admits,
    assert_project_name_admits,
    project_archive_op_is_current,
)
from omnigent.stores.sandbox_profile_store import (
    PROFILE_LABEL_KEYS,
    PROFILE_LABEL_PREFIX,
    encode_snapshot,
    has_profile_reference,
    profile_from_labels,
    profile_labels,
    reject_profile_labels,
    same_profile_identity,
)
from omnigent.stores.session_journal_store import (
    JOURNAL_DELETE_BATCH,
    copy_journal_for_fork,
    delete_journal_entries_batch,
    delete_journal_heads,
    discard_fork_journal,
    fork_journal_entry_id,
    reserve_fork_journal,
)
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    is_session_closed,
    title_without_closed_marker,
)
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

_DELETE_METADATA_BATCH_SIZE = 100
_DELETE_LABEL_BATCH_SIZE = 100
_FAMILY_READ_BATCH_SIZE = 10
_RECOVERY_LABEL_KEYS = tuple(
    RECOVERY_LABEL_PREFIX + field.name for field in fields(SessionRecovery)
)
# At most 500 recovery label rows per query.
_RECOVERY_READ_BATCH_SIZE = 500 // len(_RECOVERY_LABEL_KEYS)

_SESSION_TODOS_STATE_KEY = "_omnigent_native_plan_snapshot_v1"
_RUNNER_BINDING_LIMIT = 200
_RUNNER_HOST_LOOKUP_LIMIT = 10_000

# Idle auto-archive reads its exclusions for at most this many ids per query.
_IDLE_ARCHIVE_CHUNK = 500
# Mirrors ``omnigent.server.routes._sessions.common._KEEP_WARM_LABEL_KEY`` (a
# test cross-checks the two). The episode label carries a compact JSON state;
# ``"s":"w"`` marks a session the keep-warm sweeper is actively warming, which
# must not be archived out from under it.
_KEEP_WARM_LABEL_KEY = "omnigent.keep_warm"


def _keep_warm_label_active(raw: str | None) -> bool:
    """Whether a keep-warm episode label says the session is being warmed now.

    The label is the keep-warm sweeper's compact JSON (``s`` = episode state,
    ``a`` = in-flight ping attempt). A warming episode or any outstanding
    attempt counts: either way a ping is in flight or about to be.
    """
    if not raw:
        return False
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    return data.get("s") == "w" or data.get("a") is not None


_BindingWrite = TypeVar("_BindingWrite", bound=Callable[..., Any])
_UsageUpdateResult = TypeVar("_UsageUpdateResult")


def _host_binding_admission(method: _BindingWrite) -> _BindingWrite:
    """Fence every host binding write against safe archive cleanup."""
    signature = inspect.signature(method)

    @wraps(method)
    def wrapped(self: SqlAlchemyConversationStore, *args: Any, **kwargs: Any) -> Any:
        bound = signature.bind(self, *args, **kwargs)
        undo_archive = (
            "archived" in signature.parameters and bound.arguments.get("archived") is False
        )
        archive_intent = bound.arguments.get("archived") is True and (
            bound.arguments.get("delete_worktree") is True
            or bound.arguments.get("keep_worktree") is True
        )
        if "archived" in signature.parameters and not undo_archive and not archive_intent:
            return method(self, *args, **kwargs)
        previous_binding = bound.arguments.get("previous")
        if not isinstance(previous_binding, (Conversation, ProfileHostBinding)):
            previous_binding = None
        conversation_id = bound.arguments.get("conversation_id")
        if conversation_id is None and previous_binding is not None:
            conversation_id = (
                previous_binding.session_id
                if isinstance(previous_binding, ProfileHostBinding)
                else previous_binding.id
            )
        while True:
            before = self._get_meta(conversation_id) if conversation_id is not None else None
            cascade_bindings = (
                self._archive_cascade_bindings(conversation_id)
                if undo_archive or archive_intent
                else {}
            )
            previous_host_id = before.host_id if before is not None else None
            host_id = (
                bound.arguments.get("admission_host_id")
                or bound.arguments.get("host_id")
                or (previous_binding.host_id if previous_binding is not None else None)
                or previous_host_id
            )
            with ExitStack() as leases:
                lease_hosts = {
                    candidate
                    for candidate in (previous_host_id, host_id)
                    if isinstance(candidate, str)
                }
                lease_hosts.update(host for host in cascade_bindings.values() if host is not None)
                for lease_host_id in sorted(lease_hosts):
                    leases.enter_context(self._host_admission_lease(lease_host_id))
                current = self._get_meta(conversation_id) if conversation_id is not None else None
                if (current.host_id if current is not None else None) != previous_host_id:
                    continue
                if (undo_archive or archive_intent) and self._archive_cascade_bindings(
                    conversation_id
                ) != cascade_bindings:
                    continue
                if conversation_id is not None and not undo_archive:
                    for owner_id in (conversation_id, *cascade_bindings):
                        with self._conv_session("check_worktree_admission_owner") as session:
                            labels = _fetch_labels(
                                session,
                                owner_id,
                                keys=(
                                    ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY,
                                    ARCHIVE_REMOVED_WORKTREE_LABEL_KEY,
                                ),
                            )
                        if (
                            ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY in labels
                            and ARCHIVE_REMOVED_WORKTREE_LABEL_KEY not in labels
                        ):
                            raise OmnigentError(
                                "Worktree removal is unresolved; wait for host confirmation",
                                code=ErrorCode.CONFLICT,
                            )
                path = (
                    bound.arguments.get("admission_workspace")
                    or bound.arguments.get("worktree")
                    or bound.arguments.get("workspace")
                )
                if path is None and previous_binding is not None:
                    path = previous_binding.worktree or previous_binding.workspace
                if path is None and current is not None:
                    path = current.worktree or current.workspace
                # Undo changes history, not the runner's worktree binding. It
                # must remain possible after removal; any later binding still
                # checks the persistent fence.
                if (
                    not undo_archive
                    and host_id is not None
                    and path
                    and self._worktree_admission_fenced(host_id, path)
                ):
                    raise OmnigentError(
                        "Worktree was removed during admission; refresh its binding",
                        code=ErrorCode.CONFLICT,
                    )
                return method(self, *args, **kwargs)

    return cast(_BindingWrite, wrapped)


def _decode_session_state(
    value: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Split policy state from the reserved native Plan snapshot."""
    state = json.loads(value) if value else {}
    if not isinstance(state, dict):
        raise TypeError("session_state must decode to an object")
    raw_todos = state.pop(_SESSION_TODOS_STATE_KEY, None)
    todos: list[dict[str, Any]] = []
    if raw_todos is not None:
        with suppress(TypeError, ValueError):
            todos = validate_session_todos(raw_todos)
    return state, todos


def _encode_session_state(
    state: dict[str, Any],
    todos: list[dict[str, Any]] | None,
) -> str:
    """Serialize policy state while preserving an optional Plan snapshot."""
    payload = dict(state)
    payload.pop(_SESSION_TODOS_STATE_KEY, None)
    if todos:
        payload[_SESSION_TODOS_STATE_KEY] = todos
    return json.dumps(payload, separators=(",", ":"))


# Server-side deadline (ms) for the content-search query in
# ``list_conversations``. Session search matches ``LOWER(search_text) LIKE
# '%q%'`` across ``conversation_items``; that is index-backed by the pg_trgm
# GIN index (migration ``d5e9f1a2b3c4``), but if the index is ever missing the
# scan can run unbounded and — since the query runs in a worker thread — a
# client disconnect does not stop it. ``SET LOCAL statement_timeout`` caps it so
# a degraded deployment fails the search fast instead of pinning a DB
# connection on PostgreSQL and CockroachDB. ``SET LOCAL`` reverts on commit so
# it never leaks to the connection's next pooled use. Longer than the client's own
# ``SEARCH_FETCH_TIMEOUT_MS`` so the browser gives up first on the happy path.
_SEARCH_STATEMENT_TIMEOUT_MS = 15_000

# ``list_conversations(search_scope=...)`` values; see its docstring.
_SEARCH_SCOPES = frozenset({"all", "title", "content"})

# Ranked search candidates checked per round when permissions live in another
# database. Bounds the metadata lookup to one indexed IN batch.
_SEARCH_CANDIDATE_WINDOW = 200

# Ranked candidates one search reads. Bounds the total work when most matches
# are unreadable; readable matches ranked below it are not returned.
_SEARCH_MAX_CANDIDATES = 2_000

# Escapes LIKE wildcards in a search query. ``/``, as SQLAlchemy's own
# ``autoescape`` uses, sidesteps MySQL's backslash handling in string literals.
_LIKE_ESCAPE = "/"


def _binary_id_hex(value: bytes | memoryview | str) -> str:
    """
    Return the bare 32-char hex of a raw or Uuid16 conversation/item id.

    :param value: Raw 16-byte id bytes from the driver, or an already-hex string.
    :returns: The lowercase bare hex form, e.g. ``"a1b2c3..."``.
    """
    if isinstance(value, (bytes, memoryview)):
        return bytes(value).hex()
    return uuid_to_bytes(value).hex()


def _fts_uuid_bytes(column: str) -> str:
    """Convert the mirror's text UUID to a primary-key operand on older SQLite and D1."""
    # The UUID suffix is stored bare, dashed, or after a legacy prefix.
    uuid_hex = f"substr(lower(replace({column}, '-', '')), -32)"
    digits = "'0123456789abcdef'"
    alphabet = "x'" + bytes(range(256)).hex() + "'"
    octets = []
    for offset in range(1, 33, 2):
        high = f"instr({digits}, substr({uuid_hex}, {offset}, 1)) - 1"
        low = f"instr({digits}, substr({uuid_hex}, {offset + 1}, 1)) - 1"
        octets.append(f"substr({alphabet}, 16 * ({high}) + ({low}) + 1, 1)")
    return f"CASE WHEN length({uuid_hex}) = 32 AND {uuid_hex} NOT GLOB '*[^0-9a-f]*' " + (
        "THEN CAST(" + " || ".join(octets) + " AS BLOB) END"
    )


_FTS_ITEM_KEY_MATCH = (
    f"{{items}}.conversation_id = {_fts_uuid_bytes('f.conversation_id')} "
    f"AND {{items}}.id = {_fts_uuid_bytes('f.item_id')} "
)


def _like_contains_pattern(query: str) -> str:
    """
    Return a lowercase ``LIKE`` pattern matching ``query`` as a literal substring.

    :param query: The user's search string, e.g. ``"50%_off"``.
    :returns: The pattern with ``%``, ``_`` and the escape character escaped,
        e.g. ``"%50/%/_off%"``; pass ``escape=_LIKE_ESCAPE`` alongside it.
    """
    escaped = (
        query.lower()
        .replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", f"{_LIKE_ESCAPE}%")
        .replace("_", f"{_LIKE_ESCAPE}_")
    )
    return f"%{escaped}%"


# Upper bound on rows fetched per SQL statement when listing conversation
# items. A deployed managed-Postgres backend failed one oversized read of a
# large conversation (multi-megabyte pages 500'd at limit>=500 while limit<=400
# served fine), so ``list_items`` assembles bigger pages from bounded reads
# stitched on ``position``. 200 keeps 2x headroom under the last known-good
# read size (row payloads vary) while the default 100-row page stays the
# single statement it always was.
_LIST_ITEMS_MAX_ROWS_PER_STATEMENT = 200

# Max stable ids bound per idempotency-probe statement; each can match a full row.
_APPEND_STABLE_ID_PROBE_BATCH = _LIST_ITEMS_MAX_ROWS_PER_STATEMENT

# How many co-located sessions ``has_other_live_session_in_workspace`` will
# name before it stops looking. Real directories hold one or two sessions; the
# bound keeps the archived-filter query's ``IN`` list small and caps the work a
# pathological directory can impose on a delete. Hitting it answers "in use".
_WORKSPACE_SHARER_SCAN_LIMIT = 32


class _RowCountResult(Protocol):
    rowcount: int


def _bind_runner(meta: SqlConversationMetadata, runner_id: str | None) -> None:
    """
    Set a session's runner, resetting its background flag when the runner changes.

    Only the bound runner reports the flag, so the old runner's value would stay
    on a moved or unbound session, and report times from two runners' clocks
    would be compared. The reset is written even when the row was read with no
    flag, since the old runner may have stored one after that read.

    :param meta: The session's metadata row, inside the write transaction.
    :param runner_id: The runner to bind, e.g. ``"runner_abc123"``, or ``None``.
    """
    if meta.runner_id != runner_id:
        meta.background_work_running = None
        meta.background_work_reported_at = None
        flag_modified(meta, "background_work_running")
        flag_modified(meta, "background_work_reported_at")
    meta.runner_id = runner_id


def _to_conversation(
    row: SqlConversation,
    meta: SqlConversationMetadata | None = None,
    labels: dict[str, str] | None = None,
) -> Conversation:
    """
    Convert a :class:`SqlConversation` ORM row (plus optional metadata) to a
    :class:`Conversation` entity.

    The agent binding (``agent_id``) and per-session overrides live on the
    conversation row itself — the latter packed in the ``session_overrides``
    JSON blob, unpacked here via :func:`_decode_session_overrides`.

    :param row: The SQLAlchemy ORM row to convert.
    :param meta: Optional metadata row from
        ``omnigent_conversation_metadata``. When ``None``, all
        Omnigent-operational fields default (``kind="default"``,
        everything else ``None`` / ``False``).
    :param labels: Pre-fetched guardrails labels for this
        conversation. ``None`` means "no label fetch was
        performed" (callers that don't need labels pass
        ``None`` rather than forcing a second query); this
        maps to an empty dict on the entity. Populated
        callers pass the JOINed ``{key: value}`` map.
    :returns: A :class:`Conversation` dataclass instance.
    """
    session_state, session_todos = _decode_session_state(meta.session_state if meta else None)
    session_usage: dict[str, Any] = {}
    if meta and meta.session_usage:
        session_usage = json.loads(meta.session_usage)
    provider_usage_limits: dict[str, Any] | None = None
    if meta and meta.provider_usage_limits:
        from omnigent.provider_usage_limits import validate_provider_usage_limits_snapshot

        try:
            provider_usage_limits = validate_provider_usage_limits_snapshot(
                json.loads(meta.provider_usage_limits)
            )
        except (json.JSONDecodeError, ValueError):
            provider_usage_limits = None
    overrides = _decode_session_overrides(row.session_overrides)
    return Conversation(
        id=row.id,
        created_at=row.created_at,
        updated_at=row.updated_at,
        title=row.title or None,  # empty string → None at entity layer
        # kind is derived from parent-nullness, not the stored metadata column:
        # a conversation is a sub-agent iff it has a parent. This is the single
        # source of truth (every writer couples them) and stays correct even for
        # an orphaned row whose metadata write crashed (``meta is None``).
        kind="sub_agent" if row.parent_conversation_id is not None else "default",
        parent_conversation_id=row.parent_conversation_id,
        root_conversation_id=row.root_conversation_id,
        agent_id=row.agent_id,
        runner_id=meta.runner_id if meta else None,
        host_id=meta.host_id if meta else None,
        labels=labels if labels is not None else {},
        session_state=session_state,
        session_usage=session_usage,
        provider_usage_limits=provider_usage_limits,
        session_todos=session_todos,
        reasoning_effort=overrides["reasoning_effort"],
        model_override=overrides["model_override"],
        inference_snapshot=(
            json.loads(meta.inference_snapshot)
            if meta and meta.inference_snapshot is not None
            else None
        ),
        reported_model=overrides["reported_model"],
        cost_control_mode_override=overrides["cost_control_mode_override"],
        subagent_routing_override=overrides["subagent_routing_override"],
        harness_override=overrides["harness_override"],
        # Stored as ``"on"`` / absent; surfaced as a plain bool on the entity.
        share_workspace_files=overrides["share_workspace_files"] == "on",
        sub_agent_name=meta.sub_agent_name if meta else None,
        task_summary=meta.task_summary if meta else None,
        external_session_id=meta.external_session_id if meta else None,
        # NULL → None; a stored JSON array (e.g. ``"[]"`` or
        # ``'["--foo"]'``) decodes back to a list. ``"[]"`` is a
        # non-empty, truthy string, so an explicitly-empty arg list
        # round-trips as ``[]`` and stays distinct from NULL/None.
        terminal_launch_args=(
            json.loads(meta.terminal_launch_args)
            if meta and meta.terminal_launch_args is not None
            else None
        ),
        workspace=meta.workspace if meta else None,
        git_branch=meta.git_branch if meta else None,
        worktree=meta.worktree if meta else None,
        archived=row.archived,
        archived_at=row.archived_at,
        archive_revision=row.archive_revision,
        archive_close_requested_revision=row.archive_close_requested_revision,
        archive_close_completed_revision=row.archive_close_completed_revision,
        archive_close_claimed=row.archive_close_claim_token is not None,
        archive_close_last_error=row.archive_close_last_error,
        cancel_generation=row.cancel_generation,
        cancel_fenced_generation=row.cancel_fenced_generation,
        live_status=(
            decode_session_live_status(meta.live_status)
            if meta and meta.live_status is not None
            else None
        ),
        pending_elicitation_count=meta.pending_elicitation_count if meta else None,
        runner_last_seen=meta.runner_last_seen if meta else None,
        next_position=row.next_position,
        background_work_running=meta.background_work_running if meta else None,
        task_board_liveness=(
            Liveness(
                cast(StoredState, meta.liveness_state),
                meta.idle_since,
                meta.next_wake_at,
                meta.child_idle_until,
                meta.child_next_wake_at,
            )
            if meta is not None and meta.liveness_state is not None
            else None
        ),
        task_board_shell_count=(meta.liveness_shell_count or 0) if meta else 0,
        blocked_on=meta.blocked_on if meta else None,
        project_id=meta.project_id if meta else None,
        side_chat_parent_id=meta.side_chat_parent_id if meta else None,
        family_id=meta.family_id if meta else None,
    )


def _to_session_succession(row: SqlSessionSuccession) -> SessionSuccession:
    """Convert a succession receipt row with its JSON payloads decoded."""
    return SessionSuccession(
        id=row.id,
        old_id=row.old_id,
        new_id=row.new_id,
        phase=row.phase,
        direct_ids=json.loads(row.direct_ids),
        moved_ids=json.loads(row.moved_ids),
        opening=json.loads(row.opening) if row.opening is not None else None,
        opening_item_id=row.opening_item_id,
        dropped=json.loads(row.dropped) if row.dropped is not None else None,
        questions=json.loads(row.questions) if row.questions is not None else None,
        deferred_runners=json.loads(row.deferred_runners) if row.deferred_runners else None,
        error=row.error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_detached_card(row: SqlDetachedCard) -> DetachedCard:
    """Convert a detached card row with its JSON payloads decoded."""
    return DetachedCard(
        elicitation_id=row.elicitation_id,
        session_id=row.session_id,
        kind=row.kind,
        state=row.state,
        mirror=row.mirror,
        params=json.loads(row.params),
        payload=json.loads(row.payload),
        grant_key=json.loads(row.grant_key) if row.grant_key is not None else None,
        verdict=json.loads(row.verdict) if row.verdict is not None else None,
        delivery_text=row.delivery_text,
        created_at=row.created_at,
        expires_at=row.expires_at,
    )


def _to_subtree_cancel_target(row: SqlSubtreeCancelTarget) -> SubtreeCancelTarget:
    """Convert one persisted subtree-cancel target row into its frozen entity."""
    return SubtreeCancelTarget(
        root_id=row.root_id,
        root_generation=row.root_generation,
        target_id=row.target_id,
        parent_id=row.parent_id,
        depth=row.depth,
        target_generation=row.target_generation,
        state=cast(SubtreeCancelTargetState, row.state),
        attempts=row.attempts,
        next_attempt_at=row.next_attempt_at,
        last_status=row.last_status,
        last_detail=row.last_detail,
        owner_id=row.owner_id,
        updated_at=row.updated_at,
    )


def _to_subtree_cancel_op(
    row: SqlSubtreeCancelOp,
    targets: Sequence[SqlSubtreeCancelTarget],
) -> SubtreeCancelOp:
    """Convert one persisted subtree-cancel operation row and its targets."""
    return SubtreeCancelOp(
        root_id=row.root_id,
        root_generation=row.root_generation,
        state=cast(SubtreeCancelOpState, row.state),
        requested_by=row.requested_by,
        claim_token=row.claim_token,
        claimed_at=row.claimed_at,
        created_at=row.created_at,
        settled_at=row.settled_at,
        targets=tuple(_to_subtree_cancel_target(target) for target in targets),
    )


def _new_session_conversation_row(
    conversation_id: str,
    now: int,
    title: str | None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    agent_id: str | None = None,
    session_overrides: str | None = None,
) -> SqlConversation:
    """
    Build the AP conversation row for atomic session creation.

    The agent binding (``agent_id``) and the per-session override blob
    (``session_overrides``) live on this row; Omnigent operational fields
    (runner_id, host_id, workspace, terminal_launch_args, kind, etc.)
    live on the paired metadata row.

    :param conversation_id: New conversation id, e.g.
        ``"conv_abc123"``.
    :param now: Unix epoch seconds used for created/updated fields.
    :param title: Optional session title.
    :param parent_conversation_id: Optional parent conversation id,
        e.g. ``"conv_parent1"``. ``None`` creates a top-level row.
    :param root_conversation_id: Root of the spawn tree. Required
        when ``parent_conversation_id`` is set; ``None`` for
        top-level rows where the root mirrors the primary key.
    :param agent_id: Optional agent binding. ``None`` leaves it NULL.
    :param session_overrides: Optional pre-encoded per-session override
        JSON blob (see :func:`_encode_session_overrides`). ``None`` leaves
        it NULL.
    :returns: Unsaved :class:`SqlConversation` row.
    """
    # Sub-agent children must have a unique title per parent.
    # Fall back to the conversation id to guarantee uniqueness.
    if parent_conversation_id and not title:
        title = f"untitled:{conversation_id}"
    return SqlConversation(
        id=conversation_id,
        created_at=now,
        updated_at=now,
        title=title or "",  # None → '' for top-level conversations
        parent_conversation_id=parent_conversation_id,
        # Top-level row: ``root_conversation_id`` mirrors the
        # primary key so tree-scoped lookups treat it as its own
        # root. Child rows inherit their parent's root.
        root_conversation_id=root_conversation_id or conversation_id,
        agent_id=agent_id,
        session_overrides=session_overrides,
    )


def _validate_inference_snapshot(value: str | None) -> None:
    """Reject snapshots that cannot fit a MySQL BLOB before writing either database."""
    stored = compress_text(value)
    if stored is not None and len(stored) > 65_535:
        raise OmnigentError(
            "Inference snapshot exceeds the 65,535-byte compressed storage limit. "
            "Reduce the configured model catalog or allowlist.",
            code=ErrorCode.INVALID_INPUT,
        )


def _new_session_metadata_row(
    conversation_id: str,
    parent_conversation_id: str | None = None,
    runner_id: str | None = None,
    workspace: str | None = None,
    worktree: str | None = None,
    git_branch: str | None = None,
    terminal_launch_args: list[str] | None = None,
    project_id: str | None = None,
    host_id: str | None = None,
    inference_snapshot: str | None = None,
) -> SqlConversationMetadata:
    """
    Build the Omnigent metadata row paired with a new session conversation.

    :param conversation_id: New conversation id, e.g. ``"conv_abc123"``.
    :param parent_conversation_id: When set, the row is created as a
        sub-agent child (``kind="sub_agent"``); ``None`` → ``"default"``.
    :param runner_id: Optional runner binding inherited from the
        parent session. ``None`` leaves the column NULL.
    :param workspace: Optional starting cwd. ``None`` leaves it NULL.
    :param worktree: Optional working tree when it differs from
        ``workspace``. ``None`` leaves it NULL.
    :param terminal_launch_args: Optional pass-through CLI args for a
        native terminal wrapper. ``None`` leaves it NULL; a list
        (including ``[]``) is JSON-encoded.
    :param host_id: Optional external host the session binds to. Callers
        must supply ``workspace`` alongside it (the
        ``workspace_required_for_host`` check constraint enforces the
        pairing). ``None`` leaves the column NULL.
    :param inference_snapshot: Pre-encoded JSON configuration saved for this session.
    :returns: Unsaved :class:`SqlConversationMetadata` row.
    """
    return SqlConversationMetadata(
        id=conversation_id,
        kind=encode_conversation_kind("sub_agent" if parent_conversation_id else "default"),
        runner_id=runner_id,
        project_id=project_id,
        host_id=host_id,
        inference_snapshot=inference_snapshot,
        workspace=workspace,
        worktree=worktree,
        git_branch=git_branch,
        terminal_launch_args=(
            json.dumps(terminal_launch_args) if terminal_launch_args is not None else None
        ),
    )


def _new_session_agent_row(
    *,
    agent_id: str,
    agent_name: str,
    agent_bundle_location: str,
    agent_description: str | None,
    now: int,
    created_by: str | None = None,
) -> SqlAgent:
    """
    Build the session-scoped agent row for atomic creation.

    :param agent_id: New agent id, e.g. ``"ag_abc123"``.
    :param agent_name: Agent name loaded from the uploaded spec.
    :param agent_bundle_location: Artifact-store key for the bundle.
    :param agent_description: Optional description from the spec.
    :param now: Unix epoch seconds used for the created field.
    :param created_by: Identity of the creating user, recorded so
        agent-code mutation can be restricted to the owner. ``None`` in
        single-user mode.
    :returns: Unsaved :class:`SqlAgent` row.
    """
    return SqlAgent(
        id=agent_id,
        created_at=now,
        name=agent_name,
        bundle_location=agent_bundle_location,
        version=1,
        kind=encode_agent_kind("user"),
        description=agent_description,
        created_by=created_by,
    )


def _created_session_from_rows(
    conversation_row: SqlConversation,
    meta_row: SqlConversationMetadata | None,
    agent_row: SqlAgent,
    labels: dict[str, str] | None,
) -> CreatedSession:
    """
    Convert committed session creation rows to store entities.

    :param conversation_row: Inserted conversation row (carries the agent
        binding + per-session override blob).
    :param meta_row: Inserted metadata row, or ``None`` when not yet
        persisted (entity defaults apply).
    :param agent_row: Inserted session-scoped agent row.
    :param labels: Labels written during creation, or ``None``.
    :returns: :class:`CreatedSession` with entity objects.
    """
    return CreatedSession(
        conversation=_to_conversation(
            conversation_row,
            meta_row,
            labels if labels is not None else {},
        ),
        agent=sql_agent_to_entity(agent_row, session_id=conversation_row.id),
    )


def _prepare_label_updates(updates: dict[str, str]) -> dict[str, str]:
    """Return the exact label values accepted by the persistence schema."""
    reject_profile_labels(updates)
    if any(key.startswith(FAMILY_PIN_LABEL_PREFIX) for key in updates):
        raise OmnigentError("Session family labels are server-owned", code=ErrorCode.INVALID_INPUT)
    reject_recovery_labels(updates)
    # Clamp by characters, matching PostgreSQL ``VARCHAR(n)`` semantics.
    return {key: value[:LABEL_VALUE_MAX_LEN] for key, value in updates.items()}


def _upsert_labels(
    session: Session,
    conversation_id: str,
    updates: dict[str, str],
    updated_at: int,
) -> None:
    """
    Atomically UPSERT multiple labels on one conversation.

    Dialect-aware: SQLite and PostgreSQL-family databases support
    ``INSERT ... ON CONFLICT ... DO UPDATE``, so we use
    their dedicated INSERT builders. Other dialects fall
    back to a SELECT-then-INSERT/UPDATE path, which is
    race-safe inside one transaction under SERIALIZABLE or
    (for SQLite) its default single-writer semantics.

    :param session: Active SQLAlchemy session (the atomic
        unit of work).
    :param conversation_id: Owning conversation ID.
    :param updates: Non-empty dict of label key → value.
    :param updated_at: Timestamp to write on every row
        touched by this call.
    """
    # Defense-in-depth: clamp every value to the column width so no label
    # writer can overflow ``String(256)`` and raise ``DataError`` on
    # PostgreSQL. Creation paths prepare once before both persistence and
    # response construction; all other writers normalize at this boundary.
    _upsert_prepared_labels(
        session,
        conversation_id,
        _prepare_label_updates(updates),
        updated_at,
    )


def _reject_artifact_key_collision(requested_key: str, stored_key: str) -> None:
    # MySQL's utf8mb4_0900_ai_ci collation matches case, accent and U+FEFF
    # variants as equal, so a variant key can select the canonical row and
    # overwrite the session's signing secret.
    if stored_key == requested_key:
        return
    if stored_key == ARTIFACT_LINK_KEY_LABEL or requested_key == ARTIFACT_LINK_KEY_LABEL:
        raise ValueError(f"label key {requested_key!r} collides with stored key {stored_key!r}")


def _upsert_prepared_labels(
    session: Session,
    conversation_id: str,
    updates: dict[str, str],
    updated_at: int,
) -> None:
    """UPSERT label values already normalized for the persistence schema."""
    if not updates:
        return
    dialect = session.bind.dialect.name if session.bind is not None else ""
    rows = [
        {
            "conversation_id": conversation_id,
            "key": key,
            "value": value,
            "updated_at": updated_at,
        }
        for key, value in updates.items()
    ]
    if dialect == "sqlite" or is_postgresql_family(dialect):
        _dialect_upsert_labels(session, dialect, rows)
        return
    # Generic dialect fallback — SELECT-then-INSERT/UPDATE in
    # one transaction. Safe for the v1 "one active workflow
    # per conversation" invariant (POLICIES.md §10); the
    # SQLite / Postgres dialect-specific paths above give
    # true atomic UPSERT for the supported production dbs.
    for row in rows:
        existing = session.get(
            SqlConversationLabel,
            (current_workspace_id(), row["conversation_id"], row["key"]),
            with_for_update=True,
        )
        if existing is None:
            session.add(SqlConversationLabel(**row))
        else:
            _reject_artifact_key_collision(row["key"], existing.key)
            # mypy sees existing.{value,updated_at} as the
            # Mapped[...] descriptor types; at runtime these
            # are plain attributes that accept the target
            # Python type directly. SQLAlchemy's ORM handles
            # the coercion.
            existing.value = row["value"]  # type: ignore[assignment]
            existing.updated_at = row["updated_at"]  # type: ignore[assignment]


def _dialect_upsert_labels(
    session: Session,
    dialect: str,
    rows: list[dict[str, Any]],
) -> None:
    """
    Dialect-specific UPSERT path for SQLite / PostgreSQL-family databases.

    Extracted from ``_upsert_labels`` so the two branches
    (which use different ``insert`` builders producing
    incompatible type variances at the mypy level) each live
    in their own narrow scope. The outer function selects the
    branch; this one executes it.

    :param session: Active SQLAlchemy session.
    :param dialect: ``"sqlite"``, ``"postgresql"``, or ``"cockroachdb"`` (the
        outer function gates all other dialects onto the
        generic fallback path).
    :param rows: Pre-built row dicts to upsert.
    """
    # Typed as Any to sidestep the mypy variance issue between
    # the two dialect-specific ``Insert`` classes; the runtime
    # shape of both classes is identical for our use.
    stmt: Any
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        stmt = sqlite_insert(SqlConversationLabel).values(rows)
    else:
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = pg_insert(SqlConversationLabel).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["workspace_id", "conversation_id", "key"],
        set_={
            "value": stmt.excluded.value,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    session.execute(stmt)


def _fetch_labels(
    session: Session,
    conversation_id: str,
    *,
    keys: tuple[str, ...] | None = None,
) -> dict[str, str]:
    """
    Load guardrails labels for a conversation, optionally restricted to exact keys.

    Returns an empty dict when no labels have been written
    yet — a conversation that was created before its spec
    declared guardrails, or before any policy wrote a label.

    :param session: The active SQLAlchemy session.
    :param conversation_id: Unique conversation identifier,
        e.g. ``"conv_abc123"``.
    :returns: Mapping from label key to value (string-typed).
        Empty dict when no rows match.
    """
    with query_name_scope("omnigent.conversation_store.select_conversation_labels"):
        statement = select(SqlConversationLabel.key, SqlConversationLabel.value).where(
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id == conversation_id,
        )
        if keys is not None:
            statement = statement.where(SqlConversationLabel.key.in_(keys))
        rows = session.execute(statement).tuples().all()
    return {key: value for key, value in rows if not key.startswith(RECOVERY_LABEL_PREFIX)}


def _delete_wait_labels(session: Session, conversation_id: str) -> None:
    """Drop every durable wait label from one conversation in this transaction."""
    session.execute(
        delete(SqlConversationLabel).where(
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id == conversation_id,
            SqlConversationLabel.key.startswith(WAIT_LABEL_PREFIX, autoescape=True),
        )
    )


def _transfer_checkin_labels(
    session: Session, old_id: str, new_id: str, stamp: int
) -> list[dict[str, Any]]:
    """Move durable check-in state while preserving the successor's overrides."""
    source = {
        key: value
        for key, value in _fetch_labels(session, old_id).items()
        if key.startswith(CHECKIN_LABEL_PREFIX) and key != LAST_KEY
    }
    target = {
        key: value
        for key, value in _fetch_labels(session, new_id).items()
        if key.startswith(CHECKIN_LABEL_PREFIX)
    }
    has_instructions = any(key.startswith(INSTRUCTIONS_PREFIX) for key in target)
    reserved_keys = source.keys() | target.keys()
    updates: dict[str, str] = {}
    for key, value in source.items():
        if key == FOLLOWUP_NEXT_KEY or (has_instructions and key.startswith(INSTRUCTIONS_PREFIX)):
            continue
        # Wait specs are executable and bound to the old session's process,
        # so they die with it instead of following the work to the successor.
        if key.startswith(
            (
                WAIT_LABEL_PREFIX,
                f"{CHECKIN_LABEL_PREFIX}dg.",
                f"{CHECKIN_LABEL_PREFIX}trn.",
                f"{CHECKIN_LABEL_PREFIX}trn_pending",
            )
        ):
            continue
        if key.startswith(FOLLOWUP_PREFIX):
            if key in target:
                while (key := f"{FOLLOWUP_PREFIX}{uuid4().hex[:8]}") in reserved_keys:
                    pass
                reserved_keys.add(key)
        elif key in target:
            continue
        updates[key] = value

    due = next_followup_due(target | updates)
    if due is not None:
        updates[FOLLOWUP_NEXT_KEY] = str(due)
    else:
        session.execute(
            delete(SqlConversationLabel).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == new_id,
                SqlConversationLabel.key == FOLLOWUP_NEXT_KEY,
            )
        )
    if updates:
        _upsert_prepared_labels(session, new_id, updates, stamp)
    if source:
        session.execute(
            delete(SqlConversationLabel).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == old_id,
                SqlConversationLabel.key.in_(source),
            )
        )
    return [
        {
            "kind": "follow-up",
            "id": key.removeprefix(FOLLOWUP_PREFIX),
            "name": item.text,
            "due_at": item.due,
            "target": new_id,
            "uncertain": item.uncertain,
        }
        for key, value in updates.items()
        if key.startswith(FOLLOWUP_PREFIX) and (item := decode_followup(value)) is not None
    ]


def _assert_conversation_restore_admits(
    ap_sess: Session, meta_sess: Session, conversation_id: str
) -> None:
    """Lock the project's visibility row through the conversation transition."""
    from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL

    metadata = meta_sess.get(SqlConversationMetadata, (current_workspace_id(), conversation_id))
    if metadata is not None and metadata.project_id is not None:
        assert_project_admits(meta_sess, metadata.project_id)
        return
    name = _fetch_labels(ap_sess, conversation_id).get(PROJECT_LABEL_KEY)
    if not name:
        return
    owner = meta_sess.scalar(
        select(SqlSessionPermission.user_id)
        .where(
            SqlSessionPermission.workspace_id == current_workspace_id(),
            SqlSessionPermission.conversation_id == conversation_id,
            SqlSessionPermission.level >= LEVEL_OWNER,
        )
        .order_by(SqlSessionPermission.level.desc())
        .limit(1)
    )
    assert_project_name_admits(
        meta_sess, name, user_id=None if owner == RESERVED_USER_LOCAL else owner
    )


def _fetch_labels_bulk(
    session: Session,
    conversation_ids: list[str],
    *,
    keys: tuple[str, ...] | None = None,
) -> dict[str, dict[str, str]]:
    """
    Load labels for many conversations in a single query.

    Used by ``list_conversations`` to avoid an N+1 fan-out.
    Empty input returns an empty map without touching the
    database.

    :param session: The active SQLAlchemy session.
    :param conversation_ids: Conversation IDs to fetch labels
        for, e.g. ``["conv_a", "conv_b"]``. Duplicates are
        tolerated but yield the same map entries.
    :param keys: Optional exact label keys to load, e.g.
        ``PROFILE_LABEL_KEYS``. ``None`` loads every label.
    :returns: Mapping ``{conversation_id: {key: value}}``.
        Conversations with no label rows are absent from the
        outer map (callers should default to ``{}``).
    """
    if not conversation_ids:
        return {}
    statement = select(
        SqlConversationLabel.conversation_id,
        SqlConversationLabel.key,
        SqlConversationLabel.value,
    ).where(
        SqlConversationLabel.workspace_id == current_workspace_id(),
        SqlConversationLabel.conversation_id.in_(conversation_ids),
    )
    if keys is not None:
        statement = statement.where(SqlConversationLabel.key.in_(keys))
    rows = session.execute(statement).all()
    out: dict[str, dict[str, str]] = {}
    for conv_id, key, value in rows:
        if not key.startswith(RECOVERY_LABEL_PREFIX):
            out.setdefault(conv_id, {})[key] = value
    return out


def _literal_like_pattern(value: str) -> str:
    """Build a SQL LIKE pattern that treats the user's query as literal text."""
    escaped = value.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _legacy_hidden_message_blocks(dialect_name: str) -> Any:
    """Use the renderer's per-input-block rule for historical prompt messages."""
    data = SqlConversationItem.data
    if _supports_fts5(dialect_name):
        blocks = func.json_each(data, "$.content").table_valued("value")
        block_type = func.json_extract(blocks.c.value, "$.type")
        block_text = func.json_extract(blocks.c.value, "$.text")
    elif dialect_name in {"postgresql", "cockroachdb"}:
        blocks = (
            func.json_array_elements(sql_cast(data, JSON)["content"])
            .table_valued("value")
            .render_derived()
        )
        block_type = func.json_extract_path_text(blocks.c.value, "type")
        block_text = func.json_extract_path_text(blocks.c.value, "text")
    else:
        blocks = func.json_table(
            func.coalesce(func.nullif(data, ""), "{}"),
            literal_column(
                "'$.content[*]' COLUMNS (block_type VARCHAR(32) PATH '$.type', "
                "block_text TEXT PATH '$.text')"
            ),
        ).table_valued("block_type", "block_text")
        block_type = blocks.c.block_type
        block_text = blocks.c.block_text.collate("utf8mb4_bin")
    whitespace = (
        " \t\n\r\v\f\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
        "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
    )
    trimmed = (
        func.regexp_replace(block_text, f"^[{whitespace}]+", "")
        if dialect_name == "mysql"
        else func.ltrim(block_text, whitespace)
    )
    contains = func.strpos if dialect_name in {"postgresql", "cockroachdb"} else func.instr
    prefix = CLAUDE_TASK_NOTIFICATION_MARKERS[0]
    hidden = or_(
        func.substr(block_text, 1, len(CLAUDE_COMPACTION_SUMMARY_PREFIX))
        == CLAUDE_COMPACTION_SUMMARY_PREFIX,
        and_(
            func.substr(trimmed, 1, len(prefix)) == prefix,
            *(contains(block_text, marker) > 0 for marker in CLAUDE_TASK_NOTIFICATION_MARKERS[1:]),
        ),
    )
    return (
        select(1)
        .select_from(blocks)
        .where(block_type == "input_text", hidden)
        .correlate(SqlConversationItem)
        .exists()
    )


def _visible_search_match_predicate(pattern: str, dialect_name: str) -> Any:
    """Exclude legacy hidden messages before applying the result limit."""
    data = SqlConversationItem.data
    text_match = (
        SqlConversationItem.search_text.like(pattern, escape="\\")
        if dialect_name == "mysql"
        else SqlConversationItem.search_text.ilike(pattern, escape="\\")
    )
    return and_(
        text_match,
        or_(
            SqlConversationItem.type != encode_item_type("message"),
            and_(
                data.not_like('%"is_meta": true%'),
                or_(
                    data.not_like('%"role": "user"%'),
                    ~_legacy_hidden_message_blocks(dialect_name),
                ),
            ),
        ),
    )


def _read_session_recovery(session: Session, conversation_id: str) -> SessionRecovery | None:
    rows = (
        session.execute(
            select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key.in_(_RECOVERY_LABEL_KEYS),
            )
        )
        .tuples()
        .all()
    )
    return _parse_session_recovery(rows)


def _parse_session_recovery(rows: Sequence[tuple[str, str]]) -> SessionRecovery | None:
    if not rows:
        return None
    try:
        return SessionRecovery(
            **{key.removeprefix(RECOVERY_LABEL_PREFIX): json.loads(value) for key, value in rows}
        )
    except (TypeError, ValueError):
        # These keys could be user-authored before recovery reserved the prefix.
        return None


def _write_session_recovery(
    session: Session, conversation_id: str, recovery: SessionRecovery | None
) -> None:
    """Caller holds the conversation lock; all fields share its input transaction."""
    if recovery is None:
        session.execute(
            delete(SqlConversationLabel).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key.in_(_RECOVERY_LABEL_KEYS),
            )
        )
        return
    # Each field fits an existing label; never truncate recovery identity or state.
    updates = {
        RECOVERY_LABEL_PREFIX + key: json.dumps(value, ensure_ascii=False)
        for key, value in asdict(recovery).items()
    }
    if any(len(value) > LABEL_VALUE_MAX_LEN for value in updates.values()):
        raise ValueError("Session recovery field exceeds label storage limit")
    _upsert_prepared_labels(session, conversation_id, updates, now_epoch())


def _fetch_search_matches(
    session: Session,
    conversation_ids: list[str],
    query: str,
) -> dict[str, tuple[str, str, int, str, int]]:
    """
    Build a per-conversation preview excerpt of matching chat content.

    For each conversation whose body matched ``query`` (case-insensitive
    substring on ``search_text``), returns a short snippet centered on the
    match so the search UI can show *where* the session matched. The
    earliest matching item per conversation wins.

    Bulk (no N+1) *and* bounded to one row per conversation: a grouped
    subquery finds the min matching ``position`` per conversation, then the
    outer query materializes only those rows. Without the ``MIN(position)``
    join, the plain ``LIKE`` would stream every matching item's full
    ``search_text`` body — potentially thousands per long conversation —
    just to keep the first.

    :param session: The active SQLAlchemy session.
    :param conversation_ids: Conversation IDs to build snippets for,
        e.g. ``["conv_a", "conv_b"]``.
    :param query: The user's search string.
    :returns: Mapping ``{conversation_id: (item_id, response_id,
        created_at, snippet)}``. Conversations whose
        only match was the title (no item body match) are absent — the
        caller leaves their ``search_snippet`` as ``None``.
    """
    if not conversation_ids or not query:
        return {}
    pattern = _literal_like_pattern(query)
    workspace_id = current_workspace_id()
    # workspace_id leads the (workspace_id, conversation_id, position) index.
    # Both the aggregate and the join-back below must include it or Postgres
    # can't use that index and falls back to a full table scan of every item.
    # ILIKE on the raw column rather than ``lower(search_text) LIKE`` for the
    # same reason as the content match in ``list_conversations``: the lower()
    # form matches the pg_trgm index expression, and the planner then scans the
    # whole workspace even though this is already scoped to one page of ids.
    match_pred = and_(
        SqlConversationItem.workspace_id == workspace_id,
        SqlConversationItem.conversation_id.in_(conversation_ids),
        _visible_search_match_predicate(pattern, session.get_bind().dialect.name),
    )
    # Earliest matching position per conversation — a small (conv_id, position)
    # aggregate, no bodies materialized.
    earliest = (
        select(
            SqlConversationItem.conversation_id.label("cid"),
            func.min(SqlConversationItem.position).label("pos"),
            func.count().label("match_count"),
        )
        .where(match_pred)
        .group_by(SqlConversationItem.conversation_id)
        .subquery()
    )
    # Join back to pull exactly one search_text body per conversation. The
    # workspace_id predicate keeps this on the composite index.
    rows = session.execute(
        select(
            SqlConversationItem.conversation_id,
            SqlConversationItem.id,
            SqlConversationItem.response_id,
            SqlConversationItem.created_at,
            SqlConversationItem.search_text,
            earliest.c.match_count,
        ).join(
            earliest,
            and_(
                SqlConversationItem.workspace_id == workspace_id,
                SqlConversationItem.conversation_id == earliest.c.cid,
                SqlConversationItem.position == earliest.c.pos,
            ),
        )
    ).all()
    out: dict[str, tuple[str, str, int, str, int]] = {}
    for conv_id, item_id, response_id, created_at, search_text, match_count in rows:
        if not search_text:
            continue
        snippet = build_search_snippet(search_text, query)
        if snippet is not None:
            out[conv_id] = (item_id, response_id, created_at, snippet, int(match_count))
    return out


def _to_item(row: SqlConversationItem, data_json: str) -> ConversationItem:
    """
    Convert a :class:`SqlConversationItem` ORM row to a
    :class:`ConversationItem` entity.

    Parses *data_json* into the appropriate typed data model.

    :param row: The SQLAlchemy ORM row to convert.
    :param data_json: The row's already-decoded ``data`` JSON. Callers decode a
        page of rows up front via
        :meth:`SqlAlchemyConversationStore._decode_item_data_batch` (identity by
        default), so this builds the entity from plaintext and never reads
        ``row.data`` directly — letting a subclass decode a whole page in one
        pass (e.g. a single batched decrypt) rather than once per row.
    :returns: A :class:`ConversationItem` Pydantic model.
    """
    item_type = decode_item_type(row.type)
    return ConversationItem(
        id=row.id,
        type=item_type,
        status=decode_item_status(row.status),
        response_id=row.response_id,
        created_at=row.created_at,
        data=parse_item_data(item_type, json.loads(data_json)),
        created_by=row.created_by,
    )


def _remap_item_file_references(
    item_data: dict[str, Any],
    file_id_map: Mapping[str, str],
    fork_conversation_id: str,
) -> bool:
    """
    Rewrite a copied item's file references to the fork's own file copies.

    Handles the two payload shapes that reference session-scoped files:
    message content blocks carrying a raw ``file_id`` (pre-resolution
    attachments) and file ``resource_event`` payloads (``resource_id``
    plus the embedded resource object).

    :param item_data: Decoded item ``data`` JSON, mutated in place.
    :param file_id_map: Source file id → fork-owned file id.
    :param fork_conversation_id: The fork's conversation id, stamped into
        a remapped resource object's ``session_id``.
    :returns: Whether anything was rewritten.
    """
    changed = False
    content = item_data.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_file_id = block.get("file_id")
            if isinstance(block_file_id, str) and block_file_id in file_id_map:
                block["file_id"] = file_id_map[block_file_id]
                changed = True
    if item_data.get("resource_type") == "file":
        resource_id = item_data.get("resource_id")
        if isinstance(resource_id, str) and resource_id in file_id_map:
            item_data["resource_id"] = file_id_map[resource_id]
            resource = item_data.get("resource")
            if isinstance(resource, dict):
                resource["id"] = file_id_map[resource_id]
                resource["session_id"] = fork_conversation_id
            changed = True
    return changed


def _ranked_latest_message_items(conversation_ids: list[str]) -> Subquery:
    """
    Build a ranked latest-message subquery for multiple conversations.

    Selects only the columns :func:`_to_item` needs (plus ``conversation_id``
    and ``position`` for grouping/ordering) and a per-conversation ``row_num``
    so the caller can filter to the top-N rows without a join back to the base
    table. Avoiding the join is critical: the primary key is
    ``(workspace_id, conversation_id, id)``, so a join on ``id`` alone forces a
    full table scan. The heavy ``search_text`` column is deliberately omitted —
    the message-preview caller never reads it, and it roughly doubles the bytes
    pulled per row on a chatty conversation.

    :param conversation_ids: Conversation ids to fetch messages for,
        e.g. ``["conv_child1", "conv_child2"]``.
    :returns: SQLAlchemy subquery with the projected item columns plus
        per-conversation ``row_num``, newest message first.
    """
    return (
        select(
            SqlConversationItem.conversation_id,
            SqlConversationItem.id,
            SqlConversationItem.response_id,
            SqlConversationItem.created_at,
            SqlConversationItem.status,
            SqlConversationItem.position,
            SqlConversationItem.type,
            SqlConversationItem.data,
            SqlConversationItem.created_by,
            func.row_number()
            .over(
                partition_by=SqlConversationItem.conversation_id,
                order_by=desc(SqlConversationItem.position),
            )
            .label("row_num"),
        )
        .where(
            SqlConversationItem.workspace_id == current_workspace_id(),
            SqlConversationItem.conversation_id.in_(conversation_ids),
            SqlConversationItem.type == encode_item_type("message"),
        )
        .subquery()
    )


class SqlAlchemyConversationStore(ConversationStore):
    """
    SQLAlchemy-backed implementation of :class:`ConversationStore`.

    Persists conversations and their items in a relational database
    via SQLAlchemy ORM. Also manages a full-text search (FTS) table
    for item content.
    """

    def __init__(
        self, storage_location: str, conversation_storage_location: str | None = None
    ) -> None:
        """
        Initialize the SQLAlchemy conversation store.

        Creates or reuses a SQLAlchemy engine and session factory,
        and ensures the FTS virtual table exists.

        :param storage_location: SQLAlchemy database URI for the Omnigent DB,
            e.g. ``"sqlite:///omnigent.db"`` or
            ``"postgresql://<user>:<password>@host/db"``.
        :param conversation_storage_location: SQLAlchemy database URI for the Agent
            Platform DB (conversations, items, labels). Defaults to
            ``storage_location`` when ``None`` (single-DB mode).
        """
        super().__init__(storage_location, conversation_storage_location)
        self._task_board_archive_hook: (
            Callable[[Session, list[SqlConversation], int | None], int] | None
        ) = None
        self._post_archive_hook: Callable[[list[str]], None] | None = None
        self._host_binding_store = HostStore(storage_location)
        # Omnigent DB: agents, hosts, policies, files, user_daily_costs,
        # session_permissions, comments, omnigent_conversation_metadata,
        # session_journal_entries, session_journal_heads.
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.conversation_store",
        )
        # Immediate session: used for read-modify-write operations that must be
        # atomic. On SQLite, ``BEGIN IMMEDIATE`` acquires the write lock before
        # the first read, preventing ``SQLITE_BUSY_SNAPSHOT`` under concurrent
        # writers. On other dialects ``immediate=True`` is a no-op — those paths
        # use ``SELECT … FOR UPDATE`` via ``_supports_for_update`` instead.
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.conversation_store",
            immediate=True,
        )

        # Agent Platform DB: conversations, conversation_items, conversation_labels.
        # Defaults to the Omnigent DB when not separately configured. Always creates
        # a separate session factory so AP and Omnigent writes run in independent
        # transactions, even when both point at the same underlying engine.
        conv_uri = conversation_storage_location or storage_location
        self._conv_engine = (
            self._engine
            if conv_uri == storage_location
            else get_or_create_conversation_engine(conv_uri)
        )
        self._conv_session = make_named_managed_session_maker(
            self._conv_engine,
            query_name_prefix="omnigent.conversation_store",
        )
        self._conv_session_immediate = make_named_managed_session_maker(
            self._conv_engine,
            query_name_prefix="omnigent.conversation_store",
            immediate=True,
        )

        # Dialect-appropriate row-locking flags. Each flag is derived from its
        # own engine so a mixed-dialect split-DB (e.g. Postgres AP + SQLite
        # Omnigent) gets the correct lock strategy for each table group.
        self._supports_for_update = self._conv_engine.dialect.name != "sqlite"
        self._meta_supports_for_update = self._engine.dialect.name != "sqlite"
        # SQLite rowid is monotonically increasing absent deletions; it serves
        # as an insertion-ordered tiebreaker for timestamp ties. Note: without
        # the AUTOINCREMENT keyword, SQLite may reuse a rowid if the max-rowid
        # row is deleted — acceptable here since deletions won't cause
        # same-timestamp collisions in practice. Other dialects fall back to
        # the string id column (non-deterministic for ties; proper fix: add a
        # BIGSERIAL seq col).
        self._tiebreaker_col: ColumnElement[Any] = (
            literal_column("conversations.rowid")
            if self._conv_engine.dialect.name == "sqlite"
            else cast(ColumnElement[Any], SqlConversation.id)
        )
        ensure_fts_table(self._conv_engine)
        from omnigent.stores.conversation_store.search_index import SessionSearchStore

        self.search_index = SessionSearchStore(self)

    @contextmanager
    def _host_admission_lease(self, host_id: str | None) -> Any:
        if host_id is None:
            yield
            return
        token = self._host_binding_store.acquire_worktree_admission(host_id)
        try:
            yield
        finally:
            if token is not None:
                self._host_binding_store.release_cli_retention(host_id, token)

    def _archive_cascade_bindings(self, conversation_id: str | None) -> dict[str, str | None]:
        from omnigent.stores.conversation_store import archive_cascade_members

        if conversation_id is None:
            return {}
        root = self.get_conversation(conversation_id)
        if root is None:
            return {}
        return {
            child_id: child.host_id
            for child_id, revision in archive_cascade_members(root).items()
            if (child := self.get_conversation(child_id)) is not None
            and child.archived
            and child.archive_revision == revision
        }

    def _worktree_admission_fenced(self, host_id: str, path: str) -> bool:
        fingerprints = worktree_admission_ancestor_fingerprints(host_id, path)
        with self._conv_session("check_worktree_admission_fence") as session:
            return (
                session.execute(
                    select(SqlConversationLabel.conversation_id)
                    .where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        or_(
                            SqlConversationLabel.key == ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY,
                            SqlConversationLabel.key.startswith(
                                ARCHIVE_WORKTREE_ADMISSION_FENCE_ALIAS_PREFIX, autoescape=True
                            ),
                        ),
                        SqlConversationLabel.value.in_(fingerprints),
                    )
                    .limit(1)
                ).first()
                is not None
            )

    def clear_verified_worktree_admission_fence(self, host_id: str, root: str) -> None:
        """Clear a removal marker only after the host verifies a linked tree anew."""
        fingerprint = worktree_admission_fingerprint(host_id, root)

        def write(session: Session) -> None:
            fence_keys = or_(
                SqlConversationLabel.key == ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY,
                SqlConversationLabel.key.startswith(
                    ARCHIVE_WORKTREE_ADMISSION_FENCE_ALIAS_PREFIX, autoescape=True
                ),
            )
            owners = list(
                session.execute(
                    select(SqlConversationLabel.conversation_id).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        fence_keys,
                        SqlConversationLabel.value == fingerprint,
                    )
                ).scalars()
            )
            session.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    fence_keys,
                    SqlConversationLabel.conversation_id.in_(owners),
                )
            )

        run_write_transaction(
            self._conv_session_immediate, "clear_verified_worktree_admission_fence", write
        )

    def _get_meta(self, conversation_id: str) -> SqlConversationMetadata | None:
        """
        Fetch the metadata row for a conversation from the Omnigent DB.

        Always goes through the Omnigent-DB session maker: in split-DB mode
        ``omnigent_conversation_metadata`` lives on a different engine than the
        caller's AP session, so the caller's session cannot serve it. A caller
        inside :func:`shared_read_scope` pays no second pool checkout for it
        when both logical databases share one engine.
        """
        with self._session("select_conversation_metadata_by_id") as meta_sess:
            return meta_sess.get(
                SqlConversationMetadata, (current_workspace_id(), conversation_id)
            )

    def _lock_conversation(self, session: Session, conversation_id: str) -> None:
        """
        Acquire a row-level lock on the conversation to serialize
        position writes.

        On PostgreSQL, issues ``SELECT ... FOR UPDATE`` on the
        conversation row.

        On SQLite, issues a no-op ``UPDATE`` on the conversation
        row to escalate the transaction to ``RESERVED``. SQLite
        starts transactions as ``DEFERRED`` (read-only) by
        default — concurrent ``append()`` calls would otherwise
        both read the same ``next_position`` counter (or, for a
        pre-counter conversation, the same ``max(position)``) without
        holding any write lock, both allocate the same position, and
        both try to INSERT it → UNIQUE
        constraint failure on
        ``ix_conversation_items_conversation_id_position``.
        Reproduced 2026-04-30 in the user's 20-shell scenario:
        the agent loop's incremental tool-call persist raced the
        steering inbox's auto-injection of idle-notification user
        messages, both grabbed positions 34 + 35, the loser
        crashed with ``IntegrityError``. Issuing an UPDATE here
        escalates this transaction to ``RESERVED`` immediately,
        so a second concurrent transaction blocks on
        ``busy_timeout`` (20s, set in :func:`make_managed_session_maker`)
        rather than racing the read, and re-reads the up-to-date
        ``next_position`` counter (or, for a pre-counter conversation,
        ``max(position)``) once the holder commits.

        :param session: The active SQLAlchemy session.
        :param conversation_id: The conversation to lock,
            e.g. ``"conv_abc123"``.
        """
        if self._supports_for_update:
            stmt = (
                select(SqlConversation.id)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == conversation_id,
                )
                .with_for_update()
            )
            session.execute(stmt)
        else:
            # SQLite: any UPDATE escalates the transaction to
            # RESERVED. Setting ``updated_at`` to itself is the
            # cheapest no-op write that achieves this — SQLite
            # actually executes it (no statement-level
            # short-circuit on equal values), which is what we
            # want here.
            session.execute(
                text(
                    "UPDATE conversations SET updated_at = updated_at "
                    "WHERE workspace_id = :workspace_id AND id = :id"
                ),
                # Raw SQL bypasses the Uuid16 decorator; bind the 16-byte form.
                {"workspace_id": current_workspace_id(), "id": uuid_to_bytes(conversation_id)},
            )

    def create_session_successor(
        self,
        source: Conversation,
        *,
        initial_labels: dict[str, str],
        terminal_launch_args: list[str] | None,
    ) -> Conversation:
        """Create a successor once, then finish any interrupted metadata phase."""
        from omnigent.server.permission_tiers import (
            PERMISSION_CAPABILITY_LABEL_KEY,
            PERMISSION_RUNTIME_ID_LABEL_KEY,
            PERMISSION_STATE_LABEL_KEY,
            TIER_HARNESSES,
            tier_label_key,
        )

        prepared_labels = _prepare_label_updates(initial_labels)
        now = now_epoch()

        def insert_conversation(session: Session) -> str:
            self._lock_conversation(session, source.id)
            current = session.get(
                SqlConversation, (current_workspace_id(), source.id), populate_existing=True
            )
            if current is None:
                raise SuccessionRefusedError("not_found", "Source session no longer exists")
            source_labels = _fetch_labels(session, source.id)
            if current.parent_conversation_id is not None:
                raise SuccessionRefusedError("not_top_level", "Child sessions cannot rotate")
            if current.agent_id != source.agent_id or current.agent_id is None:
                raise SuccessionRefusedError("source_changed", "Source agent binding changed")
            if (
                ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY in source_labels
                and ARCHIVE_REMOVED_WORKTREE_LABEL_KEY not in source_labels
            ):
                raise SuccessionRefusedError(
                    "source_changed", "Source worktree removal is pending"
                )
            permission_keys = (
                PERMISSION_STATE_LABEL_KEY,
                PERMISSION_CAPABILITY_LABEL_KEY,
                PERMISSION_RUNTIME_ID_LABEL_KEY,
            )
            permission_harness = source.harness_override or "pi"
            if permission_harness in TIER_HARNESSES:
                permission_keys += (tier_label_key(permission_harness),)
            if any(source_labels.get(key) != source.labels.get(key) for key in permission_keys):
                raise SuccessionRefusedError("source_changed", "Source permission state changed")
            if not current.archived and current.archive_revision != source.archive_revision:
                raise SuccessionRefusedError("source_changed", "Source incarnation changed")
            revision = (
                current.archive_revision - 1 if current.archived else current.archive_revision
            )
            if revision < 0:
                raise SuccessionRefusedError("archived", "Source session is archived")
            successor_id = hashlib.sha256(
                f"session_successor:{source.id}:{revision}".encode()
            ).hexdigest()[:32]
            prepared_raw = source_labels.get(ROTATION_SUCCESSOR_LABEL_KEY)
            if prepared_raw:
                try:
                    prepared = json.loads(prepared_raw)
                    if prepared["revision"] == revision:
                        successor_id = prepared["id"]
                except (ValueError, KeyError, TypeError) as exc:
                    raise SuccessionRefusedError(
                        "source_changed", "Source successor preparation is invalid"
                    ) from exc
            if current.archived and source_labels.get(SUCCEEDED_BY_LABEL_KEY) != successor_id:
                raise SuccessionRefusedError("archived", "Source session is archived")
            successor = session.get(SqlConversation, (current_workspace_id(), successor_id))
            if successor is not None and successor.archived and not current.archived:
                receipt = session.scalar(
                    select(SqlSessionSuccession.id).where(
                        SqlSessionSuccession.workspace_id == current_workspace_id(),
                        SqlSessionSuccession.old_id == source.id,
                        SqlSessionSuccession.new_id == successor_id,
                    )
                )
                if receipt is not None:
                    raise SuccessionRefusedError(
                        "target_archived", "An archived successor already owns the succession"
                    )
                # Keep a retired candidate archived. A new preparation is stable
                # across retries of this source incarnation and failed candidate.
                successor_id = hashlib.sha256(
                    f"session_successor:{source.id}:{revision}:{successor.id}:"
                    f"{successor.archive_revision}".encode()
                ).hexdigest()[:32]
                successor = session.get(SqlConversation, (current_workspace_id(), successor_id))
            if successor is None:
                if current.archived:
                    raise SuccessionRefusedError("archived", "Archived source has no successor")
                successor = _new_session_conversation_row(
                    successor_id,
                    now,
                    current.title,
                    agent_id=current.agent_id,
                    session_overrides=_encode_session_overrides(
                        {
                            key: value
                            for key, value in _decode_session_overrides(
                                current.session_overrides
                            ).items()
                            if key != "reported_model"
                        }
                    ),
                )
                session.add(successor)
                _upsert_prepared_labels(session, successor_id, prepared_labels, now)
            _upsert_prepared_labels(session, successor_id, {SUCCEEDS_LABEL_KEY: source.id}, now)
            _upsert_prepared_labels(
                session,
                source.id,
                {
                    ROTATION_SUCCESSOR_LABEL_KEY: json.dumps(
                        {"id": successor_id, "revision": revision}, separators=(",", ":")
                    )
                },
                now,
            )
            return successor_id

        def insert_metadata(session: Session) -> None:
            if session.get(SqlConversationMetadata, (current_workspace_id(), successor_id)):
                return
            grants = list(
                session.scalars(
                    select(SqlSessionPermission).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.conversation_id == source.id,
                    )
                )
            )
            generations = dict(
                session.execute(
                    select(SqlUser.id, SqlUser.account_generation).where(
                        SqlUser.workspace_id == current_workspace_id(),
                        SqlUser.id.in_([grant.user_id for grant in grants]),
                    )
                )
                .tuples()
                .all()
            )
            require_active_account(
                session,
                None,
                related_accounts={
                    grant.user_id: generations.get(grant.user_id) for grant in grants
                },
            )
            source_stmt = select(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == source.id,
            )
            if self._meta_supports_for_update:
                source_stmt = source_stmt.with_for_update()
            source_meta = session.execute(source_stmt).scalar_one_or_none()
            if (
                source_meta is None
                or source_meta.runner_id != source.runner_id
                or source_meta.host_id != source.host_id
            ):
                raise SuccessionRefusedError("source_changed", "Source runner binding changed")
            target_meta = session.get(
                SqlConversationMetadata, (current_workspace_id(), successor_id)
            )
            if target_meta is None:
                project_id = source_meta.project_id
                if (
                    project_id is not None
                    and session.get(SqlProject, (current_workspace_id(), project_id)) is None
                ):
                    project_id = None
                session.add(
                    _new_session_metadata_row(
                        successor_id,
                        runner_id=source_meta.runner_id,
                        workspace=source_meta.workspace,
                        worktree=source_meta.worktree,
                        git_branch=source_meta.git_branch,
                        terminal_launch_args=terminal_launch_args,
                        project_id=project_id,
                        host_id=source_meta.host_id,
                        inference_snapshot=source_meta.inference_snapshot,
                    )
                )
                for grant in grants:
                    session.add(
                        SqlSessionPermission(
                            user_id=grant.user_id,
                            conversation_id=successor_id,
                            level=grant.level,
                        )
                    )
                session.flush()
                self.search_index.sync_metadata_in_tx(
                    session, current_workspace_id(), successor_id
                )

        with self._host_admission_lease(source.host_id):
            successor_id = run_write_transaction(
                self._conv_session_immediate,
                "create_session_successor_conversation",
                insert_conversation,
            )
            run_write_transaction(
                self._session_immediate, "create_session_successor_metadata", insert_metadata
            )
        result = self.get_conversation(successor_id)
        assert result is not None
        return result

    @_host_binding_admission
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
        Create a new conversation in the database.

        :param kind: Conversation type. ``"default"`` for
            user-initiated, ``"sub_agent"`` for sub-agent
            execution conversations.
        :param title: Optional title. Phase 4 named sub-agents
            store ``"<type>:<name>"`` so the partial unique
            index enforces ``(parent_conversation_id, title)``
            uniqueness within a parent.
        :param parent_conversation_id: Phase 4 — id of the
            owning parent conversation. ``None`` for top-level.
        :param agent_id: Agent to bind at creation time, e.g.
            ``"ag_abc123"``. ``None`` only for legacy rows or
            callers that cannot bind a conversation.
        :param runner_id: Optional runner binding to persist at
            creation time, e.g. ``"runner_abc123"``. Child
            sub-agent conversations inherit the parent's binding
            through this field so runner dispatch remains explicit
            in store state.
        :param sub_agent_name: For sub-agent sessions, the
            sub-agent type name within the parent's spec tree,
            e.g. ``"summarizer"``. ``None`` for top-level.
        :param host_id: Host that should launch the runner for
            this session, e.g. ``"host_a1b2c3d4..."``. ``None``
            for CLI-initiated sessions.
        :param workspace: Absolute path on disk where the runner
            should start, e.g. ``"/Users/corey/universe/src/foo"``.
            Required when ``host_id`` is set (DB check constraint
            ``ck_conversations_workspace_required_for_host``);
            optional for CLI-launched sessions that record their
            starting cwd for display. The caller passes the
            already-canonicalized realpath from
            ``host.stat`` — this method does no expansion. When a git
            worktree was created, this is the worktree directory path.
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
            the column NULL; a list (including ``[]``) is JSON-encoded
            so the runner applies it when it auto-launches the
            terminal.
        :param conversation_id: Optional caller-supplied identifier.
            ``None`` generates a new random id.
        :returns: The newly created :class:`Conversation`.
        :raises NameAlreadyExistsError: If
            ``parent_conversation_id`` is set and a sibling row
            with the same ``title`` already exists.
        :raises IntegrityError: If ``host_id`` is set without
            ``workspace`` (the check constraint catches it).
        :raises ConversationAlreadyExistsError: If a caller-supplied
            ``conversation_id`` is already in use.
        """
        from sqlalchemy.exc import IntegrityError

        from omnigent.stores.conversation_store import (
            ConversationNotFoundError,
            NameAlreadyExistsError,
        )

        now = now_epoch()
        new_id = conversation_id if conversation_id is not None else generate_conversation_id()
        encoded_kind = encode_conversation_kind(kind)
        encoded_terminal_launch_args = (
            json.dumps(terminal_launch_args) if terminal_launch_args is not None else None
        )
        encoded_inference_snapshot = (
            json.dumps(inference_snapshot) if inference_snapshot is not None else None
        )
        # A child with no routing of its own inherits the parent's. The
        # ancestor walk below runs inside the write transaction; this read
        # only needs Omnigent meta, so it stays outside it.
        if inference_snapshot is None and parent_conversation_id is not None:
            parent_meta = self._get_meta(parent_conversation_id)
            encoded_inference_snapshot = parent_meta.inference_snapshot if parent_meta else None
        encoded_overrides = _encode_session_overrides(
            {
                "reasoning_effort": reasoning_effort,
                "model_override": model_override,
                "cost_control_mode_override": cost_control_mode_override,
                "subagent_routing_override": subagent_routing_override,
                "harness_override": harness_override,
            }
        )
        prepared_labels: dict[str, str] = _prepare_label_updates(labels) if labels else {}
        try:
            if parent_conversation_id is not None:
                with self._conv_session("select_parent_conversation") as ap_sess:
                    parent_row = ap_sess.get(
                        SqlConversation,
                        (current_workspace_id(), parent_conversation_id),
                    )
                    if parent_row is None:
                        raise ConversationNotFoundError(
                            f"parent conversation {parent_conversation_id!r} does not exist"
                        )
                    role_labels = _fetch_labels(
                        ap_sess,
                        parent_conversation_id,
                        keys=(PROJECT_IDENTITY_LABEL_KEY, ROLE_APPROVAL_REQUIRED_LABEL_KEY),
                    )
                    if role_labels:
                        prepared_labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
            _validate_inference_snapshot(encoded_inference_snapshot)
            if parent_conversation_id is not None and not title:
                title = f"untitled:{new_id}"

            def insert_conversation(ap_sess: Session) -> tuple[SqlConversation, dict[str, str]]:
                # Full ancestor validation and child INSERT share one write
                # transaction. On SQLite BEGIN IMMEDIATE serializes archive vs
                # child-create; on row-locking databases every ancestor row is
                # locked before the INSERT, matching the row an archive transition
                # mutates whether it targets the top root or a middle subtree.
                root_id = new_id
                if parent_conversation_id is not None:
                    # Same intent as the standalone parent lookup this replaced,
                    # so it keeps that name: resolve the parent (and the rest of
                    # the chain) before the child row lands.
                    with query_name_scope(
                        "omnigent.conversation_store.select_parent_conversation"
                    ):
                        ancestor_id: str | None = parent_conversation_id
                        seen_ancestors: set[str] = set()
                        seen_ancestors_order: list[str] = []
                        ancestor_parents: dict[str, str | None] = {}
                        while ancestor_id is not None and ancestor_id not in seen_ancestors:
                            seen_ancestors.add(ancestor_id)
                            seen_ancestors_order.append(ancestor_id)
                            ancestor = ap_sess.get(
                                SqlConversation,
                                (current_workspace_id(), ancestor_id),
                            )
                            if ancestor is None:
                                raise ConversationNotFoundError(
                                    f"ancestor conversation {ancestor_id!r} does not exist"
                                )
                            ancestor_parents[ancestor_id] = ancestor.parent_conversation_id
                            ancestor_id = ancestor.parent_conversation_id
                        if ancestor_id is not None:
                            raise ConversationArchiveClosingError(
                                "conversation ancestry contains a cycle"
                            )
                        for locked_ancestor_id in reversed(seen_ancestors_order):
                            self._lock_conversation(ap_sess, locked_ancestor_id)
                            # Under MySQL REPEATABLE READ a plain refresh still sees
                            # the ancestry walk's snapshot, even after taking the lock.
                            ancestor = ap_sess.get(
                                SqlConversation,
                                (current_workspace_id(), locked_ancestor_id),
                                populate_existing=True,
                                with_for_update=self._supports_for_update,
                            )
                            if ancestor is None:
                                raise ConversationNotFoundError(
                                    f"ancestor conversation {locked_ancestor_id!r} does not exist"
                                )
                            if (
                                ancestor.parent_conversation_id
                                != ancestor_parents[locked_ancestor_id]
                            ):
                                raise ConversationArchiveClosingError(
                                    "conversation ancestry changed; retry session creation"
                                )
                            if (
                                ancestor.archived
                                and ancestor.archive_close_requested_revision
                                == ancestor.archive_revision
                            ):
                                raise ConversationArchiveClosingError(
                                    f"ancestor conversation {locked_ancestor_id!r} is archived"
                                )
                            if (
                                prepared_labels.get(SCHEDULED_TASK_PLACEMENT_LABEL_KEY)
                                == "under_lead"
                            ):
                                ancestor_labels = _fetch_labels(
                                    ap_sess,
                                    locked_ancestor_id,
                                    keys=(CLOSED_LABEL_KEY, SUCCEEDED_BY_LABEL_KEY),
                                )
                                if successor_id := ancestor_labels.get(SUCCEEDED_BY_LABEL_KEY):
                                    raise SessionSupersededError(successor_id)
                                if (
                                    ancestor.archived
                                    or ancestor.parent_conversation_id is not None
                                    or is_session_closed(ancestor_labels, ancestor.title)
                                ):
                                    raise ConversationArchiveClosingError(
                                        "scheduled run's lead is no longer open"
                                    )
                            if ancestor.cancel_fenced_generation is not None:
                                raise ConversationSubtreeCancelError(
                                    f"ancestor conversation {locked_ancestor_id!r} "
                                    "is being cancelled"
                                )
                        root_id = seen_ancestors_order[-1]
                # Application-level (parent, title) uniqueness — there is no DB
                # unique constraint. Only children are scoped; top-level sessions
                # (NULL parent) may reuse titles freely. The SELECT seeks this
                # parent's children via idx_conversations_parent and filters
                # title as a residual. Best-effort: a concurrent same-name create
                # can still race past this check, yielding a duplicate child
                # rather than an error (the common repeat-send path is served by
                # the runner's find-or-create pre-check, so this fires only on a
                # genuine collision).
                if parent_conversation_id is not None:
                    with query_name_scope(
                        "omnigent.conversation_store.select_duplicate_child_title"
                    ):
                        duplicate = ap_sess.execute(
                            select(SqlConversation.id)
                            .where(
                                SqlConversation.workspace_id == current_workspace_id(),
                                SqlConversation.parent_conversation_id == parent_conversation_id,
                                SqlConversation.title == (title or ""),
                            )
                            .limit(1)
                        ).first()
                    if duplicate is not None:
                        raise NameAlreadyExistsError(
                            f"sub-agent name already exists under parent "
                            f"{parent_conversation_id!r}: title={title!r}"
                        )
                creation_labels = dict(prepared_labels)
                # Workers retain the automated work that launched them even if
                # their parent later returns to an interactive turn. The creator
                # label holds the id callers see, so look its labels up by the stored id.
                creator_id = prepared_labels.get(CREATED_BY_SESSION_LABEL_KEY)
                for source_id in dict.fromkeys(
                    (
                        self._conversation_storage_id(creator_id) if creator_id else None,
                        parent_conversation_id,
                    )
                ):
                    if source_id is None:
                        continue
                    inherited = {}
                    for key in (SCHEDULED_TASK_ORIGIN_LABEL_KEY, SCHEDULED_TASK_RUN_LABEL_KEY):
                        label = ap_sess.get(
                            SqlConversationLabel, (current_workspace_id(), source_id, key)
                        )
                        if label is not None:
                            inherited[key] = label.value
                    if inherited:
                        creation_labels = {**inherited, **creation_labels}
                        break
                row = SqlConversation(
                    id=new_id,
                    created_at=now,
                    updated_at=now,
                    title=title or "",
                    parent_conversation_id=parent_conversation_id,
                    root_conversation_id=root_id,
                    agent_id=agent_id,
                    session_overrides=encoded_overrides,
                )
                ap_sess.add(row)
                if creation_labels:
                    _upsert_prepared_labels(ap_sess, new_id, creation_labels, now)
                return row, creation_labels

            def insert_metadata(meta_sess: Session) -> SqlConversationMetadata:
                resolved_project_id = admitted_project_id(
                    meta_sess, project_id, admission=project_admission
                )
                if PROJECT_LABEL_KEY in prepared_labels:
                    try:
                        assert_project_name_admits(
                            meta_sess,
                            prepared_labels[PROJECT_LABEL_KEY],
                            user_id=project_owner_user_id,
                        )
                    except ProjectArchivedError:
                        if project_admission != "inherit":
                            raise
                        del prepared_labels[PROJECT_LABEL_KEY]
                lock_host_for_binding(meta_sess, host_id)
                previous = (
                    meta_sess.get(SqlConversationMetadata, (current_workspace_id(), new_id))
                    if conversation_id is not None
                    else None
                )
                if previous is not None:
                    # ponytail: keep the binding so replacement can resume after a crash.
                    if previous.host_id != host_id:
                        raise OmnigentError(
                            "Incomplete conversation replacement must reuse its host",
                            code=ErrorCode.CONFLICT,
                        )
                    meta_sess.delete(previous)
                    meta_sess.flush()
                meta = SqlConversationMetadata(
                    id=new_id,
                    kind=encoded_kind,
                    runner_id=runner_id,
                    host_id=host_id,
                    sub_agent_name=sub_agent_name,
                    workspace=workspace,
                    git_branch=git_branch,
                    worktree=worktree,
                    terminal_launch_args=encoded_terminal_launch_args,
                    inference_snapshot=encoded_inference_snapshot,
                    project_id=resolved_project_id,
                    side_chat_parent_id=side_chat_parent_id,
                )
                meta_sess.add(meta)
                return meta

            ap_committed: tuple[SqlConversation, dict[str, str]] | None = None

            def insert_with_project_admission(meta_sess: Session):
                nonlocal ap_committed
                meta = insert_metadata(meta_sess)
                meta_sess.flush()
                if self._conv_engine is self._engine:
                    created = insert_conversation(meta_sess)
                    meta_sess.flush()
                    self.search_index.sync_metadata_in_tx(
                        meta_sess,
                        current_workspace_id(),
                        new_id,
                        fallback_owner_id=project_owner_user_id,
                    )
                else:
                    if ap_committed is None:
                        ap_committed = run_write_transaction(
                            self._conv_session_immediate,
                            "insert_conversation",
                            insert_conversation,
                        )
                    created = ap_committed
                return created, meta

            try:
                (row, creation_labels), meta = run_write_transaction(
                    self._session_immediate,
                    "insert_conversation_project_admission",
                    insert_with_project_admission,
                )
            except OmnigentError:
                if ap_committed is not None:
                    self._discard_unbound_conversation(new_id)
                raise
            return _to_conversation(row, meta, creation_labels)
        except IntegrityError as exc:
            # Translate a caller-supplied-id PK collision into a clean exception
            # type. Per-parent title uniqueness is enforced by the SELECT above,
            # not a DB constraint, so only the id PK violation is handled here;
            # other integrity violations (FK, check constraints) re-raise.
            #
            # Detection prefers the PK constraint name (Postgres/MySQL surface it
            # directly), and falls back on SQLite's failed-column signature:
            #   Postgres → "pk_conversations" (repo naming convention; the stock
            #     "conversations_pkey" is kept as a defensive fallback)
            #   MySQL    → duplicate entry ... for key '...PRIMARY'
            #   SQLite   → "conversations.id" (dotted) in the failed-UNIQUE clause.
            msg = str(exc).lower()
            driver_args = getattr(exc.orig, "args", ())
            driver_code = driver_args[0] if driver_args else None
            is_id_unique_violation = conversation_id is not None and (
                "pk_conversations" in msg
                or "conversations_pkey" in msg
                or (
                    getattr(exc.orig, "sqlstate", None) == "23505"
                    and getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
                    == "omnigent_conversation_metadata_pkey"
                )
                or (
                    "duplicate entry" in msg
                    and (
                        "for key 'primary'" in msg
                        or "for key 'conversations.primary'" in msg
                        or (
                            driver_code == 1062
                            and "for key 'omnigent_conversation_metadata.primary'" in msg
                        )
                    )
                )
                or ("unique" in msg and "conversations.id" in msg)
                or ("unique" in msg and "omnigent_conversation_metadata.id" in msg)
            )
            if is_id_unique_violation:
                raise ConversationAlreadyExistsError(
                    f"conversation id {conversation_id!r} already exists"
                ) from exc
            raise

    def _discard_unbound_conversation(self, conversation_id: str) -> None:
        """Undo an unpublished conversation when metadata admission was rejected."""

        def write(session: Session) -> bool:
            keys = list(
                session.scalars(
                    select(SqlConversationLabel.key)
                    .where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == conversation_id,
                    )
                    .order_by(SqlConversationLabel.key)
                    .limit(_DELETE_LABEL_BATCH_SIZE)
                )
            )
            if keys:
                session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key.in_(keys),
                    )
                )
            else:
                session.execute(
                    delete(SqlConversation).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                    )
                )
            return bool(keys)

        while run_write_transaction(
            self._conv_session_immediate, "discard_unbound_conversation", write
        ):
            pass

    def get_conversation(
        self, conversation_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        """
        Fetch a conversation by its unique ID.

        Issues three queries: the conversation row (which carries the agent
        binding + per-session override blob), the Omnigent-DB metadata row, and
        a label fetch on ``conversation_labels``. They run inside a
        :func:`shared_read_scope` so the whole read costs one pool checkout per
        engine — one in single-DB mode, where the metadata table would otherwise
        force a second checkout (and, with ``pool_pre_ping``, a second network
        round trip) for every session read in the product.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param label_keys: Exact label keys to load; ``None`` loads all labels.
        :returns: The :class:`Conversation` if found, otherwise
            ``None``.
        """
        with shared_read_scope(), self._conv_session("select_conversation_by_id") as session:
            row = session.get(SqlConversation, (current_workspace_id(), conversation_id))
            if row is None:
                return None
            meta = self._get_meta(conversation_id)
            return _to_conversation(
                row, meta, _fetch_labels(session, conversation_id, keys=label_keys)
            )

    def find_conversation_by_external_session_id(
        self,
        external_session_id: str,
    ) -> Conversation | None:
        """Find an existing conversation wrapping one external (harness) session id.

        Matches the ``external_session_id`` column, which both an imported
        transcript and a natively-run session populate, so an import dedupes
        against a prior import and against a native run of the same underlying
        session alike. Returns the earliest-created match when more than one row
        carries the id (the historical duplicate a fixed dedup should collapse).
        """
        with self._session("select_conversation_by_external_session_id") as session:
            ids = list(
                session.execute(
                    select(SqlConversationMetadata.id).where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.external_session_id == external_session_id,
                    )
                ).scalars()
            )
        matches = sorted(
            (c for c in (self.get_conversation(cid) for cid in ids) if c is not None),
            key=lambda c: (c.created_at, c.id),
        )
        return matches[0] if matches else None

    def find_conversations_by_external_session_ids(
        self, session_ids: set[str]
    ) -> list[Conversation]:
        """Resolve distinct exporter session ids without per-point queries."""
        ids: list[str] = []
        values = sorted(session_ids)
        with self._session("find_exported_sessions") as session:
            for offset in range(0, len(values), 500):
                ids.extend(
                    session.execute(
                        select(SqlConversationMetadata.id).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.external_session_id.in_(
                                values[offset : offset + 500]
                            ),
                        )
                    ).scalars()
                )
        return list(self.get_conversations(ids).values())

    def get_runner_ids(self, conversation_ids: list[str]) -> dict[str, str | None]:
        """
        Single ``SELECT id, runner_id WHERE id IN (...)`` — bulk
        variant of :meth:`get_conversation` for the runner-dot path.
        Missing ids are omitted; ids without a bound runner map to
        ``None``.
        """
        if not conversation_ids:
            return {}
        unique_ids = list(set(conversation_ids))
        with self._session("select_runner_ids") as session:
            rows = session.execute(
                select(SqlConversationMetadata.id, SqlConversationMetadata.runner_id).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(unique_ids),
                )
            ).all()
        return {row.id: row.runner_id for row in rows}

    def get_runner_liveness(self, conversation_id: str) -> tuple[str | None, int | None] | None:
        """Read one session's bound runner and heartbeat from the metadata DB only."""
        with self._session("get_runner_liveness") as session:
            row = session.execute(
                select(
                    SqlConversationMetadata.runner_id,
                    SqlConversationMetadata.runner_last_seen,
                ).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
            ).one_or_none()
        return (row.runner_id, row.runner_last_seen) if row is not None else None

    def get_session_connectivity(
        self, conversation_ids: list[str]
    ) -> dict[str, SessionConnectivity]:
        """
        Return connectivity fields for a batch of sessions in one query.

        Two bulk ``SELECT`` s — one over ``conversations`` for the
        runner/host binding, one over ``conversation_labels`` for the
        fork-source connectivity marker — instead of the per-id
        ``get_conversation`` + labels fan-out the sidebar online-dot used
        to drive. See the abstract method for the contract.

        :param conversation_ids: Session/conversation IDs to look up,
            e.g. ``["conv_abc123", "conv_def456"]``.
        :returns: Mapping ``conversation_id -> SessionConnectivity``;
            ids without a conversation row are omitted.
        """
        if not conversation_ids:
            return {}
        unique_ids = list(set(conversation_ids))
        # runner_id and host_id are in the Omnigent DB (metadata).
        with self._session("get_session_connectivity") as session:
            meta_rows = session.execute(
                select(
                    SqlConversationMetadata.id,
                    SqlConversationMetadata.runner_id,
                    SqlConversationMetadata.host_id,
                    SqlConversationMetadata.runner_last_seen,
                ).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(unique_ids),
                )
            ).all()
        # Connectivity markers are in the AP DB. Both signal on presence:
        # the fork-source label forces an unbound clone to pick a workspace;
        # the import-source label marks a transcript with no live executor.
        with self._conv_session("get_session_connectivity") as ap_sess:
            label_rows = ap_sess.execute(
                select(
                    SqlConversationLabel.conversation_id,
                    SqlConversationLabel.key,
                    SqlConversationLabel.value,
                ).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id.in_(unique_ids),
                    SqlConversationLabel.key.in_([FORK_SOURCE_LABEL_KEY, IMPORT_SOURCE_LABEL_KEY]),
                )
            ).all()
        needs_workspace_ids = {
            row.conversation_id for row in label_rows if row.key == FORK_SOURCE_LABEL_KEY
        }
        imported_ids = {
            row.conversation_id for row in label_rows if row.key == IMPORT_SOURCE_LABEL_KEY
        }
        return {
            row.id: SessionConnectivity(
                runner_id=row.runner_id,
                host_id=row.host_id,
                needs_workspace=row.id in needs_workspace_ids,
                imported=row.id in imported_ids,
                runner_last_seen=row.runner_last_seen,
            )
            for row in meta_rows
        }

    def get_session_activity(self, conversation_ids: list[str]) -> dict[str, SessionActivity]:
        """Fetch one page per query, joining metadata only on the same engine."""
        if not conversation_ids:
            return {}
        shared = self._conv_engine is self._engine
        workspace = current_workspace_id()
        metadata = (
            SqlConversationMetadata.live_status,
            SqlConversationMetadata.session_usage,
            SqlConversationMetadata.pending_elicitation_count,
            SqlConversationMetadata.runner_id,
        )
        query = (
            select(
                SqlConversation.id,
                SqlConversation.updated_at,
                SqlConversation.archived,
                SqlConversationLabel.value.label("current_run_id"),
            )
            .select_from(SqlConversation)
            .outerjoin(
                SqlConversationLabel,
                and_(
                    SqlConversationLabel.workspace_id == SqlConversation.workspace_id,
                    SqlConversationLabel.conversation_id == SqlConversation.id,
                    SqlConversationLabel.key == SCHEDULED_TASK_RUN_LABEL_KEY,
                ),
            )
            .where(SqlConversation.workspace_id == workspace)
        )
        if shared:
            query = query.add_columns(*metadata).outerjoin(
                SqlConversationMetadata,
                and_(
                    SqlConversationMetadata.workspace_id == SqlConversation.workspace_id,
                    SqlConversationMetadata.id == SqlConversation.id,
                ),
            )
        # D1 permits 100 parameters, including the workspace and current-run key.
        page_size = 98 if self._conv_engine.dialect.name == "cloudflare_d1" else 200
        with self._conv_session("get_session_activity") as session:
            updated = [
                row
                for ids in batched(dict.fromkeys(conversation_ids), page_size)
                for row in session.execute(query.where(SqlConversation.id.in_(ids)))
            ]
        if not updated:
            return {}
        by_id = {}
        if not shared:
            page_size = 98 if self._engine.dialect.name == "cloudflare_d1" else 200
            with self._session("get_session_activity") as session:
                by_id = {
                    row.id: row
                    for ids in batched((r.id for r in updated), page_size)
                    for row in session.execute(
                        select(SqlConversationMetadata.id, *metadata).where(
                            SqlConversationMetadata.workspace_id == workspace,
                            SqlConversationMetadata.id.in_(ids),
                        )
                    )
                }
        activity: dict[str, SessionActivity] = {}
        for row in updated:
            meta = row if shared else by_id.get(row.id)
            status = meta.live_status if meta is not None else None
            usage = meta.session_usage if meta is not None else None
            try:
                live_status = decode_session_live_status(status) if status is not None else None
            except ValueError:
                # A newer replica's status must not drop the rest of the batch.
                live_status = None
            activity[row.id] = SessionActivity(
                updated_at=row.updated_at,
                live_status=live_status,
                total_cost_usd=json.loads(usage).get("total_cost_usd") if usage else None,
                pending_elicitation_count=meta.pending_elicitation_count
                if meta is not None
                else None,
                runner_id=meta.runner_id if meta is not None else None,
                archived=bool(row.archived),
                current_run_id=row.current_run_id,
            )
        return activity

    def get_conversations(
        self, conversation_ids: list[str], *, label_keys: tuple[str, ...] | None = None
    ) -> dict[str, Conversation]:
        """
        Bulk variant of :meth:`get_conversation` — one ``SELECT ... WHERE
        id IN (...)`` for the rows plus one batched label query, so the
        watch-set rescan costs a constant number of round-trips instead
        of one per id. Missing ids are omitted from the result.

        :param conversation_ids: Conversation ids to fetch,
            e.g. ``["conv_abc123", "conv_def456"]``. Duplicates are
            tolerated; empty input returns ``{}`` without a query.
        :param label_keys: Exact label keys to hydrate; ``None`` loads all labels.
        :returns: Mapping ``{conversation_id: Conversation}`` for the
            ids that resolved to a row.
        """
        if not conversation_ids:
            return {}
        unique_ids = list(set(conversation_ids))
        with self._conv_session("get_conversations") as session:
            rows = list(
                session.execute(
                    select(SqlConversation).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id.in_(unique_ids),
                    )
                )
                .scalars()
                .all()
            )
            # Batch the labels in the same session so the bulk fetch sees a
            # consistent snapshot and avoids the per-row label fan-out that
            # get_conversation incurs. Build the entities inside the session
            # too — _to_conversation reads ORM columns, which would raise
            # DetachedInstanceError once the session closes.
            labels_by_conv = _fetch_labels_bulk(session, [row.id for row in rows], keys=label_keys)
        meta_rows: list[SqlConversationMetadata] = []
        if rows:
            row_ids = [r.id for r in rows]
            with self._session("get_conversations") as meta_sess:
                meta_rows = list(
                    meta_sess.execute(
                        select(SqlConversationMetadata).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id.in_(row_ids),
                        )
                    )
                    .scalars()
                    .all()
                )
        meta_by_id = {m.id: m for m in meta_rows}
        return {
            row.id: _to_conversation(
                row,
                meta_by_id.get(row.id),
                labels_by_conv.get(row.id, {}),
            )
            for row in rows
        }

    def get_session_list_state(
        self, conversation_ids: list[str], *, label_keys: tuple[str, ...] = ()
    ) -> dict[str, SessionListState]:
        """Project child rollup state; large historical usage and label blobs stay in SQL."""
        if not conversation_ids:
            return {}
        ids = list(set(conversation_ids))
        with self._conv_session("read_session_list_state") as session:
            existing = (
                session.execute(
                    select(SqlConversation.id).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id.in_(ids),
                    )
                )
                .scalars()
                .all()
            )
            labels: dict[str, dict[str, str]] = {}
            if existing and label_keys:
                for cid, key, value in session.execute(
                    select(
                        SqlConversationLabel.conversation_id,
                        SqlConversationLabel.key,
                        SqlConversationLabel.value,
                    ).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id.in_(existing),
                        SqlConversationLabel.key.in_(label_keys),
                    )
                ):
                    labels.setdefault(cid, {})[key] = value
        if not existing:
            return {}
        with self._session("read_session_list_state") as session:
            rows = session.execute(
                select(
                    SqlConversationMetadata.id,
                    SqlConversationMetadata.runner_id,
                    SqlConversationMetadata.pending_elicitation_count,
                ).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(existing),
                )
            ).all()
        result = {cid: SessionListState(None, None, labels.get(cid, {})) for cid in existing}
        result.update(
            {
                cid: SessionListState(runner_id, pending_count, labels.get(cid, {}))
                for cid, runner_id, pending_count in rows
            }
        )
        return result

    def get_conversation_labels(
        self, conversation_id: str, *, keys: tuple[str, ...]
    ) -> dict[str, str]:
        with self._conv_session("read_conversation_labels") as session:
            return _fetch_labels(session, conversation_id, keys=keys)

    def response_start_position(self, conversation_id: str, response_id: str) -> int | None:
        item = SqlConversationItem
        with self._conv_session("read_response_start_position") as session:
            return session.scalar(
                select(func.min(item.position)).where(
                    item.workspace_id == current_workspace_id(),
                    item.conversation_id == conversation_id,
                    item.response_id == response_id,
                )
            )

    def list_child_conversation_ids_by_parent(
        self,
        parent_conversation_ids: list[str],
    ) -> dict[str, list[str]]:
        """
        Return direct sub-agent child ids grouped by parent conversation.

        A conversation has a parent iff it is a sub-agent (``kind`` is fully
        determined by parent nullness), so filtering on
        ``parent_conversation_id IN (...)`` alone already yields exactly the
        sub-agent children — no metadata ``kind`` lookup needed. This resolves
        as one batched query on the AP ``idx_conversations_parent`` index,
        giving sidebar session-list status roll-up one identity query instead
        of one full child listing per visible parent row.

        :param parent_conversation_ids: Parent conversation ids to
            inspect, e.g. ``["conv_parent1", "conv_parent2"]``.
            Duplicates are tolerated.
        :returns: Mapping from every unique input parent id to direct
            child ids. Parents with no direct sub-agent children, or ids
            that do not exist, map to an empty list.
        """
        if not parent_conversation_ids:
            return {}
        with self._conv_session("list_child_conversation_ids_by_parent") as ap_sess:
            return self._child_conversation_ids_by_parent(ap_sess, parent_conversation_ids)

    def _child_conversation_ids_by_parent(
        self, ap_sess: Session, parent_conversation_ids: list[str]
    ) -> dict[str, list[str]]:
        unique_ids = list(dict.fromkeys(parent_conversation_ids))
        result: dict[str, list[str]] = {parent_id: [] for parent_id in unique_ids}
        if not unique_ids:
            return result
        rows = ap_sess.execute(
            select(SqlConversation.parent_conversation_id, SqlConversation.id)
            .where(SqlConversation.workspace_id == current_workspace_id())
            .where(SqlConversation.parent_conversation_id.in_(unique_ids))
            .order_by(
                SqlConversation.parent_conversation_id,
                desc(SqlConversation.created_at),
                desc(self._tiebreaker_col),
            )
        ).all()
        for parent_id, child_id in rows:
            if parent_id is not None:
                result[parent_id].append(child_id)
        return result

    def count_counted_children(self, parent_conversation_id: str) -> int:
        """Count unarchived, unnamed direct children outside scheduled/discussion extra slots."""
        with self._conv_session("count_counted_children") as ap_sess:
            ids = (
                ap_sess.execute(
                    select(SqlConversation.id).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.parent_conversation_id == parent_conversation_id,
                        SqlConversation.archived.is_(False),
                        ~select(SqlConversationLabel.conversation_id)
                        .where(
                            SqlConversationLabel.workspace_id == SqlConversation.workspace_id,
                            SqlConversationLabel.conversation_id == SqlConversation.id,
                            or_(
                                and_(
                                    SqlConversationLabel.key == SCHEDULED_TASK_PLACEMENT_LABEL_KEY,
                                    SqlConversationLabel.value == "under_lead",
                                ),
                                SqlConversationLabel.key == DISCUSSION_SEAT_LABEL_KEY,
                            ),
                        )
                        .exists(),
                    )
                )
                .scalars()
                .all()
            )
        if not ids:
            return 0
        # Metadata can live in a separate database, so join the id-only AP
        # result in batches instead of joining tables across engines.
        count = 0
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            with self._session("count_counted_children_metadata") as meta_sess:
                rows = meta_sess.execute(
                    select(SqlConversationMetadata.id, SqlConversationMetadata.sub_agent_name)
                    .where(SqlConversationMetadata.workspace_id == current_workspace_id())
                    .where(SqlConversationMetadata.id.in_(batch))
                ).all()
            count += sum(name is None for _, name in rows)
            # Legacy AP rows with no metadata are unnamed by definition.
            count += len(batch) - len(rows)
        return count

    def has_active_direct_child(self, parent_conversation_id: str) -> bool:
        workspace_id = current_workspace_id()
        children = select(SqlConversation.id).where(
            SqlConversation.workspace_id == workspace_id,
            SqlConversation.parent_conversation_id == parent_conversation_id,
            SqlConversation.archived.is_(False),
        )
        active = select(SqlConversationMetadata.id).where(
            SqlConversationMetadata.workspace_id == workspace_id,
            SqlConversationMetadata.live_status.in_(
                encode_session_live_status(status) for status in ("running", "waiting")
            ),
        )
        if self._conv_engine is self._engine:
            with self._session("has_active_direct_child") as session:
                return (
                    session.scalar(active.where(SqlConversationMetadata.id.in_(children)).limit(1))
                    is not None
                )

        with self._conv_session("read_direct_child_ids") as ap_session:
            ids = list(ap_session.scalars(children))
        with self._session("has_active_direct_child") as session:
            return any(
                session.scalar(
                    active.where(SqlConversationMetadata.id.in_(ids[start : start + 500])).limit(1)
                )
                is not None
                for start in range(0, len(ids), 500)
            )

    def list_child_conversation_ids_page(
        self,
        parent_conversation_id: str,
        *,
        after: tuple[int, str] | None = None,
        limit: int = 128,
    ) -> list[tuple[str, int]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        stmt = select(SqlConversation.id, SqlConversation.created_at).where(
            SqlConversation.workspace_id == current_workspace_id(),
            SqlConversation.parent_conversation_id == parent_conversation_id,
        )
        if after is not None:
            stmt = stmt.where(tuple_(SqlConversation.created_at, SqlConversation.id) < after)
        with self._conv_session("list_child_conversation_ids_page") as ap_sess:
            return [
                (child_id, created_at)
                for child_id, created_at in ap_sess.execute(
                    stmt.order_by(
                        desc(SqlConversation.created_at), desc(SqlConversation.id)
                    ).limit(limit)
                ).all()
            ]

    def list_side_chat_ids(
        self,
        parent_id: str,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> list[str]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        meta = SqlConversationMetadata
        stmt = select(meta.id).where(
            meta.workspace_id == current_workspace_id(),
            meta.side_chat_parent_id == parent_id,
        )
        if after is not None:
            stmt = stmt.where(meta.id > after)
        with self._session("list_side_chat_ids") as session:
            return list(session.scalars(stmt.order_by(meta.id).limit(limit)))

    def set_labels(
        self,
        conversation_id: str,
        updates: dict[str, str],
        updated_at: int | None = None,
    ) -> None:
        """
        Upsert guardrails labels on a conversation.

        Single-transaction batched UPSERT — either every key
        lands or none do (POLICIES.md §6.3). The dialect-aware
        path dispatches to ``INSERT ... ON CONFLICT`` on
        SQLite / PostgreSQL; other dialects fall back to
        SELECT-then-INSERT/UPDATE inside the same transaction.
        Empty updates is a no-op.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param updates: Mapping from label key to new value.
            Example: ``{"integrity": "0"}``. Empty dict
            returns immediately without opening a transaction.
        :param updated_at: Caller-supplied timestamp
            (``None`` → current wall-clock). See the abstract
            method docstring for why callers may want to
            pass their own.
        """
        if not updates:
            return
        stamp = updated_at if updated_at is not None else now_epoch()
        stable_updates = dict(updates)
        project_name = stable_updates.get(PROJECT_LABEL_KEY)
        owner: str | None = None
        if project_name:
            from omnigent.server.auth import RESERVED_USER_LOCAL

            owner = self.get_session_owner(conversation_id, owner_only=True)
            if owner == RESERVED_USER_LOCAL:
                owner = None

        def write(session: Session) -> None:
            if project_name and self._conv_engine is self._engine:
                assert_project_name_admits(session, project_name, user_id=owner)
            closing = stable_updates.get(CLOSED_LABEL_KEY) == "true"
            if (
                closing
                or LOOP_TIMER_SUPERSEDED_LABEL_KEY in stable_updates
                or ACP_SESSION_MODE_SELECTION_LABEL_KEY in stable_updates
                or any(
                    key.startswith(("omnigent.interrupted_turn.", "omnigent.startup"))
                    for key in stable_updates
                )
            ):
                self._lock_conversation(session, conversation_id)
            if closing:
                recovery = _read_session_recovery(session, conversation_id)
                if recovery is not None:
                    _write_session_recovery(
                        session, conversation_id, replace(recovery, phase="stopped")
                    )
            _upsert_labels(session, conversation_id, stable_updates, stamp)
            if closing:
                # A closed session cannot keep waiting on a process or file;
                # clear the specs so no probe outlives the close.
                _delete_wait_labels(session, conversation_id)
            if self._conv_engine is self._engine:
                self.search_index.sync_metadata_in_tx(
                    session, current_workspace_id(), conversation_id
                )

        if project_name and self._conv_engine is not self._engine:

            def write_with_project_lock(meta_sess: Session) -> None:
                assert_project_name_admits(meta_sess, project_name, user_id=owner)
                run_write_transaction(self._conv_session_immediate, "set_labels", write)

            run_write_transaction(
                self._session_immediate, "set_project_label_admission", write_with_project_lock
            )
        else:
            run_write_transaction(self._conv_session_immediate, "set_labels", write)

    def _lock_permission_readback_binding(
        self, session: Session, expected: Conversation
    ) -> SqlConversationMetadata | None:
        meta = session.get(
            SqlConversationMetadata,
            (current_workspace_id(), expected.id),
            with_for_update=self._meta_supports_for_update,
        )
        if meta is None or (meta.host_id, meta.runner_id) != (
            expected.host_id,
            expected.runner_id,
        ):
            return None
        return meta

    def save_runner_permission_readback(
        self,
        expected: Conversation,
        labels: dict[str, str],
        *,
        update_launch_args: Callable[[list[str] | None], list[str]] | None = None,
    ) -> Literal["saved", "binding-changed", "observation-changed"]:
        """Fence both settings writes with the metadata row used for runner binding."""
        operation = "save_runner_permission_readback"
        key = CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY

        def write(
            session: Session, *, save_args: bool, save_labels: bool
        ) -> Literal["saved", "binding-changed", "observation-changed"]:
            meta = self._lock_permission_readback_binding(session, expected)
            if meta is None:
                return "binding-changed"
            with self._profile_label_session(
                session, read_only=not save_labels, operation=operation
            ) as labels_session:
                saved = _fetch_labels(labels_session, expected.id, keys=(key,))
                if saved.get(key) != expected.labels.get(key):
                    return "observation-changed"
                if save_args and update_launch_args is not None:
                    args = (
                        json.loads(meta.terminal_launch_args)
                        if meta.terminal_launch_args is not None
                        else None
                    )
                    meta.terminal_launch_args = json.dumps(update_launch_args(args))
                if save_labels:
                    _upsert_labels(labels_session, expected.id, labels, now_epoch())
            return "saved"

        split_args = update_launch_args is not None and self._conv_engine is not self._engine
        if split_args:
            # Commit metadata before exposing the observation on the other engine.
            result = run_write_transaction(
                self._session_immediate,
                operation,
                lambda session: write(session, save_args=True, save_labels=False),
            )
            if result != "saved":
                return result
        return run_write_transaction(
            self._session_immediate,
            operation,
            lambda session: write(session, save_args=not split_args, save_labels=True),
        )

    def publish_runner_permission_readback(
        self, expected: Conversation, encoded: str, publish: Callable[[], None]
    ) -> bool:
        key = CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY
        # Publishing schedules a stream frame synchronously. Do not retry that side effect.
        with self._session_immediate("publish_runner_permission_readback") as session:
            if self._lock_permission_readback_binding(session, expected) is None:
                return False
            with self._profile_label_session(
                session, read_only=True, operation="publish_runner_permission_readback"
            ) as labels_session:
                if _fetch_labels(labels_session, expected.id, keys=(key,)).get(key) == encoded:
                    publish()
            return True

    def mutate_label_group(
        self,
        conversation_id: str,
        prefix: str,
        change: Callable[[dict[str, str]], LabelGroupChange],
        *,
        cancelled_pending_out: list[ConversationItem] | None = None,
    ) -> dict[str, str]:
        """Serialize a label group's read, validation and writes on its owner."""
        workspace_id = current_workspace_id()

        def write(
            session: Session,
        ) -> tuple[
            dict[str, str],
            list[tuple[str, int, int, str, int, str | None, str]],
        ]:
            statement = select(
                SqlConversation.archived, SqlConversation.cancel_fenced_generation
            ).where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                statement = statement.with_for_update()
            row = session.execute(statement).one_or_none()
            if row is None:
                raise ConversationNotFoundError(f"conversation not found: {conversation_id!r}")
            conditions = (
                SqlConversationLabel.workspace_id == workspace_id,
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key.startswith(prefix, autoescape=True),
            )
            current = dict(
                session.execute(
                    select(SqlConversationLabel.key, SqlConversationLabel.value).where(*conditions)
                )
                .tuples()
                .all()
            )
            changes = change(dict(current))
            if changes.require_unfenced and (
                row.archived or row.cancel_fenced_generation is not None
            ):
                return current, []
            if any(not key.startswith(prefix) for key in changes.upserts.keys() | changes.deletes):
                raise ValueError("label group change contains a key outside its prefix")
            if any(len(value) > LABEL_VALUE_MAX_LEN for value in changes.upserts.values()):
                raise ValueError("label value exceeds its storage limit")
            deleted: list[tuple[str, int, int, str, int, str | None, str]] = []
            has_settled_startup = False
            settled_startup_label: str | None = None
            if changes.cancel_pending_inputs:
                _, settled_startup_label = self._settle_pending_inputs(
                    session,
                    conversation_id,
                    cancel=True,
                    deleted_out=deleted if cancelled_pending_out is not None else None,
                )
                has_settled_startup = True
            if changes.deletes:
                session.execute(
                    delete(SqlConversationLabel).where(
                        *conditions, SqlConversationLabel.key.in_(changes.deletes)
                    )
                )
            if changes.upserts:
                _upsert_prepared_labels(session, conversation_id, changes.upserts, now_epoch())
            result = dict(current)
            if has_settled_startup and STARTUP_LABEL.startswith(prefix):
                if settled_startup_label is None:
                    result.pop(STARTUP_LABEL, None)
                else:
                    result[STARTUP_LABEL] = settled_startup_label
            result = {
                key: value for key, value in result.items() if key not in changes.deletes
            } | changes.upserts
            return result, deleted

        result, deleted = run_write_transaction(
            self._conv_session_immediate, "mutate_label_group", write
        )
        if cancelled_pending_out is not None and deleted:
            cancelled_pending_out.extend(self._decode_item_snapshots(deleted))
        return result

    def list_label_values(self, key: str) -> dict[str, str]:
        """Read one discovery key without hydrating conversations or other labels."""
        with self._conv_session("list_label_values") as session:
            return dict(
                session.execute(
                    select(SqlConversationLabel.conversation_id, SqlConversationLabel.value).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.key == key,
                    )
                )
                .tuples()
                .all()
            )

    def list_active_workspace_ids(self) -> list[int]:
        """Scan every workspace that holds at least one non-archived conversation."""
        with self._conv_session("list_active_workspace_ids") as session:
            rows = session.scalars(
                select(SqlConversation.workspace_id)
                .where(SqlConversation.archived.is_(False))
                .distinct()
                .order_by(SqlConversation.workspace_id)
            ).all()
        return [int(row) for row in rows]

    def arm_wait_labels(
        self,
        conversation_id: str,
        upserts: Mapping[str, str],
        *,
        expected_cancel_gen: int,
        expected_archive_rev: int,
    ) -> bool:
        """Replace a session's wait labels only while its archive fence holds."""
        workspace_id = current_workspace_id()

        def write(session: Session) -> bool:
            statement = select(SqlConversation).where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                statement = statement.with_for_update()
            row = session.scalar(statement)
            if row is None:
                return False
            current_labels = _fetch_labels(session, conversation_id)
            if (
                row.archived
                or row.cancel_generation != expected_cancel_gen
                or row.archive_revision != expected_archive_rev
                or is_session_closed(current_labels, row.title)
            ):
                return False
            _delete_wait_labels(session, conversation_id)
            _upsert_prepared_labels(session, conversation_id, dict(upserts), now_epoch())
            return True

        return run_write_transaction(self._conv_session_immediate, "arm_wait_labels", write)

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
        """Compare-and-set a wait state record inside the session's write fence."""
        workspace_id = current_workspace_id()

        def write(session: Session) -> Literal["ok", "replaced", "stale", "conflict"]:
            statement = select(SqlConversation).where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                statement = statement.with_for_update()
            row = session.scalar(statement)
            if row is None:
                return "stale"
            current_labels = _fetch_labels(session, conversation_id)
            spec = decode_wait_spec(current_labels)
            # A newer spec superseded this observer; never clear the new wait.
            if spec is None or spec.id != expected_spec_id:
                return "replaced"
            stale = (
                row.archived
                or is_session_closed(current_labels, row.title)
                or row.cancel_generation != expected_cancel_gen
                or row.archive_revision != expected_archive_rev
                or (expected_settled_pos is not None and row.next_position != expected_settled_pos)
                or (check_host_id and expected_host_id != resolved_host_id)
            )
            if stale:
                if clear_on_stale:
                    _delete_wait_labels(session, conversation_id)
                return "stale"
            if current_labels.get(WAIT_STATE_KEY) != expected_state_raw:
                return "conflict"
            if new_state_raw is None:
                session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key == WAIT_STATE_KEY,
                    )
                )
            else:
                _upsert_prepared_labels(
                    session,
                    conversation_id,
                    {WAIT_STATE_KEY: new_state_raw},
                    now_epoch(),
                )
            return "ok"

        return run_write_transaction(
            self._conv_session_immediate, "mutate_wait_state_fenced", write
        )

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
        """Compare-and-set a wait's owner-wake receipt inside the session write fence."""
        owner_wake_key = f"{WAIT_LABEL_PREFIX}owner_wake"
        workspace_id = current_workspace_id()

        def write(session: Session) -> Literal["ok", "replaced", "stale", "conflict"]:
            statement = select(SqlConversation).where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                statement = statement.with_for_update()
            row = session.scalar(statement)
            if row is None:
                return "stale"
            current_labels = _fetch_labels(session, conversation_id)
            spec = decode_wait_spec(current_labels)
            if spec is None or spec.id != expected_spec_id:
                return "replaced"
            terminal_owner_state = (
                row.archived
                or is_session_closed(current_labels, row.title)
                or SUCCEEDED_BY_LABEL_KEY in current_labels
                or row.archive_revision != expected_archive_rev
            )
            stale = (
                (not allow_terminal_fallback and terminal_owner_state)
                or row.cancel_generation != expected_cancel_gen
                or (expected_settled_pos is not None and row.next_position != expected_settled_pos)
                or (check_host_id and expected_host_id != resolved_host_id)
            )
            if stale:
                if clear_on_stale:
                    _delete_wait_labels(session, conversation_id)
                return "stale"
            if current_labels.get(owner_wake_key) != expected_owner_wake_raw:
                return "conflict"
            if clear_wait:
                _delete_wait_labels(session, conversation_id)
                return "ok"
            if new_owner_wake_raw is None:
                session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key == owner_wake_key,
                    )
                )
            else:
                _upsert_prepared_labels(
                    session,
                    conversation_id,
                    {owner_wake_key: new_owner_wake_raw},
                    now_epoch(),
                )
            return "ok"

        return run_write_transaction(
            self._conv_session_immediate, "mutate_wait_owner_wake_fenced", write
        )

    def compare_and_set_label(
        self,
        conversation_id: str,
        key: str,
        expected: str,
        value: str | None,
        *,
        updates: dict[str, str] | None = None,
    ) -> bool:
        """Fence a label transition against concurrent observers and stale retries."""
        if value is not None and len(value) > LABEL_VALUE_MAX_LEN:
            raise ValueError("label value exceeds its storage limit")
        if updates and any(len(item) > LABEL_VALUE_MAX_LEN for item in updates.values()):
            raise ValueError("label value exceeds its storage limit")

        def write(session: Session) -> bool:
            try:
                self._lock_conversation(session, conversation_id)
            except ConversationNotFoundError:
                return False
            conditions = (
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key == key,
                SqlConversationLabel.value == expected,
            )
            statement = (
                delete(SqlConversationLabel).where(*conditions)
                if value is None
                else update(SqlConversationLabel)
                .where(*conditions)
                .values(value=value, updated_at=now_epoch())
            )
            result = cast(_RowCountResult, session.execute(statement))
            if result.rowcount == 1 and updates:
                _upsert_labels(session, conversation_id, updates, now_epoch())
            return result.rowcount == 1

        return run_write_transaction(self._conv_session_immediate, "compare_and_set_label", write)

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

        Dialect-aware like :meth:`set_labels`: SQLite / PostgreSQL-family
        databases use ``INSERT ... ON CONFLICT DO NOTHING``, other dialects
        insert inside a SAVEPOINT and treat the duplicate-key error as the
        lost race.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param key: The label key to create, e.g.
            ``"omnigent.artifact_link_key"``.
        :param value: Value to store when the key is absent.
        :returns: The stored value — the pre-existing one when another
            writer won the race.
        """
        stamp = now_epoch()
        workspace_id = current_workspace_id()
        row = {
            "workspace_id": workspace_id,
            "conversation_id": conversation_id,
            "key": key,
            "value": value[:LABEL_VALUE_MAX_LEN],
            "updated_at": stamp,
        }

        def write(session: Session) -> str:
            dialect = session.bind.dialect.name if session.bind is not None else ""
            conditions = (
                SqlConversationLabel.workspace_id == workspace_id,
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key == key,
            )
            stored_query = select(SqlConversationLabel.value).where(*conditions)
            if dialect == "sqlite" or is_postgresql_family(dialect):
                if dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert as guarded_insert
                else:
                    from sqlalchemy.dialects.postgresql import insert as guarded_insert

                session.execute(
                    guarded_insert(SqlConversationLabel)
                    .values(row)
                    .on_conflict_do_nothing(
                        index_elements=["workspace_id", "conversation_id", "key"]
                    )
                )
                return session.execute(stored_query).scalar_one()
            # Generic dialects (MySQL reachable): the insert is the race
            # arbiter; its SAVEPOINT isolates the loser's duplicate-key
            # error, and the locking read sees the winner under any snapshot.
            try:
                with session.begin_nested():
                    session.add(SqlConversationLabel(**row))
            except IntegrityError:
                pass
            stored_key, stored_value = session.execute(
                select(SqlConversationLabel.key, SqlConversationLabel.value)
                .where(*conditions)
                .with_for_update()
            ).one()
            _reject_artifact_key_collision(key, stored_key)
            return stored_value

        return run_write_transaction(
            self._conv_session_immediate,
            "insert_label_if_absent",
            write,
        )

    def claim_conversation_deletion(
        self,
        conversation_id: str,
        token: str,
        *,
        claimed_at: int,
        stale_before: int,
        retention_guard: Any | None = None,
    ) -> DeletionClaimResult:
        """Claim one unlocked conversation on its database row.

        The conditional ``UPDATE`` is the linearization point shared by every
        Server worker.  The correlated label check runs inside that statement,
        so a committed archive lock and an active delete claim cannot both win.
        When *retention_guard* is supplied, eligibility and expected fences are
        enforced in the same conditional ``UPDATE``.
        """
        workspace_id = current_workspace_id()
        claim_available = or_(
            SqlConversation.deletion_claim_token.is_(None),
            SqlConversation.deletion_claimed_at.is_(None),
            SqlConversation.deletion_claimed_at < stale_before,
        )
        conditions: list[Any] = [
            SqlConversation.workspace_id == workspace_id,
            SqlConversation.id == conversation_id,
            claim_available,
            SqlConversation.archive_locked.is_(False),
        ]
        if retention_guard is not None:
            norm_sid = uuid_to_bytes(conversation_id).hex()
            norm_root = uuid_to_bytes(retention_guard.root_id).hex()
            if norm_sid not in retention_guard.expected_fences:
                from omnigent.server.session_archive_tables import RetentionGuardError

                raise RetentionGuardError("membership_changed")
            expected_pos, expected_rev = retention_guard.expected_fences[norm_sid]
            if norm_sid == norm_root:
                conditions.extend(
                    [
                        SqlConversation.archived.is_(True),
                        SqlConversation.archived_at.is_not(None),
                        SqlConversation.archived_at == retention_guard.expected_archived_at,
                        SqlConversation.archived_at < retention_guard.cutoff,
                    ]
                )
            else:
                conditions.append(
                    or_(
                        SqlConversation.archived_at.is_(None),
                        SqlConversation.archived_at < retention_guard.cutoff,
                    )
                )
            conditions.extend(
                [
                    SqlConversation.updated_at < retention_guard.cutoff,
                    SqlConversation.archive_revision == expected_rev,
                    (
                        SqlConversation.next_position.is_(None)
                        if expected_pos is None
                        else SqlConversation.next_position == expected_pos
                    ),
                ]
            )
        with self._conv_session("claim_conversation_deletion") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(*conditions)
                    .values(
                        deletion_claim_token=token,
                        deletion_claimed_at=claimed_at,
                    )
                ),
            )
            if result.rowcount > 0:
                return "claimed"
            row = session.get(SqlConversation, (workspace_id, conversation_id))
            if row is None:
                return "not_found"
            if row.archive_locked:
                return "locked"
            if (
                row.deletion_claim_token is not None
                and row.deletion_claimed_at is not None
                and row.deletion_claimed_at >= stale_before
            ):
                return "busy"
            if retention_guard is not None:
                from omnigent.server.session_archive_tables import RetentionGuardError

                norm_sid = uuid_to_bytes(conversation_id).hex()
                norm_root = uuid_to_bytes(retention_guard.root_id).hex()
                if norm_sid == norm_root:
                    still_expired = (
                        bool(row.archived)
                        and row.archived_at == retention_guard.expected_archived_at
                        and row.archived_at < retention_guard.cutoff
                        and row.updated_at < retention_guard.cutoff
                    )
                else:
                    still_expired = row.updated_at < retention_guard.cutoff and (
                        row.archived_at is None or row.archived_at < retention_guard.cutoff
                    )
                raise RetentionGuardError(
                    "fence_mismatch" if still_expired else "tree_no_longer_expired"
                )
            return "busy"

    def has_active_deletion_claim(self, conversation_id: str, *, stale_before: int) -> bool:
        """Return whether *conversation_id* holds an unexpired deletion claim."""
        workspace_id = current_workspace_id()
        with self._conv_session("has_active_deletion_claim") as session:
            row = session.execute(
                select(
                    SqlConversation.deletion_claim_token,
                    SqlConversation.deletion_claimed_at,
                ).where(
                    SqlConversation.workspace_id == workspace_id,
                    SqlConversation.id == conversation_id,
                )
            ).first()
        if row is None or row[0] is None or row[1] is None:
            return False
        return int(row[1]) >= stale_before

    def list_pending_archive_closes(self, *, limit: int = 200) -> list[Conversation]:
        """Return bounded durable archive teardown work in stable order."""
        with self._conv_session("list_pending_archive_closes") as session:
            ids = list(
                session.scalars(
                    select(SqlConversation.id)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.archived.is_(True),
                        SqlConversation.archive_close_requested_revision.is_not(None),
                        or_(
                            SqlConversation.archive_close_completed_revision.is_(None),
                            SqlConversation.archive_close_completed_revision
                            != SqlConversation.archive_close_requested_revision,
                        ),
                    )
                    .order_by(SqlConversation.archived_at, SqlConversation.id)
                    .limit(limit)
                )
            )
        by_id = self.get_conversations(list(ids))
        return [by_id[conversation_id] for conversation_id in ids if conversation_id in by_id]

    def pending_archive_close_workspaces(self) -> set[int]:
        """Find every tenant partition with restart-recoverable archive work."""
        with self._conv_session("pending_archive_close_workspaces") as session:
            return set(
                session.scalars(
                    select(SqlConversation.workspace_id)
                    .where(
                        SqlConversation.archived.is_(True),
                        SqlConversation.archive_close_requested_revision.is_not(None),
                        or_(
                            SqlConversation.archive_close_completed_revision.is_(None),
                            SqlConversation.archive_close_completed_revision
                            != SqlConversation.archive_close_requested_revision,
                        ),
                    )
                    .distinct()
                )
            )

    @property
    def is_split_conversation_db(self) -> bool:
        """Whether conversation tables live on a separate database engine."""
        return self._conv_engine is not self._engine

    @property
    def engine(self) -> Any:
        """Primary SQLAlchemy engine (Omnigent tables, and conversations when unified)."""
        return self._engine

    def get_session_tree_fences(
        self, session_ids: Sequence[str]
    ) -> dict[str, tuple[int | None, int]]:
        """Read ``(next_position, archive_revision)`` per member in the current workspace."""
        if not session_ids:
            return {}
        with self._conv_session("get_session_tree_fences") as session:
            rows = session.execute(
                select(
                    SqlConversation.id,
                    SqlConversation.next_position,
                    SqlConversation.archive_revision,
                ).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id.in_(list(session_ids)),
                )
            ).all()
        return {row[0]: (row[1], row[2]) for row in rows}

    def list_workspace_ids_with_archived_before(self, *, archived_before: int) -> list[int]:
        """Find every tenant partition holding a conversation archived before a cutoff.

        Privileged cross-workspace scan for the archive cleanup job, which runs
        in the lifespan's default workspace. Ordered by workspace id so a sweep
        is deterministic.

        :param archived_before: Exclusive epoch-seconds cutoff on ``archived_at``.
        :returns: Workspace ids in ascending order.
        """
        with self._conv_session("list_archived_workspace_ids") as session:
            return list(
                session.scalars(
                    select(SqlConversation.workspace_id)
                    .where(
                        SqlConversation.archived.is_(True),
                        SqlConversation.archived_at.is_not(None),
                        SqlConversation.archived_at < archived_before,
                    )
                    .distinct()
                    .order_by(SqlConversation.workspace_id)
                )
            )

    def _expired_session_trees_query(self, cutoff: int) -> Select:
        """Select old archived roots with no fresh, locked or held member."""
        member = aliased(SqlConversation)
        removed = aliased(SqlConversationLabel)
        held_member = (
            select(SqlConversationLabel.conversation_id)
            .where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == member.id,
                SqlConversationLabel.key == ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY,
                ~select(removed.conversation_id)
                .where(
                    removed.workspace_id == current_workspace_id(),
                    removed.conversation_id == member.id,
                    removed.key == ARCHIVE_REMOVED_WORKTREE_LABEL_KEY,
                )
                .correlate(member)
                .exists(),
            )
            .correlate(member)
            .exists()
        )
        ineligible_member = (
            select(member.id)
            .where(
                member.workspace_id == current_workspace_id(),
                member.root_conversation_id == SqlConversation.id,
                or_(
                    member.updated_at >= cutoff,
                    member.archived_at >= cutoff,
                    member.archive_locked.is_(True),
                    held_member,
                ),
            )
            .correlate(SqlConversation)
            .exists()
        )
        return select(SqlConversation.id, SqlConversation.archived_at).where(
            SqlConversation.workspace_id == current_workspace_id(),
            SqlConversation.id == SqlConversation.root_conversation_id,
            SqlConversation.archived.is_(True),
            SqlConversation.archived_at < cutoff,
            ~ineligible_member,
        )

    def list_expired_session_trees(
        self, cutoff: int, limit: int, *, after: tuple[int, str] | None = None
    ) -> list[tuple[str, int]]:
        """Page expired roots oldest first in the current workspace."""
        query = self._expired_session_trees_query(cutoff)
        if after is not None:
            query = query.where(tuple_(SqlConversation.archived_at, SqlConversation.id) > after)
        query = query.order_by(SqlConversation.archived_at, SqlConversation.id).limit(limit)
        with self._conv_session("list_expired_session_trees") as session:
            return [(row[0], row[1]) for row in session.execute(query)]

    def session_tree_still_expired(self, root_id: str, root_archived_at: int, cutoff: int) -> bool:
        """Recheck the whole tree and the archive date selected by the sweep."""
        query = self._expired_session_trees_query(cutoff).where(
            SqlConversation.id == root_id, SqlConversation.archived_at == root_archived_at
        )
        with self._conv_session("session_tree_still_expired") as session:
            return session.execute(query).first() is not None

    def list_session_tree_bottom_up(self, root_id: str) -> list[str]:
        """List tree members with every child before its parent, root last."""
        with self._conv_session("list_session_tree_bottom_up") as session:
            rows = session.execute(
                select(SqlConversation.id, SqlConversation.parent_conversation_id).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.root_conversation_id == root_id,
                )
            ).all()
        children: dict[str, list[str]] = {}
        for session_id, parent_id in rows:
            if parent_id is not None:
                children.setdefault(parent_id, []).append(session_id)
        ordered: list[str] = []
        stack = [(root_id, False)]
        while stack:
            session_id, visited = stack.pop()
            if visited:
                ordered.append(session_id)
            else:
                stack.append((session_id, True))
                stack.extend((child, False) for child in sorted(children.get(session_id, [])))
        return ordered

    @staticmethod
    def _idle_archive_workspaces_stmt(*, updated_before: int) -> Select:
        """Build the cross-workspace discovery query (shared with the plan test).

        A distinct walk of ``ix_conversations_archived_updated``: the index
        carries ``workspace_id`` first, so this reads index entries only, one per
        idle row in the eligible range, and never a conversation row.
        """
        return (
            select(SqlConversation.workspace_id)
            .where(
                SqlConversation.archived.is_(False),
                SqlConversation.updated_at < updated_before,
            )
            .distinct()
            .order_by(SqlConversation.workspace_id)
        )

    def list_workspace_ids_with_unarchived_before(self, *, updated_before: int) -> list[int]:
        """Find every tenant partition holding an unarchived session idle before a cutoff.

        Privileged cross-workspace scan for the idle auto-archive sweep, which
        runs in the lifespan's default workspace. Served by
        ``ix_conversations_archived_updated``: a distinct walk of the index
        range ``archived = false AND updated_at < cutoff``.

        :param updated_before: Exclusive epoch-seconds cutoff on ``updated_at``.
        :returns: Workspace ids in ascending order.
        """
        query = self._idle_archive_workspaces_stmt(updated_before=updated_before)
        with self._conv_session("list_idle_unarchived_workspace_ids") as session:
            return list(session.scalars(query))

    @staticmethod
    def _idle_archive_candidates_stmt(
        *,
        updated_before: int,
        tier: Literal["top_level", "child"],
        limit: int,
        after: tuple[int, str] | None = None,
        with_parent_state: bool = False,
    ) -> Select:
        """Build the candidate page query (shared with the plan-coverage test).

        Without ``with_parent_state`` the statement is a plain index range so
        the engine can walk ``ix_conversations_archived_updated`` in
        ``(updated_at, id)`` order and stop at ``limit``. The parent join exists
        only for the preview and the dry run, which report how many candidates
        hang off an already archived parent; it would otherwise cost the sweep
        an index-order-preserving plan.
        """
        if not with_parent_state:
            query = select(
                SqlConversation.id,
                SqlConversation.title,
                SqlConversation.parent_conversation_id,
                SqlConversation.root_conversation_id,
                SqlConversation.updated_at,
                literal(False),
            ).where(
                SqlConversation.workspace_id == current_workspace_id(),
                # A plain ``=`` keeps ``archived`` an index equality: MySQL reads
                # ``archived IS false`` as a filter over the whole workspace
                # partition and sorts every page, which loses the ordered seek.
                SqlConversation.archived == literal(False),
                SqlConversation.updated_at < updated_before,
                SqlConversation.parent_conversation_id.is_(None)
                if tier == "top_level"
                else SqlConversation.parent_conversation_id.is_not(None),
            )
        else:
            parent = aliased(SqlConversation)
            query = (
                select(
                    SqlConversation.id,
                    SqlConversation.title,
                    SqlConversation.parent_conversation_id,
                    SqlConversation.root_conversation_id,
                    SqlConversation.updated_at,
                    func.coalesce(parent.archived, False),
                )
                .select_from(SqlConversation)
                .outerjoin(
                    parent,
                    and_(
                        parent.workspace_id == SqlConversation.workspace_id,
                        parent.id == SqlConversation.parent_conversation_id,
                    ),
                )
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.archived.is_(False),
                    SqlConversation.updated_at < updated_before,
                    SqlConversation.parent_conversation_id.is_(None)
                    if tier == "top_level"
                    else SqlConversation.parent_conversation_id.is_not(None),
                )
            )
        if after is not None:
            query = query.where(tuple_(SqlConversation.updated_at, SqlConversation.id) > after)
        return query.order_by(SqlConversation.updated_at, SqlConversation.id).limit(limit)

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

        Seeks ``ix_conversations_archived_updated`` in ``(updated_at, id)``
        order so the scan walks only idle rows and stops at ``limit``.

        :param updated_before: Exclusive epoch-seconds cutoff on ``updated_at``.
        :param tier: ``top_level`` (no parent) or ``child`` rows only.
        :param limit: Page size.
        :param after: Keyset cursor ``(updated_at, id)`` of the previous page.
        :param with_parent_state: Also report whether each row's parent is
            archived (preview and dry run only; costs a join).
        :returns: Candidate rows in ascending ``(updated_at, id)`` order.
        """
        query = self._idle_archive_candidates_stmt(
            updated_before=updated_before,
            tier=tier,
            limit=limit,
            after=after,
            with_parent_state=with_parent_state,
        )
        with self._conv_session("list_idle_archive_candidates") as session:
            rows = session.execute(query).all()
        return [
            IdleArchiveCandidate(
                id=row[0],
                title=row[1] or "",
                parent_conversation_id=row[2],
                root_conversation_id=row[3] or row[0],
                updated_at=row[4],
                parent_archived=bool(row[5]),
            )
            for row in rows
        ]

    def idle_archive_blockers(
        self, session_ids: Sequence[str], *, idle_before: int, now: int
    ) -> dict[str, IdleArchiveOutcome]:
        """Classify scanned candidates by their database-visible protection.

        Read-only bulk twin of the checks :meth:`archive_conversation_if_idle`
        applies under lock, for the preview and the dry run. Protections are
        read chunk-wise so a scan costs bounded queries, not one per row.

        :param session_ids: Ids from :meth:`list_idle_archive_candidates`.
        :param idle_before: Cutoff those rows were scanned with.
        :param now: Epoch seconds to compare pending wake times against.
        :returns: Reason per protected session id; absent means unclassified.
        """
        ids = list(dict.fromkeys(session_ids))
        if not ids:
            return {}
        workspace_id = current_workspace_id()
        task_states = (
            encode_scheduled_task_state("active"),
            encode_scheduled_task_state("paused"),
        )
        run_states = (
            encode_scheduled_task_run_status("scheduled"),
            encode_scheduled_task_run_status("starting"),
            encode_scheduled_task_run_status("running"),
        )
        busy_codes = (
            encode_session_live_status("running"),
            encode_session_live_status("waiting"),
        )
        reasons: dict[str, IdleArchiveOutcome] = {}
        for offset in range(0, len(ids), _IDLE_ARCHIVE_CHUNK):
            chunk = ids[offset : offset + _IDLE_ARCHIVE_CHUNK]
            with self._conv_session("read_idle_archive_rows") as session:
                current = {
                    row[0]: row[1]
                    for row in session.execute(
                        select(SqlConversation.id, SqlConversation.updated_at).where(
                            SqlConversation.workspace_id == workspace_id,
                            SqlConversation.id.in_(chunk),
                            SqlConversation.archived.is_(False),
                        )
                    )
                }
                carried = {
                    row[0]
                    for row in session.execute(
                        select(SqlDetachedCard.session_id).where(
                            SqlDetachedCard.workspace_id == workspace_id,
                            SqlDetachedCard.session_id.in_(chunk),
                            SqlDetachedCard.state.in_(("pending", "answered")),
                        )
                    )
                }
            for session_id in chunk:
                updated_at = current.get(session_id)
                if updated_at is None or updated_at >= idle_before:
                    reasons[session_id] = "not_idle"
                elif session_id in carried:
                    reasons[session_id] = "pending_prompt"
            with self._session("read_idle_archive_busy_state") as session:
                for row in session.execute(
                    select(
                        SqlConversationMetadata.id,
                        SqlConversationMetadata.live_status,
                        SqlConversationMetadata.background_work_running,
                        SqlConversationMetadata.pending_elicitation_count,
                        SqlConversationMetadata.next_wake_at,
                        SqlConversationMetadata.liveness_pending_wake_at,
                    ).where(
                        SqlConversationMetadata.workspace_id == workspace_id,
                        SqlConversationMetadata.id.in_(chunk),
                    )
                ):
                    if row[0] in reasons:
                        continue
                    if row[1] in busy_codes or row[2] is True:
                        reasons[row[0]] = "busy"
                    elif (row[3] or 0) > 0:
                        reasons[row[0]] = "pending_prompt"
                    elif (row[4] is not None and row[4] > now) or (
                        row[5] is not None and row[5] > now
                    ):
                        reasons[row[0]] = "scheduled_or_timer"
            with self._session("read_idle_archive_scheduled_state") as session:
                bound: set[str] = {
                    session_id
                    for session_id in session.scalars(
                        select(SqlScheduledTask.session_id).where(
                            SqlScheduledTask.workspace_id == workspace_id,
                            SqlScheduledTask.state.in_(task_states),
                            SqlScheduledTask.session_id.in_(chunk),
                        )
                    )
                    if session_id is not None
                }
                bound.update(
                    session_id
                    for session_id in session.scalars(
                        select(SqlScheduledTask.source_session_id).where(
                            SqlScheduledTask.workspace_id == workspace_id,
                            SqlScheduledTask.state.in_(task_states),
                            SqlScheduledTask.source_session_id.in_(chunk),
                        )
                    )
                    if session_id is not None
                )
                bound.update(
                    session_id
                    for session_id in session.scalars(
                        select(SqlScheduledTaskRun.conversation_id).where(
                            SqlScheduledTaskRun.workspace_id == workspace_id,
                            SqlScheduledTaskRun.conversation_id.in_(chunk),
                            SqlScheduledTaskRun.status.in_(run_states),
                        )
                    )
                    if session_id is not None
                )
            for session_id in bound:
                reasons.setdefault(session_id, "scheduled_or_timer")
            with self._conv_session("read_idle_archive_label_guards") as session:
                for session_id, key, value in session.execute(
                    select(
                        SqlConversationLabel.conversation_id,
                        SqlConversationLabel.key,
                        SqlConversationLabel.value,
                    ).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id.in_(chunk),
                        or_(
                            SqlConversationLabel.key == PINNED_LABEL_KEY,
                            SqlConversationLabel.key.startswith(
                                PINNED_LABEL_KEY + ".", autoescape=True
                            ),
                            SqlConversationLabel.key.startswith(
                                FAMILY_PIN_LABEL_PREFIX, autoescape=True
                            ),
                            SqlConversationLabel.key == RETAIN_LABEL_KEY,
                            SqlConversationLabel.key == _KEEP_WARM_LABEL_KEY,
                        ),
                    )
                ):
                    if session_id in reasons:
                        continue
                    if key == _KEEP_WARM_LABEL_KEY:
                        if _keep_warm_label_active(value):
                            reasons[session_id] = "keep_warm"
                    else:
                        reasons[session_id] = "pinned"
        return reasons

    def idle_archive_parent_ids(self, session_ids: Sequence[str]) -> set[str]:
        """Return which of *session_ids* still have a non-archived child."""
        ids = list(dict.fromkeys(session_ids))
        if not ids:
            return set()
        workspace_id = current_workspace_id()
        candidates = set(ids)
        parents: set[str] = set()
        for offset in range(0, len(ids), _IDLE_ARCHIVE_CHUNK):
            chunk = ids[offset : offset + _IDLE_ARCHIVE_CHUNK]
            with self._conv_session("read_idle_archive_parent_ids") as session:
                parents.update(
                    parent_id
                    for parent_id in session.scalars(
                        select(SqlConversation.parent_conversation_id)
                        .where(
                            SqlConversation.workspace_id == workspace_id,
                            SqlConversation.archived.is_(False),
                            SqlConversation.parent_conversation_id.in_(chunk),
                        )
                        .distinct()
                    )
                    if parent_id is not None
                )
        return parents & candidates

    def _idle_archive_tree_blocker(self, session: Session, conversation_id: str) -> bool:
        """Whole-subtree check: an archived parent may never hide a live descendant."""
        workspace_id = current_workspace_id()
        subtree = (
            select(SqlConversation.id)
            .where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.parent_conversation_id == conversation_id,
            )
            .cte("idle_archive_subtree", recursive=True)
        )
        subtree = subtree.union_all(
            select(SqlConversation.id).where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.parent_conversation_id == subtree.c.id,
            )
        )
        query = (
            select(subtree.c.id)
            .select_from(subtree)
            .join(
                SqlConversation,
                and_(
                    SqlConversation.workspace_id == workspace_id,
                    SqlConversation.id == subtree.c.id,
                ),
            )
            .where(SqlConversation.archived.is_(False))
            .limit(1)
        )
        return session.execute(query).first() is not None

    def _idle_archive_label_blocker(
        self, session: Session, conversation_id: str
    ) -> IdleArchiveOutcome | None:
        """Pins, family pins, retain and an active keep-warm episode, read under lock."""
        rows = session.execute(
            select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == conversation_id,
                or_(
                    SqlConversationLabel.key == PINNED_LABEL_KEY,
                    SqlConversationLabel.key.startswith(PINNED_LABEL_KEY + ".", autoescape=True),
                    SqlConversationLabel.key.startswith(FAMILY_PIN_LABEL_PREFIX, autoescape=True),
                    SqlConversationLabel.key == RETAIN_LABEL_KEY,
                    SqlConversationLabel.key == _KEEP_WARM_LABEL_KEY,
                ),
            )
        ).all()
        pinned = False
        for key, value in rows:
            if key == _KEEP_WARM_LABEL_KEY:
                if _keep_warm_label_active(value):
                    return "keep_warm"
            else:
                pinned = True
        return "pinned" if pinned else None

    def _idle_archive_prompt_blocker(self, session: Session, conversation_id: str) -> bool:
        """A pending or still-owed detached card keeps the session in place."""
        return (
            session.execute(
                select(SqlDetachedCard.elicitation_id)
                .where(
                    SqlDetachedCard.workspace_id == current_workspace_id(),
                    SqlDetachedCard.session_id == conversation_id,
                    SqlDetachedCard.state.in_(("pending", "answered")),
                )
                .limit(1)
            ).first()
            is not None
        )

    def _idle_archive_metadata_blocker(
        self, session: Session, conversation_id: str, now: int, *, lock: bool
    ) -> IdleArchiveOutcome | None:
        """Live state, pending prompts, wakes and scheduled tasks.

        Metadata and scheduled tasks share the Omnigent database, so one
        transaction covers them together. ``lock`` takes the metadata row lock
        (the split-database path, whose metadata transaction commits before the
        conversation one); the unified path reads it without a lock after taking
        the conversation row lock, which is what the scheduled-task writer takes
        first — so nothing can commit a bind between the read and the archive.
        """
        workspace_id = current_workspace_id()
        meta = session.get(
            SqlConversationMetadata,
            (workspace_id, conversation_id),
            with_for_update=self._meta_supports_for_update and lock,
        )
        if meta is not None:
            if (
                meta.live_status
                in (
                    encode_session_live_status("running"),
                    encode_session_live_status("waiting"),
                )
                or meta.background_work_running is True
            ):
                return "busy"
            if (meta.pending_elicitation_count or 0) > 0:
                return "pending_prompt"
            if (meta.next_wake_at is not None and meta.next_wake_at > now) or (
                meta.liveness_pending_wake_at is not None and meta.liveness_pending_wake_at > now
            ):
                return "scheduled_or_timer"
        # Two separate lookups, each on its own access path: the ``continue``
        # target uses ``ix_scheduled_tasks_session_wakes``, and the template
        # source — which retention would otherwise pack away, pausing the
        # automation with ``source_session_missing`` on its next fire — is read
        # over the small active/paused set of the task table, never over the
        # conversation history.
        task_states = (
            encode_scheduled_task_state("active"),
            encode_scheduled_task_state("paused"),
        )
        bound = session.execute(
            select(SqlScheduledTask.id)
            .where(
                SqlScheduledTask.workspace_id == workspace_id,
                SqlScheduledTask.session_id == conversation_id,
                SqlScheduledTask.state.in_(task_states),
            )
            .limit(1)
        ).first()
        if bound is None:
            bound = session.execute(
                select(SqlScheduledTask.id)
                .where(
                    SqlScheduledTask.workspace_id == workspace_id,
                    SqlScheduledTask.source_session_id == conversation_id,
                    SqlScheduledTask.state.in_(task_states),
                )
                .limit(1)
            ).first()
        if bound is not None:
            return "scheduled_or_timer"
        running = session.execute(
            select(SqlScheduledTaskRun.id)
            .where(
                SqlScheduledTaskRun.workspace_id == workspace_id,
                SqlScheduledTaskRun.conversation_id == conversation_id,
                SqlScheduledTaskRun.status.in_(
                    (
                        encode_scheduled_task_run_status("scheduled"),
                        encode_scheduled_task_run_status("starting"),
                        encode_scheduled_task_run_status("running"),
                    )
                ),
            )
            .limit(1)
        ).first()
        return "scheduled_or_timer" if running is not None else None

    def _apply_idle_archive(
        self,
        session: Session,
        row: SqlConversation,
        now: int,
        provenance: Mapping[str, str],
    ) -> None:
        """Apply the ordinary archive transition, minus every teardown request."""
        recovery = _read_session_recovery(session, row.id)
        if recovery is not None:
            _write_session_recovery(session, row.id, replace(recovery, phase="stopped"))
        row.archived = True
        row.archived_at = now
        row.archive_revision += 1
        row.updated_at = now
        _upsert_labels(
            session,
            row.id,
            {ARCHIVED_AT_LABEL_KEY: str(now), **provenance},
            now,
        )
        session.execute(
            delete(SqlConversationLabel).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id == row.id,
                SqlConversationLabel.key.in_(
                    (ARTIFACT_LINK_KEY_LABEL, ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY)
                ),
            )
        )

    def _close_idle_archive_work_spans(self, conversation_id: str, root_id: str, now: int) -> None:
        """End the task-board work spans an archived session left open.

        The hook runs in its own Omnigent-database transaction (the task board's
        own store), so it works for unified and split conversation databases
        alike; it reads only identity and archive time from the passed rows.
        """
        hook = self._task_board_archive_hook
        if hook is None:
            return
        target = SqlConversation(
            id=conversation_id,
            root_conversation_id=root_id,
            archived=False,
            archived_at=None,
        )
        try:
            run_write_transaction(
                self._session_immediate,
                "close_idle_archive_work_spans",
                lambda meta_sess: hook(meta_sess, [target], now),
                max_retries=0,
            )
        except Exception:
            _logger.warning(
                "Could not close task-board work spans for idle-archived session %s",
                conversation_id,
                exc_info=True,
            )

    def archive_conversation_if_idle(
        self,
        conversation_id: str,
        *,
        idle_before: int,
        now: int | None = None,
        provenance: Mapping[str, str] | None = None,
    ) -> IdleArchiveOutcome:
        """Archive one idle session, or return the protection that kept it.

        Every exclusion is rechecked inside the write transaction: metadata and
        scheduled tasks first (Omnigent database), then the conversation row,
        its labels and its whole subtree (conversation database), in the store's
        usual lock order. A message, pin, scheduled-task bind or starting child
        that lands after the sweep's scan therefore wins over the archive.

        A session is never archived while any descendant is unarchived: a sweep
        retires a tree leaf by leaf instead of hiding live children.

        :param conversation_id: Session to archive.
        :param idle_before: Epoch seconds the row's ``updated_at`` must be below.
        :param now: Archive timestamp, default: the current epoch second.
        :param provenance: Extra labels to write with the transition.
        :returns: ``archived``, or the reason it was left alone.
        """
        now_ts = now_epoch() if now is None else now
        labels = dict(provenance or {})
        workspace_id = current_workspace_id()

        def check_metadata(meta_sess: Session) -> IdleArchiveOutcome:
            blocker = self._idle_archive_metadata_blocker(
                meta_sess, conversation_id, now_ts, lock=True
            )
            return "archived" if blocker is None else blocker

        def write(ap_sess: Session) -> tuple[IdleArchiveOutcome, str | None]:
            query = select(SqlConversation).where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                query = query.with_for_update()
            row = ap_sess.scalar(query)
            if row is None:
                return "not_found", None
            if row.archived:
                return "already_archived", None
            if row.updated_at >= idle_before:
                return "not_idle", None
            if self._idle_archive_prompt_blocker(ap_sess, conversation_id):
                return "pending_prompt", None
            if self._idle_archive_tree_blocker(ap_sess, conversation_id):
                return "active_descendant", None
            if self._conv_engine is self._engine:
                # Row lock held: anything a writer serialized on it has committed
                # already, and an unlocked read of the other database sees it.
                blocker = self._idle_archive_metadata_blocker(
                    ap_sess, conversation_id, now_ts, lock=False
                )
                if blocker is not None:
                    return blocker, None
            # Pins and the keep-warm episode are read last: a pin arrives from a
            # label write that takes no conversation lock, so this is the closest
            # a reader can get to the write.
            blocker = self._idle_archive_label_blocker(ap_sess, conversation_id)
            if blocker is not None:
                return blocker, None
            self._apply_idle_archive(ap_sess, row, now_ts, labels)
            if self._conv_engine is self._engine and self._task_board_archive_hook is not None:
                # Same transaction as the ordinary archive: a span close that
                # fails rolls the archive back instead of leaving it stale.
                self._task_board_archive_hook(ap_sess, [row], None)
            return "archived", row.root_conversation_id

        root_id: str | None = None
        if self._conv_engine is self._engine:
            outcome, root_id = run_write_transaction(
                self._conv_session_immediate, "archive_idle_conversation", write
            )
        else:
            # Split database: one immediate transaction proves metadata and
            # scheduled tasks idle, then the conversation row is locked and
            # rechecked in its own transaction. The row's own ``updated_at``
            # check runs last, so a turn that starts in between still wins.
            checked = run_write_transaction(
                self._session_immediate, "check_idle_archive_exclusions", check_metadata
            )
            if checked != "archived":
                return checked
            outcome, root_id = run_write_transaction(
                self._conv_session_immediate, "archive_idle_conversation", write
            )
        if outcome != "archived":
            return outcome
        from omnigent.server.session_live_state import note_liveness_edge

        note_liveness_edge(conversation_id)
        if self._conv_engine is not self._engine:
            # Split databases cannot share the archive's transaction, so the
            # task board's own store closes its spans afterwards.
            self._close_idle_archive_work_spans(
                conversation_id, root_id or conversation_id, now_ts
            )
        if self._post_archive_hook is not None:
            try:
                self._post_archive_hook([conversation_id])
            except Exception:
                _logger.warning(
                    "Post-archive attention hook failed for idle-archived %s",
                    conversation_id,
                    exc_info=True,
                )
        return "archived"

    def has_unresolved_worktree_hold(self, session_id: str) -> bool:
        """Read the subtree hold gate before a route removes files or blobs."""
        subtree = (
            select(SqlConversation.id)
            .where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == session_id,
            )
            .cte(recursive=True)
        )
        subtree = subtree.union_all(
            select(SqlConversation.id).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.parent_conversation_id == subtree.c.id,
            )
        )
        removed = aliased(SqlConversationLabel)
        query = select(SqlConversationLabel.conversation_id).where(
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id.in_(select(subtree.c.id)),
            SqlConversationLabel.key == ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY,
            ~select(removed.conversation_id)
            .where(
                removed.workspace_id == current_workspace_id(),
                removed.conversation_id == SqlConversationLabel.conversation_id,
                removed.key == ARCHIVE_REMOVED_WORKTREE_LABEL_KEY,
            )
            .exists(),
        )
        with self._conv_session("has_unresolved_worktree_hold") as session:
            return session.execute(query.limit(1)).first() is not None

    def claim_archive_close(
        self,
        conversation_id: str,
        revision: int,
        token: str,
        *,
        claimed_at: int,
        stale_before: int,
    ) -> ArchiveCloseClaimResult:
        """Lease one current archive-close request using a conditional UPDATE."""
        workspace_id = current_workspace_id()
        claim_available = or_(
            SqlConversation.archive_close_claim_token.is_(None),
            SqlConversation.archive_close_claimed_at.is_(None),
            SqlConversation.archive_close_claimed_at < stale_before,
        )
        with self._conv_session("claim_archive_close") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.id == conversation_id,
                        SqlConversation.archived.is_(True),
                        SqlConversation.archive_revision == revision,
                        SqlConversation.archive_close_requested_revision == revision,
                        or_(
                            SqlConversation.archive_close_completed_revision.is_(None),
                            SqlConversation.archive_close_completed_revision != revision,
                        ),
                        claim_available,
                    )
                    .values(
                        archive_close_claim_token=token,
                        archive_close_claimed_at=claimed_at,
                        archive_close_last_error=None,
                    )
                ),
            )
            if result.rowcount > 0:
                return "claimed"
            row = session.get(SqlConversation, (workspace_id, conversation_id))
            if row is None:
                return "not_found"
            current = (
                row.archived
                and row.archive_revision == revision
                and row.archive_close_requested_revision == revision
                and row.archive_close_completed_revision != revision
            )
            return "busy" if current else "stale"

    def complete_archive_close(
        self,
        conversation_id: str,
        revision: int,
        token: str,
    ) -> bool:
        """Commit success only while the same archive revision and lease remain."""
        with self._conv_session("complete_archive_close") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.archived.is_(True),
                        SqlConversation.archive_revision == revision,
                        SqlConversation.archive_close_requested_revision == revision,
                        SqlConversation.archive_close_claim_token == token,
                    )
                    .values(
                        archive_close_completed_revision=revision,
                        archive_close_claim_token=None,
                        archive_close_claimed_at=None,
                        archive_close_last_error=None,
                    )
                ),
            )
            return result.rowcount > 0

    def renew_archive_close_claim(
        self,
        conversation_id: str,
        token: str,
        *,
        claimed_at: int,
    ) -> bool:
        """Renew a root lease, including while unarchive waits for cleanup."""
        with self._conv_session("renew_archive_close_claim") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.archive_close_claim_token == token,
                    )
                    .values(archive_close_claimed_at=claimed_at)
                ),
            )
            return result.rowcount > 0

    def release_archive_close_claim(
        self,
        conversation_id: str,
        revision: int,
        token: str,
        *,
        error: str | None = None,
    ) -> bool:
        """Return retryable work to the queue without clearing its request."""
        del revision  # token identity remains valid after an unarchive supersedes revision
        detail = error[:512] if error else None
        with self._conv_session("release_archive_close_claim") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.archive_close_claim_token == token,
                    )
                    .values(
                        archive_close_claim_token=None,
                        archive_close_claimed_at=None,
                        archive_close_last_error=detail,
                    )
                ),
            )
            return result.rowcount > 0

    def clear_stale_archive_close_claim(
        self,
        conversation_id: str,
        *,
        stale_before: int,
    ) -> bool:
        """Release a dead worker's fence left behind across an unarchive.

        Separate from :meth:`claim_archive_close` on purpose: a claim leases
        CURRENT close work, so it must require ``archived`` and a matching
        revision, and must never mint close work on an unarchived row. This
        clear is the reverse — it only fires where no current request is
        outstanding (unarchived/superseded, or otherwise no longer current),
        so it can never create or move a lease, only drop a dead one.

        Keyed on staleness (``archive_close_claimed_at < stale_before``, the
        same notion ``claim_archive_close`` uses), not mere presence, so a
        live worker that keeps renewing via :meth:`renew_archive_close_claim`
        never matches. A still-current archived request is refused even when
        stale-looking: its recovery is a reclaiming ``claim_archive_close``
        (which transfers ownership to a live worker), and clearing the token
        there would not even lift the user-work fence (an archived row with
        ``requested == revision`` stays fenced) while destroying lease
        accountability.

        No in-scope caller yet: the natural caller is the user-work fence in
        ``omnigent/server/routes/sessions/routes_events.py``
        (``_archive_blocks_external_user_work``), which should attempt this
        clear — with ``stale_before = now - ARCHIVE_CLOSE_CLAIM_STALE_AFTER_S``
        — when it observes ``archive_close_claimed`` on a scope whose request
        is no longer current, then re-read before fencing.
        """
        with self._conv_session("clear_stale_archive_close_claim") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.archive_close_claim_token.is_not(None),
                        or_(
                            SqlConversation.archive_close_claimed_at.is_(None),
                            SqlConversation.archive_close_claimed_at < stale_before,
                        ),
                        # No current request outstanding: unarchived, superseded
                        # (the request is gone or trails the archive revision),
                        # or already completed. A still-current archived request
                        # is deliberately excluded (see docstring).
                        or_(
                            SqlConversation.archived.is_(False),
                            SqlConversation.archive_close_requested_revision.is_(None),
                            SqlConversation.archive_close_requested_revision
                            != SqlConversation.archive_revision,
                            SqlConversation.archive_close_completed_revision
                            == SqlConversation.archive_close_requested_revision,
                        ),
                    )
                    .values(
                        archive_close_claim_token=None,
                        archive_close_claimed_at=None,
                        archive_close_last_error="stale_claim_cleared",
                    )
                ),
            )
            return result.rowcount > 0

    def finalize_archive_close(self, conversation_id: str, revision: int) -> bool:
        """Complete a root request only if its archive revision is still current."""
        with self._conv_session("finalize_archive_close") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.archived.is_(True),
                        SqlConversation.archive_revision == revision,
                        SqlConversation.archive_close_requested_revision == revision,
                    )
                    .values(
                        archive_close_completed_revision=revision,
                        archive_close_claim_token=None,
                        archive_close_claimed_at=None,
                        archive_close_last_error=None,
                    )
                ),
            )
            return result.rowcount > 0

    def complete_archive_descendants(self, conversation_id: str, revision: int) -> None:
        """Mark cascaded generations released while leaving root cleanup retryable."""
        from omnigent.stores.conversation_store import archive_cascade_members

        with self._conv_session("complete_archive_descendants") as session:
            root = session.get(SqlConversation, (current_workspace_id(), conversation_id))
            if root is None or not root.archived or root.archive_revision != revision:
                return
            root_labels = _fetch_labels(session, conversation_id)
            members = archive_cascade_members(_to_conversation(root, None, root_labels))
            for child_id, child_revision in members.items():
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == child_id,
                        SqlConversation.archived.is_(True),
                        SqlConversation.archive_revision == child_revision,
                    )
                    .values(archive_close_completed_revision=child_revision)
                )

    def _load_locked_conversation(
        self,
        session: Session,
        conversation_id: str,
    ) -> SqlConversation | None:
        """Load one conversation row using a current locking read on row-locking backends."""
        stmt = select(SqlConversation).where(
            SqlConversation.workspace_id == current_workspace_id(),
            SqlConversation.id == conversation_id,
        )
        if self._supports_for_update:
            stmt = stmt.with_for_update()
        return session.scalar(stmt.execution_options(populate_existing=True))

    def _load_subtree_cancel_targets(
        self,
        session: Session,
        root_id: str,
        root_generation: int,
        *,
        for_update: bool = False,
    ) -> list[SqlSubtreeCancelTarget]:
        stmt = (
            select(SqlSubtreeCancelTarget)
            .where(
                SqlSubtreeCancelTarget.workspace_id == current_workspace_id(),
                SqlSubtreeCancelTarget.root_id == root_id,
                SqlSubtreeCancelTarget.root_generation == root_generation,
            )
            .order_by(SqlSubtreeCancelTarget.depth, SqlSubtreeCancelTarget.target_id)
        )
        if for_update and self._supports_for_update:
            stmt = stmt.with_for_update()
        return list(session.scalars(stmt.execution_options(populate_existing=True)))

    def install_subtree_cancel(
        self,
        root_id: str,
        *,
        requested_by: str | None = None,
        now: int | None = None,
    ) -> SubtreeCancelInstallResult:
        """Atomically fence *root_id*'s subtree and install or join an active cancel op."""
        ts = now if now is not None else now_epoch()
        ws = current_workspace_id()

        def write(ap_sess: Session) -> SubtreeCancelInstallResult:
            ancestors: list[str] = []
            ancestor_parents: dict[str, str | None] = {}
            cursor_id: str | None = root_id
            while cursor_id is not None and cursor_id not in ancestor_parents:
                row = ap_sess.get(SqlConversation, (ws, cursor_id))
                if row is None:
                    if cursor_id == root_id:
                        raise ConversationNotFoundError(f"conversation {root_id!r} does not exist")
                    break
                ancestors.append(cursor_id)
                ancestor_parents[cursor_id] = row.parent_conversation_id
                cursor_id = row.parent_conversation_id
            if cursor_id is not None and cursor_id in ancestor_parents:
                raise OmnigentError(
                    "Conversation ancestry contains a cycle",
                    code=ErrorCode.CONFLICT,
                )

            # Lock lineage root-first via current locking reads so MySQL REPEATABLE READ
            # sees the latest committed fence state and ancestry.
            root_row: SqlConversation | None = None
            for aid in reversed(ancestors):
                locked = self._load_locked_conversation(ap_sess, aid)
                if locked is None or locked.parent_conversation_id != ancestor_parents[aid]:
                    raise OmnigentError(
                        "Conversation ancestry changed; retry subtree cancel",
                        code=ErrorCode.CONFLICT,
                    )
                if aid == root_id:
                    root_row = locked

            if root_row is None:
                raise ConversationNotFoundError(f"conversation {root_id!r} does not exist")

            # Decide join vs install only after acquiring row locks, using current locking reads.
            if root_row.cancel_fenced_generation is not None:
                active_ops_stmt = (
                    select(SqlSubtreeCancelOp)
                    .where(
                        SqlSubtreeCancelOp.workspace_id == ws,
                        SqlSubtreeCancelOp.state == "active",
                    )
                    .order_by(SqlSubtreeCancelOp.root_id, SqlSubtreeCancelOp.root_generation)
                )
                if self._supports_for_update:
                    active_ops_stmt = active_ops_stmt.with_for_update()
                active_ops = list(
                    ap_sess.scalars(active_ops_stmt.execution_options(populate_existing=True))
                )
                active_op_map = {(op.root_id, op.root_generation): op for op in active_ops}
                if active_op_map:
                    target_stmt = (
                        select(SqlSubtreeCancelTarget)
                        .where(
                            SqlSubtreeCancelTarget.workspace_id == ws,
                            SqlSubtreeCancelTarget.target_id == root_id,
                        )
                        .order_by(
                            SqlSubtreeCancelTarget.target_generation.desc(),
                            SqlSubtreeCancelTarget.root_generation.desc(),
                        )
                    )
                    if self._supports_for_update:
                        target_stmt = target_stmt.with_for_update()
                    for cand in ap_sess.scalars(
                        target_stmt.execution_options(populate_existing=True)
                    ):
                        active_op = active_op_map.get((cand.root_id, cand.root_generation))
                        if active_op is not None:
                            targets = self._load_subtree_cancel_targets(
                                ap_sess,
                                active_op.root_id,
                                active_op.root_generation,
                                for_update=True,
                            )
                            return SubtreeCancelInstallResult(
                                op=_to_subtree_cancel_op(active_op, targets),
                                joined=True,
                            )

            members: list[tuple[SqlConversation, int]] = [(root_row, 0)]
            seen: set[str] = {root_row.id}
            frontier: list[str] = [root_row.id]
            depth = 0
            while frontier:
                depth += 1
                level_query = (
                    select(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == ws,
                        SqlConversation.parent_conversation_id.in_(frontier),
                    )
                    .order_by(SqlConversation.id)
                )
                if self._supports_for_update:
                    level_query = level_query.with_for_update()
                children = list(
                    ap_sess.scalars(level_query.execution_options(populate_existing=True))
                )
                next_frontier: list[str] = []
                for child in children:
                    if child.id in seen:
                        continue
                    seen.add(child.id)
                    next_frontier.append(child.id)
                    members.append((child, depth))
                frontier = next_frontier

            for member, _ in members:
                member.cancel_generation = (member.cancel_generation or 0) + 1
                member.cancel_fenced_generation = member.cancel_generation

            op_row = SqlSubtreeCancelOp(
                workspace_id=ws,
                root_id=root_row.id,
                root_generation=root_row.cancel_generation,
                state="active",
                requested_by=requested_by[:256] if requested_by else None,
                claim_token=None,
                claimed_at=None,
                created_at=ts,
                settled_at=None,
            )
            ap_sess.add(op_row)
            target_rows: list[SqlSubtreeCancelTarget] = []
            for member, member_depth in members:
                target_row = SqlSubtreeCancelTarget(
                    workspace_id=ws,
                    root_id=root_row.id,
                    root_generation=root_row.cancel_generation,
                    target_id=member.id,
                    parent_id=member.parent_conversation_id,
                    depth=member_depth,
                    target_generation=member.cancel_generation,
                    state="pending",
                    attempts=0,
                    next_attempt_at=ts,
                    last_status=None,
                    last_detail=None,
                    owner_id=None,
                    updated_at=ts,
                )
                ap_sess.add(target_row)
                target_rows.append(target_row)
            ap_sess.flush()
            return SubtreeCancelInstallResult(
                op=_to_subtree_cancel_op(op_row, target_rows),
                joined=False,
            )

        return run_write_transaction(
            self._conv_session_immediate,
            "install_subtree_cancel",
            write,
        )

    def get_subtree_cancel_op(
        self,
        root_id: str,
        root_generation: int,
    ) -> SubtreeCancelOp | None:
        """Return one persisted subtree cancel operation with its targets."""
        ws = current_workspace_id()
        with self._conv_session("get_subtree_cancel_op") as session:
            op_row = session.get(SqlSubtreeCancelOp, (ws, root_id, root_generation))
            if op_row is None:
                return None
            targets = self._load_subtree_cancel_targets(session, root_id, root_generation)
            return _to_subtree_cancel_op(op_row, targets)

    def list_active_subtree_cancel_ops(self, *, limit: int = 200) -> list[SubtreeCancelOp]:
        """List active subtree cancel operations in the current workspace."""
        ws = current_workspace_id()
        with self._conv_session("list_active_subtree_cancel_ops") as session:
            op_rows = list(
                session.scalars(
                    select(SqlSubtreeCancelOp)
                    .where(
                        SqlSubtreeCancelOp.workspace_id == ws,
                        SqlSubtreeCancelOp.state == "active",
                    )
                    .order_by(
                        SqlSubtreeCancelOp.created_at,
                        SqlSubtreeCancelOp.root_id,
                        SqlSubtreeCancelOp.root_generation,
                    )
                    .limit(limit)
                )
            )
            results: list[SubtreeCancelOp] = []
            for op_row in op_rows:
                targets = self._load_subtree_cancel_targets(
                    session, op_row.root_id, op_row.root_generation
                )
                results.append(_to_subtree_cancel_op(op_row, targets))
            return results

    def active_subtree_cancel_workspaces(self) -> set[int]:
        """Return workspace ids holding at least one active subtree cancel operation."""
        with self._conv_session("active_subtree_cancel_workspaces") as session:
            return set(
                session.scalars(
                    select(SqlSubtreeCancelOp.workspace_id)
                    .where(SqlSubtreeCancelOp.state == "active")
                    .distinct()
                )
            )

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
        ws = current_workspace_id()
        claim_available = or_(
            SqlSubtreeCancelOp.claim_token.is_(None),
            SqlSubtreeCancelOp.claimed_at.is_(None),
            SqlSubtreeCancelOp.claimed_at < stale_before,
        )
        with self._conv_session("claim_subtree_cancel_op") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlSubtreeCancelOp)
                    .where(
                        SqlSubtreeCancelOp.workspace_id == ws,
                        SqlSubtreeCancelOp.root_id == root_id,
                        SqlSubtreeCancelOp.root_generation == root_generation,
                        SqlSubtreeCancelOp.state == "active",
                        claim_available,
                    )
                    .values(
                        claim_token=token,
                        claimed_at=claimed_at,
                    )
                ),
            )
            if result.rowcount > 0:
                return "claimed"
            row = session.get(SqlSubtreeCancelOp, (ws, root_id, root_generation))
            if row is None:
                return "not_found"
            return "busy" if row.state == "active" else "stale"

    def renew_subtree_cancel_claim(
        self,
        root_id: str,
        root_generation: int,
        token: str,
        *,
        claimed_at: int,
    ) -> bool:
        """Renew the coordinator lease while *token* still holds it."""
        with self._conv_session("renew_subtree_cancel_claim") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlSubtreeCancelOp)
                    .where(
                        SqlSubtreeCancelOp.workspace_id == current_workspace_id(),
                        SqlSubtreeCancelOp.root_id == root_id,
                        SqlSubtreeCancelOp.root_generation == root_generation,
                        SqlSubtreeCancelOp.state == "active",
                        SqlSubtreeCancelOp.claim_token == token,
                    )
                    .values(claimed_at=claimed_at)
                ),
            )
            return result.rowcount > 0

    def release_subtree_cancel_claim(
        self,
        root_id: str,
        root_generation: int,
        token: str,
    ) -> bool:
        """Release the coordinator lease when *token* still holds it."""
        with self._conv_session("release_subtree_cancel_claim") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlSubtreeCancelOp)
                    .where(
                        SqlSubtreeCancelOp.workspace_id == current_workspace_id(),
                        SqlSubtreeCancelOp.root_id == root_id,
                        SqlSubtreeCancelOp.root_generation == root_generation,
                        SqlSubtreeCancelOp.claim_token == token,
                    )
                    .values(claim_token=None, claimed_at=None)
                ),
            )
            return result.rowcount > 0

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
        ws = current_workspace_id()
        ts = updated_at if updated_at is not None else now_epoch()

        def write(ap_sess: Session) -> SubtreeCancelTarget | None:
            # Lock the op row before the target row (ops -> targets order) and verify
            # active state plus claim ownership so a superseded executor cannot mutate state.
            op_stmt = select(SqlSubtreeCancelOp).where(
                SqlSubtreeCancelOp.workspace_id == ws,
                SqlSubtreeCancelOp.root_id == root_id,
                SqlSubtreeCancelOp.root_generation == root_generation,
            )
            if self._supports_for_update:
                op_stmt = op_stmt.with_for_update()
            op_row = ap_sess.scalar(op_stmt.execution_options(populate_existing=True))
            if op_row is None or op_row.state != "active":
                return None
            if claim_token is not None and op_row.claim_token != claim_token:
                return None

            stmt = select(SqlSubtreeCancelTarget).where(
                SqlSubtreeCancelTarget.workspace_id == ws,
                SqlSubtreeCancelTarget.root_id == root_id,
                SqlSubtreeCancelTarget.root_generation == root_generation,
                SqlSubtreeCancelTarget.target_id == target_id,
            )
            if self._supports_for_update:
                stmt = stmt.with_for_update()
            row = ap_sess.scalar(stmt.execution_options(populate_existing=True))
            if row is None:
                return None
            row.state = state
            if attempts is not None:
                row.attempts = attempts
            if next_attempt_at is not None:
                row.next_attempt_at = next_attempt_at
            if last_status is not None:
                row.last_status = last_status
            if last_detail is not None:
                row.last_detail = last_detail[:512]
            if owner_id is not None:
                row.owner_id = owner_id
            row.updated_at = ts
            ap_sess.flush()
            return _to_subtree_cancel_target(row)

        return run_write_transaction(
            self._conv_session_immediate,
            "update_subtree_cancel_target",
            write,
        )

    def settle_subtree_cancel_op(
        self,
        root_id: str,
        root_generation: int,
        *,
        claim_token: str | None = None,
        now: int | None = None,
    ) -> SubtreeCancelOp | None:
        """Settle an active operation once all targets are terminal and lift uncovered fences."""
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()

        def write(ap_sess: Session) -> SubtreeCancelOp | None:
            initial_targets = self._load_subtree_cancel_targets(ap_sess, root_id, root_generation)
            if not initial_targets:
                op_check = ap_sess.get(SqlSubtreeCancelOp, (ws, root_id, root_generation))
                if op_check is None:
                    return None

            member_ids = [t.target_id for t in initial_targets]
            # Lock member conversation rows in tree order (depth, target_id) first via
            # current locking reads, preserving conversations -> ops -> targets order.
            locked_members: dict[str, SqlConversation] = {}
            for member_id in member_ids:
                member_row = self._load_locked_conversation(ap_sess, member_id)
                if member_row is not None:
                    locked_members[member_id] = member_row

            # Lock our op plus all currently active ops in deterministic (root_id, root_generation)
            # order via current locking reads so MySQL REPEATABLE READ observes settled peers.
            ops_stmt = (
                select(SqlSubtreeCancelOp)
                .where(
                    SqlSubtreeCancelOp.workspace_id == ws,
                    or_(
                        SqlSubtreeCancelOp.state == "active",
                        and_(
                            SqlSubtreeCancelOp.root_id == root_id,
                            SqlSubtreeCancelOp.root_generation == root_generation,
                        ),
                    ),
                )
                .order_by(SqlSubtreeCancelOp.root_id, SqlSubtreeCancelOp.root_generation)
            )
            if self._supports_for_update:
                ops_stmt = ops_stmt.with_for_update()
            locked_ops = list(ap_sess.scalars(ops_stmt.execution_options(populate_existing=True)))
            op_row = next(
                (
                    o
                    for o in locked_ops
                    if o.root_id == root_id and o.root_generation == root_generation
                ),
                None,
            )
            if op_row is None:
                return None

            targets = self._load_subtree_cancel_targets(
                ap_sess, root_id, root_generation, for_update=True
            )
            if op_row.state != "active":
                return _to_subtree_cancel_op(op_row, targets)
            if claim_token is not None and op_row.claim_token != claim_token:
                return _to_subtree_cancel_op(op_row, targets)
            if not all(target.state in SUBTREE_CANCEL_TERMINAL_STATES for target in targets):
                return _to_subtree_cancel_op(op_row, targets)

            op_row.state = (
                "completed"
                if all(target.state in SUBTREE_CANCEL_CLEAN_STATES for target in targets)
                else "partial"
            )
            op_row.settled_at = ts
            op_row.claim_token = None
            op_row.claimed_at = None
            ap_sess.flush()

            other_active_keys = {
                (o.root_id, o.root_generation)
                for o in locked_ops
                if o.state == "active"
                and (o.root_id != root_id or o.root_generation != root_generation)
            }
            still_covered: set[str] = set()
            if member_ids and other_active_keys:
                cov_stmt = (
                    select(
                        SqlSubtreeCancelTarget.root_id,
                        SqlSubtreeCancelTarget.root_generation,
                        SqlSubtreeCancelTarget.target_id,
                    )
                    .where(
                        SqlSubtreeCancelTarget.workspace_id == ws,
                        SqlSubtreeCancelTarget.target_id.in_(member_ids),
                    )
                    .order_by(
                        SqlSubtreeCancelTarget.root_id,
                        SqlSubtreeCancelTarget.root_generation,
                        SqlSubtreeCancelTarget.target_id,
                    )
                )
                if self._supports_for_update:
                    cov_stmt = cov_stmt.with_for_update()
                for cov_root, cov_gen, cov_tid in ap_sess.execute(cov_stmt).all():
                    if (cov_root, cov_gen) in other_active_keys:
                        still_covered.add(cov_tid)

            for member_id in member_ids:
                if member_id in still_covered:
                    continue
                member_row = locked_members.get(member_id)
                if member_row is not None:
                    member_row.cancel_fenced_generation = None
            ap_sess.flush()
            return _to_subtree_cancel_op(op_row, targets)

        return run_write_transaction(
            self._conv_session_immediate,
            "settle_subtree_cancel_op",
            write,
        )

    def release_conversation_deletion(self, conversation_id: str, token: str) -> bool:
        """Clear a claim only when the opaque owner token still matches."""
        with self._conv_session("release_conversation_deletion") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.deletion_claim_token == token,
                    )
                    .values(deletion_claim_token=None, deletion_claimed_at=None)
                ),
            )
            return result.rowcount > 0

    def renew_conversation_deletion(
        self,
        conversation_id: str,
        token: str,
        *,
        claimed_at: int,
    ) -> bool:
        """Refresh the lease timestamp without reviving a superseded token."""
        with self._conv_session("renew_conversation_deletion") as session:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.deletion_claim_token == token,
                    )
                    .values(deletion_claimed_at=claimed_at)
                ),
            )
            return result.rowcount > 0

    def set_archive_lock(
        self,
        conversation_id: str,
        locked: bool,
        *,
        updated_at: int,
        stale_before: int,
    ) -> ArchiveLockWriteResult:
        """Write archive protection in the same row transaction as the claim gate."""
        workspace_id = current_workspace_id()
        claim_available = or_(
            SqlConversation.deletion_claim_token.is_(None),
            SqlConversation.deletion_claimed_at.is_(None),
            SqlConversation.deletion_claimed_at < stale_before,
        )
        with self._conv_session("set_archive_lock") as session:
            # Even when no stale claim exists, this no-op row write serializes
            # with a competing claim UPDATE on Postgres and SQLite.
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.id == conversation_id,
                        claim_available,
                    )
                    .values(
                        archive_locked=locked,
                        deletion_claim_token=None,
                        deletion_claimed_at=None,
                    )
                ),
            )
            if result.rowcount == 0:
                row = session.get(SqlConversation, (workspace_id, conversation_id))
                return "not_found" if row is None else "busy"
            if locked:
                _upsert_labels(
                    session,
                    conversation_id,
                    {ARCHIVE_LOCK_LABEL_KEY: "1"},
                    updated_at,
                )
            else:
                session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key == ARCHIVE_LOCK_LABEL_KEY,
                    )
                )
            return "updated"

    def set_session_state(
        self,
        conversation_id: str,
        state: dict[str, Any],
    ) -> None:
        """
        Persist policy session state while preserving the reserved Plan key.

        Writes the encoded object to conversation metadata. The internal Plan
        snapshot is retained but never exposed through the caller's *state*.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param state: The complete session-state dict to persist.
        """

        def write(session: Session) -> None:
            q = select(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == conversation_id,
            )
            if self._meta_supports_for_update:
                q = q.with_for_update()
            meta = session.scalars(q).first()
            if meta is not None:
                _, todos = _decode_session_state(meta.session_state)
                meta.session_state = _encode_session_state(state, todos)

        run_write_transaction(self._session_immediate, "set_session_state", write)

    def set_session_usage(
        self,
        conversation_id: str,
        usage: dict[str, Any],
    ) -> None:
        """
        Persist the cumulative LLM token usage for a conversation.

        Serializes *usage* as JSON and writes it to the
        ``session_usage`` column on the ``conversations`` table.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param usage: The complete usage dict to persist, e.g.
            ``{"input_tokens": 1500, "output_tokens": 350,
            "total_tokens": 1850}``. May carry a nested ``"by_model"``
            sub-dict (per-model token/cost buckets), hence ``Any``.
        """
        import json

        encoded_usage = json.dumps(usage)

        def write(session: Session) -> None:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(session_usage=encoded_usage)
            )

        run_write_transaction(self._session_immediate, "set_session_usage", write)

    def set_provider_usage_limits(
        self,
        conversation_id: str,
        snapshot: dict[str, Any] | None,
    ) -> None:
        """Persist or clear the latest provider allowance snapshot."""
        payload = json.dumps(snapshot, separators=(",", ":")) if snapshot is not None else None
        with self._session("set_provider_usage_limits") as session:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(provider_usage_limits=payload)
            )

    def set_session_todos(
        self,
        conversation_id: str,
        todos: list[dict[str, Any]],
    ) -> SessionTodosUpdate | None:
        """Store a validated Plan snapshot in metadata; empty clears it.

        :returns: The accepted update and its previous snapshot, or ``None`` if missing.
        """
        validated = validate_session_todos(todos)

        def write(session: Session) -> SessionTodosUpdate | None:
            q = select(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == conversation_id,
            )
            if self._meta_supports_for_update:
                q = q.with_for_update()
            meta = session.scalars(q).first()
            if meta is None:
                return None
            state, previous = _decode_session_state(meta.session_state)
            meta.session_state = _encode_session_state(state, validated)
            return SessionTodosUpdate(id=uuid.uuid4().hex, previous=previous)

        return run_write_transaction(self._session_immediate, "set_session_todos", write)

    def _lock_session_family(self, session: Session, family_id: str) -> SqlPreference:
        """Keep the family lock after its original session is deleted."""
        # ponytail: one retained lock per family; reclaim only with
        # coordinated deletion and admission across split databases.
        from sqlalchemy.dialects.mysql import insert as mysql_insert
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        values = {
            "workspace_id": current_workspace_id(),
            "user_id": "__session_families__",
            "key": family_id,
            "value": "{}",
        }
        dialect = self._engine.dialect.name
        if dialect == "mysql":
            statement = (
                mysql_insert(SqlPreference).values(**values).on_duplicate_key_update(key=family_id)
            )
        elif dialect == "sqlite":
            statement = sqlite_insert(SqlPreference).values(**values).on_conflict_do_nothing()
        else:
            statement = pg_insert(SqlPreference).values(**values).on_conflict_do_nothing()
        session.execute(statement)
        return session.execute(
            select(SqlPreference)
            .where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.user_id == "__session_families__",
                SqlPreference.key == family_id,
            )
            .with_for_update()
        ).scalar_one()

    def _family_member_ids(self, session: Session, family_id: str) -> list[str]:
        ids = list(
            session.scalars(
                select(SqlConversationMetadata.id)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.family_id == family_id,
                )
                .order_by(SqlConversationMetadata.id)
                .limit(MAX_SESSION_FAMILY_MEMBERS + 1)
            )
        )
        if len(ids) > MAX_SESSION_FAMILY_MEMBERS:
            raise OmnigentError("Session family is too large", code=ErrorCode.CONFLICT)
        return ids

    def _conversation_storage_id(self, conversation_id: str) -> str:
        """
        Return the stored id of a session that callers or labels name.

        Rows are keyed by stored ids. The default returns *conversation_id*
        unchanged; a store whose readers return sessions under other ids
        overrides this to map them back before an id is used as a row key.

        :param conversation_id: A session id as callers see it, e.g. a
            ``CREATED_BY_SESSION_LABEL_KEY`` value.
        :returns: The id rows are stored under.
        """
        return conversation_id

    def _public_conversation_id(self, stored: str) -> str:
        """Return the public id of a stored session; stores that map ids override this."""
        return stored

    def get_session_family(self, session_id: str) -> list[Conversation]:
        source = self.get_conversation(session_id)
        if source is None:
            return []
        family_id = source.family_id
        if family_id is None:
            return [source]
        return self.get_session_families([family_id])[family_id]

    def get_session_families(self, family_ids: list[str]) -> dict[str, list[Conversation]]:
        families: dict[str, list[Conversation]] = {family_id: [] for family_id in family_ids}
        if not families:
            return families
        for family_batch in batched(families, _FAMILY_READ_BATCH_SIZE):
            with self._session("read_session_families") as session:
                rows = session.execute(
                    select(SqlConversationMetadata.id, SqlConversationMetadata.family_id)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.family_id.in_(family_batch),
                    )
                    .order_by(SqlConversationMetadata.family_id, SqlConversationMetadata.id)
                    .limit(len(family_batch) * MAX_SESSION_FAMILY_MEMBERS + 1)
                ).all()
            members = self.get_conversations([row.id for row in rows])
            for row in rows:
                if row.id in members:
                    families[row.family_id].append(members[row.id])
        for family_id, family in families.items():
            if len(family) > MAX_SESSION_FAMILY_MEMBERS:
                raise OmnigentError("Session family is too large", code=ErrorCode.CONFLICT)
            family.sort(key=lambda member: (member.id != family_id, member.created_at, member.id))
        return families

    def add_new_sibling(
        self, source_id: str, session_id: str, *, user_id: str | None, move_existing: bool = False
    ) -> None:
        source = self.get_conversation(source_id)
        if source is None:
            raise ConversationNotFoundError(source_id)
        family_id = source.family_id or self._conversation_storage_id(source.id)
        target = self.get_conversation(session_id) if move_existing else None
        if source.family_id is None:
            with self._session("prepare_sibling_membership") as session:
                members = self._family_member_ids(session, family_id)
                if members and source_id not in members:
                    family_id = uuid.uuid4().hex
        pin_key = pinned_label_key(user_id)
        family_pin_key = family_pinned_label_key(user_id)

        def copy_labels(
            labels_session: Session,
            member_ids: list[str],
            *,
            label_source_id: str,
            promote_pin: bool,
            project_id: str | None,
        ) -> None:
            if move_existing:
                labels_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == session_id,
                        SqlConversationLabel.key == family_pin_key,
                    )
                )
            source_labels = _fetch_labels(
                labels_session, label_source_id, keys=(PROJECT_LABEL_KEY, pin_key, family_pin_key)
            )
            updates: dict[str, str] = {}
            if project_id is None and PROJECT_LABEL_KEY in source_labels:
                updates[PROJECT_LABEL_KEY] = source_labels[PROJECT_LABEL_KEY]
            else:
                labels_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id.in_(member_ids),
                        SqlConversationLabel.key == PROJECT_LABEL_KEY,
                    )
                )
            if promote_pin and pin_key in source_labels:
                updates[family_pin_key] = source_labels[pin_key]
                labels_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == label_source_id,
                        SqlConversationLabel.key == pin_key,
                    )
                )
            elif family_pin_key in source_labels:
                updates[family_pin_key] = source_labels[family_pin_key]
            if updates:
                for member_id in member_ids:
                    _upsert_prepared_labels(labels_session, member_id, updates, now_epoch())

        def write(session: Session) -> None:
            lock_ids = {family_id}
            if move_existing:
                lock_ids.update(
                    key
                    for key in (source_id, session_id, target.family_id if target else None)
                    if key
                )
            locks = {key: self._lock_session_family(session, key) for key in sorted(lock_ids)}
            family_lock = locks[family_id]
            source_meta = session.get(
                SqlConversationMetadata, (current_workspace_id(), source_id), with_for_update=True
            )
            target_meta = session.get(
                SqlConversationMetadata, (current_workspace_id(), session_id), with_for_update=True
            )
            if source_meta is None or target_meta is None:
                raise ConversationNotFoundError(source_id if source_meta is None else session_id)
            with self._profile_label_session(session) as labels_session:
                source_row = labels_session.get(
                    SqlConversation, (current_workspace_id(), source_id), with_for_update=True
                )
                target_row = labels_session.get(
                    SqlConversation, (current_workspace_id(), session_id), with_for_update=True
                )
                if (
                    source_row is None
                    or target_row is None
                    or source_row.archived
                    or target_row.archived
                    or source_row.parent_conversation_id is not None
                    or target_row.parent_conversation_id is not None
                    or (not move_existing and target_meta.family_id is not None)
                    or (
                        move_existing
                        and target_meta.family_id != (target.family_id if target else None)
                    )
                    or source_meta.family_id not in (source.family_id, family_id)
                    or (
                        move_existing
                        and any(
                            row.labels.get(SIDE_CHAT_LABEL_KEY) for row in (source, target) if row
                        )
                    )
                ):
                    raise OmnigentError(
                        "Sibling source is no longer available", code=ErrorCode.CONFLICT
                    )
                members = self._family_member_ids(session, family_id)
                if source_meta.family_id is None and members:
                    raise OmnigentError(
                        "This session ID is still used by another family",
                        code=ErrorCode.CONFLICT,
                    )
                if len(set(members) | {source_id, session_id}) > MAX_SESSION_FAMILY_MEMBERS:
                    raise OmnigentError(
                        f"A family supports up to {MAX_SESSION_FAMILY_MEMBERS} sessions",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if self._conv_engine is self._engine:
                    copy_labels(
                        labels_session,
                        [source_id, session_id],
                        label_source_id=source_id,
                        promote_pin=source_meta.family_id is None,
                        project_id=source_meta.project_id,
                    )
            if self._conv_engine is not self._engine and source_meta.family_id is None:
                family_lock.value = "pending_initial_labels"
            target_meta.project_id = source_meta.project_id
            source_meta.family_id = family_id
            target_meta.family_id = family_id

        run_write_transaction(self._session_immediate, "create_sibling_membership", write)
        if self._conv_engine is not self._engine:
            # Commit membership before moving pins in a separate database.
            def finish_labels(session: Session) -> None:
                family_lock = self._lock_session_family(session, family_id)
                source_meta = session.get(
                    SqlConversationMetadata, (current_workspace_id(), source_id)
                )
                members = self._family_member_ids(session, family_id)
                if source_meta is None or source_id not in members or session_id not in members:
                    raise OmnigentError(
                        "Sibling source is no longer available", code=ErrorCode.CONFLICT
                    )
                initialize_labels = family_lock.value == "pending_initial_labels"
                with self._profile_label_session(session) as labels_session:
                    copy_labels(
                        labels_session,
                        members if initialize_labels else [session_id],
                        label_source_id=family_id
                        if initialize_labels and family_id in members
                        else source_id,
                        promote_pin=initialize_labels,
                        project_id=source_meta.project_id,
                    )
                # Clear only after the separate label transaction commits.
                family_lock.value = "{}"

            run_write_transaction(self._session_immediate, "copy_sibling_labels", finish_labels)

    def set_session_nest(
        self, session_id: str, source_id: str | None, *, user_id: str | None
    ) -> None:
        if source_id == session_id:
            return
        if source_id is not None:
            self.add_new_sibling(source_id, session_id, user_id=user_id, move_existing=True)
            return
        source = self.get_conversation(session_id)
        if source is None:
            raise ConversationNotFoundError(session_id)
        if (
            source.archived
            or source.parent_conversation_id
            or source.labels.get(SIDE_CHAT_LABEL_KEY)
        ):
            raise OmnigentError(
                "Only active independent sessions can leave a nest", code=ErrorCode.INVALID_INPUT
            )

        def write(session: Session) -> None:
            self._lock_session_family(session, source.family_id or session_id)
            meta = session.get(
                SqlConversationMetadata, (current_workspace_id(), session_id), with_for_update=True
            )
            if meta is None or meta.family_id != source.family_id:
                raise OmnigentError(
                    "Session family changed; retry the move", code=ErrorCode.CONFLICT
                )
            meta.family_id = None
            with self._profile_label_session(
                session, operation="move_session_nest"
            ) as labels_session:
                labels_session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == session_id,
                        SqlConversationLabel.key == family_pinned_label_key(user_id),
                    )
                )

        run_write_transaction(self._session_immediate, "move_session_nest", write)

    def set_family_pin(self, session_id: str, value: str, *, user_id: str | None) -> None:
        source = self.get_conversation(session_id)
        if source is None or source.family_id is None:
            raise OmnigentError("Session has no family", code=ErrorCode.INVALID_INPUT)
        family_id = source.family_id

        def write(session: Session) -> None:
            self._lock_session_family(session, family_id)
            ids = self._family_member_ids(session, family_id)
            with self._profile_label_session(session) as labels_session:
                self._require_family_representative(labels_session, ids, session_id, family_id)
                self._write_family_pin(labels_session, ids, value, user_id=user_id)

        run_write_transaction(self._session_immediate, "pin_session_family", write)

    @staticmethod
    def _write_family_pin(
        session: Session, ids: list[str], value: str, *, user_id: str | None
    ) -> None:
        value = _prepare_label_updates({PINNED_LABEL_KEY: value})[PINNED_LABEL_KEY]
        key = family_pinned_label_key(user_id)
        if value:
            for member_id in ids:
                _upsert_prepared_labels(session, member_id, {key: value}, now_epoch())
        else:
            session.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id.in_(ids),
                    SqlConversationLabel.key == key,
                )
            )

    def _require_family_representative(
        self, session: Session, ids: list[str], source_id: str, family_id: str
    ) -> None:
        representative = session.scalar(
            select(SqlConversation.id)
            .where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id.in_(ids),
            )
            .order_by(
                SqlConversation.archived,
                case((SqlConversation.id == family_id, 0), else_=1),
                SqlConversation.created_at,
                SqlConversation.id,
            )
            .limit(1)
            .with_for_update()
        )
        if representative != source_id:
            raise OmnigentError(
                "Only the family representative can move or pin the family",
                code=ErrorCode.CONFLICT,
            )

    @staticmethod
    def _clear_family_project_labels(session: Session, ids: list[str]) -> None:
        session.execute(
            delete(SqlConversationLabel).where(
                SqlConversationLabel.workspace_id == current_workspace_id(),
                SqlConversationLabel.conversation_id.in_(ids),
                SqlConversationLabel.key == PROJECT_LABEL_KEY,
            )
        )

    def set_conversation_project(
        self,
        conversation_id: str,
        project_id: str | None,
    ) -> bool:
        """
        File a conversation into a first-class project (or unfile it).

        Sets ``omnigent_conversation_metadata.project_id``. ``None`` unfiles the
        session. The first-class counterpart to moving a session between
        ``omni_project`` labels.

        :param conversation_id: The conversation to update, e.g. ``"conv_abc"``.
        :param project_id: The project id to file under, or ``None`` to unfile.
        :returns: ``True`` if a metadata row was updated; ``False`` if the
            conversation has no metadata row.
        """

        source = self.get_conversation(conversation_id)
        if source is None:
            return False
        if source.family_id is None:

            def move_standalone(session: Session) -> bool:
                assert_project_admits(session, project_id)
                result = session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                        SqlConversationMetadata.family_id.is_(None),
                    )
                    .values(project_id=project_id)
                )
                if not cast(_RowCountResult, result).rowcount:
                    if (
                        session.get(
                            SqlConversationMetadata, (current_workspace_id(), conversation_id)
                        )
                        is None
                    ):
                        return False
                    raise OmnigentError("Session family changed", code=ErrorCode.CONFLICT)
                return True

            return run_write_transaction(self._session_immediate, "move_session", move_standalone)
        family_id = source.family_id

        def family_members(session: Session) -> list[str]:
            meta = session.get(SqlConversationMetadata, (current_workspace_id(), conversation_id))
            if meta is None or meta.family_id is None:
                return []
            if meta.family_id != family_id:
                raise OmnigentError("Session family changed", code=ErrorCode.CONFLICT)
            return self._family_member_ids(session, family_id)

        def write(session: Session) -> bool:
            assert_project_admits(session, project_id)
            self._lock_session_family(session, family_id)
            ids = family_members(session)
            with self._profile_label_session(session) as labels_session:
                if ids:
                    self._require_family_representative(
                        labels_session, ids, conversation_id, family_id
                    )
                    if self._conv_engine is self._engine:
                        self._clear_family_project_labels(labels_session, ids)
                else:
                    ids = [conversation_id]
            result = session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(ids),
                )
                .values(project_id=project_id)
            )
            return cast(_RowCountResult, result).rowcount > 0

        changed = run_write_transaction(self._session_immediate, "move_session_family", write)
        if changed and self._conv_engine is not self._engine:
            # Commit filing before deleting the only legacy copy in another database.
            def clear_labels(session: Session) -> None:
                self._lock_session_family(session, family_id)
                ids = family_members(session)
                if ids:
                    with self._profile_label_session(session) as labels_session:
                        self._clear_family_project_labels(labels_session, ids)

            run_write_transaction(
                self._session_immediate, "clear_family_project_labels", clear_labels
            )
        return changed

    def increment_session_usage_with_project(
        self,
        conversation_id: str,
        delta: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        """Atomically increment ``session_usage`` and return the locked row's ``project_id``."""
        import json

        from omnigent.stores.conversation_store import apply_session_usage_delta

        def write(session: Session) -> tuple[dict[str, Any], str | None]:
            ws_id = current_workspace_id()
            q = select(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == ws_id,
                SqlConversationMetadata.id == conversation_id,
            )
            if self._meta_supports_for_update:
                q = q.with_for_update()
            meta = session.scalars(q).first()
            current: dict[str, Any] = (
                dict(json.loads(meta.session_usage)) if meta and meta.session_usage else {}
            )
            apply_session_usage_delta(current, delta)
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == ws_id,
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(session_usage=json.dumps(current))
            )
            return current, (meta.project_id if meta is not None else None)

        return run_write_transaction(
            self._session_immediate,
            "increment_session_usage",
            write,
        )

    def increment_session_usage(
        self,
        conversation_id: str,
        delta: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Atomically increment the session usage for one conversation.

        Runs the read-modify-write in a single database transaction, serialising
        concurrent writers via two complementary mechanisms:

        - **PostgreSQL / MySQL / MariaDB**: ``SELECT … FOR UPDATE`` acquires an
          exclusive row lock for the duration of the transaction; a concurrent
          second writer blocks until this one commits.
        - **SQLite**: the session is opened with ``BEGIN IMMEDIATE``
          (``self._session_immediate``), which acquires SQLite's write lock
          *before* the first read. A plain ``SELECT``-then-``UPDATE`` in a
          deferred transaction would expose concurrent writers to
          ``SQLITE_BUSY_SNAPSHOT`` because each writer takes a read snapshot
          first; ``BEGIN IMMEDIATE`` prevents that by serialising at lock
          acquisition time.

        :param conversation_id: The conversation to update.
        :param delta: Usage increments (see
            :meth:`ConversationStore.increment_session_usage`).
        :returns: The updated ``session_usage`` dict.
        """
        updated, _ = self.increment_session_usage_with_project(conversation_id, delta)
        return updated

    def update_session_usage_atomic(
        self,
        conversation_id: str,
        updater: Callable[[dict[str, Any]], tuple[dict[str, Any], _UsageUpdateResult]],
    ) -> tuple[dict[str, Any], str | None, _UsageUpdateResult] | None:
        """Atomically transform ``session_usage`` under row lock and return ``project_id``."""
        import json

        def write(
            session: Session,
        ) -> tuple[dict[str, Any], str | None, _UsageUpdateResult] | None:
            ws_id = current_workspace_id()
            q = select(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == ws_id,
                SqlConversationMetadata.id == conversation_id,
            )
            if self._meta_supports_for_update:
                q = q.with_for_update()
            meta = session.scalars(q).first()
            if meta is None:
                return None
            existing: dict[str, Any] = (
                dict(json.loads(meta.session_usage)) if meta.session_usage else {}
            )
            updated, extra = updater(existing)
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == ws_id,
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(session_usage=json.dumps(updated))
            )
            return updated, meta.project_id, extra

        return run_write_transaction(
            self._session_immediate,
            "update_session_usage_atomic",
            write,
        )

    def add_daily_cost(self, user_id: str, day_utc: str, delta_usd: float) -> None:
        """
        Atomically add *delta_usd* to a user's spend for one UTC day.

        Dialect-aware: SQLite and PostgreSQL both support
        ``INSERT ... ON CONFLICT ... DO UPDATE``, used here for a true
        atomic increment (``cost_usd = cost_usd + :delta``) so
        concurrent turns never lose updates. Other dialects fall back
        to a SELECT-then-INSERT/UPDATE inside the same transaction.
        ``delta_usd <= 0`` is a no-op (never creates a row).

        :param user_id: The user the cost is attributed to (session
            creator), e.g. ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :param delta_usd: USD amount to add; ``<= 0`` is a no-op.
        """
        if delta_usd <= 0:
            return
        now = now_epoch()

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            dialect = session.bind.dialect.name if session.bind is not None else ""
            if dialect == "sqlite" or is_postgresql_family(dialect):
                self._upsert_daily_cost_dialect(session, dialect, user_id, day_utc, delta_usd, now)
                return
            # Generic dialect fallback — SELECT-then-INSERT/UPDATE in one
            # transaction (race-safe under SERIALIZABLE / SQLite's
            # single-writer semantics).
            existing = session.get(
                SqlUserDailyCost,
                (current_workspace_id(), user_id, day_utc),
            )
            if existing is None:
                session.add(
                    SqlUserDailyCost(
                        user_id=user_id,
                        day_utc=day_utc,
                        cost_usd=delta_usd,
                        updated_at=now,
                    )
                )
            else:
                existing.cost_usd = existing.cost_usd + delta_usd
                existing.updated_at = now

        run_write_transaction(
            self._session_immediate,
            "add_daily_cost",
            write,
        )

    def _upsert_daily_cost_dialect(
        self,
        session: Session,
        dialect: str,
        user_id: str,
        day_utc: str,
        delta_usd: float,
        now: int,
    ) -> None:
        """
        Atomic ``INSERT ... ON CONFLICT DO UPDATE`` increment for
        SQLite / PostgreSQL.

        Extracted from :meth:`add_daily_cost` so each method stays
        small; the outer method selects the dialect branch and this
        one executes the dedicated INSERT builder. The conflict target
        is the ``(user_id, day_utc)`` primary key; on conflict the
        existing ``cost_usd`` is incremented by the new row's value.

        :param session: Active SQLAlchemy session.
        :param dialect: ``"sqlite"`` or ``"postgresql"`` (the caller
            gates all other dialects onto the generic fallback).
        :param user_id: The user the cost is attributed to, e.g.
            ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :param delta_usd: USD amount to add (already validated ``> 0``).
        :param now: Unix epoch seconds to stamp on ``updated_at``.
        """
        # Typed as Any to sidestep the mypy variance between the two
        # dialect-specific ``Insert`` classes; their runtime shape is
        # identical for this UPSERT.
        stmt: Any
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            stmt = sqlite_insert(SqlUserDailyCost)
        else:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(SqlUserDailyCost)
        stmt = stmt.values(
            user_id=user_id,
            day_utc=day_utc,
            cost_usd=delta_usd,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["workspace_id", "user_id", "day_utc"],
            set_={
                "cost_usd": SqlUserDailyCost.cost_usd + stmt.excluded.cost_usd,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        session.execute(stmt)

    def get_daily_cost(self, user_id: str, day_utc: str) -> float:
        """
        Return a user's accumulated LLM spend for one UTC day.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :returns: The accumulated ``cost_usd``, or ``0.0`` when no row
            exists for ``(user_id, day_utc)``.
        """
        with self._session("get_daily_cost") as session:
            row = session.get(
                SqlUserDailyCost,
                (current_workspace_id(), user_id, day_utc),
            )
            return float(row.cost_usd) if row is not None else 0.0

    def sum_daily_cost(self, user_id: str, since_day_utc: str) -> float:
        """
        Sum a user's LLM spend over all UTC days ``>= since_day_utc``.

        See :meth:`ConversationStore.sum_daily_cost`. Day strings compare
        lexicographically (zero-padded ``"YYYY-MM-DD"``), so the range is
        a plain ``>=`` on the string column; ``SUM`` returns ``NULL`` for
        an empty range, coalesced to ``0.0``.
        """
        with self._session("sum_daily_cost") as session:
            total = session.execute(
                select(func.coalesce(func.sum(SqlUserDailyCost.cost_usd), 0.0))
                .where(SqlUserDailyCost.workspace_id == current_workspace_id())
                .where(SqlUserDailyCost.user_id == user_id)
                .where(SqlUserDailyCost.day_utc >= since_day_utc)
                .where(func.length(SqlUserDailyCost.day_utc) == 10)
            ).scalar_one()
            return float(total or 0.0)

    def list_daily_costs(
        self, user_id: str, since_day_utc: str, through_day_utc: str | None = None
    ) -> list[tuple[str, float]]:
        """
        List a user's per-day LLM spend for all days in the requested window.

        Filters to daily rows only (``LENGTH(day_utc) = 10``) to exclude
        period rollup rows (week/month/quarter/year) stored in the same table.
        """
        statement = (
            select(SqlUserDailyCost.day_utc, SqlUserDailyCost.cost_usd)
            .where(SqlUserDailyCost.workspace_id == current_workspace_id())
            .where(SqlUserDailyCost.user_id == user_id)
            .where(SqlUserDailyCost.day_utc >= since_day_utc)
            .where(func.length(SqlUserDailyCost.day_utc) == 10)
        )
        if through_day_utc is not None:
            statement = statement.where(SqlUserDailyCost.day_utc <= through_day_utc)
        with self._session("list_daily_costs") as session:
            rows = session.execute(statement.order_by(SqlUserDailyCost.day_utc.asc())).all()
            return [(row.day_utc, float(row.cost_usd)) for row in rows]

    def get_daily_cost_state(self, user_id: str, day_utc: str) -> dict[str, float]:
        """
        Return a user's daily cost rollup state for one UTC day.

        Reads both fields the per-user daily cost-budget policy needs in
        a single point lookup: the accumulated spend and the highest
        soft checkpoint already approved that day.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :returns: ``{"cost_usd": <float>, "ask_approved_usd": <float>}``;
            both ``0.0`` when no row exists for ``(user_id, day_utc)``.
        """
        with self._session("get_daily_cost_state") as session:
            row = session.get(
                SqlUserDailyCost,
                (current_workspace_id(), user_id, day_utc),
            )
            if row is None:
                return {"cost_usd": 0.0, "ask_approved_usd": 0.0}
            return {
                "cost_usd": float(row.cost_usd),
                "ask_approved_usd": float(row.ask_approved_usd or 0.0),
            }

    def set_daily_ask_approved(self, user_id: str, day_utc: str, ask_approved_usd: float) -> None:
        """
        Record the highest approved soft checkpoint for a user+day.

        UPSERT that sets ``ask_approved_usd`` **without touching
        ``cost_usd``** (inserts a ``cost_usd = 0`` row when none exists
        yet, otherwise updates only the approval field). Called when a
        per-user daily cost-budget ASK is approved, so the same
        checkpoint won't re-prompt for that user again that day — even
        from a different session.

        :param user_id: The user the approval is for, e.g.
            ``"alice@example.com"``.
        :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :param ask_approved_usd: The crossed checkpoint value (USD) the
            user approved continuing past, e.g. ``0.05``.
        """
        now = now_epoch()

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            dialect = session.bind.dialect.name if session.bind is not None else ""
            if dialect == "sqlite" or is_postgresql_family(dialect):
                # Typed as Any to sidestep the mypy variance between the
                # two dialect-specific ``Insert`` classes.
                stmt: Any
                if dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                    stmt = sqlite_insert(SqlUserDailyCost)
                else:
                    from sqlalchemy.dialects.postgresql import insert as pg_insert

                    stmt = pg_insert(SqlUserDailyCost)
                stmt = stmt.values(
                    user_id=user_id,
                    day_utc=day_utc,
                    cost_usd=0.0,
                    ask_approved_usd=ask_approved_usd,
                    updated_at=now,
                )
                # On conflict touch only the approval (+ stamp) — never
                # the accumulated cost.
                stmt = stmt.on_conflict_do_update(
                    index_elements=["workspace_id", "user_id", "day_utc"],
                    set_={
                        "ask_approved_usd": stmt.excluded.ask_approved_usd,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
                session.execute(stmt)
                return
            # Generic dialect fallback — SELECT-then-INSERT/UPDATE.
            existing = session.get(
                SqlUserDailyCost,
                (current_workspace_id(), user_id, day_utc),
            )
            if existing is None:
                session.add(
                    SqlUserDailyCost(
                        user_id=user_id,
                        day_utc=day_utc,
                        cost_usd=0.0,
                        ask_approved_usd=ask_approved_usd,
                        updated_at=now,
                    )
                )
            else:
                existing.ask_approved_usd = ask_approved_usd
                existing.updated_at = now

        run_write_transaction(
            self._session_immediate,
            "set_daily_ask_approved",
            write,
        )

    def list_daily_cost_states(
        self,
        user_id: str,
        since_day_utc: str,
    ) -> list[DailyCostState]:
        """
        Return daily cost states for a user from since_day_utc onward.

        Reads cost_usd, ask_approved_usd, and day_utc for each day
        >= since_day_utc. Used by period cost policies to aggregate
        daily records at read time.
        """
        with self._session("list_daily_cost_states") as session:
            rows = session.execute(
                select(SqlUserDailyCost)
                .where(SqlUserDailyCost.workspace_id == current_workspace_id())
                .where(SqlUserDailyCost.user_id == user_id)
                .where(SqlUserDailyCost.day_utc >= since_day_utc)
                .order_by(SqlUserDailyCost.day_utc.asc())
            ).scalars()
            return [
                {
                    "cost_usd": float(row.cost_usd),
                    "ask_approved_usd": float(row.ask_approved_usd or 0.0),
                    "day_utc": row.day_utc,
                    "user_id": row.user_id,
                }
                for row in rows
            ]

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
        owner = self.get_session_owner_authority(conversation_id, owner_only=owner_only)
        return owner.user_id if owner is not None else None

    def get_session_owner_authority(
        self, conversation_id: str, *, owner_only: bool = False
    ) -> AccountAuthority | None:
        """Read the owner grant and registration together, including external identities."""
        with self._session("select_session_owner") as session:
            return self._session_owner_authority(session, conversation_id, owner_only=owner_only)

    @staticmethod
    def _session_owner_authority(
        session: Session, conversation_id: str, *, owner_only: bool
    ) -> AccountAuthority | None:
        from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_PUBLIC

        query = (
            select(SqlSessionPermission.user_id, SqlUser.account_generation)
            .outerjoin(
                SqlUser,
                and_(
                    SqlUser.workspace_id == SqlSessionPermission.workspace_id,
                    SqlUser.id == SqlSessionPermission.user_id,
                ),
            )
            .where(SqlSessionPermission.workspace_id == current_workspace_id())
            .where(SqlSessionPermission.conversation_id == conversation_id)
            .where(SqlSessionPermission.user_id != RESERVED_USER_PUBLIC)
            .where(SqlUser.deleted_at.is_(None))
            .order_by(SqlSessionPermission.level.desc())
            .limit(1)
        )
        if owner_only:
            query = query.where(SqlSessionPermission.level >= LEVEL_OWNER)
        row = session.execute(query).one_or_none()
        if row is None:
            return None
        return AccountAuthority(row.user_id, row.account_generation, current_workspace_id())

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

        Uses the FTS virtual table to match items by
        ``search_text``, ranked by relevance.

        :param query: The FTS search query string,
            e.g. ``"deployment error"``.
        :param conversation_id: Optional conversation to scope
            the search to, e.g. ``"conv_abc123"``.
        :param limit: Maximum number of results to return.
        :param accessible_by: Authenticated user whose permissions restrict
            which ranked candidates can become results.
        :returns: Matching items with their conversation ids, in relevance order.
        """
        if not accessible_by or limit <= 0:
            return []
        workspace_id = current_workspace_id()
        conversation_filter = (
            "AND ci.conversation_id = :cid " if conversation_id is not None else ""
        )
        with self._conv_session("search_conversations") as session:
            # SQLite's FTS mirror and other backends' search_text column carry
            # the same extracted transcript text, without JSON quote escaping.
            dialect = self._conv_engine.dialect.name
            use_fts = _supports_fts5(dialect)
            like_op = "LIKE" if dialect in {"mysql", "sqlite", "cloudflare_d1"} else "ILIKE"
            params: dict[str, str | int | bytes] = {"ws": workspace_id}
            if conversation_id is not None:
                params["cid"] = uuid_to_bytes(conversation_id)
            if use_fts:
                query = '"' + query.replace('"', '""') + '"'
                params["query"] = query
                candidate_sql = (
                    "SELECT ci.conversation_id, ci.id, min(f.rowid) "
                    "FROM conversation_items_fts AS f CROSS JOIN conversation_items AS ci "
                    "WHERE f.search_text MATCH :query "
                    f"{conversation_filter}"
                    "AND ci.workspace_id = :ws "
                    f"AND {_FTS_ITEM_KEY_MATCH.format(items='ci')}"
                    "AND ci.search_text = f.search_text "
                    "GROUP BY ci.conversation_id, ci.id "
                    "ORDER BY min(f.rank), ci.conversation_id, ci.id"
                )
            else:
                candidate_sql = (
                    "SELECT ci.conversation_id, ci.id, NULL "
                    "FROM conversation_items AS ci "
                    "WHERE ci.workspace_id = :ws "
                    f"{conversation_filter}"
                    f"AND ci.search_text {like_op} :query ESCAPE :escape "
                    "ORDER BY ci.created_at DESC, ci.conversation_id, ci.id"
                )
                params.update(query=_literal_like_pattern(query), escape="\\")
            ranked_matches = [
                (_binary_id_hex(conv), _binary_id_hex(item), match_rowid)
                for conv, item, match_rowid in session.execute(
                    text(f"{candidate_sql} LIMIT :limit"),
                    {**params, "limit": _SEARCH_MAX_CANDIDATES},
                ).fetchall()
            ]

            # Read permissions from the metadata DB before fetching transcript items.
            window = _SEARCH_CANDIDATE_WINDOW
            if self._engine.dialect.name == "cloudflare_d1":
                window = min(window, 90)
            item_keys: dict[tuple[str, str], int | None] = {}
            for start in range(0, len(ranked_matches), window):
                if len(item_keys) >= limit:
                    break
                candidates = ranked_matches[start : start + window]
                permitted = self._permitted_conversation_hexes(
                    {conv for conv, _, _ in candidates}, accessible_by
                )
                for cid, iid, match_rowid in candidates:
                    if cid in permitted:
                        item_keys.setdefault((cid, iid), match_rowid)
            keys = list(item_keys)[:limit]
            if not keys:
                return []
            rows: list[SqlConversationItem] = []
            # Each D1 query stays below its bind limit, including the FTS row ids.
            for batch in batched(keys, 25):
                selected = (
                    select(SqlConversationItem)
                    .options(defer(SqlConversationItem.search_text))
                    .where(
                        SqlConversationItem.workspace_id == workspace_id,
                        tuple_(
                            SqlConversationItem.conversation_id,
                            SqlConversationItem.id,
                        ).in_(batch),
                    )
                )
                # The transcript can change between reads. Recheck the match
                # on the selected rows without projecting their search text.
                if use_fts:
                    selected = selected.where(
                        text(
                            "EXISTS (SELECT 1 FROM conversation_items_fts AS f "
                            "WHERE f.rowid IN :matched_rows AND f.search_text MATCH :query "
                            f"AND {_FTS_ITEM_KEY_MATCH.format(items='conversation_items')}"
                            "AND conversation_items.search_text = f.search_text)"
                        ).bindparams(
                            bindparam(
                                "matched_rows", [item_keys[key] for key in batch], expanding=True
                            ),
                            bindparam("query", query),
                        )
                    )
                else:
                    selected = selected.where(
                        text(
                            f"conversation_items.search_text {like_op} :query ESCAPE :escape"
                        ).bindparams(
                            bindparam("query", params["query"]),
                            bindparam("escape", params["escape"]),
                        )
                    )
                rows.extend(session.scalars(selected).all())
            # Preserve FTS rank or recency order without widening the result
            # to a second conversation that reused an item id.
            order = {key: i for i, key in enumerate(keys)}
            ordered = sorted(rows, key=lambda r: order[(r.conversation_id, r.id)])
            decoded = self._decode_item_data_batch([r.data for r in ordered])
            return [
                ConversationSearchHit(conversation_id=r.conversation_id, **_to_item(r, d).__dict__)
                for r, d in zip(ordered, decoded, strict=True)
            ]

    def search_visible_items_literal(
        self,
        conversation_id: str,
        query: str,
        limit: int = 20,
    ) -> list[ConversationItem]:
        """Search one transcript using the Archive reader's literal contract."""
        if not query or limit <= 0:
            return []
        with self._conv_session("search_visible_conversation_items_literal") as session:
            if session.bind is not None and is_postgresql_family(session.bind.dialect.name):
                session.execute(
                    text(f"SET LOCAL statement_timeout = {int(_SEARCH_STATEMENT_TIMEOUT_MS)}")
                )
            rows = (
                session.execute(
                    select(SqlConversationItem)
                    .options(
                        load_only(
                            SqlConversationItem.id,
                            SqlConversationItem.type,
                            SqlConversationItem.status,
                            SqlConversationItem.response_id,
                            SqlConversationItem.created_at,
                            SqlConversationItem.position,
                            SqlConversationItem.data,
                            SqlConversationItem.created_by,
                        )
                    )
                    .where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id == conversation_id,
                        _visible_search_match_predicate(
                            _literal_like_pattern(query), self._conv_engine.dialect.name
                        ),
                    )
                    .order_by(SqlConversationItem.position.asc(), SqlConversationItem.id.asc())
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            decoded = self._decode_item_data_batch([row.data for row in rows])
            return [_to_item(row, data) for row, data in zip(rows, decoded, strict=True)]

    def _permitted_conversation_hexes(
        self, conversation_hexes: set[str], user_id: str
    ) -> set[str]:
        """
        Return the subset of *conversation_hexes* that *user_id* can read.

        Reads the metadata database, which holds ``session_permissions`` when
        the conversation tables live elsewhere. The caller bounds the set size.

        :param conversation_hexes: Bare 32-char hex conversation ids.
        :param user_id: The grantee to check, e.g. ``"alice@example.com"``.
        :returns: The permitted bare 32-char hex ids.
        """
        with self._session("search_conversations_acl") as meta_session:
            rows = (
                meta_session.execute(
                    select(SqlSessionPermission.conversation_id).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == user_id,
                        SqlSessionPermission.conversation_id.in_(sorted(conversation_hexes)),
                    )
                )
                .scalars()
                .all()
            )
            return set(rows)

    supports_session_recovery = True

    def get_session_interruption_time(self, conversation_id: str) -> int | None:
        """Read the interruption error's write time without loading conversation data."""
        with self._conv_session("get_session_interruption_time") as session:
            row = session.execute(
                select(SqlConversationLabel.value, SqlConversationLabel.updated_at).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key == "omnigent.last_task_error_code",
                )
            ).one_or_none()
        if row is None or row.value not in {"runner_disconnected", "runner_interrupted"}:
            return None
        return row.updated_at

    def get_session_recovery(self, conversation_id: str) -> SessionRecovery | None:
        with self._conv_session("get_session_recovery") as session:
            return _read_session_recovery(session, conversation_id)

    def get_session_recoveries(self, conversation_ids: list[str]) -> dict[str, SessionRecovery]:
        if not conversation_ids:
            return {}
        if (
            getattr(self.get_session_recovery, "__func__", None)
            is not SqlAlchemyConversationStore.get_session_recovery
        ):
            return super().get_session_recoveries(conversation_ids)
        grouped: dict[str, list[tuple[str, str]]] = {}
        with self._conv_session("get_session_recoveries") as session:
            for chunk in batched(dict.fromkeys(conversation_ids), _RECOVERY_READ_BATCH_SIZE):
                rows = session.execute(
                    select(
                        SqlConversationLabel.conversation_id,
                        SqlConversationLabel.key,
                        SqlConversationLabel.value,
                    ).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id.in_(chunk),
                        SqlConversationLabel.key.in_(_RECOVERY_LABEL_KEYS),
                    )
                )
                for conversation_id, key, value in rows:
                    grouped.setdefault(conversation_id, []).append((key, value))
        return {
            conversation_id: recovery
            for conversation_id, labels in grouped.items()
            if (recovery := _parse_session_recovery(labels)) is not None
        }

    def replace_session_recovery(
        self,
        conversation_id: str,
        expected: SessionRecovery | None,
        recovery: SessionRecovery | None,
        *,
        expected_conversation: Conversation | None = None,
    ) -> bool:
        def write(session: Session) -> bool:
            self._lock_conversation(session, conversation_id)
            conversation = session.get(SqlConversation, (current_workspace_id(), conversation_id))
            if conversation is None or conversation.archived:
                return False
            if (
                expected_conversation is not None
                and conversation.next_position != expected_conversation.next_position
            ):
                return False
            actual = _read_session_recovery(session, conversation_id)
            if actual != expected:
                return False
            _write_session_recovery(session, conversation_id, recovery)
            return True

        return run_write_transaction(
            self._conv_session_immediate, "replace_session_recovery", write
        )

    def admit_session_recovery(self, conversation_id: str, expected: SessionRecovery) -> bool:
        """Order turn admission against binding changes and accepted input."""
        if expected.phase != "dispatching":
            return False

        def check_binding(meta_session: Session) -> bool:
            meta = meta_session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if (
                meta is None
                or meta.host_id != expected.host_id
                or meta.runner_id != expected.runner_id
                or meta.pending_elicitation_count
                or meta.live_status == encode_session_live_status("waiting")
            ):
                return False

            def check_input(session: Session) -> bool:
                self._lock_conversation(session, conversation_id)
                row = session.get(SqlConversation, (current_workspace_id(), conversation_id))
                return (
                    row is not None
                    and not row.archived
                    and _read_session_recovery(session, conversation_id) == expected
                )

            if self._conv_engine is self._engine:
                return check_input(meta_session)
            return run_write_transaction(
                self._conv_session_immediate, "admit_session_recovery_input", check_input
            )

        return run_write_transaction(
            self._session_immediate, "admit_session_recovery", check_binding
        )

    def list_host_conversation_ids(
        self,
        host_id: str,
        *,
        after: str | None = None,
        limit: int = 32,
    ) -> list[str]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        query = select(SqlConversationMetadata.id).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.host_id == host_id,
        )
        if after is not None:
            query = query.where(SqlConversationMetadata.id > after)
        with self._session("list_host_conversations") as session:
            return list(session.scalars(query.order_by(SqlConversationMetadata.id).limit(limit)))

    def list_pending_inputs_page(
        self,
        conversation_id: str,
        *,
        after: int | None = None,
        limit: int = MAX_PENDING_INPUTS,
    ) -> tuple[list[ConversationItem], int | None]:
        # The cursor is the last returned position. The response-id index bounds
        # the read to the conversation's pending rows (append caps them at
        # MAX_PENDING_INPUTS), so ordering them by position stays small.
        query = select(SqlConversationItem).where(
            SqlConversationItem.workspace_id == current_workspace_id(),
            SqlConversationItem.conversation_id == conversation_id,
            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
        )
        if after is not None:
            query = query.where(SqlConversationItem.position > after)
        with self._conv_session("list_pending_inputs") as session:
            rows = list(
                session.scalars(
                    query.order_by(SqlConversationItem.position, SqlConversationItem.id).limit(
                        limit + 1
                    )
                )
            )
        more = len(rows) > limit
        rows = rows[:limit]
        decoded = self._decode_item_data_batch([row.data for row in rows])
        items = [_to_item(row, data) for row, data in zip(rows, decoded, strict=True)]
        return items, rows[-1].position if more else None

    def _annotation_authority(
        self, session: Session, user_id: str, grant_id: str, generation: str, now: int
    ) -> None:
        """Lock the actor before the grant, matching account mutation ordering."""
        actual = require_active_account(session, user_id, generation=generation)
        if actual != generation:
            raise AnnotationFailure(401, "reconnect_required")
        grant = session.get(
            SqlDeviceGrant, (current_workspace_id(), grant_id), with_for_update=True
        )
        if (
            grant is None
            or grant.user_id != user_id
            or grant.account_generation != generation
            or grant.status != encode_device_grant_status("redeemed")
            or grant.client_id != "omnigent-chrome"
            or grant.scope != "annotations:write"
            or grant.approved_at is None
            or grant.approved_at <= now - 30 * 24 * 3600
        ):
            raise AnnotationFailure(401, "reconnect_required")

    def _annotation_target(
        self, session: Session, user_id: str, session_id: str
    ) -> SqlConversation:
        """Lock the conversation and the explicit edit grant; admins get no override."""
        workspace_id = current_workspace_id()
        conversation = session.get(
            SqlConversation, (workspace_id, session_id), with_for_update=True
        )
        if conversation is None or conversation.deletion_claim_token is not None:
            raise AnnotationFailure(404, "target_unavailable")
        if conversation.archived:
            raise AnnotationFailure(409, "target_archived")
        metadata = session.get(
            SqlConversationMetadata, (workspace_id, session_id), with_for_update=True
        )
        if metadata is None or metadata.kind != 1:
            raise AnnotationFailure(404, "target_unavailable")
        permission = session.get(
            SqlSessionPermission, (workspace_id, user_id, session_id), with_for_update=True
        )
        if permission is None or permission.level < 2:
            raise AnnotationFailure(403, "target_forbidden")
        return conversation

    @staticmethod
    def _annotation_receipt(row: SqlAnnotationReceipt) -> dict[str, object]:
        from omnigent.runtime.pending_inputs import make_pending_id

        return {
            "batch_id": row.batch_id,
            "session_id": row.session_id,
            "state": "delivery_unknown"
            if row.dispatch_phase in ("dispatching", "uncertain")
            else "accepted",
            "dispatch_phase": row.dispatch_phase,
            "retry_required": row.retry_required,
            "item_id": row.item_id,
            "pending_id": make_pending_id(row.session_id, row.item_id),
            "accepted_at": row.accepted_at,
            "session_path": f"/sessions/{row.session_id}",
        }

    def _insert_annotation_pending(
        self, session: Session, conversation: SqlConversation, item: NewConversationItem
    ) -> None:
        """Use the existing item encoding and position allocator in the caller's transaction."""
        workspace_id = current_workspace_id()
        next_position = conversation.next_position
        if next_position is None:
            next_position = session.scalar(
                select(func.coalesce(func.max(SqlConversationItem.position), -1) + 1).where(
                    SqlConversationItem.workspace_id == workspace_id,
                    SqlConversationItem.conversation_id == conversation.id,
                )
            )
        assert next_position is not None
        pending_count = session.scalar(
            select(func.count(SqlConversationItem.id)).where(
                SqlConversationItem.workspace_id == workspace_id,
                SqlConversationItem.conversation_id == conversation.id,
                SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
            )
        )
        if pending_count is None or pending_count >= MAX_PENDING_INPUTS:
            raise AnnotationFailure(409, "pending_input_limit")
        encoded = self._encode_item_data_batch(
            [strip_nul_bytes(json.dumps(item.data.model_dump(exclude_none=True)))]
        )[0]
        now = now_epoch()
        session.add(
            SqlConversationItem(
                workspace_id=workspace_id,
                conversation_id=conversation.id,
                id=item.stable_id,
                response_id=PENDING_INPUT_RESPONSE_ID,
                created_at=now,
                status=encode_item_status("in_progress"),
                position=next_position,
                type=encode_item_type("message"),
                data=encoded,
                search_text="",
                created_by=item.created_by,
            )
        )
        conversation.next_position = next_position + 1
        conversation.updated_at = now

    def admit_annotation_batch(
        self,
        user_id: str,
        grant_id: str,
        generation: str,
        session_id: str,
        batch: AnnotationBatch,
        *,
        target_live: bool,
    ) -> tuple[dict[str, object], bool]:
        """Commit receipt, captures and one pending user input in one SQL transaction."""
        if self._engine is not self._conv_engine:
            raise AnnotationFailure(503, "annotation_storage_unsupported")
        digest = canonical_digest(session_id, batch)
        input_id = uuid4().hex
        pending = NewConversationItem(
            type="message",
            response_id=PENDING_INPUT_RESPONSE_ID,
            stable_id=input_id,
            status="in_progress",
            data=MessageData(
                role="user", content=render_annotation_batch(batch), user_authored=True
            ),
            created_by=user_id,
        )
        now = int(time.time())

        def write(session: Session) -> tuple[dict[str, object], bool]:
            self._annotation_authority(session, user_id, grant_id, generation, now)
            workspace_id = current_workspace_id()
            key = (workspace_id, user_id, grant_id, batch.batch_id)
            prior = session.get(SqlAnnotationReceipt, key, with_for_update=True)
            if prior is not None:
                if prior.digest != digest or prior.session_id != session_id:
                    raise AnnotationFailure(409, "idempotency_conflict")
                return self._annotation_receipt(prior), False
            conversation = self._annotation_target(session, user_id, session_id)
            if not target_live:
                raise AnnotationFailure(503, "target_unavailable")
            expired: list[str] = []
            total_bytes = 0
            captures: list[SqlAnnotationCapture] = []
            for item in batch.items:
                capture_key = (workspace_id, user_id, grant_id, item.capture_id)
                capture = session.get(SqlAnnotationCapture, capture_key, with_for_update=True)
                item_digest = capture_digest(item)
                if capture is not None and (
                    capture.batch_id != batch.batch_id
                    or capture.session_id != session_id
                    or (
                        capture.evidence_digest is not None
                        and capture.evidence_digest != item_digest
                    )
                ):
                    raise AnnotationFailure(409, "capture_conflict")
                if item.screenshot is not None:
                    if (
                        capture is None
                        or capture.file_id != item.screenshot.file_id
                        or capture.sha256 != item.screenshot.sha256
                        or capture.expires_at is None
                        or capture.expires_at <= now
                        or capture.upload_state != "ready"
                    ):
                        expired.append(item.capture_id)
                        continue
                    file_row = session.get(SqlFile, (workspace_id, capture.file_id))
                    if file_row is None or file_row.session_id != session_id:
                        expired.append(item.capture_id)
                        continue
                    total_bytes += file_row.bytes
                elif capture is not None and capture.file_id is not None:
                    raise AnnotationFailure(409, "capture_conflict")
                if capture is None:
                    capture = SqlAnnotationCapture(
                        workspace_id=workspace_id,
                        user_id=user_id,
                        grant_id=grant_id,
                        capture_id=item.capture_id,
                        batch_id=batch.batch_id,
                        session_id=session_id,
                    )
                    session.add(capture)
                capture.evidence_digest = item_digest
                captures.append(capture)
            if expired:
                raise AnnotationFailure(410, "screenshot_staging_expired", tuple(expired))
            if total_bytes > 20 * 1024 * 1024:
                raise AnnotationFailure(413, "batch_images_too_large")
            self._insert_annotation_pending(session, conversation, pending)
            for capture in captures:
                capture.committed = True
            receipt = SqlAnnotationReceipt(
                workspace_id=workspace_id,
                user_id=user_id,
                grant_id=grant_id,
                batch_id=batch.batch_id,
                session_id=session_id,
                item_id=input_id,
                digest=digest,
                accepted_at=now,
                dispatch_phase="ready",
                retry_required=False,
            )
            session.add(receipt)
            return self._annotation_receipt(receipt), True

        return run_write_transaction(self._session_immediate, "admit_annotation_batch", write)

    def reserve_annotation_screenshot(
        self,
        user_id: str,
        grant_id: str,
        generation: str,
        session_id: str,
        batch_id: str,
        capture_id: str,
        sha256: str,
        delete_blob: Callable[[str], None],
    ) -> tuple[dict[str, object], bool]:
        """Commit an owner-bound blob key before any screenshot bytes are written."""
        if self._engine is not self._conv_engine:
            raise AnnotationFailure(503, "annotation_storage_unsupported")
        now = int(time.time())

        def write(session: Session) -> tuple[dict[str, object], bool]:
            self._annotation_authority(session, user_id, grant_id, generation, now)
            self._annotation_target(session, user_id, session_id)
            workspace_id = current_workspace_id()
            capture = session.get(
                SqlAnnotationCapture,
                (workspace_id, user_id, grant_id, capture_id),
                with_for_update=True,
            )
            if capture is not None and (
                capture.batch_id != batch_id
                or capture.session_id != session_id
                or capture.sha256 != sha256
            ):
                raise AnnotationFailure(409, "capture_conflict")
            if capture is not None and capture.file_id is not None:
                if capture.committed or (
                    capture.expires_at is not None and capture.expires_at > now
                ):
                    return (
                        {
                            "file_id": capture.file_id,
                            "sha256": sha256,
                            "expires_at": capture.expires_at,
                        },
                        capture.upload_state != "ready",
                    )
                delete_blob(capture.file_id)
                old_file = session.get(SqlFile, (workspace_id, capture.file_id))
                if old_file is not None:
                    session.delete(old_file)
            if capture is None:
                capture = SqlAnnotationCapture(
                    workspace_id=workspace_id,
                    user_id=user_id,
                    grant_id=grant_id,
                    capture_id=capture_id,
                    batch_id=batch_id,
                    session_id=session_id,
                )
                session.add(capture)
            blob_identity = f"{workspace_id}:{user_id}:{grant_id}:{capture_id}:{sha256}"
            capture.file_id = hashlib.sha256(blob_identity.encode()).hexdigest()[:32]
            capture.sha256 = sha256
            capture.expires_at = now + 24 * 3600
            capture.upload_state = "reserved"
            return (
                {
                    "file_id": capture.file_id,
                    "sha256": sha256,
                    "expires_at": capture.expires_at,
                },
                True,
            )

        return run_write_transaction(
            self._session_immediate, "reserve_annotation_screenshot", write
        )

    def complete_annotation_screenshot(
        self,
        user_id: str,
        grant_id: str,
        generation: str,
        session_id: str,
        batch_id: str,
        capture_id: str,
        sha256: str,
        file_id: str,
        content: bytes,
        content_type: str,
        put_blob: Callable[[str, bytes], None],
    ) -> dict[str, object]:
        """Serialize a blob write and its metadata completion under the capture lock."""
        if hashlib.sha256(content).hexdigest() != sha256:
            raise AnnotationFailure(422, "screenshot_hash_mismatch")
        if self._engine is not self._conv_engine:
            raise AnnotationFailure(503, "annotation_storage_unsupported")
        now = int(time.time())

        def write(session: Session) -> dict[str, object]:
            self._annotation_authority(session, user_id, grant_id, generation, now)
            self._annotation_target(session, user_id, session_id)
            workspace_id = current_workspace_id()
            capture = session.get(
                SqlAnnotationCapture,
                (workspace_id, user_id, grant_id, capture_id),
                with_for_update=True,
            )
            if (
                capture is None
                or capture.batch_id != batch_id
                or capture.session_id != session_id
                or capture.sha256 != sha256
                or capture.file_id != file_id
                or capture.expires_at is None
                or capture.expires_at <= now
            ):
                raise AnnotationFailure(409, "screenshot_reservation_changed")
            if capture.upload_state == "ready":
                return {"file_id": file_id, "sha256": sha256, "expires_at": capture.expires_at}
            if capture.upload_state != "reserved" or capture.committed:
                raise AnnotationFailure(409, "screenshot_reservation_changed")
            put_blob(file_id, content)
            extension = "png" if content_type == "image/png" else "jpg"
            session.add(
                SqlFile(
                    workspace_id=workspace_id,
                    id=file_id,
                    created_at=now,
                    filename=f"annotation-{capture_id}.{extension}",
                    bytes=len(content),
                    content_type=content_type,
                    session_id=session_id,
                    blob_key=file_id,
                )
            )
            capture.upload_state = "ready"
            capture.expires_at = now + 24 * 3600
            return {"file_id": file_id, "sha256": sha256, "expires_at": capture.expires_at}

        return run_write_transaction(
            self._session_immediate, "complete_annotation_screenshot", write
        )

    def stage_annotation_screenshot(
        self,
        user_id: str,
        grant_id: str,
        generation: str,
        session_id: str,
        batch_id: str,
        capture_id: str,
        sha256: str,
        file_id: str,
        size: int,
        content_type: str,
    ) -> tuple[dict[str, object], str | None]:
        """Bind validated bytes to one owner and capture; return an old blob to retire."""
        if self._engine is not self._conv_engine:
            raise AnnotationFailure(503, "annotation_storage_unsupported")
        now = int(time.time())

        def write(session: Session) -> tuple[dict[str, object], str | None]:
            self._annotation_authority(session, user_id, grant_id, generation, now)
            self._annotation_target(session, user_id, session_id)
            workspace_id = current_workspace_id()
            key = (workspace_id, user_id, grant_id, capture_id)
            capture = session.get(SqlAnnotationCapture, key, with_for_update=True)
            if capture is not None and (
                capture.batch_id != batch_id
                or capture.session_id != session_id
                or capture.sha256 != sha256
            ):
                raise AnnotationFailure(409, "capture_conflict")
            if capture is not None and capture.committed:
                return (
                    {
                        "file_id": capture.file_id,
                        "sha256": sha256,
                        "expires_at": capture.expires_at,
                    },
                    file_id,
                )
            if capture is not None and capture.file_id is not None and capture.expires_at:
                if capture.expires_at > now:
                    return (
                        {
                            "file_id": capture.file_id,
                            "sha256": sha256,
                            "expires_at": capture.expires_at,
                        },
                        file_id,
                    )
                old_file = capture.file_id
                old_row = session.get(SqlFile, (workspace_id, old_file))
                if old_row is not None:
                    session.delete(old_row)
            else:
                old_file = None
            extension = "png" if content_type == "image/png" else "jpg"
            session.add(
                SqlFile(
                    workspace_id=workspace_id,
                    id=file_id,
                    created_at=now,
                    filename=f"annotation-{capture_id}.{extension}",
                    bytes=size,
                    content_type=content_type,
                    session_id=session_id,
                    blob_key=file_id,
                )
            )
            if capture is None:
                capture = SqlAnnotationCapture(
                    workspace_id=workspace_id,
                    user_id=user_id,
                    grant_id=grant_id,
                    capture_id=capture_id,
                    batch_id=batch_id,
                    session_id=session_id,
                )
                session.add(capture)
            capture.sha256 = sha256
            capture.file_id = file_id
            capture.expires_at = now + 24 * 3600
            return (
                {"file_id": file_id, "sha256": sha256, "expires_at": capture.expires_at},
                old_file,
            )

        return run_write_transaction(self._session_immediate, "stage_annotation_screenshot", write)

    def cleanup_expired_annotation_staging(
        self,
        user_id: str,
        grant_id: str,
        delete_blob: Callable[[str], None],
        *,
        limit: int = 20,
    ) -> int:
        """Remove only this owner's expired, uncommitted file rows in bounded pages."""
        now = int(time.time())

        def write(session: Session) -> int:
            rows = list(
                session.scalars(
                    select(SqlAnnotationCapture)
                    .where(
                        SqlAnnotationCapture.workspace_id == current_workspace_id(),
                        SqlAnnotationCapture.user_id == user_id,
                        SqlAnnotationCapture.grant_id == grant_id,
                        SqlAnnotationCapture.committed.is_(False),
                        SqlAnnotationCapture.expires_at <= now,
                        SqlAnnotationCapture.file_id.is_not(None),
                    )
                    .order_by(SqlAnnotationCapture.expires_at, SqlAnnotationCapture.capture_id)
                    .limit(limit)
                    .with_for_update()
                )
            )
            retired = 0
            for capture in rows:
                if capture.file_id is None:
                    continue
                delete_blob(capture.file_id)
                retired += 1
                file_row = session.get(SqlFile, (current_workspace_id(), capture.file_id))
                if file_row is not None:
                    session.delete(file_row)
                capture.file_id = None
                capture.expires_at = None
            return retired

        return run_write_transaction(
            self._session_immediate, "cleanup_expired_annotation_staging", write
        )

    def list_expired_annotation_staging(
        self, *, limit: int = 200
    ) -> list[tuple[int, str, str, str, str]]:
        """Find expired staging across workspaces for the periodic cleanup job."""
        with self._session("list_expired_annotation_staging") as session:
            rows = session.scalars(
                select(SqlAnnotationCapture)
                .where(
                    SqlAnnotationCapture.committed.is_(False),
                    SqlAnnotationCapture.expires_at <= int(time.time()),
                    SqlAnnotationCapture.file_id.is_not(None),
                )
                .order_by(
                    SqlAnnotationCapture.expires_at,
                    SqlAnnotationCapture.workspace_id,
                    SqlAnnotationCapture.capture_id,
                )
                .limit(limit)
            )
            return [
                (row.workspace_id, row.user_id, row.grant_id, row.capture_id, row.file_id)
                for row in rows
                if row.file_id is not None
            ]

    def retire_expired_annotation_staging(
        self,
        candidate: tuple[int, str, str, str, str],
        delete_blob: Callable[[str], None],
    ) -> bool:
        """Recheck expiry under lock and delete bytes before releasing the SQL claim."""
        workspace_id, user_id, grant_id, capture_id, file_id = candidate

        def write(session: Session) -> bool:
            capture = session.get(
                SqlAnnotationCapture,
                (workspace_id, user_id, grant_id, capture_id),
                with_for_update=True,
            )
            if (
                capture is None
                or capture.committed
                or capture.file_id != file_id
                or capture.expires_at is None
                or capture.expires_at > int(time.time())
            ):
                return False
            delete_blob(file_id)
            file_row = session.get(SqlFile, (workspace_id, file_id))
            if file_row is not None:
                session.delete(file_row)
            capture.file_id = None
            capture.expires_at = None
            return True

        return run_write_transaction(
            self._session_immediate, "retire_expired_annotation_staging", write
        )

    def annotation_receipt_for_item(
        self, session_id: str, item_id: str
    ) -> dict[str, object] | None:
        """Let the existing startup worker distinguish annotation pending rows."""
        with self._session("lookup_annotation_pending") as session:
            row = session.scalar(
                select(SqlAnnotationReceipt).where(
                    SqlAnnotationReceipt.workspace_id == current_workspace_id(),
                    SqlAnnotationReceipt.session_id == session_id,
                    SqlAnnotationReceipt.item_id == item_id,
                )
            )
            if row is None:
                return None
            receipt = self._annotation_receipt(row)
            grant = session.get(SqlDeviceGrant, (current_workspace_id(), row.grant_id))
            receipt.update(
                user_id=row.user_id,
                grant_id=row.grant_id,
                generation=grant.account_generation if grant is not None else None,
            )
            return receipt

    def get_annotation_receipt(
        self, user_id: str, grant_id: str, batch_id: str
    ) -> dict[str, object] | None:
        """Read only a receipt owned by this user and grant."""
        with self._session("read_annotation_receipt") as session:
            row = session.get(
                SqlAnnotationReceipt,
                (current_workspace_id(), user_id, grant_id, batch_id),
            )
            return self._annotation_receipt(row) if row is not None else None

    def get_old_annotation_receipt(
        self, user_id: str, generation: str, grant_id: str, batch_id: str
    ) -> dict[str, object]:
        """First-party check of one original owner's old batch after credential loss."""
        with self._session("read_old_annotation_receipt_owner") as session:
            owner = session.get(SqlAnnotationGrantOwner, (current_workspace_id(), grant_id))
            if owner is None or owner.user_id != user_id or owner.account_generation != generation:
                raise AnnotationFailure(404, "not_found")
            grant = session.get(SqlDeviceGrant, (current_workspace_id(), grant_id))
            closed = (
                grant is None
                or grant.status != encode_device_grant_status("redeemed")
                or grant.approved_at is None
                or grant.approved_at <= int(time.time()) - 30 * 24 * 3600
            )
        receipt = self.get_annotation_receipt(user_id, grant_id, batch_id)
        if receipt is not None:
            return receipt
        return {"batch_id": batch_id, "state": "not_admitted" if closed else "unknown_record"}

    def begin_annotation_dispatch(
        self,
        user_id: str,
        grant_id: str,
        generation: str,
        batch_id: str,
        *,
        target_live: bool,
        explicit_retry: bool = False,
    ) -> dict[str, object] | None:
        """Commit ready→dispatching before the first runner call."""
        now = int(time.time())

        def write(session: Session) -> dict[str, object] | None:
            self._annotation_authority(session, user_id, grant_id, generation, now)
            key = (current_workspace_id(), user_id, grant_id, batch_id)
            row = session.get(SqlAnnotationReceipt, key)
            if row is None or row.dispatch_phase != "ready":
                return None
            self._annotation_target(session, user_id, row.session_id)
            row = session.get(
                SqlAnnotationReceipt, key, with_for_update=True, populate_existing=True
            )
            if row is None or row.dispatch_phase != "ready":
                return None
            if not target_live:
                row.retry_required = True
                return None
            if row.retry_required and not explicit_retry:
                return None
            row.retry_required = False
            row.dispatch_phase = "dispatching"
            return self._annotation_receipt(row)

        return run_write_transaction(self._session_immediate, "begin_annotation_dispatch", write)

    def mark_annotation_uncertain(self, session_id: str, item_id: str) -> None:
        """A recovered post-CAS pending item may have reached its runner."""

        def write(session: Session) -> None:
            row = session.scalar(
                select(SqlAnnotationReceipt)
                .where(
                    SqlAnnotationReceipt.workspace_id == current_workspace_id(),
                    SqlAnnotationReceipt.session_id == session_id,
                    SqlAnnotationReceipt.item_id == item_id,
                    SqlAnnotationReceipt.dispatch_phase == "dispatching",
                )
                .with_for_update()
            )
            if row is not None:
                row.dispatch_phase = "uncertain"

        run_write_transaction(self._session_immediate, "mark_annotation_uncertain", write)

    def defer_unsubmitted_annotation(
        self, session_id: str, item_id: str, *, runner_reported: bool = False
    ) -> None:
        """Keep a known-unsent input pending for an explicit retry."""

        def write(session: Session) -> None:
            row = session.scalar(
                select(SqlAnnotationReceipt)
                .where(
                    SqlAnnotationReceipt.workspace_id == current_workspace_id(),
                    SqlAnnotationReceipt.session_id == session_id,
                    SqlAnnotationReceipt.item_id == item_id,
                    SqlAnnotationReceipt.dispatch_phase.in_(
                        ("dispatching", "uncertain") if runner_reported else ("dispatching",)
                    ),
                )
                .with_for_update()
            )
            if row is not None:
                row.dispatch_phase = "ready"
                row.retry_required = True
                pending = session.scalar(
                    select(SqlConversationItem)
                    .where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id == session_id,
                        SqlConversationItem.id == item_id,
                        SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                    )
                    .with_for_update()
                )
                if pending is not None and pending.status == encode_item_status("incomplete"):
                    pending.status = encode_item_status("in_progress")

        run_write_transaction(self._session_immediate, "defer_unsubmitted_annotation", write)

    def defer_annotation_input(self, session_id: str, item_id: str) -> None:
        """A stopped or failed launch cannot auto-deliver a ready annotation."""

        def write(session: Session) -> None:
            row = session.scalar(
                select(SqlAnnotationReceipt)
                .where(
                    SqlAnnotationReceipt.workspace_id == current_workspace_id(),
                    SqlAnnotationReceipt.session_id == session_id,
                    SqlAnnotationReceipt.item_id == item_id,
                    SqlAnnotationReceipt.dispatch_phase == "ready",
                )
                .with_for_update()
            )
            if row is not None:
                row.retry_required = True

        run_write_transaction(self._session_immediate, "defer_annotation_input", write)

    def _decode_item_snapshots(
        self,
        snapshots: list[tuple[str, int, int, str, int, str | None, str]],
    ) -> list[ConversationItem]:
        """Decode raw deleted-item column tuples after the write lock is released."""
        decoded = self._decode_item_data_batch([entry[6] for entry in snapshots])
        items: list[ConversationItem] = []
        for (
            item_id,
            raw_type,
            raw_status,
            response_id,
            created_at,
            created_by,
            _,
        ), data_json in zip(snapshots, decoded, strict=True):
            item_type = decode_item_type(raw_type)
            items.append(
                ConversationItem(
                    id=item_id,
                    type=item_type,
                    status=decode_item_status(raw_status),
                    response_id=response_id,
                    created_at=created_at,
                    data=parse_item_data(item_type, json.loads(data_json)),
                    created_by=created_by,
                )
            )
        return items

    def settle_pending_inputs(
        self,
        conversation_id: str,
        *,
        cancel: bool = False,
        cancelled_out: list[ConversationItem] | None = None,
    ) -> list[str]:
        """Settle startup and queued inputs under the same lock as claims and appends."""

        def write(
            session: Session,
        ) -> tuple[
            list[str],
            list[tuple[str, int, int, str, int, str | None, str]],
        ]:
            self._lock_conversation(session, conversation_id)
            deleted: list[tuple[str, int, int, str, int, str | None, str]] = []
            submitted, _ = self._settle_pending_inputs(
                session,
                conversation_id,
                cancel=cancel,
                deleted_out=deleted if (cancel and cancelled_out is not None) else None,
            )
            return submitted, deleted

        submitted, deleted = run_write_transaction(
            self._conv_session_immediate, "settle_pending_inputs", write
        )
        if cancelled_out is not None and deleted:
            cancelled_out.extend(self._decode_item_snapshots(deleted))
        return submitted

    def _settle_pending_inputs(
        self,
        session: Session,
        conversation_id: str,
        *,
        cancel: bool,
        deleted_out: list[tuple[str, int, int, str, int, str | None, str]] | None = None,
    ) -> tuple[list[str], str | None]:
        rows = list(
            session.scalars(
                select(SqlConversationItem)
                .where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == conversation_id,
                    SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                )
                .order_by(SqlConversationItem.id)
                .limit(MAX_PENDING_INPUTS + 1)
            )
        )
        if len(rows) > MAX_PENDING_INPUTS:
            raise OmnigentError("Too many startup inputs to settle", code=ErrorCode.CONFLICT)
        incomplete = encode_item_status("incomplete")
        submitted = [row.id for row in rows if row.status == incomplete]
        remaining = rows
        if cancel and rows:
            receipts = {}
            # Annotation admission requires metadata and inputs in the same database.
            if self._engine is self._conv_engine:
                receipts = {
                    receipt.item_id: receipt
                    for receipt in session.scalars(
                        select(SqlAnnotationReceipt)
                        .where(
                            SqlAnnotationReceipt.workspace_id == current_workspace_id(),
                            SqlAnnotationReceipt.session_id == conversation_id,
                            SqlAnnotationReceipt.item_id.in_([row.id for row in rows]),
                        )
                        .with_for_update()
                    )
                }
            submitted = [item_id for item_id in submitted if item_id not in receipts]
            remaining = []
            for row in rows:
                if (receipt := receipts.get(row.id)) is not None:
                    if receipt.dispatch_phase == "ready":
                        receipt.retry_required = True
                    remaining.append(row)
                elif row.status == incomplete:
                    remaining.append(row)
                else:
                    if deleted_out is not None:
                        deleted_out.append(
                            (
                                row.id,
                                row.type,
                                row.status,
                                row.response_id,
                                row.created_at,
                                row.created_by,
                                row.data,
                            )
                        )
                    session.delete(row)
        label = session.get(
            SqlConversationLabel, (current_workspace_id(), conversation_id, STARTUP_LABEL)
        )
        if not remaining:
            if label is not None:
                session.delete(label)
            startup_label_value: str | None = None
        else:
            cancelled = cancel or (submitted and label is not None and label.value == "cancelled")
            startup_label_value = "cancelled" if cancelled else "ready"
            _upsert_labels(
                session,
                conversation_id,
                {STARTUP_LABEL: startup_label_value},
                now_epoch(),
            )
        return submitted, startup_label_value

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
        expected_status = encode_item_status(expected)
        with self._conv_session("read_pending_input_transition") as reader:
            before = reader.execute(
                select(SqlConversationItem.created_at, SqlConversationItem.data)
                .where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == conversation_id,
                    SqlConversationItem.id == item_id,
                    SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                    SqlConversationItem.status == expected_status,
                )
                .limit(1)
            ).one_or_none()
        if before is None:
            return False
        created_at, before_data = before
        check_receipt = receipt_deadline is not None or expected_receipt_deadline is not None
        updated_data = None
        if check_receipt:
            # Decode or encode before taking the write lock, as for regular appends.
            payload = json.loads(self._decode_item_data_batch([before_data])[0])
            options = payload.get("startup_options") or {}
            if expected_receipt_deadline is not None:
                required = (
                    None if expected_receipt_deadline == "unset" else expected_receipt_deadline
                )
                if options.get("receipt_deadline") != required:
                    return False
            if receipt_deadline is not None:
                payload["startup_options"] = {**options, "receipt_deadline": receipt_deadline}
                updated_data = self._encode_item_data_batch([json.dumps(payload)])[0]

        def write(session: Session) -> bool:
            self._lock_conversation(session, conversation_id)
            if expected_labels is not None:
                conversation = session.get(
                    SqlConversation, (current_workspace_id(), conversation_id)
                )
                labels = dict(
                    session.execute(
                        select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.conversation_id == conversation_id,
                            SqlConversationLabel.key.in_(expected_labels),
                        )
                    )
                    .tuples()
                    .all()
                )
                if (
                    conversation is None
                    or conversation.archived
                    or any(labels.get(name) != value for name, value in expected_labels.items())
                ):
                    return False
            row = session.get(
                SqlConversationItem,
                (
                    current_workspace_id(),
                    conversation_id,
                    item_id,
                    created_at,
                ),
            )
            if (
                row is None
                or row.response_id != PENDING_INPUT_RESPONSE_ID
                or row.status != expected_status
                or (check_receipt and row.data != before_data)
            ):
                return False
            if status is None:
                session.delete(row)
            else:
                row.status = encode_item_status(status)
                if updated_data is not None:
                    row.data = updated_data
            return True

        return run_write_transaction(
            self._conv_session_immediate, "transition_pending_input", write
        )

    def get_item(self, conversation_id: str, item_id: str) -> ConversationItem | None:
        """
        Fetch one persisted item by id, or ``None`` when absent.

        A point lookup on the ``(workspace_id, conversation_id, id)`` primary key.

        :param conversation_id: The conversation to look in, e.g. ``"conv_abc123"``.
        :param item_id: The item id, e.g. a source-derived ``stable_id``.
        :returns: The item, or ``None``.
        """
        with self._conv_session("get_item") as session:
            row = session.execute(
                select(SqlConversationItem).where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == conversation_id,
                    SqlConversationItem.id == item_id,
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            [data] = self._decode_item_data_batch([row.data])
            return _to_item(row, data)

    def transcript_boundary_after_item(self, conversation_id: str, item_id: str) -> int | None:
        with self._conv_session("capture_transcript_boundary") as session:
            position = session.scalar(
                select(SqlConversationItem.position).where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == conversation_id,
                    SqlConversationItem.id == item_id,
                )
            )
            return None if position is None else position + 1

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
        List items in a conversation with cursor-based pagination.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param limit: Maximum number of items to return.
        :param after: Cursor item ID; return items appearing
            after this item in sort order,
            e.g. ``"msg_xyz789"``.
        :param before: Cursor item ID; return items appearing
            before this item in sort order.
        :param order: Sort direction on position,
            ``"asc"`` or ``"desc"``.
        :param type: Optional item type filter. When provided, only items
            with this type are returned, e.g. ``"compaction"``. ``None``
            means return all types.
        :param before_position: Exclusive transcript position bound captured by a turn event.
        :param created_since: Inclusive creation timestamp bound, independent of position.
        :returns: A :class:`PagedList` of
            :class:`ConversationItem` objects.
        """
        with self._conv_session("list_items") as session:
            is_asc = order == "asc"
            sort_fn = asc if is_asc else desc
            # Load only the columns _to_item reads. search_text is a wide Text
            # column (roughly mirrors the message body) that this read path never
            # touches; on Postgres it is TOAST-ed, so omitting it skips a detoast
            # and roughly halves the bytes pulled per row on a chatty conversation.
            stmt = (
                select(SqlConversationItem)
                .options(
                    load_only(
                        SqlConversationItem.id,
                        SqlConversationItem.type,
                        SqlConversationItem.status,
                        SqlConversationItem.response_id,
                        SqlConversationItem.created_at,
                        SqlConversationItem.data,
                        SqlConversationItem.created_by,
                        # position stitches chunked reads below; loading it here
                        # avoids a per-chunk lazy refresh that would pull the
                        # wide search_text column back in.
                        SqlConversationItem.position,
                    )
                )
                .where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == conversation_id,
                    SqlConversationItem.response_id != PENDING_INPUT_RESPONSE_ID,
                )
            )
            if before_position is not None:
                stmt = stmt.where(SqlConversationItem.position < before_position)
            if created_since is not None:
                stmt = stmt.where(SqlConversationItem.created_at >= created_since)
            if type is not None:
                stmt = stmt.where(SqlConversationItem.type == encode_item_type(type))
            if response_id is not None:
                stmt = stmt.where(SqlConversationItem.response_id == response_id)
            if after:
                after_pos = self._resolve_item_cursor_position(session, conversation_id, after)
                # "after" = further in sort direction
                stmt = stmt.where(
                    SqlConversationItem.position > after_pos
                    if is_asc
                    else SqlConversationItem.position < after_pos
                )
            if before:
                before_pos = self._resolve_item_cursor_position(session, conversation_id, before)
                # "before" = opposite of sort direction
                stmt = stmt.where(
                    SqlConversationItem.position < before_pos
                    if is_asc
                    else SqlConversationItem.position > before_pos
                )
            # Never ask the backend for more than the per-statement row cap:
            # deployed managed Postgres failed one oversized read of a large
            # conversation while serving the same rows fine in smaller
            # statements. Chunks stitch on position (unique per conversation
            # via the append counter); pages at or under the cap remain the
            # single statement they always were.
            stmt = stmt.order_by(sort_fn(SqlConversationItem.position))
            target = limit + 1  # one sentinel row decides has_more
            rows: list[SqlConversationItem] = []
            last_position: int | None = None
            while len(rows) < target:
                chunk_stmt = stmt
                if last_position is not None:
                    chunk_stmt = chunk_stmt.where(
                        SqlConversationItem.position > last_position
                        if is_asc
                        else SqlConversationItem.position < last_position
                    )
                chunk_size = min(target - len(rows), _LIST_ITEMS_MAX_ROWS_PER_STATEMENT)
                chunk = list(session.execute(chunk_stmt.limit(chunk_size)).scalars().all())
                rows.extend(chunk)
                if len(chunk) < chunk_size:
                    break
                last_position = chunk[-1].position
            has_more = len(rows) > limit
            if has_more:
                rows = rows[:limit]
            decoded = self._decode_item_data_batch([r.data for r in rows])
            items = [_to_item(r, d) for r, d in zip(rows, decoded, strict=True)]
            return PagedList(
                data=items,
                first_id=items[0].id if items else None,
                last_id=items[-1].id if items else None,
                has_more=has_more,
            )

    def get_compaction_stats(self, conversation_id: str) -> CompactionStats:
        """
        Return the compaction aggregate for one conversation.

        Aggregates over the newest ``COMPACTION_COUNT_CAP`` compaction
        items, walked newest-first on the conversation/type/position
        index, so a snapshot does bounded work however many times the
        session has compacted; ``count`` saturates at the cap.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :returns: A :class:`CompactionStats`; ``count=0`` with
            ``last_compaction_at=None`` when the conversation has no
            compaction items (or does not exist).
        """
        newest = (
            select(SqlConversationItem.created_at)
            .where(
                SqlConversationItem.workspace_id == current_workspace_id(),
                SqlConversationItem.conversation_id == conversation_id,
                SqlConversationItem.type == encode_item_type("compaction"),
            )
            .order_by(SqlConversationItem.position.desc())
            .limit(COMPACTION_COUNT_CAP)
            .subquery()
        )
        with self._conv_session("select_compaction_stats") as session:
            count, last_at = session.execute(
                select(func.count(), func.max(newest.c.created_at)).select_from(newest)
            ).one()
        return CompactionStats(
            count=int(count or 0),
            last_compaction_at=int(last_at) if last_at is not None else None,
        )

    @staticmethod
    def _resolve_item_cursor_position(
        session: Session,
        conversation_id: str,
        cursor_id: str,
    ) -> int:
        """
        Resolve an item cursor id to its ``position`` at read time.

        Scoped to ``conversation_id`` so the lookup lands on the
        ``(workspace_id, conversation_id, id)`` primary key as a point
        lookup, and so another conversation's cursor id can never supply a
        cutoff position. Resolving eagerly (instead of a correlated scalar
        subquery, which yields NULL for a missing row) makes an
        unresolvable cursor distinguishable from a completed enumeration
        rather than silently truncating it.

        :param session: Open conversation-DB session.
        :param conversation_id: The conversation being listed.
        :param cursor_id: The ``after``/``before`` item id.
        :returns: The cursor item's position.
        :raises StaleCursorError: If no such item exists in this
            conversation — deleted between two page fetches, or a cursor
            id from another conversation.
        """
        position = session.execute(
            select(SqlConversationItem.position).where(
                SqlConversationItem.workspace_id == current_workspace_id(),
                SqlConversationItem.conversation_id == conversation_id,
                SqlConversationItem.id == cursor_id,
            )
        ).scalar_one_or_none()
        if position is None:
            raise StaleCursorError(cursor_id)
        return position

    def list_latest_message_items_for_conversations(
        self,
        conversation_ids: list[str],
        per_conversation_limit: int = 10,
    ) -> dict[str, list[ConversationItem]]:
        """
        Return newest message items for multiple conversations.

        Uses ``row_number() over (partition by conversation_id order by
        position desc)`` so the database returns at most
        ``per_conversation_limit`` message rows per conversation. This keeps
        child-session summary rendering to one query instead of an N+1
        ``list_items`` fan-out.

        :param conversation_ids: Conversation ids to fetch messages for,
            e.g. ``["conv_child1", "conv_child2"]``.
        :param per_conversation_limit: Maximum number of message items per
            conversation, e.g. ``10``.
        :returns: Mapping from every unique input id to its newest message
            items in descending position order.
        """
        unique_ids = list(dict.fromkeys(conversation_ids))
        result: dict[str, list[ConversationItem]] = {cid: [] for cid in unique_ids}
        if not unique_ids or per_conversation_limit <= 0:
            return result

        with self._conv_session("list_latest_message_items_for_conversations") as session:
            ranked = _ranked_latest_message_items(unique_ids)
            rows = session.execute(
                select(ranked)
                .where(ranked.c.row_num <= per_conversation_limit)
                .order_by(ranked.c.conversation_id, ranked.c.position.desc())
            ).all()
            decoded = self._decode_item_data_batch([row.data for row in rows])
            for row, data_json in zip(rows, decoded, strict=True):
                result[row.conversation_id].append(_to_item(row, data_json))  # type: ignore[arg-type]
        return result

    def _encode_item_data(self, data_json: str) -> str:
        """
        Transform an item's serialized ``data`` JSON on its way into the
        ``conversation_items.data`` column. Inverse of
        :meth:`_decode_item_data_batch`.

        The default is identity — the column stays plaintext ``Text`` and the
        JSON is returned unchanged. A subclass may override to compress or
        encrypt the payload, provided it applies the matching inverse in
        :meth:`_decode_item_data_batch` (and maps the column to a binary type if
        the transform yields non-text bytes).
        """
        return data_json

    def _encode_item_data_batch(self, data_jsons: list[str]) -> list[str]:
        """
        Encode a whole page of item ``data`` JSONs on write, the write-side
        mirror of :meth:`_decode_item_data_batch`. Returns one encoded value per
        input, in order.

        The default fans out to per-item :meth:`_encode_item_data`, so a store
        that overrides only the per-item hook is unaffected. A subclass whose
        encode carries a per-call cost (e.g. one encrypt RPC) should override
        *this* method to transform every item in a single call instead of one
        per item — :meth:`append` invokes it once for the whole batch.
        """
        return [self._encode_item_data(data_json) for data_json in data_jsons]

    def _decode_item_data_batch(self, stored: list[str]) -> list[str]:
        """
        Inverse of :meth:`_encode_item_data` for a whole page of rows, applied
        when reading. Returns one decoded ``data`` JSON per input, in order.

        The default returns the values unchanged (the column is plaintext). A
        subclass that encoded the column on write reverses it here; overriding
        the *batch* — rather than a per-row hook — lets it decode the page in a
        single pass (e.g. one bulk decrypt call) instead of once per row.
        """
        return stored

    def _item_search_text(self, item: NewConversationItem) -> str | None:
        """
        Plain-text extraction of *item* persisted in ``search_text`` and indexed
        for full-text search by :meth:`append`.

        The default extracts the searchable text as before. A subclass whose
        schema omits ``search_text`` (e.g. because ``data`` is stored opaquely
        and cannot be searched in SQL) returns ``None`` to skip persisting the
        column and its FTS row entirely.
        """
        return strip_nul_bytes(extract_search_text(item))

    @staticmethod
    def _idempotent_item_id(conversation_id: str, key: str) -> str:
        return hashlib.sha256(json.dumps([conversation_id, key]).encode()).hexdigest()[:32]

    def find_idempotent_item(self, conversation_id: str, key: str) -> ConversationItem | None:
        item_id = self._idempotent_item_id(conversation_id, key)
        with self._conv_session("find_idempotent_item") as session:
            row = session.execute(
                select(SqlConversationItem).where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == conversation_id,
                    SqlConversationItem.id == item_id,
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            session.expunge(row)
        return _to_item(row, self._decode_item_data_batch([row.data])[0])

    def append(
        self,
        conversation_id: str,
        items: list[NewConversationItem],
        *,
        while_label: str | tuple[str, str | None] | None = None,
        claim_absent_label: str | None = None,
    ) -> list[ConversationItem]:
        """
        Append items to a conversation.

        Assigns a globally unique ID, timestamp, and incrementing
        position to each item. Also inserts FTS records for
        searchability.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param items: List of :class:`NewConversationItem` objects
            to persist.
        :returns: The persisted :class:`ConversationItem` list
            with store-assigned IDs and timestamps.
        """
        now = now_epoch()
        if any(item.native_recovery for item in items) and len(items) != 1:
            raise NativeReplayConflictError("Historical recovery requires one ordered item")

        # Encode every item payload up front, in one batch, BEFORE opening the
        # write transaction. The transform depends only on item data, not on any
        # row we lock, so a subclass whose encode is a per-call RPC (encrypt)
        # issues one call for the page and never holds the conversation's
        # FOR UPDATE lock while it round-trips. strip_nul_bytes runs here so a
        # Postgres text column never sees a NUL (tool output can embed one, e.g.
        # reading a binary file), which would abort the whole INSERT.
        recovery_candidates: dict[int, NewConversationItem] = {}
        input_candidates: set[int] = set()
        interruption_notices: set[int] = set()
        for index, item in enumerate(items):
            if (
                isinstance(item.data, MessageData)
                and item.data.role == "user"
                and (not item.data.is_meta or item.data.user_authored)
            ) or (isinstance(item.data, SlashCommandData) and item.data.kind == "skill"):
                input_candidates.add(index)
            if isinstance(item.data, MessageData) and not item.data.user_authored:
                from omnigent.inner.executor import is_interruption_marker

                if is_interruption_marker({"role": item.data.role, "content": item.data.content}):
                    interruption_notices.add(index)
            if isinstance(item.data, MessageData) and is_native_recovery_echo(item.data):
                recovery_candidates[index] = item.model_copy(
                    update={"data": item.data.model_copy(update={"is_meta": True})}
                )
        # Native echoes omit the submitted input ID. Prepare both forms so the
        # locked recovery claim can decide without an encryption RPC under lock.
        raw_jsons = [
            strip_nul_bytes(json.dumps(item.data.model_dump(exclude_none=True)))
            for item in [*items, *recovery_candidates.values()]
        ]
        encoded_data = self._encode_item_data_batch(raw_jsons)
        recovery_encoded = dict(zip(recovery_candidates, encoded_data[len(items) :], strict=True))
        workspace_id = current_workspace_id()
        # Precompute per-item row values (sans position) BEFORE the write
        # transaction so a CockroachDB 40001 replay reuses the same generated
        # ids: a retry must be indistinguishable from the first attempt. A
        # stable id doubles as the row id so an idempotent re-post targets the
        # same primary key (see the dedup probe inside ``write``).
        prepared_rows: list[tuple[NewConversationItem, dict[str, object], str | None]] = []
        for item, data in zip(items, encoded_data[: len(items)], strict=True):
            search = self._item_search_text(item)
            if item.response_id == PENDING_INPUT_RESPONSE_ID and search is not None:
                search = ""
            # Our derivation, moved into upstream's precompute: an idempotency
            # key must map to the SAME row id on a re-post, and precomputing it
            # here is what makes a CockroachDB 40001 replay reuse it.
            item_id = item.stable_id or (
                self._idempotent_item_id(conversation_id, item.idempotency_key)
                if item.idempotency_key is not None
                else generate_item_id(item.type)
            )
            values: dict[str, object] = {
                "workspace_id": workspace_id,
                "id": item_id,
                "conversation_id": conversation_id,
                "response_id": item.response_id,
                "created_at": now,
                "status": encode_item_status(item.status),
                "type": encode_item_type(item.type),
                "data": data,
                "created_by": item.created_by,
            }
            # A backend may omit search_text (see _item_search_text): when it
            # returns None we drop the column so a schema without it still
            # works, and skip its FTS row. The hook is all-or-nothing per
            # store, so the key set stays uniform across the executemany.
            if search is not None:
                values["search_text"] = search
            prepared_rows.append((item, values, search))

        def write(session: Session) -> list[ConversationItem]:
            # Built fresh on every attempt: a CockroachDB 40001 replay must
            # re-run the dedup probe against a fresh snapshot and rebuild the
            # result list rather than appending to a previous attempt's.
            persisted: list[ConversationItem] = []
            # Lock the conversation row to serialize position writes.
            # On PostgreSQL this is a row-level FOR UPDATE lock; on
            # SQLite the database-level lock already serializes.
            self._lock_conversation(session, conversation_id)

            if while_label is not None:
                from omnigent.stores.conversation_store import ConversationLabelConditionFailed

                label_key, expected_value = (
                    while_label if isinstance(while_label, tuple) else (while_label, None)
                )
                present = session.scalar(
                    select(SqlConversationLabel.value).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key == label_key,
                    )
                )
                if isinstance(while_label, tuple):
                    if present != expected_value:
                        raise ConversationLabelConditionFailed
                elif present is None:
                    raise ConversationLabelConditionFailed
                if not items:
                    return []

            if claim_absent_label is not None:
                from omnigent.stores.conversation_store import ConversationLabelConditionFailed

                existing_claim = session.scalar(
                    select(SqlConversationLabel.value).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key == claim_absent_label,
                    )
                )
                if existing_claim:
                    raise ConversationLabelConditionFailed

            stable_ids = list(
                dict.fromkeys(item.stable_id for item in items if item.stable_id is not None)
            )
            replaced_ids = {item.replaces_pending_id for item in items}
            existing_ids: set[str] = set()
            for start in range(0, len(stable_ids), _APPEND_STABLE_ID_PROBE_BATCH):
                batch = stable_ids[start : start + _APPEND_STABLE_ID_PROBE_BATCH]
                probe = select(SqlConversationItem.id).where(
                    SqlConversationItem.workspace_id == workspace_id,
                    SqlConversationItem.conversation_id == conversation_id,
                    SqlConversationItem.id.in_(batch),
                )
                if replacements_pending := replaced_ids - {None}:
                    probe = probe.where(
                        ~(
                            SqlConversationItem.id.in_(replacements_pending)
                            & (SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID)
                        )
                    )
                existing_ids.update(session.scalars(probe))
            has_new_input = any(
                index in input_candidates and item.stable_id not in existing_ids
                for index, item in enumerate(items)
            )
            recovery = _read_session_recovery(session, conversation_id) if has_new_input else None
            replacements: dict[str, tuple[int, int]] = {}
            for item, prepared, _ in prepared_rows:
                if item.replaces_pending_id is None or item.stable_id in existing_ids:
                    continue
                row = session.scalar(
                    select(SqlConversationItem)
                    .where(
                        SqlConversationItem.workspace_id == workspace_id,
                        SqlConversationItem.conversation_id == conversation_id,
                        SqlConversationItem.id == item.replaces_pending_id,
                        SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                    )
                    .limit(1)
                )
                if row is not None:
                    replacements[cast(str, prepared["id"])] = (row.position, row.created_at)
                    if item.annotation_delivery_confirmed:
                        receipt = session.scalar(
                            select(SqlAnnotationReceipt)
                            .where(
                                SqlAnnotationReceipt.workspace_id == workspace_id,
                                SqlAnnotationReceipt.session_id == conversation_id,
                                SqlAnnotationReceipt.item_id == row.id,
                                SqlAnnotationReceipt.dispatch_phase.in_(
                                    ("dispatching", "uncertain")
                                ),
                            )
                            .with_for_update()
                        )
                        if receipt is not None:
                            receipt.dispatch_phase = "confirmed"
                    session.execute(
                        delete(SqlConversationItem).where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == conversation_id,
                            SqlConversationItem.id == row.id,
                            SqlConversationItem.created_at == row.created_at,
                        )
                    )

            new_pending = {
                cast(str, values["id"])
                for item, values, _ in prepared_rows
                if item.response_id == PENDING_INPUT_RESPONSE_ID
                and item.stable_id not in existing_ids
            }
            if new_pending:
                queued = list(
                    session.scalars(
                        select(SqlConversationItem.id)
                        .where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == conversation_id,
                            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                        )
                        .limit(MAX_PENDING_INPUTS)
                    )
                )
                if len(queued) + len(new_pending) > MAX_PENDING_INPUTS:
                    raise OmnigentError(
                        "Too many messages waiting for startup", code=ErrorCode.CONFLICT
                    )

            conv_row = session.get(SqlConversation, (current_workspace_id(), conversation_id))

            # Allocate item positions from the conversation's maintained
            # next_position counter instead of running a MAX(position) aggregate
            # on every append. Reading + advancing the counter under
            # _lock_conversation keeps allocation O(1), drops a query per write,
            # and stays collision-free. The aggregate is an index lookup on this
            # schema (ix_conversation_items_conversation_id_position), but a
            # maintained counter avoids the per-append round-trip regardless and
            # scales to backends where that same allocation is a full scan.
            #
            # Backwards compatibility: conversations created before this counter
            # existed have next_position = NULL; fall back to a one-time
            # MAX(position) scan (coalesce to -1 so the first item gets 0), then
            # persist the counter below so every later append is scan-free.
            if conv_row is not None and conv_row.next_position is not None:
                next_pos = conv_row.next_position
            else:
                next_pos = (
                    session.execute(
                        select(func.coalesce(func.max(SqlConversationItem.position), -1)).where(
                            SqlConversationItem.workspace_id == current_workspace_id(),
                            SqlConversationItem.conversation_id == conversation_id,
                        )
                    ).scalar_one()
                    + 1
                )

            fts_rows: list[tuple[str, str, str]] = []
            row_values: list[dict[str, object]] = []
            fresh_items: list[tuple[int, NewConversationItem]] = []
            batch_stable: dict[str, ConversationItem] = {}
            has_new_conversation_activity = False
            for index, (item, prepared, search) in enumerate(prepared_rows):
                item_id = cast(str, prepared["id"])
                recovery_echo = recovery_candidates.get(index)
                if item.stable_id is not None and item.stable_id in batch_stable:
                    persisted.append(
                        batch_stable[item.stable_id].model_copy(update={"deduplicated": True})
                    )
                    continue
                if item.native_recovery:
                    # Match the NEXT historical item under the same lock used
                    # for appends. Batch-derived response IDs are not stable
                    # across a cold read. Never search ahead by message text.
                    after_position = -1
                    if item.recovery_after is not None:
                        try:
                            uuid_to_bytes(item.recovery_after)
                        except ValueError as exc:
                            raise NativeReplayConflictError(
                                "Historical recovery cursor is missing"
                            ) from exc
                        after_position = session.execute(
                            select(SqlConversationItem.position).where(
                                SqlConversationItem.workspace_id == workspace_id,
                                SqlConversationItem.conversation_id == conversation_id,
                                SqlConversationItem.id == item.recovery_after,
                            )
                        ).scalar_one_or_none()
                        if after_position is None:
                            raise NativeReplayConflictError(
                                "Historical recovery cursor is missing"
                            )
                    historical = session.execute(
                        select(SqlConversationItem)
                        .where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == conversation_id,
                            SqlConversationItem.position > after_position,
                        )
                        .order_by(SqlConversationItem.position)
                        .limit(1)
                    ).scalar_one_or_none()
                    if historical is not None:
                        existing = _to_item(
                            historical, self._decode_item_data_batch([historical.data])[0]
                        )
                        source_row = session.execute(
                            select(SqlConversationItem.id).where(
                                SqlConversationItem.workspace_id == workspace_id,
                                SqlConversationItem.conversation_id == conversation_id,
                                SqlConversationItem.id == item_id,
                            )
                        ).scalar_one_or_none()
                        if source_row is not None and source_row != historical.id:
                            raise NativeReplayConflictError("Transcript source is out of order")
                        if not (
                            existing.matches_native_replay(
                                item, exact_source=historical.id == item_id
                            )
                            or (
                                recovery_echo is not None
                                and existing.matches_native_replay(
                                    recovery_echo, exact_source=historical.id == item_id
                                )
                            )
                        ):
                            if (
                                item.type == "reasoning"
                                and existing.type != "reasoning"
                                and source_row is None
                            ):
                                prior_reasoning = session.execute(
                                    select(SqlConversationItem.id)
                                    .where(
                                        SqlConversationItem.workspace_id == workspace_id,
                                        SqlConversationItem.conversation_id == conversation_id,
                                        SqlConversationItem.position <= after_position,
                                        SqlConversationItem.type == encode_item_type("reasoning"),
                                    )
                                    .limit(1)
                                ).scalar_one_or_none()
                                if prior_reasoning is None:
                                    # Old Claude projections omitted thinking. Do not insert it
                                    # into the existing prefix or advance the stored cursor.
                                    raise NativeRecoveryItemSkipped
                            raise NativeReplayConflictError("Historical transcript prefix differs")
                        persisted.append(existing.model_copy(update={"replayed": True}))
                        continue
                if item.idempotency_key is not None or item.stable_id is not None:
                    # The conversation lock also serializes concurrent retries.
                    # Replays retain their original ID and timestamp and must
                    # not move the conversation to the top of the session list.
                    existing = next((old for old in persisted if old.id == item_id), None)
                    if existing is None:
                        row = session.execute(
                            select(SqlConversationItem).where(
                                SqlConversationItem.workspace_id == workspace_id,
                                SqlConversationItem.conversation_id == conversation_id,
                                SqlConversationItem.id == item_id,
                            )
                        ).scalar_one_or_none()
                        if row is not None:
                            decoded = self._decode_item_data_batch([row.data])[0]
                            existing = _to_item(row, decoded)
                            if (
                                item.stable_id is not None
                                and isinstance(existing.data, CompactionData)
                                and isinstance(item.data, CompactionData)
                                and existing.data.snapshot_source
                                in ("hook_fallback", "transcript_degraded")
                                and item.data.snapshot_source == "transcript"
                                and item.data.compacted_messages
                            ):
                                # Upgrade the snapshot under the append lock without
                                # advancing the boundary's position or round timestamp.
                                upgraded = item.data.model_copy(
                                    update={"last_item_id": existing.data.last_item_id}
                                )
                                row.data = self._encode_item_data_batch(
                                    [
                                        strip_nul_bytes(
                                            json.dumps(upgraded.model_dump(exclude_none=True))
                                        )
                                    ]
                                )[0]
                                if search is not None:
                                    row.search_text = search
                                    if session.bind and _supports_fts5(session.bind.dialect.name):
                                        session.execute(
                                            text(
                                                "DELETE FROM conversation_items_fts "
                                                "WHERE item_id = :id AND conversation_id = :cid"
                                            ),
                                            {
                                                "id": item_id,
                                                "cid": conversation_id,
                                            },
                                        )
                                    if search:
                                        fts_rows.append((item_id, conversation_id, search))
                                existing = existing.model_copy(update={"data": upgraded})
                    if existing is not None:
                        if item.idempotency_key is not None and not (
                            existing.matches_native_replay(item, exact_source=True)
                            or (
                                recovery_echo is not None
                                and existing.matches_native_replay(
                                    recovery_echo, exact_source=True
                                )
                            )
                        ):
                            raise NativeReplayConflictError("Transcript source identity changed")
                        if item.native_recovery:
                            raise NativeReplayConflictError("Transcript source is out of order")
                        persisted.append(
                            existing.model_copy(
                                update={
                                    "replayed": item.idempotency_key is not None,
                                    "deduplicated": item.stable_id is not None,
                                }
                            )
                        )
                        continue
                position = next_pos
                values = dict(prepared)
                if recovery_echo is not None and (
                    item.recovery_prompt_echo is True
                    or (
                        item.recovery_prompt_echo is None
                        and recovery is not None
                        and recovery.accepts_native_echo
                    )
                ):
                    item = recovery_echo
                    values["data"] = recovery_encoded[index]
                    if search is not None:
                        search = ""
                        values["search_text"] = search
                elif (
                    recovery is not None
                    and index in input_candidates
                    and index not in interruption_notices
                    and (
                        not isinstance(item.data, MessageData)
                        or item.data.user_authored
                        or item.response_id != recovery.response_id
                    )
                ):
                    # A delayed native echo must not erase the accepted input's fence.
                    recovery = (
                        SessionRecovery(
                            recovery.host_id,
                            recovery.runner_id,
                            recovery.interrupted_at,
                            phase="active",
                            response_id=item.response_id,
                        )
                        if isinstance(item.data, MessageData)
                        and not item.data.user_authored
                        and item.response_id == recovery.next_response_id
                        else None
                    )
                    _write_session_recovery(session, conversation_id, recovery)
                replacement = replacements.get(cast(str, values["id"]))
                if replacement is not None:
                    position, values["created_at"] = replacement
                else:
                    next_pos += 1
                values["position"] = position
                fresh_items.append((position, item))
                item_id = cast(str, values["id"])
                if search:
                    fts_rows.append((item_id, conversation_id, search))
                row_values.append(values)
                if item.type != "resource_event":
                    has_new_conversation_activity = True
                persisted.append(
                    ConversationItem(
                        id=item_id,
                        type=item.type,
                        status=item.status,
                        response_id=item.response_id,
                        created_at=cast(int, values["created_at"]),
                        data=item.data,
                        created_by=item.created_by,
                    )
                )
                if item.stable_id is not None:
                    batch_stable[item.stable_id] = persisted[-1]
            # One executemany for the batch: positions are pre-allocated above so
            # the rows carry no inter-row dependency, and a single round-trip
            # persists all N. A per-row ORM add round-trips per item, which
            # dominates append latency against a remote managed Postgres.
            if row_values:
                session.execute(insert(SqlConversationItem), row_values)
                if (
                    conv_row is not None
                    and not items[0].native_recovery
                    and has_new_conversation_activity
                ):
                    conv_row.updated_at = now
            if claim_absent_label is not None and persisted:
                _upsert_labels(
                    session, conversation_id, {claim_absent_label: persisted[0].id}, now
                )
            insert_fts_bulk(session, fts_rows)
            self._fold_latest_activity_error(session, conversation_id, fresh_items, now)
            self._record_scheduled_run_activity(session, conversation_id, fresh_items, now)
            self._clear_interruption_markers_on_output(session, conversation_id, fresh_items, now)

            # Persist the advanced counter so the next append reads it instead
            # of scanning; this also lazily backfills a pre-counter conversation.
            if conv_row is not None:
                conv_row.next_position = next_pos

            if row_values and self._conv_engine is self._engine:
                visible_msgs: list[tuple[str, str]] = []
                max_vis_pos: int | None = None
                for pos, fresh_item in fresh_items:
                    if fresh_item.type == "message" and isinstance(fresh_item.data, MessageData):
                        if fresh_item.data.is_meta:
                            continue
                        vis_text = extract_search_text(fresh_item)
                        if vis_text.strip():
                            visible_msgs.append((fresh_item.data.role, vis_text))
                            max_vis_pos = pos if max_vis_pos is None else max(max_vis_pos, pos)
                self.search_index.record_append_in_tx(
                    session,
                    workspace_id,
                    conversation_id,
                    item_delta=len(row_values),
                    max_visible_position=max_vis_pos,
                    initial_visible_messages=visible_msgs,
                    updated_at=now
                    if has_new_conversation_activity and not items[0].native_recovery
                    else None,
                )

            return persisted

        return run_write_transaction(
            self._conv_session_immediate,
            "append_conversation_items",
            write,
        )

    def list_project_archive_sessions(
        self,
        project_id: str,
        project_name: str,
        user_id: str | None,
        batch: str | None = None,
    ) -> list[Conversation]:
        """Find owner-scoped members without confusing a same-name foreign project."""
        from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL

        with self._session("list_project_archive_owner_ids") as meta_sess:
            owner_query = select(SqlSessionPermission.conversation_id).where(
                SqlSessionPermission.workspace_id == current_workspace_id(),
                SqlSessionPermission.level >= LEVEL_OWNER,
            )
            if user_id is None:
                # No-auth sessions have no grant row. Include them and local
                # grants, but never an explicitly foreign-owned session.
                foreign_ids = set(
                    meta_sess.scalars(
                        owner_query.where(SqlSessionPermission.user_id != RESERVED_USER_LOCAL)
                    )
                )
                owned_ids = None
            else:
                foreign_ids = set()
                owned_ids = set(
                    meta_sess.scalars(owner_query.where(SqlSessionPermission.user_id == user_id))
                )
            if owned_ids is not None and not owned_ids:
                return []

            def owner_scope(ids: set[str]) -> set[str]:
                return ids - foreign_ids if owned_ids is None else ids & owned_ids

            direct_ids: set[str] = set()
            metadata_ids: set[str] = set()
            if batch is None:
                direct_ids = owner_scope(
                    set(
                        meta_sess.scalars(
                            select(SqlConversationMetadata.id).where(
                                SqlConversationMetadata.workspace_id == current_workspace_id(),
                                SqlConversationMetadata.project_id == project_id,
                            )
                        )
                    )
                )
                metadata_ids = set(
                    meta_sess.scalars(
                        select(SqlConversationMetadata.id).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.project_id.is_not(None),
                        )
                    )
                )

        with self._conv_session("list_project_archive_labels") as ap_sess:
            if batch is None:
                legacy_ids = (
                    owner_scope(
                        set(
                            ap_sess.scalars(
                                select(SqlConversationLabel.conversation_id).where(
                                    SqlConversationLabel.workspace_id == current_workspace_id(),
                                    SqlConversationLabel.key == PROJECT_LABEL_KEY,
                                    SqlConversationLabel.value == project_name,
                                )
                            )
                        )
                    )
                    - metadata_ids
                )
                selected = direct_ids | legacy_ids
                frontier = set(selected)
                while frontier:
                    children: set[str] = set()
                    for start in range(0, len(frontier), 500):
                        batch_ids = list(frontier)[start : start + 500]
                        children.update(
                            ap_sess.scalars(
                                select(SqlConversation.id).where(
                                    SqlConversation.workspace_id == current_workspace_id(),
                                    SqlConversation.parent_conversation_id.in_(batch_ids),
                                )
                            )
                        )
                    frontier = owner_scope(children) - selected
                    selected.update(frontier)
                rows = []
                for start in range(0, len(selected), 500):
                    rows.extend(
                        ap_sess.scalars(
                            select(SqlConversation.id).where(
                                SqlConversation.workspace_id == current_workspace_id(),
                                SqlConversation.id.in_(list(selected)[start : start + 500]),
                                SqlConversation.archived.is_(False),
                            )
                        )
                    )
                selected = set(rows)
            else:
                selected = owner_scope(
                    set(
                        ap_sess.scalars(
                            select(SqlConversationLabel.conversation_id).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                or_(
                                    SqlConversationLabel.key
                                    == project_archive_batch_label_key(batch),
                                    and_(
                                        SqlConversationLabel.key == PROJECT_ARCHIVE_LABEL_KEY,
                                        SqlConversationLabel.value.like(f"{batch}:%"),
                                    ),
                                ),
                            )
                        )
                    )
                )
        result: list[Conversation] = []
        ids = sorted(selected)
        for start in range(0, len(ids), 500):
            result.extend(self.get_conversations(ids[start : start + 500]).values())
        return result

    def clear_project_archive_labels(
        self, conversation_id: str, project_id: str, op_id: str, batch: str
    ) -> bool:
        """Clear one batch's provenance under its current project operation."""

        def clear(ap_sess: Session) -> bool:
            labels = _fetch_labels(ap_sess, conversation_id)
            keys = [project_archive_batch_label_key(batch)]
            if labels.get(PROJECT_ARCHIVE_LABEL_KEY, "").startswith(f"{batch}:"):
                keys.append(PROJECT_ARCHIVE_LABEL_KEY)
            result = cast(
                _RowCountResult,
                ap_sess.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key.in_(keys),
                    )
                ),
            )
            return bool(result.rowcount)

        def guarded(meta_sess: Session) -> bool:
            if not project_archive_op_is_current(meta_sess, project_id, op_id, batch=batch):
                return False
            if self._conv_engine is self._engine:
                return clear(meta_sess)
            return run_write_transaction(
                self._conv_session_immediate, "clear_project_archive_labels", clear
            )

        return run_write_transaction(
            self._session_immediate, "guard_project_archive_label_clear", guarded
        )

    @staticmethod
    def _record_scheduled_run_activity(
        session: Session,
        conversation_id: str,
        fresh_items: list[tuple[int, NewConversationItem]],
        stamp: int,
    ) -> None:
        """Latch the session-creating run's activity independently of continuations."""
        if not any(
            item.type in {"function_call", "function_call_output", "reasoning", "native_tool"}
            or (item.type == "message" and getattr(item.data, "role", None) == "assistant")
            for _, item in fresh_items
        ):
            return
        labels = dict(
            session.execute(
                select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key.in_(
                        (
                            SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
                            SCHEDULED_TASK_RUN_LABEL_KEY,
                            SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
                        )
                    ),
                )
            )
            .tuples()
            .all()
        )
        run_id = labels.get(SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY) or labels.get(
            SCHEDULED_TASK_RUN_LABEL_KEY
        )
        if run_id and labels.get(SCHEDULED_TASK_ACTIVITY_LABEL_KEY) != run_id:
            _upsert_prepared_labels(
                session, conversation_id, {SCHEDULED_TASK_ACTIVITY_LABEL_KEY: run_id}, stamp
            )

    @staticmethod
    def _clear_interruption_markers_on_output(
        session: Session,
        conversation_id: str,
        fresh_items: list[tuple[int, NewConversationItem]],
        stamp: int,
    ) -> None:
        """Clear interruption/quota markers via CAS when genuine agent output resumes a turn."""
        if not any(
            item.type in {"function_call", "function_call_output", "reasoning", "native_tool"}
            or (
                item.type == "message"
                and isinstance(item.data, MessageData)
                and item.data.role == "assistant"
                and not item.data.is_meta
                and not item.data.interrupted
                and not item.data.is_handover_note
                and item.data.agent != "system"
            )
            for _, item in fresh_items
        ):
            return
        keys = (RUN_INTERRUPTED_AT_LABEL_KEY, QUOTA_STOPPED_AT_LABEL_KEY)
        labels = dict(
            session.execute(
                select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key.in_(keys),
                )
            )
            .tuples()
            .all()
        )
        for key in keys:
            current_value = labels.get(key)
            if not current_value:
                continue
            session.execute(
                update(SqlConversationLabel)
                .where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key == key,
                    SqlConversationLabel.value == current_value,
                )
                .values(value="", updated_at=stamp)
            )

    def _fold_latest_activity_error(
        self,
        session: Session,
        conversation_id: str,
        fresh_items: list[tuple[int, NewConversationItem]],
        stamp: int,
    ) -> None:
        """
        Fold newly inserted items into the latest-activity-error label.

        Runs inside the append transaction under the conversation row lock. The
        stored value is read once and rewritten only when the fold changes it.

        :param session: The append's open write session.
        :param conversation_id: The conversation being appended to.
        :param fresh_items: ``(position, item)`` for every inserted item, in order.
        :param stamp: The append's timestamp, e.g. ``1753900000``.
        """
        items = [item for _, item in fresh_items]
        if fold_activity_error(items) is None:
            return
        keys = (LATEST_ACTIVITY_ERROR_LABEL_KEY, LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY)
        stored = dict(
            session.execute(
                select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key.in_(keys),
                )
            )
            .tuples()
            .all()
        )
        previous_value = stored.get(LATEST_ACTIVITY_ERROR_LABEL_KEY)
        previous = ActivityErrorSummary(
            previous_value if previous_value in ("error", "disconnected") else "",
            stored.get(LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY, ""),
        )
        summary = fold_activity_error(items, previous)
        assert summary is not None
        labels = {
            LATEST_ACTIVITY_ERROR_LABEL_KEY: summary.value,
            LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY: summary.response_id,
        }
        changed = {key: value for key, value in labels.items() if stored.get(key) != value}
        if changed:
            _upsert_prepared_labels(session, conversation_id, changed, stamp)

    def list_projects(
        self,
        accessible_by: str | None = None,
        owned_by: str | None = None,
    ) -> list[str]:
        """
        Return all distinct project names, ordered alphabetically.

        Projects are implicit: they exist as long as at least one
        *non-archived* ``conversation_labels`` row with ``key="omni_project"``
        references them. Archived sessions keep their project label (so
        unarchiving restores a session to its original project), but a project
        whose every member is archived drops out of this list — that is what
        makes "Delete project" (which archives all members) remove the folder
        while leaving the sessions recoverable. The label key is namespaced
        (``omni_*``) to keep this internal storage key distinct from the
        user-facing "project" term and from any future reserved keys; it is
        never surfaced as a label in the UI.

        :param accessible_by: When set, restrict to sessions that
            ``accessible_by`` has a permission row for (mirrors the
            ``list_conversations`` ACL filter).
        :param owned_by: When set, restrict to projects that contain at
            least one session ``owned_by`` owns (an ``owner``-level grant).
            Filing into a project is owner-only, so the sidebar renders
            folders only on "My sessions"; scoping by ownership keeps a
            project shared *with* the user (but owned by someone else) from
            surfacing as one of their own folders.
        :returns: List of project names ordered ascending.
        """
        from omnigent.server.auth import LEVEL_OWNER

        # ACL strategy mirrors list_conversations: single-DB pushes the
        # permission check into the labels query as correlated EXISTS (no
        # id materialization); split-DB keeps the prefetch fallback since a
        # cross-DB EXISTS is impossible. Archived lives on the AP
        # conversations table and is filtered inline below either way.
        needs_acl = accessible_by is not None or owned_by is not None
        acl_pushdown = needs_acl and self._conv_engine is self._engine

        permission_ids: list[str] | None = None
        if needs_acl and not acl_pushdown:
            with self._session("list_projects") as meta_sess:
                accessible_set: set[str] | None = None
                owned_set: set[str] | None = None
                if accessible_by is not None:
                    accessible_set = set(
                        meta_sess.execute(
                            select(SqlSessionPermission.conversation_id).where(
                                SqlSessionPermission.workspace_id == current_workspace_id(),
                                SqlSessionPermission.user_id == accessible_by,
                            )
                        ).scalars()
                    )
                if owned_by is not None:
                    owned_set = set(
                        meta_sess.execute(
                            select(SqlSessionPermission.conversation_id).where(
                                SqlSessionPermission.workspace_id == current_workspace_id(),
                                SqlSessionPermission.user_id == owned_by,
                                SqlSessionPermission.level >= LEVEL_OWNER,
                            )
                        ).scalars()
                    )
                if accessible_set is not None and owned_set is not None:
                    permission_ids = list(accessible_set & owned_set)
                else:
                    permission_ids = list(
                        accessible_set if accessible_set is not None else owned_set or set()
                    )
        with self._conv_session("list_projects") as ap_sess:
            # Non-archived conversations, resolved on the AP table.
            non_archived_ids = select(SqlConversation.id).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.archived.is_(False),
            )
            stmt = (
                select(SqlConversationLabel.value)
                .where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.key == PROJECT_LABEL_KEY,
                    SqlConversationLabel.conversation_id.in_(non_archived_ids),
                )
                .distinct()
                .order_by(SqlConversationLabel.value)
            )
            if permission_ids is not None:
                stmt = stmt.where(SqlConversationLabel.conversation_id.in_(permission_ids))
            if acl_pushdown:
                if accessible_by is not None:
                    stmt = stmt.where(
                        select(SqlSessionPermission.conversation_id)
                        .where(
                            SqlSessionPermission.workspace_id == SqlConversationLabel.workspace_id,
                            SqlSessionPermission.conversation_id
                            == SqlConversationLabel.conversation_id,
                            SqlSessionPermission.user_id == accessible_by,
                        )
                        .exists()
                    )
                if owned_by is not None:
                    stmt = stmt.where(
                        select(SqlSessionPermission.conversation_id)
                        .where(
                            SqlSessionPermission.workspace_id == SqlConversationLabel.workspace_id,
                            SqlSessionPermission.conversation_id
                            == SqlConversationLabel.conversation_id,
                            SqlSessionPermission.user_id == owned_by,
                            SqlSessionPermission.level >= LEVEL_OWNER,
                        )
                        .exists()
                    )
            return [row[0] for row in ap_sess.execute(stmt).all()]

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
        """Aggregate linked Archive facets without loading conversation entities."""
        if search_scope not in {"title", "content"}:
            raise ValueError(f"invalid search_scope: {search_scope!r}")

        workspace_id = current_workspace_id()
        same_database = self._conv_engine is self._engine
        access_ids: list[str] | None = None
        host_match_ids: list[str] | None = None
        project_member_ids: list[str] | None = None
        project_ids_for_name: list[str] = []
        agent_ids_for_name: list[str] = []

        with self._session("list_archived_facets_metadata_filters") as meta_sess:
            if meta_sess.bind is not None and is_postgresql_family(meta_sess.bind.dialect.name):
                meta_sess.execute(
                    text(f"SET LOCAL statement_timeout = {int(_SEARCH_STATEMENT_TIMEOUT_MS)}")
                )
            if accessible_by is not None and not same_database:
                access_ids = list(
                    meta_sess.execute(
                        select(SqlSessionPermission.conversation_id).where(
                            SqlSessionPermission.workspace_id == workspace_id,
                            SqlSessionPermission.user_id == accessible_by,
                        )
                    ).scalars()
                )
                if not access_ids:
                    return ArchivedConversationFacets(projects=[], host_ids=[], agent_ids=[])
            if host_id is not None and not same_database:
                host_match_ids = list(
                    meta_sess.execute(
                        select(SqlConversationMetadata.id).where(
                            SqlConversationMetadata.workspace_id == workspace_id,
                            SqlConversationMetadata.host_id == host_id,
                        )
                    ).scalars()
                )
            if project is not None:
                project_ids_for_name = list(
                    meta_sess.execute(
                        select(SqlProject.id).where(
                            SqlProject.workspace_id == workspace_id,
                            SqlProject.user_id == accessible_by,
                            SqlProject.name == project,
                        )
                    ).scalars()
                )
                if not same_database and project_ids_for_name:
                    project_member_ids = list(
                        meta_sess.execute(
                            select(SqlConversationMetadata.id).where(
                                SqlConversationMetadata.workspace_id == workspace_id,
                                SqlConversationMetadata.project_id.in_(project_ids_for_name),
                            )
                        ).scalars()
                    )
            if agent_name is not None:
                agent_ids_for_name = list(
                    meta_sess.execute(
                        select(SqlAgent.id).where(
                            SqlAgent.workspace_id == workspace_id,
                            SqlAgent.name == agent_name,
                        )
                    ).scalars()
                )

        permission_subquery = select(SqlSessionPermission.conversation_id).where(
            SqlSessionPermission.workspace_id == workspace_id,
            SqlSessionPermission.user_id == accessible_by,
        )
        host_subquery = select(SqlConversationMetadata.id).where(
            SqlConversationMetadata.workspace_id == workspace_id,
            SqlConversationMetadata.host_id == host_id,
        )
        project_member_subquery = select(SqlConversationMetadata.id).where(
            SqlConversationMetadata.workspace_id == workspace_id,
            SqlConversationMetadata.project_id.in_(project_ids_for_name),
        )
        label_project_subquery = select(SqlConversationLabel.conversation_id).where(
            SqlConversationLabel.workspace_id == workspace_id,
            SqlConversationLabel.key == PROJECT_LABEL_KEY,
            SqlConversationLabel.value == project,
        )

        def _candidate_stmt(skip: str, scope_ids: list[str] | None = None) -> Any:
            predicates: list[Any] = [
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.archived.is_(True),
                SqlConversation.parent_conversation_id.is_(None),
                SqlConversation.agent_id.is_not(None),
            ]
            if scope_ids is not None:
                predicates.append(SqlConversation.id.in_(scope_ids))
            elif accessible_by is not None:
                predicates.append(
                    SqlConversation.id.in_(
                        permission_subquery if same_database else (access_ids or [])
                    )
                )
            if skip != "host" and host_id is not None:
                predicates.append(
                    SqlConversation.id.in_(
                        host_subquery if same_database else (host_match_ids or [])
                    )
                )
            if skip != "agent" and agent_name is not None:
                predicates.append(SqlConversation.agent_id.in_(agent_ids_for_name))
            if skip != "project" and project is not None:
                first_class_match = SqlConversation.id.in_(
                    project_member_subquery if same_database else (project_member_ids or [])
                )
                predicates.append(
                    or_(
                        first_class_match,
                        SqlConversation.id.in_(label_project_subquery),
                    )
                )
            if created_after is not None:
                predicates.append(SqlConversation.created_at >= created_after)
            if created_before is not None:
                predicates.append(SqlConversation.created_at < created_before)
            if active_before is not None:
                predicates.append(SqlConversation.created_at < active_before)
            if active_after is not None:
                predicates.append(
                    or_(
                        SqlConversation.created_at >= active_after,
                        select(SqlConversationItem.id)
                        .where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == SqlConversation.id,
                            SqlConversationItem.created_at >= active_after,
                        )
                        .correlate(SqlConversation)
                        .exists(),
                    )
                )
            if archived_after is not None:
                predicates.append(SqlConversation.archived_at >= archived_after)
            if archived_before is not None:
                predicates.append(SqlConversation.archived_at < archived_before)
            if search_query:
                pattern = _literal_like_pattern(search_query)
                title_match = func.lower(SqlConversation.title).like(pattern, escape="\\")
                content_match = (
                    select(SqlConversationItem.id)
                    .where(
                        SqlConversationItem.workspace_id == workspace_id,
                        SqlConversationItem.conversation_id == SqlConversation.id,
                        _visible_search_match_predicate(pattern, self._conv_engine.dialect.name),
                    )
                    .correlate(SqlConversation)
                    .exists()
                )
                predicates.append(title_match if search_scope == "title" else content_match)
            return select(SqlConversation.id).where(*predicates)

        # Split databases cannot embed Omnigent metadata subqueries in the AP
        # query. Intersect those bridge ids first, then keep every SQL IN list
        # bounded while the DISTINCT aggregates merge compact values.
        def _scope_batches(skip: str) -> list[list[str] | None]:
            ids = access_ids
            if not same_database and skip != "host" and host_id is not None:
                host_set = set(host_match_ids or [])
                ids = (
                    [candidate for candidate in (ids or []) if candidate in host_set]
                    if ids is not None
                    else list(host_set)
                )
            if same_database or ids is None:
                return [None]
            return [ids[index : index + 500] for index in range(0, len(ids), 500)]

        projects: set[str] = set()
        host_ids: set[str] = set()
        agent_ids: set[str] = set()

        with self._conv_session("list_archived_facets") as ap_sess:
            if ap_sess.bind is not None and is_postgresql_family(ap_sess.bind.dialect.name):
                ap_sess.execute(
                    text(f"SET LOCAL statement_timeout = {int(_SEARCH_STATEMENT_TIMEOUT_MS)}")
                )

            for batch in _scope_batches("project"):
                candidates = _candidate_stmt("project", batch)
                projects.update(
                    value
                    for value in ap_sess.execute(
                        select(SqlConversationLabel.value)
                        .where(
                            SqlConversationLabel.workspace_id == workspace_id,
                            SqlConversationLabel.key == PROJECT_LABEL_KEY,
                            SqlConversationLabel.conversation_id.in_(candidates),
                        )
                        .distinct()
                    ).scalars()
                    if value
                )
                if same_database:
                    projects.update(
                        value
                        for value in ap_sess.execute(
                            select(SqlProject.name)
                            .join(
                                SqlConversationMetadata,
                                SqlConversationMetadata.project_id == SqlProject.id,
                            )
                            .where(
                                SqlProject.workspace_id == workspace_id,
                                SqlProject.user_id == accessible_by,
                                SqlConversationMetadata.workspace_id == workspace_id,
                                SqlConversationMetadata.id.in_(candidates),
                            )
                            .distinct()
                        ).scalars()
                        if value
                    )
                else:
                    for candidate_batch in (
                        ap_sess.execute(candidates.execution_options(yield_per=500))
                        .scalars()
                        .partitions(500)
                    ):
                        with self._session("list_archived_facets_project_values") as meta_sess:
                            projects.update(
                                value
                                for value in meta_sess.execute(
                                    select(SqlProject.name)
                                    .join(
                                        SqlConversationMetadata,
                                        SqlConversationMetadata.project_id == SqlProject.id,
                                    )
                                    .where(
                                        SqlProject.workspace_id == workspace_id,
                                        SqlProject.user_id == accessible_by,
                                        SqlConversationMetadata.workspace_id == workspace_id,
                                        SqlConversationMetadata.id.in_(list(candidate_batch)),
                                    )
                                    .distinct()
                                ).scalars()
                                if value
                            )

            for batch in _scope_batches("host"):
                candidates = _candidate_stmt("host", batch)
                if same_database:
                    host_ids.update(
                        value
                        for value in ap_sess.execute(
                            select(SqlConversationMetadata.host_id)
                            .where(
                                SqlConversationMetadata.workspace_id == workspace_id,
                                SqlConversationMetadata.host_id.is_not(None),
                                SqlConversationMetadata.id.in_(candidates),
                            )
                            .distinct()
                        ).scalars()
                        if value
                    )
                else:
                    for candidate_batch in (
                        ap_sess.execute(candidates.execution_options(yield_per=500))
                        .scalars()
                        .partitions(500)
                    ):
                        with self._session("list_archived_facets_host_values") as meta_sess:
                            host_ids.update(
                                value
                                for value in meta_sess.execute(
                                    select(SqlConversationMetadata.host_id)
                                    .where(
                                        SqlConversationMetadata.workspace_id == workspace_id,
                                        SqlConversationMetadata.host_id.is_not(None),
                                        SqlConversationMetadata.id.in_(list(candidate_batch)),
                                    )
                                    .distinct()
                                ).scalars()
                                if value
                            )

            for batch in _scope_batches("agent"):
                candidates = _candidate_stmt("agent", batch)
                agent_ids.update(
                    value
                    for value in ap_sess.execute(
                        select(SqlConversation.agent_id)
                        .where(
                            SqlConversation.workspace_id == workspace_id,
                            SqlConversation.id.in_(candidates),
                        )
                        .distinct()
                    ).scalars()
                    if value
                )

        return ArchivedConversationFacets(
            projects=sorted(projects),
            host_ids=sorted(host_ids),
            agent_ids=sorted(agent_ids),
        )

    def delete_label(
        self,
        conversation_id: str,
        key: str,
    ) -> None:
        """
        Delete a single label key from a conversation.

        No-op if the label does not exist.

        :param conversation_id: The conversation to update.
        :param key: The label key to remove, e.g. ``"omni_project"``.
        """
        reject_recovery_labels([key])

        _prepare_label_updates({key: ""})

        def write(session: Session) -> None:
            session.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key == key,
                )
            )

        run_write_transaction(self._conv_session_immediate, "delete_label", write)

    def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        """Select only the named label rows. See base class for contract."""
        if not keys:
            return {}
        with self._conv_session("read_labels_by_key") as session:
            return _fetch_labels(session, conversation_id, keys=keys)

    def arm_loop(self, conversation_id: str, timer_id: str) -> str | None:
        key = LOOP_TIMER_LABEL_KEY

        def write(session: Session) -> str | None:
            self._lock_conversation(session, conversation_id)
            labels = _fetch_labels(
                session, conversation_id, keys=(key, LOOP_TIMER_SUPERSEDED_LABEL_KEY)
            )
            if LOOP_TIMER_SUPERSEDED_LABEL_KEY in labels:
                raise LoopSessionSupersededError
            _upsert_labels(session, conversation_id, {key: timer_id}, now_epoch())
            return labels.get(key)

        return run_write_transaction(self._conv_session_immediate, "arm_loop", write)

    def replace_label_if(
        self,
        conversation_id: str,
        key: str,
        *,
        expected: str | None,
        value: str | None,
    ) -> bool:
        """Change one label in a single conditional write. See base class for contract."""
        from sqlalchemy.exc import IntegrityError

        if expected is None and value is None:
            raise ValueError("replace_label_if needs an expected value or a new value")
        if value is not None:
            value = _prepare_label_updates({key: value})[key]
        else:
            _prepare_label_updates({key: ""})
        if expected is None:

            def insert_absent(session: Session) -> None:
                if key.startswith(LOOP_TIMER_LABEL_PREFIX):
                    self._lock_conversation(session, conversation_id)
                session.execute(
                    insert(SqlConversationLabel).values(
                        workspace_id=current_workspace_id(),
                        conversation_id=conversation_id,
                        key=key,
                        value=value,
                        updated_at=now_epoch(),
                    )
                )

            try:
                run_write_transaction(
                    self._conv_session_immediate, "replace_label_if", insert_absent
                )
            except IntegrityError:
                # Another writer set the label first.
                return False
            return True
        match = (
            SqlConversationLabel.workspace_id == current_workspace_id(),
            SqlConversationLabel.conversation_id == conversation_id,
            SqlConversationLabel.key == key,
            SqlConversationLabel.value == expected,
        )

        def write(session: Session) -> bool:
            if key.startswith(LOOP_TIMER_LABEL_PREFIX):
                self._lock_conversation(session, conversation_id)
            statement = (
                delete(SqlConversationLabel).where(*match)
                if value is None
                else update(SqlConversationLabel)
                .where(*match)
                .values(value=value, updated_at=now_epoch())
            )
            result = cast("CursorResult[Any]", session.execute(statement))
            return result.rowcount > 0

        return run_write_transaction(self._conv_session_immediate, "replace_label_if", write)

    def clear_scheduled_run_label(
        self, conversation_id: str, run_id: str, *, pending_run_finished: bool = False
    ) -> bool:
        """Clear only the observed run, recovering an abandoned pending stamp."""
        from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS

        def write(session: Session) -> bool:
            self._lock_conversation(session, conversation_id)
            owner_key = (current_workspace_id(), conversation_id)
            current = session.get(SqlConversationLabel, (*owner_key, SCHEDULED_TASK_RUN_LABEL_KEY))
            if current is None or current.value != run_id:
                return False
            pending = session.get(
                SqlConversationLabel,
                (*owner_key, SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + run_id),
            )
            if (
                pending is not None
                and not pending_run_finished
                and pending.updated_at > now_epoch() - STALE_RUN_MAX_AGE_SECONDS
            ):
                return False
            session.delete(current)
            if pending is not None:
                # Older pending nodes cannot restore a label that no longer names them.
                session.delete(pending)
            return True

        return run_write_transaction(
            self._conv_session_immediate, "clear_scheduled_run_label", write
        )

    def update_scheduled_run_label(
        self,
        conversation_id: str,
        run_id: str,
        *,
        action: Literal["begin", "commit", "rollback"],
    ) -> None:
        """Splice tentative run attribution under the conversation's row lock.

        Each pending label holds two run IDs: its predecessor and successor.
        A change touches only this node, its immediate neighbors and the current
        run label, so overlapping attempts never require an unbounded scan.
        """
        if action not in ("begin", "commit", "rollback"):
            raise ValueError(f"unknown scheduled run label action: {action}")

        def write(session: Session) -> None:
            self._lock_conversation(session, conversation_id)
            owner_key = (current_workspace_id(), conversation_id)
            updates: dict[str, str] = {}
            stamp = now_epoch()

            def pending(pending_id: str | None) -> SqlConversationLabel | None:
                if not pending_id:
                    return None
                return session.get(
                    SqlConversationLabel,
                    (*owner_key, SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + pending_id),
                )

            def link(pending_id: str, previous: str | None, following: str | None) -> None:
                value = json.dumps([previous, following], separators=(",", ":"))
                if len(value) > LABEL_VALUE_MAX_LEN:
                    raise ValueError("pending scheduled run links exceed the label size limit")
                updates[SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + pending_id] = value

            node = pending(run_id)
            if action == "begin":
                if node is not None:
                    return
                current = session.get(
                    SqlConversationLabel, (*owner_key, SCHEDULED_TASK_RUN_LABEL_KEY)
                )
                previous = current.value if current is not None else None
                if previous == run_id:
                    return
                predecessor = pending(previous)
                if previous is not None and predecessor is not None:
                    older, _ = json.loads(predecessor.value)
                    link(previous, older, run_id)
                link(run_id, previous, None)
                updates[SCHEDULED_TASK_RUN_LABEL_KEY] = run_id
            elif node is not None:
                previous, following = json.loads(node.value)
                predecessor = pending(previous)
                if predecessor is not None:
                    older, next_id = json.loads(predecessor.value)
                    if next_id == run_id:
                        link(previous, older, following if action == "rollback" else None)
                if action == "rollback":
                    successor = pending(following)
                    if successor is not None:
                        prior_id, newer = json.loads(successor.value)
                        if prior_id == run_id:
                            link(following, previous, newer)
                    match = (
                        SqlConversationLabel.workspace_id == owner_key[0],
                        SqlConversationLabel.conversation_id == conversation_id,
                        SqlConversationLabel.key == SCHEDULED_TASK_RUN_LABEL_KEY,
                        SqlConversationLabel.value == run_id,
                    )
                    session.execute(
                        delete(SqlConversationLabel).where(*match)
                        if previous is None
                        else update(SqlConversationLabel)
                        .where(*match)
                        .values(value=previous, updated_at=stamp)
                    )
                session.delete(node)
            if updates:
                _upsert_labels(session, conversation_id, updates, stamp)

        run_write_transaction(self._conv_session_immediate, "update_scheduled_run_label", write)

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

        :param limit: Maximum number of conversations to return.
        :param after: Cursor conversation ID; return
            conversations appearing after this one in sort
            order, e.g. ``"conv_abc123"``.
        :param before: Cursor conversation ID; return
            conversations appearing before this one in sort
            order.
        :param kind: Filter to conversations of this kind.
        :param parent_conversation_id: Phase 4 — when set, only
            return conversations whose parent matches. ``None``
            disables the filter.
        :param agent_id: When set, only return conversations
            that have at least one task whose ``agent_id``
            matches. Implemented as an EXISTS subquery on
            ``tasks`` so the resulting rows stay distinct (no
            JOIN duplication). ``None`` disables the filter.
        :param agent_name: When set, only return conversations
            whose bound ``conversations.agent_id`` points at an
            agent row with this name. Unlike ``agent_id``, this
            intentionally matches session-scoped agents that share
            a user-authored name. ``None`` disables the filter.
        :param has_agent_id: When ``True``, only return
            conversations whose ``agent_id`` column is not
            ``None``. Powers ``GET /v1/sessions`` — sessions
            always have an agent binding. ``None`` disables.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :param sort_by: "created_at", "updated_at", "archived_at",
            "title", or "id" (bounded index order for spawn-tree reads).
        :param search_query: Case-insensitive substring filter on
            the session title or conversation item content.
            ``None`` or empty string disables the filter;
            otherwise matches conversations where
            ``LOWER(title) LIKE %query%`` or any
            ``conversation_items.search_text`` contains the
            query. Implemented with the SQL ``LIKE`` operator
            (no FTS) so it works against both SQLite and
            Postgres without extra extensions.
        :param search_scope: Search ``"title"``, non-title ``"content"``, or ``"all"``
            supported text fields. ``"all"`` also includes workspace metadata.
        :param include_search_match: Populate the first matching item, snippet,
            and match count. Facet scans disable this extra result query.
        :param live_only: Only sessions with a fresh bound runner heartbeat or
            a running/waiting turn. Does not imply host-relaunch reachability.
        :param include_archived: When ``False`` (default), exclude
            rows where ``archived`` is true. When ``True``, include
            archived rows alongside non-archived ones.
        :param project: Filter by project NAME, dual-reading both storage
            paths. A non-empty string returns sessions that EITHER have a
            first-class membership (``metadata.project_id`` → the caller's
            project of this name) OR carry the legacy ``omni_project`` label
            with this value. ``""`` returns sessions with NEITHER (unfiled).
            ``None`` disables the filter. The name→id resolution is scoped to
            ``owned_by`` when set, otherwise ``accessible_by`` (projects are
            owner-private). With neither set it resolves no-auth projects.
        :param pinned: When ``True``, restrict to sessions ``pinned_owner`` has
            pinned (their per-user ``omnigent.pinned.<user>`` label — the
            sidebar's Pinned section). ``False`` (default) disables the filter.
            Lets the client enumerate its pinned sessions independent of the
            loaded pagination window.
        :param pinned_owner: The user whose pins ``pinned=True`` filters to.
            ``None`` → the single-user ``local`` sentinel.
        :param owned_by: When set, restrict to sessions the user owns
            (an ``owner``-level grant) — stricter than ``accessible_by``,
            which also matches sessions merely shared with them. Powers
            the per-project folder fetch. ``None`` disables the filter.
        :param shared_only: When ``True``, restrict to sessions the user
            can access but does NOT own — i.e. sessions shared with them
            by another user. Requires ``accessible_by`` to be set.
            ``False`` (default) disables the filter.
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
        :raises ValueError: If ``search_scope`` is not a known scope.
        :raises StaleCursorError: If a cursor names a vanished conversation,
            or one that ``accessible_by``/``owned_by`` has no grant on.
        """
        from omnigent.server.auth import LEVEL_OWNER

        if search_scope not in {"all", "title", "content"}:
            raise ValueError(f"invalid search_scope: {search_scope!r}")
        if touched_label_key is not None and (after or before):
            raise ValueError("touched_label_key cannot be combined with after/before")
        sort_col = self._resolve_sort_column(sort_by)
        is_desc = order == "desc"
        sort_fn = desc if is_desc else asc

        # ``kind`` is fully determined by ``parent_conversation_id`` nullness — a
        # child always has a parent, a top-level session never does — so the kind
        # filter is expressed directly on the AP ``conversations`` table below
        # instead of prefetching the metadata ``kind`` column across the pool.
        kind_requires_parent: bool | None = None
        if kind == "sub_agent":
            kind_requires_parent = True
        elif kind == "default":
            kind_requires_parent = False

        # kind and archived both live on the AP ``conversations`` table now
        # (kind derived from parent-nullness, archived a real column), so they
        # are filtered directly on the AP query below. The only filters that
        # still require Omnigent-side data are the permission scopes, plus the
        # host filter. shared_only (accessible − owned) is a permission scope too.
        filter_metadata = host_id is not None or live_only or project_id is not None
        needs_meta_filter = (
            (accessible_by is not None) or (owned_by is not None) or filter_metadata or shared_only
        )
        if shared_only and accessible_by is None:
            raise ValueError("shared_only=True requires accessible_by to be set")
        if search_scope not in _SEARCH_SCOPES:
            raise ValueError(f"invalid search_scope: {search_scope!r}")

        # ACL strategy. Single-DB (the AP and Omnigent tables share one bind):
        # push the permission check into the conversations query as a
        # correlated EXISTS, so LIMIT bounds the work and no ids round-trip
        # through Python — the prefetch otherwise costs O(all-accessible) per
        # request (ids out, ids back in as an IN clause, two UUID conversions
        # each). Split-DB: a cross-DB EXISTS is impossible, so keep the
        # prefetch fallback. Host and liveness predicates use a second EXISTS
        # over metadata, scoped to the same workspace and conversation.
        acl_pushdown = needs_meta_filter and self._conv_engine is self._engine
        metadata_conditions = [
            SqlConversationMetadata.workspace_id == current_workspace_id(),
        ]
        if host_id is not None:
            metadata_conditions.append(SqlConversationMetadata.host_id == host_id)
        if project_id is not None:
            metadata_conditions.append(SqlConversationMetadata.project_id == project_id)
        if live_only:
            metadata_conditions.append(
                or_(
                    (
                        SqlConversationMetadata.runner_id.is_not(None)
                        & (
                            SqlConversationMetadata.runner_last_seen
                            >= now_epoch() - RUNNER_LIVENESS_TTL_S
                        )
                    ),
                    SqlConversationMetadata.live_status.in_(
                        (
                            encode_session_live_status("running"),
                            encode_session_live_status("waiting"),
                        )
                    ),
                )
            )

        qualifying_ids: list[str] | None = None
        workspace_matching_ids: list[str] | None = None
        if needs_meta_filter and not acl_pushdown:
            # Pre-fetch permission-qualifying IDs from the Omnigent DB
            # (session_permissions), then filter the AP query. accessible_by and
            # owned_by are intersected (both applied) to match the prior
            # behaviour.
            with self._session("list_conversations") as meta_sess:
                accessible_set: set[str] | None = None
                owned_set: set[str] | None = None
                if accessible_by is not None or shared_only:
                    acl_user = accessible_by
                    accessible_set = set(
                        meta_sess.execute(
                            select(SqlSessionPermission.conversation_id).where(
                                SqlSessionPermission.workspace_id == current_workspace_id(),
                                SqlSessionPermission.user_id == acl_user,
                            )
                        ).scalars()
                    )
                if owned_by is not None or shared_only:
                    # shared_only needs the owned set to subtract from the
                    # accessible set; use accessible_by as the user anchor when
                    # owned_by isn't explicitly set (they refer to the same user).
                    owner_user = owned_by if owned_by is not None else accessible_by
                    owned_set = set(
                        meta_sess.execute(
                            select(SqlSessionPermission.conversation_id).where(
                                SqlSessionPermission.workspace_id == current_workspace_id(),
                                SqlSessionPermission.user_id == owner_user,
                                SqlSessionPermission.level >= LEVEL_OWNER,
                            )
                        ).scalars()
                    )
                if shared_only:
                    qualifying_sets = [(accessible_set or set()) - (owned_set or set())]
                else:
                    qualifying_sets = [
                        candidate
                        for candidate in (accessible_set, owned_set)
                        if candidate is not None
                    ]
                if filter_metadata:
                    qualifying_sets.append(
                        set(
                            meta_sess.execute(
                                select(SqlConversationMetadata.id).where(
                                    *metadata_conditions,
                                )
                            ).scalars()
                        )
                    )
                if qualifying_sets:
                    intersection = qualifying_sets[0]
                    for candidate in qualifying_sets[1:]:
                        intersection &= candidate
                    qualifying_ids = list(intersection)

        if search_query and search_scope == "all":
            # Workspace/CWD is metadata-owned. Resolve its matching ids here,
            # then OR them with title/content matches in the AP query below.
            # The working tree matches wherever the launch directory does, so a
            # search for a worktree path finds an entry-started session too.
            with self._session("list_conversations") as meta_sess:
                is_meta_postgres = meta_sess.bind is not None and is_postgresql_family(
                    meta_sess.bind.dialect.name
                )
                if is_meta_postgres:
                    meta_sess.execute(
                        text(f"SET LOCAL statement_timeout = {int(_SEARCH_STATEMENT_TIMEOUT_MS)}")
                    )
                path_pattern = _literal_like_pattern(search_query)
                workspace_stmt = select(SqlConversationMetadata.id).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    or_(
                        func.lower(SqlConversationMetadata.workspace).like(
                            path_pattern, escape="\\"
                        ),
                        func.lower(SqlConversationMetadata.worktree).like(
                            path_pattern, escape="\\"
                        ),
                    ),
                )
                if qualifying_ids is not None:
                    workspace_stmt = workspace_stmt.where(
                        SqlConversationMetadata.id.in_(qualifying_ids)
                    )
                workspace_matching_ids = list(meta_sess.execute(workspace_stmt).scalars())

        # A permission-scoped page only lists sessions the viewer has a grant
        # on, so a cursor without one didn't come from a page. Resolving it
        # anyway would reveal where that session sorts.
        cursor_viewer = accessible_by if accessible_by is not None else owned_by
        if cursor_viewer is not None:
            for cursor_id in (after, before):
                if cursor_id:
                    self._require_cursor_grant(cursor_id, cursor_viewer)

        agent_ids_for_name: list[str] | None = None
        if agent_name is not None:
            # Agents live in the Omnigent DB — resolve to IDs first, then filter
            # on the conversations.agent_id column directly. Resolved before the
            # conversation session opens so a single-DB request never holds two
            # pooled connections at once.
            with self._session("list_conversations") as agent_sess:
                agent_ids_for_name = list(
                    agent_sess.execute(
                        select(SqlAgent.id).where(
                            SqlAgent.workspace_id == current_workspace_id(),
                            SqlAgent.name == agent_name,
                        )
                    )
                    .scalars()
                    .all()
                )

        with self._conv_session("list_conversations") as session:
            # Bound content search on PostgreSQL and CockroachDB even after a disconnect.
            # SET LOCAL ends with the transaction, before the connection returns to the pool.
            is_postgres = session.bind is not None and is_postgresql_family(
                session.bind.dialect.name
            )
            if search_query and search_scope != "title" and is_postgres:
                # Postgres SET does not accept a bind parameter, so the value is
                # inlined. Safe from injection: it is an int module constant, not
                # caller input — coerced through int() to keep it that way.
                session.execute(
                    text(f"SET LOCAL statement_timeout = {int(_SEARCH_STATEMENT_TIMEOUT_MS)}")
                )

            stmt = select(SqlConversation).where(
                SqlConversation.workspace_id == current_workspace_id()
            )

            if qualifying_ids is not None:
                stmt = stmt.where(SqlConversation.id.in_(qualifying_ids))

            if acl_pushdown:
                if filter_metadata:
                    stmt = stmt.where(
                        select(SqlConversationMetadata.id)
                        .where(
                            *metadata_conditions,
                            SqlConversationMetadata.id == SqlConversation.id,
                        )
                        .exists()
                    )
                # Correlated on both PK members so Postgres can drive the
                # semi-join off pk_session_permissions
                # (workspace_id, user_id, conversation_id). accessible_by and
                # owned_by are intersected (both applied), matching the
                # prefetch path.
                if accessible_by is not None:
                    stmt = stmt.where(
                        select(SqlSessionPermission.conversation_id)
                        .where(
                            SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                            SqlSessionPermission.conversation_id == SqlConversation.id,
                            SqlSessionPermission.user_id == accessible_by,
                        )
                        .exists()
                    )
                if shared_only:
                    # shared_only = accessible but NOT owned: an anti-semi-join
                    # (NOT EXISTS on an owner-level grant) mirrors the prefetch
                    # path's set difference row by row.
                    owner_user = owned_by if owned_by is not None else accessible_by
                    stmt = stmt.where(
                        ~select(SqlSessionPermission.conversation_id)
                        .where(
                            SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                            SqlSessionPermission.conversation_id == SqlConversation.id,
                            SqlSessionPermission.user_id == owner_user,
                            SqlSessionPermission.level >= LEVEL_OWNER,
                        )
                        .exists()
                    )
                elif owned_by is not None:
                    stmt = stmt.where(
                        select(SqlSessionPermission.conversation_id)
                        .where(
                            SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                            SqlSessionPermission.conversation_id == SqlConversation.id,
                            SqlSessionPermission.user_id == owned_by,
                            SqlSessionPermission.level >= LEVEL_OWNER,
                        )
                        .exists()
                    )

            # Kind filter as parent-nullness (see above): sub_agent ⇔ parent set.
            if kind_requires_parent is True:
                stmt = stmt.where(SqlConversation.parent_conversation_id.is_not(None))
            elif kind_requires_parent is False:
                stmt = stmt.where(SqlConversation.parent_conversation_id.is_(None))
            if has_child_history:
                child = aliased(SqlConversation)
                had_children = (
                    select(SqlConversationLabel.conversation_id)
                    .where(
                        SqlConversationLabel.workspace_id == SqlConversation.workspace_id,
                        SqlConversationLabel.conversation_id == SqlConversation.id,
                        SqlConversationLabel.key == SUCCESSION_PARENT_HISTORY_LABEL_KEY,
                    )
                    .exists()
                )
                stmt = stmt.where(
                    select(child.id)
                    .where(
                        child.workspace_id == SqlConversation.workspace_id,
                        child.parent_conversation_id == SqlConversation.id,
                    )
                    .exists()
                    | had_children
                )

            # archived lives on the AP conversations table, so exclude it inline
            # (no metadata prefetch, no post-fetch filtering).
            if archived_only:
                stmt = stmt.where(SqlConversation.archived.is_(True))
            elif not include_archived:
                stmt = stmt.where(SqlConversation.archived.is_(False))

            if created_after is not None:
                stmt = stmt.where(SqlConversation.created_at >= created_after)
            if created_before is not None:
                stmt = stmt.where(SqlConversation.created_at < created_before)
            if updated_after is not None:
                stmt = stmt.where(SqlConversation.updated_at >= updated_after)
            if updated_before is not None:
                stmt = stmt.where(SqlConversation.updated_at < updated_before)
            # Active is the interval from session creation through its newest
            # committed item. Metadata-only updates do not extend it.
            if active_before is not None:
                stmt = stmt.where(SqlConversation.created_at < active_before)
            if active_after is not None:
                active_item_exists = (
                    select(SqlConversationItem.id)
                    .where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id == SqlConversation.id,
                        SqlConversationItem.created_at >= active_after,
                    )
                    .correlate(SqlConversation)
                    .exists()
                )
                stmt = stmt.where(
                    (SqlConversation.created_at >= active_after) | active_item_exists
                )
            if archived_after is not None:
                stmt = stmt.where(SqlConversation.archived_at >= archived_after)
            if archived_before is not None:
                stmt = stmt.where(SqlConversation.archived_at < archived_before)

            if parent_conversation_id is not None:
                stmt = stmt.where(
                    SqlConversation.parent_conversation_id == parent_conversation_id,
                )
            if root_conversation_id is not None:
                stmt = stmt.where(
                    SqlConversation.root_conversation_id == root_conversation_id,
                )
            if has_agent_id is True:
                stmt = stmt.where(SqlConversation.agent_id.is_not(None))
            if agent_ids_for_name is not None:
                stmt = stmt.where(SqlConversation.agent_id.in_(agent_ids_for_name))
            if agent_id is not None:
                # Conversations without an agent binding (legacy rows) correctly
                # return no results: their agent_id column is NULL.
                stmt = stmt.where(SqlConversation.agent_id == agent_id)
            if title is not None:
                stmt = stmt.where(SqlConversation.title == title)
            if search_query:
                pattern = _literal_like_pattern(search_query)
                title_match = func.lower(SqlConversation.title).like(pattern, escape="\\")
                # Correlated EXISTS rather than ``id IN (SELECT ...)``: the IN
                # form is uncorrelated, so the match set is built for the WHOLE
                # workspace before the outer query discards every row the caller
                # cannot see. Correlating on conversation_id keeps each probe on
                # the (workspace_id, conversation_id) index and lets it stop at
                # the first matching item per conversation.
                # ``ILIKE`` on the raw column, NOT ``lower(search_text) LIKE``:
                # the latter matches the ``lower(search_text)`` pg_trgm index
                # expression, and the planner then prefers that index — scanning
                # every item in the workspace out of a multi-GB index that does
                # not fit in shared_buffers. ILIKE is the same case-insensitive
                # match but cannot use that index, so the probe stays on the
                # (workspace_id, conversation_id) btree above. Do not "simplify"
                # this back to lower(...) LIKE; see the covering test.
                content_match = (
                    select(SqlConversationItem.conversation_id)
                    .where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id == SqlConversation.id,
                        _visible_search_match_predicate(pattern, self._conv_engine.dialect.name),
                    )
                    .exists()
                )
                if search_scope == "title":
                    stmt = stmt.where(title_match)
                elif search_scope == "content":
                    stmt = stmt.where(~title_match, content_match)
                else:
                    workspace_match = SqlConversation.id.in_(workspace_matching_ids or [])
                    stmt = stmt.where(or_(title_match, content_match, workspace_match))
            if project is not None:
                # Dual-read by project NAME: a session is "in <name>" if it has
                # EITHER the first-class membership (metadata.project_id → the
                # owner's project of that name) OR the legacy ``omni_project``
                # label. The label is colocated on the AP DB (inline subquery);
                # projects + metadata are on the Omnigent DB, so member ids are
                # resolved there first, then combined with the label subquery.
                label_filed = select(SqlConversationLabel.conversation_id).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.key == PROJECT_LABEL_KEY,
                )
                if project == "":
                    # Unfiled: no first-class membership AND no label.
                    first_class_stmt = select(SqlConversationMetadata.id).where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.project_id.is_not(None),
                    )
                    if self._conv_engine is self._engine:
                        # Single-DB: metadata is colocated with conversations, so
                        # push the exclusion down as a NOT IN subquery — no need to
                        # pull every filed id into Python.
                        first_class_filed: Any = first_class_stmt
                    else:
                        # Split-DB: metadata lives elsewhere, so prefetch the ids.
                        # Bound to qualifying_ids (when permission-scoped) so the
                        # NOT IN list stays capped to the caller's own sessions.
                        if qualifying_ids is not None:
                            first_class_stmt = first_class_stmt.where(
                                SqlConversationMetadata.id.in_(qualifying_ids)
                            )
                        with self._session("list_conversations") as meta_sess:
                            first_class_filed = list(meta_sess.execute(first_class_stmt).scalars())
                    stmt = stmt.where(
                        SqlConversation.id.not_in(first_class_filed),
                        SqlConversation.id.not_in(label_filed),
                    )
                else:
                    # Archive is access-scoped; resolve the viewer's project
                    # without requiring an owner-only session filter.
                    project_owner = owned_by if owned_by is not None else accessible_by
                    member_stmt = (
                        select(SqlConversationMetadata.id)
                        .join(
                            SqlProject,
                            SqlConversationMetadata.project_id == SqlProject.id,
                        )
                        .where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlProject.workspace_id == current_workspace_id(),
                            SqlProject.user_id == project_owner,
                            SqlProject.name == project,
                        )
                    )
                    if self._conv_engine is self._engine:
                        # Single-DB: metadata + projects are colocated with
                        # conversations, so use the SELECT as an IN subquery — no
                        # need to pull member ids into Python.
                        member_match: Any = member_stmt
                    else:
                        # Split-DB: resolve member ids first, bounded to
                        # qualifying_ids (when permission-scoped) so the IN list
                        # stays capped to the caller's own sessions.
                        if qualifying_ids is not None:
                            member_stmt = member_stmt.where(
                                SqlConversationMetadata.id.in_(qualifying_ids)
                            )
                        with self._session("list_conversations") as meta_sess:
                            member_match = list(meta_sess.execute(member_stmt).scalars())
                    stmt = stmt.where(
                        or_(
                            SqlConversation.id.in_(member_match),
                            SqlConversation.id.in_(
                                label_filed.where(SqlConversationLabel.value == project)
                            ),
                        )
                    )
            if pinned:
                # Restrict to sessions the caller has pinned. Pins are per-user,
                # so match the caller's own key (``omnigent.pinned.<user>``), not
                # a shared key — otherwise one user's pin would surface for every
                # user with access. The row exists only while pinned (unpin
                # deletes it), so key presence alone is the filter; the value is
                # the pin timestamp, not a flag. Colocated on the AP DB, so an
                # inline IN-subquery is enough (no cross-DB prefetch).
                stmt = stmt.where(
                    SqlConversation.id.in_(
                        select(SqlConversationLabel.conversation_id).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.key.in_(
                                [
                                    pinned_label_key(pinned_owner),
                                    family_pinned_label_key(pinned_owner),
                                ]
                            ),
                        )
                    )
                )
            touched_sort_col: ColumnElement[Any] | None = None
            if touched_label_key is not None:
                # Untouched sessions keep their creation position. Convert
                # seconds to milliseconds after widening to avoid overflow.
                touched_label = aliased(SqlConversationLabel)
                stmt = stmt.outerjoin(
                    touched_label,
                    and_(
                        touched_label.workspace_id == current_workspace_id(),
                        touched_label.conversation_id == SqlConversation.id,
                        touched_label.key == touched_label_key,
                    ),
                )
                touched_sort_col = func.coalesce(
                    sql_cast(touched_label.value, BigInteger),
                    sql_cast(SqlConversation.created_at, BigInteger) * 1000,
                )
            for exclude_key, exclude_values in (exclude_labels or {}).items():
                # Labels are colocated on the AP DB, so an inline anti-join
                # drops labelled conversations without a cross-DB prefetch.
                stmt = stmt.where(
                    ~SqlConversation.id.in_(
                        select(SqlConversationLabel.conversation_id).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.key == exclude_key,
                            SqlConversationLabel.value.in_(exclude_values),
                        )
                    )
                )
            if after:
                stmt = self._apply_cursor(
                    session,
                    stmt,
                    after,
                    sort_col,
                    is_desc,
                    tiebreaker_col=self._tiebreaker_col,
                    forward=True,
                )
            if before:
                stmt = self._apply_cursor(
                    session,
                    stmt,
                    before,
                    sort_col,
                    is_desc,
                    tiebreaker_col=self._tiebreaker_col,
                    forward=False,
                )
            if touched_sort_col is not None:
                stmt = stmt.order_by(
                    desc(touched_sort_col),
                    sort_fn(self._tiebreaker_col),  # insertion-order tiebreaker
                )
            else:
                stmt = stmt.order_by(
                    sort_fn(sort_col),
                    sort_fn(self._tiebreaker_col),  # insertion-order tiebreaker for timestamp ties
                )
            stmt = stmt.limit(limit + 1)
            rows = list(session.execute(stmt).scalars().all())
            has_more = len(rows) > limit
            if has_more:
                rows = rows[:limit]
            row_ids = [r.id for r in rows]
            # Fetch labels for all returned conversations in a single IN-clause
            # query so the list-path is O(1) queries regardless of page size.
            # The agent binding + overrides ride on each conversation row.
            labels_by_conv = _fetch_labels_bulk(session, row_ids)
            # On a content search, fetch a preview excerpt of the matching
            # chat text so the UI can show *where* each session matched (the
            # match is often invisible in the title). Title-only matches keep
            # search_snippet=None — the title already shows the hit. Items
            # are AP-side, so this must run inside the conv session.
            search_matches = (
                _fetch_search_matches(session, row_ids, search_query)
                if search_query and search_scope != "title" and include_search_match
                else {}
            )
            # Build AP-only entities; metadata fetched separately below.
            ap_entities = [(r, labels_by_conv.get(r.id, {})) for r in rows]

        # Fetch metadata from Omnigent DB and merge.
        meta_by_id: dict[str, SqlConversationMetadata] = {}
        if row_ids:
            with self._session("list_conversations") as meta_sess:
                meta_rows = (
                    meta_sess.execute(
                        select(SqlConversationMetadata).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id.in_(row_ids),
                        )
                    )
                    .scalars()
                    .all()
                )
                # Access .id inside the session to avoid DetachedInstanceError.
                meta_by_id = {m.id: m for m in meta_rows}
                convs = [
                    _to_conversation(r, meta_by_id.get(r.id), labels) for r, labels in ap_entities
                ]
        else:
            convs = []
        for conv in convs:
            match = search_matches.get(conv.id)
            if match is None:
                continue
            (
                conv.search_item_id,
                conv.search_response_id,
                conv.search_item_created_at,
                conv.search_snippet,
                conv.search_match_count,
            ) = match
        return PagedList(
            data=convs,
            first_id=convs[0].id if convs else None,
            last_id=convs[-1].id if convs else None,
            has_more=has_more,
        )

    def _require_cursor_grant(self, cursor_id: str, viewer: str) -> None:
        """
        Reject a list cursor naming a session the viewer has no grant on.

        Fails the same way as a deleted cursor, so it doesn't reveal whether
        the session exists.

        :param cursor_id: The ``after`` or ``before`` session ID.
        :param viewer: The user whose listing the cursor pages.
        :raises StaleCursorError: If the viewer has no grant on the session.
        """
        with self._session("authorize_session_list_cursor") as meta_sess:
            granted = meta_sess.execute(
                select(SqlSessionPermission.conversation_id).where(
                    SqlSessionPermission.workspace_id == current_workspace_id(),
                    SqlSessionPermission.conversation_id == cursor_id,
                    SqlSessionPermission.user_id == viewer,
                )
            ).first()
        if granted is None:
            raise StaleCursorError(cursor_id)

    def list_spawn_tree(self, root_conversation_id: str, *, limit: int) -> PagedList[Conversation]:
        """Read one spawn tree, breaking timestamp ties by this store's tiebreaker.

        The one-level listing orders siblings by ``(created_at,
        _tiebreaker_col)`` (insertion order on SQLite, id elsewhere), so the
        tree is ordered the same way. Both reads walk the
        ``(workspace_id, root_conversation_id, id)`` index in id order, so
        *limit* bounds the rows each examines.

        :param root_conversation_id: Root of the spawn tree.
        :param limit: Maximum conversations to return.
        :returns: The tree's conversations in listing order.
        """
        page = super().list_spawn_tree(root_conversation_id, limit=limit)
        if self._conv_engine.dialect.name != "sqlite":
            return page
        with self._conv_session("list_spawn_tree") as session:
            tiebreakers: dict[str, Any] = {
                str(row[0]): row[1]
                for row in session.execute(
                    select(SqlConversation.id, self._tiebreaker_col)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.root_conversation_id == root_conversation_id,
                    )
                    .order_by(SqlConversation.id)
                    .limit(limit)
                ).all()
            }
        rows = sorted(
            page.data, key=lambda c: (c.created_at, tiebreakers.get(c.id, 0)), reverse=True
        )
        return PagedList(
            data=rows,
            first_id=rows[0].id if rows else None,
            last_id=rows[-1].id if rows else None,
            has_more=page.has_more,
        )

    # The policy-tree walk below reads the tables directly. A subclass whose own
    # reads translate ids or filter rows would get members its listing doesn't
    # return, so the walk serves only a class that sets this in its own body.
    _POLICY_TREE_WALK: ClassVar[bool] = True

    def list_spawn_tree_for_policy_page(
        self,
        root_conversation_id: str,
        *,
        full_row_ids: frozenset[str],
        limit: int,
        after: str | None = None,
    ) -> PagedList[Conversation | SpawnTreeUsage] | None:
        """Page the root index by id; usage by id; full rows only for *full_row_ids*.

        The tree listing's members: every conversation under the root in this
        workspace, archived ones and every kind included. The full-row members
        come from one :meth:`get_conversations`; the rest are three columns,
        read with the walk when conversations and metadata share a database.

        A subclass gets ``None``, so the engine keeps the full listing, until it
        sets ``_POLICY_TREE_WALK = True`` in its own class body.
        """
        if not type(self).__dict__.get("_POLICY_TREE_WALK", False):
            return None
        stored_root_id = self._conversation_storage_id(root_conversation_id)
        # Single database: the walk carries each member's usage, in one query.
        joined = self._conv_engine is self._engine
        with self._conv_session("list_spawn_tree_for_policy_page") as session:
            columns = [SqlConversation.id, SqlConversation.parent_conversation_id]
            stmt = (
                select(*columns, SqlConversationMetadata.session_usage).outerjoin(
                    SqlConversationMetadata,
                    (SqlConversationMetadata.workspace_id == SqlConversation.workspace_id)
                    & (SqlConversationMetadata.id == SqlConversation.id),
                )
                if joined
                else select(*columns)
            ).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.root_conversation_id == stored_root_id,
            )
            if after is not None:
                stmt = stmt.where(SqlConversation.id > self._conversation_storage_id(after))
            members = session.execute(stmt.order_by(SqlConversation.id).limit(limit + 1)).all()
        has_more = len(members) > limit
        members = members[:limit]
        tree = [
            (
                self._public_conversation_id(str(row.id)),
                self._public_conversation_id(str(row.parent_conversation_id))
                if row.parent_conversation_id is not None
                else None,
                row.id,
            )
            for row in members
        ]
        usage_by_id: dict[str, str | None] = (
            {str(row.id): row.session_usage for row in members} if joined else {}
        )
        if members and not joined:
            # Match list_conversations: one statement for the bounded page.
            # Separate SELECTs can see different commits under READ COMMITTED.
            with self._session("list_spawn_tree_for_policy_page") as session:
                usage_by_id = {
                    str(row.id): row.session_usage
                    for row in session.execute(
                        select(
                            SqlConversationMetadata.id, SqlConversationMetadata.session_usage
                        ).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id.in_([row.id for row in members]),
                        )
                    ).all()
                }
        # One bulk read after the walk, so these rows are no older than the
        # listing they replace. A row recreated under another root since the
        # walk is no longer this tree's member: leave it out, so the engine
        # re-resolves the session's tree rather than summing it from this one.
        full_ids = [public for public, _parent, _stored in tree if public in full_row_ids]
        full_rows = {
            conv.id: conv
            for conv in self.get_conversations(full_ids).values()
            if conv.root_conversation_id == root_conversation_id
        }
        rows: list[Conversation | SpawnTreeUsage] = []
        for public, parent, stored in tree:
            usage = usage_by_id.get(str(stored))
            projected_usage = json.loads(usage) if usage else {}
            if public in full_row_ids:
                if (full := full_rows.get(public)) is not None:
                    # Refresh identity and policy fields, but do not mix a newer
                    # root or child total into the walk's earlier usage projection.
                    rows.append(replace(full, session_usage=projected_usage))
                continue
            rows.append(
                SpawnTreeUsage(
                    id=public,
                    parent_conversation_id=parent,
                    session_usage=projected_usage,
                )
            )
        return PagedList(
            data=rows,
            first_id=tree[0][0] if tree else None,
            last_id=tree[-1][0] if tree else None,
            has_more=has_more,
        )

    def list_spawn_tree_usage_page(
        self,
        root_conversation_id: str,
        *,
        limit: int,
        after: str | None = None,
    ) -> PagedList[SpawnTreeUsage] | None:
        """Page the policy-tree walk with no full rows: ids, parents and usage alone.

        Same members as the tree listing, so the roll-up's sums don't change; it
        just skips the labels and metadata each full row decodes. A subclass the
        walk doesn't serve gets ``None`` and keeps the full listing.
        """
        page = self.list_spawn_tree_for_policy_page(
            root_conversation_id, full_row_ids=frozenset(), limit=limit, after=after
        )
        # With no full-row ids, every member comes back as a SpawnTreeUsage.
        return cast("PagedList[SpawnTreeUsage] | None", page)

    def list_spawn_tree_usage(
        self, root_conversation_id: str, *, limit: int
    ) -> PagedList[SpawnTreeUsage]:
        """Walk the root index for ids and parents, then read usage by those ids."""
        stored_root_id = self._conversation_storage_id(root_conversation_id)
        with self._conv_session("list_spawn_tree_usage") as session:
            members = session.execute(
                select(SqlConversation.id, SqlConversation.parent_conversation_id)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.root_conversation_id == stored_root_id,
                )
                .order_by(SqlConversation.id)
                .limit(limit + 1)
            ).all()
        has_more = len(members) > limit
        members = members[:limit]
        usage_by_id: dict[str, str | None] = {}
        if members:
            with self._session("list_spawn_tree_usage") as session:
                usage_by_id = {
                    str(row.id): row.session_usage
                    for row in session.execute(
                        select(
                            SqlConversationMetadata.id, SqlConversationMetadata.session_usage
                        ).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id.in_([row.id for row in members]),
                        )
                    ).all()
                }
        rows = [
            SpawnTreeUsage(
                id=self._public_conversation_id(str(row.id)),
                parent_conversation_id=(
                    self._public_conversation_id(str(row.parent_conversation_id))
                    if row.parent_conversation_id is not None
                    else None
                ),
                session_usage=json.loads(usage) if (usage := usage_by_id.get(str(row.id))) else {},
            )
            for row in members
        ]
        return PagedList(
            data=rows,
            first_id=rows[0].id if rows else None,
            last_id=rows[-1].id if rows else None,
            has_more=has_more,
        )

    @staticmethod
    def _resolve_sort_column(sort_by: str) -> ColumnElement[Any]:
        """
        Map a ``sort_by`` string to the corresponding
        :class:`SqlConversation` column.

        :param sort_by: "created_at", "updated_at", "archived_at",
            "title", or "id" (bounded index order for spawn-tree reads).
        :returns: The mapped column attribute.
        :raises ValueError: If ``sort_by`` is not a valid column
            name.
        """
        allowed = {
            "created_at": SqlConversation.created_at,
            "updated_at": SqlConversation.updated_at,
            "archived_at": SqlConversation.archived_at,
            "title": func.lower(func.coalesce(SqlConversation.title, "")),
            "id": SqlConversation.id,
        }
        col = allowed.get(sort_by)
        if col is None:
            raise ValueError(f"invalid sort_by: {sort_by!r}")
        return cast(ColumnElement[Any], col)

    @staticmethod
    def _apply_cursor(
        session: Session,
        stmt: Select[tuple[SqlConversation]],
        cursor_id: str,
        sort_col: ColumnElement[Any],
        is_desc: bool,
        tiebreaker_col: ColumnElement[Any],
        forward: bool,
    ) -> Select[tuple[SqlConversation]]:
        """
        Add a cursor-based WHERE clause to the query.

        Add a ``(sort_col, tiebreaker_col)`` composite WHERE clause so
        that cursor pagination is consistent with the ORDER BY key. The
        cursor row's position is resolved here with a point lookup and
        embedded as literal bounds (a keyset cursor) rather than left as a
        correlated scalar subquery: on a row deleted between two page
        fetches the subquery yields NULL, every comparison evaluates to
        NULL, and the page reads as empty with ``has_more=False`` — silent
        truncation indistinguishable from a completed enumeration. A
        vanished cursor row now raises instead, and a delete landing after
        the lookup still pages from the resolved position.

        :param session: Open conversation-DB session used to resolve the
            cursor row's position.
        :param stmt: The current SELECT statement to augment.
        :param cursor_id: The conversation ID acting as the page cursor,
            e.g. ``"conv_abc123"``.
        :param sort_col: Primary sort expression.
        :param is_desc: ``True`` for descending, ``False`` for ascending.
        :param tiebreaker_col: Secondary sort column; must match the
            secondary ORDER BY column. See ``_tiebreaker_col`` in
            ``__init__`` for the SQLite/non-SQLite choice.
        :param forward: ``True`` for ``after`` cursors, ``False`` for
            ``before`` cursors.
        :returns: The statement with the cursor WHERE clause applied.
        :raises StaleCursorError: If the cursor row no longer exists (it
            was deleted between two page fetches).
        """
        # Point lookup on the (workspace_id, id) key. For the non-SQLite id
        # tiebreaker this re-selects cursor_id; for SQLite it fetches rowid.
        cursor_row = session.execute(
            select(sort_col, tiebreaker_col).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == cursor_id,
            )
        ).first()
        if cursor_row is None:
            raise StaleCursorError(cursor_id)
        sort_val, tiebreaker_val = cursor_row
        # "after" (forward=True) = further in sort direction;
        # "before" (forward=False) = opposite of sort direction.
        #
        # Emitted as a ROW-VALUES comparison — ``(sort, tiebreak) < (:ts, :id)``
        # — not the equivalent ``sort < :ts OR (sort = :ts AND tiebreak < :id)``.
        # The two are semantically identical, but PostgreSQL can only turn the
        # row-values form into an index range condition; the OR form is left as
        # a residual Filter, so a deep cursor re-reads and discards every row
        # between the index start and the cursor (cost growing with cursor
        # depth, not page size). Row values are supported by every dialect the
        # store targets (PostgreSQL, SQLite >= 3.15, MySQL).
        row = tuple_(sort_col, tiebreaker_col)
        # Bind the tiebreaker with its column's type. Inside ``tuple_`` a bare
        # Python value gets no type context, so the ``Uuid16`` decorator never
        # runs and PostgreSQL is handed a hex string against a ``bytea``
        # column ("operator does not exist: bytea < character varying"). The
        # SQLite-rowid branch is an untyped ``literal_column``, whose plain int
        # value SQLAlchemy already binds correctly.
        cursor_tiebreaker = (
            literal(tiebreaker_val, tiebreaker_col.type)
            if isinstance(tiebreaker_col, QueryableAttribute)
            else tiebreaker_val
        )
        cursor_row_values = tuple_(literal(sort_val, sort_col.type), cursor_tiebreaker)
        descending_scan = is_desc if forward else not is_desc
        return stmt.where(row < cursor_row_values if descending_scan else row > cursor_row_values)

    @_host_binding_admission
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
        """
        Update mutable fields on a conversation.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param title: New title, or ``None`` to leave unchanged.
        :param reasoning_effort: Per-session reasoning effort,
            e.g. ``"high"``. ``None`` leaves unchanged.
        :param _unset_reasoning_effort: When ``True``, clear
            ``reasoning_effort`` to ``None``.
        :param model_override: Per-session LLM model override — the
            user's request, e.g. ``"claude-opus-4-7"``. ``None``
            leaves unchanged.
        :param _unset_model_override: When ``True``, clear
            ``model_override`` to ``None``.
        :param reported_model: The model the harness last reported the
            session is actually on, verbatim, e.g.
            ``"claude-opus-4-8[1m]"``. ``None`` leaves unchanged.
            No ``_unset`` variant — reports only ever move forward.
        :param cost_control_mode_override: Per-session cost-control
            switch, ``"on"`` or ``"off"``. ``None`` leaves unchanged.
        :param _unset_cost_control_mode_override: When ``True``, clear
            ``cost_control_mode_override`` to ``None``.
        :param subagent_routing_override: Per-session subagent-routing
            switch, ``"on"`` or ``"off"``. ``None`` leaves unchanged.
        :param _unset_subagent_routing_override: When ``True``, clear
            ``subagent_routing_override`` to ``None``, which reads as
            Default (the switch is two-state; nothing is inherited).
        :param harness_override: Per-session brain-harness override,
            e.g. ``"pi"``. ``None`` leaves unchanged.
        :param _unset_harness_override: When ``True``, clear
            ``harness_override`` to ``None`` (used to replace the
            ``"auto"`` sentinel after first-message routing resolves).
        :param share_workspace_files: Whether view-level collaborators may
            browse the workspace. ``True`` stores the share flag, ``False``
            clears it (back to edit-only), ``None`` leaves it unchanged.
        :param terminal_launch_args: Per-session native-terminal
            pass-through args, e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            unchanged; a list (including ``[]``) replaces the stored
            value wholesale (resume is last-write-wins, never an
            append). JSON-encoded into the column.
        :param archived: New archived state. ``True`` archives,
            ``False`` unarchives, ``None`` leaves unchanged.
        :param close_cli_on_archive: Atomically record the durable teardown
            request when this call transitions ``archived`` to ``True``.
        :param archive_stop_when_idle: When ``True`` alongside
            ``close_cli_on_archive`` on an archive transition, stamp the
            server-reserved idle-deferral label with the new archive revision
            in the same transaction. A transition without it deletes any
            prior label, as does unarchive. No effect outside a transition.
        :param delete_worktree: When ``True`` alongside
            ``close_cli_on_archive``, stamp the server-reserved
            worktree-delete label naming the archive revision the durable
            teardown must remove the root's recorded worktree for. On a
            transition that is the new revision; on an already-archived
            session it is the current revision and the same call re-opens
            the close (clearing any completed revision) so a delete-only
            teardown runs. A transition without it deletes any prior label,
            as does unarchive.
        :param label_updates: Labels to merge in the same transaction as model
            and effort settings. Omitted labels remain unchanged.
        :param expected_binding: Apply only while this runner and host still own the session.
        :param move_to_project: File the session or its family as part of a
            conditional archive. An empty string unfiles it.
        :param expected_archive_family_id: The family whose project or pin is being updated.
        :param family_pin_value: Set the family pin during archive. An empty string clears it.
        :param family_pin_user_id: The viewer whose family pin is being updated.
        :returns: The updated conversation and requested model-setting change
            flags, or ``None`` if the conversation does not exist.
        """
        now = now_epoch()
        encoded_terminal_launch_args = (
            json.dumps(terminal_launch_args) if terminal_launch_args is not None else None
        )
        archive_updates_project_or_pin = (
            move_to_project is not None or family_pin_value is not None
        )
        if archive_updates_project_or_pin and (
            archived is not True or expect_archived is None or expect_revision is None
        ):
            raise ValueError("Updating a project or pin during archive requires a revision check")
        if family_pin_value is not None and expected_archive_family_id is None:
            raise OmnigentError("Session has no family", code=ErrorCode.INVALID_INPUT)

        # Two transactions: AP (the conversation row, which carries the agent
        # binding + per-session override blob) and Omnigent (metadata).
        archive_admission_session: Session | None = None
        archived_ids_committed: list[str] = []

        class _TaskSpansCommitted(Exception):
            """Restart admission after a split-database span closure commits."""

        def update_ap(
            ap_sess: Session,
        ) -> (
            tuple[
                SqlConversation,
                dict[str, str],
                bool,
                bool,
                Literal["applied", "already", "conflict"] | None,
            ]
            | None
        ):
            nonlocal archived_ids_committed
            archived_ids_committed = []
            guard_session = archive_admission_session or ap_sess

            archive_update_ids: list[str] = []
            if archive_updates_project_or_pin:
                # Match family/project writes: lock project and membership before AP rows.
                if move_to_project is not None:
                    assert_project_admits(guard_session, move_to_project or None)
                if expected_archive_family_id is not None:
                    self._lock_session_family(guard_session, expected_archive_family_id)
                meta = guard_session.get(
                    SqlConversationMetadata,
                    (current_workspace_id(), conversation_id),
                    with_for_update=self._meta_supports_for_update,
                )
                if meta is None:
                    raise ConversationNotFoundError(conversation_id)
                if meta.family_id != expected_archive_family_id:
                    raise OmnigentError("Session family changed", code=ErrorCode.CONFLICT)
                archive_update_ids = (
                    self._family_member_ids(guard_session, expected_archive_family_id)
                    if expected_archive_family_id is not None
                    else [conversation_id]
                )
            if expected_binding is not None:
                metadata = guard_session.get(
                    SqlConversationMetadata,
                    (current_workspace_id(), conversation_id),
                    with_for_update=self._meta_supports_for_update,
                )
                binding = (metadata.runner_id, metadata.host_id) if metadata else (None, None)
                if binding != (expected_binding.runner_id, expected_binding.host_id):
                    raise OmnigentError(
                        "ACP session binding changed; retry the selection", code=ErrorCode.CONFLICT
                    )
            if archived is not None and self._supports_for_update:
                ancestors: list[str] = []
                ancestor_parents: dict[str, str | None] = {}
                ancestor_id = conversation_id
                while ancestor_id not in ancestors:
                    ancestor = ap_sess.get(SqlConversation, (current_workspace_id(), ancestor_id))
                    if ancestor is None:
                        break
                    ancestors.append(ancestor_id)
                    ancestor_parents[ancestor_id] = ancestor.parent_conversation_id
                    if ancestor.parent_conversation_id is None:
                        break
                    ancestor_id = ancestor.parent_conversation_id
                # Child creation and every subtree archive take the common
                # ancestor first, before descending to their target rows.
                for ancestor_id in reversed(ancestors):
                    self._lock_conversation(ap_sess, ancestor_id)
                    ancestor = ap_sess.get(
                        SqlConversation,
                        (current_workspace_id(), ancestor_id),
                        populate_existing=True,
                    )
                    if (
                        ancestor is None
                        or ancestor.parent_conversation_id != ancestor_parents[ancestor_id]
                    ):
                        raise OmnigentError(
                            "Conversation ancestry changed; retry the archive operation",
                            code=ErrorCode.CONFLICT,
                        )
            row_query = select(SqlConversation).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                row_query = row_query.with_for_update()
            row = ap_sess.scalar(row_query.execution_options(populate_existing=True))
            if not row:
                return None
            if archive_project_id is not None or archive_op_id is not None:
                if archive_project_id is None or archive_op_id is None:
                    raise ValueError("project archive guard needs project and operation ids")
                if not project_archive_op_is_current(
                    guard_session,
                    archive_project_id,
                    archive_op_id,
                    batch=project_archive_batch,
                ):
                    return row, _fetch_labels(ap_sess, conversation_id), False, False, "conflict"
            conditional_archive = (
                expect_archived is not None
                or expect_revision is not None
                or project_archive_batch is not None
                or archive_project_id is not None
            )
            cascade_archive = project_archive_batch is None and archive_project_id is None
            if conditional_archive:
                if archived is None:
                    raise ValueError("conditional archive requires archived state")
                if expect_archived is not None and row.archived != expect_archived:
                    outcome = "already" if row.archived == archived else "conflict"
                    return row, _fetch_labels(ap_sess, conversation_id), False, False, outcome
                if expect_revision is not None and row.archive_revision != expect_revision:
                    return row, _fetch_labels(ap_sess, conversation_id), False, False, "conflict"
            if archive_updates_project_or_pin and expected_archive_family_id is not None:
                self._require_family_representative(
                    ap_sess, archive_update_ids, conversation_id, expected_archive_family_id
                )
            ap_changed = False
            if title is not None:
                row.title = title or ""
                ap_changed = True
            # This pure JSON merge stays beside the locked read so partial updates
            # preserve keys changed by another writer. It is deterministic on replay.
            overrides = _decode_session_overrides(row.session_overrides)
            overrides_changed = False
            reasoning_effort_changed = False
            model_override_changed = False
            if _unset_reasoning_effort:
                reasoning_effort_changed = overrides["reasoning_effort"] is not None
                overrides["reasoning_effort"] = None
                overrides_changed = True
            elif reasoning_effort is not None:
                reasoning_effort_changed = overrides["reasoning_effort"] != reasoning_effort
                overrides["reasoning_effort"] = reasoning_effort
                overrides_changed = True
            if _unset_model_override:
                model_override_changed = overrides["model_override"] is not None
                overrides["model_override"] = None
                overrides_changed = True
            elif model_override is not None:
                model_override_changed = overrides["model_override"] != model_override
                overrides["model_override"] = model_override
                overrides_changed = True
            if reported_model is not None:
                overrides["reported_model"] = reported_model
                overrides_changed = True
            if _unset_cost_control_mode_override:
                overrides["cost_control_mode_override"] = None
                overrides_changed = True
            elif cost_control_mode_override is not None:
                overrides["cost_control_mode_override"] = cost_control_mode_override
                overrides_changed = True
            if _unset_subagent_routing_override:
                overrides["subagent_routing_override"] = None
                overrides_changed = True
            elif subagent_routing_override is not None:
                overrides["subagent_routing_override"] = subagent_routing_override
                overrides_changed = True
            if _unset_harness_override:
                overrides["harness_override"] = None
                overrides_changed = True
            elif harness_override is not None:
                overrides["harness_override"] = harness_override
                overrides_changed = True
            # Two-state flag: True stores ``"on"``, False clears it (edit-only
            # again), None leaves it untouched.
            if share_workspace_files is not None:
                overrides["share_workspace_files"] = "on" if share_workspace_files else None
                overrides_changed = True
            if overrides_changed:
                row.session_overrides = _encode_session_overrides(overrides)
                ap_changed = True
            root_row = row
            archive_targets = [row]
            cascade_members: dict[str, int] = {}
            defer_tree_close = archive_stop_when_idle
            if archived is not None:
                from omnigent.stores.conversation_store import archive_cascade_members

                cascade_members = archive_cascade_members(
                    _to_conversation(row, None, _fetch_labels(ap_sess, row.id))
                )
                if archived and not row.archived and cascade_archive:
                    frontier = [row.id]
                    seen = {row.id}
                    while frontier:
                        children_query = select(SqlConversation).where(
                            SqlConversation.workspace_id == current_workspace_id(),
                            SqlConversation.parent_conversation_id.in_(frontier),
                        )
                        if self._supports_for_update:
                            children_query = children_query.with_for_update()
                        children = list(ap_sess.scalars(children_query))
                        frontier = []
                        for child in children:
                            if child.id in seen:
                                continue
                            seen.add(child.id)
                            frontier.append(child.id)
                            if not child.archived:
                                archive_targets.append(child)
                                cascade_members[child.id] = child.archive_revision + 1
                    defer_tree_close = defer_tree_close or len(seen) > 1
                elif cascade_archive:
                    for child_id, child_revision in cascade_members.items():
                        self._lock_conversation(ap_sess, child_id)
                        child = ap_sess.get(SqlConversation, (current_workspace_id(), child_id))
                        if (
                            child is not None
                            and child.archived
                            and child.archive_revision == child_revision
                        ):
                            archive_targets.append(child)
            if (
                archived is not None
                and archive_admission_session is not None
                and self._task_board_archive_hook is not None
            ):
                # Commit span closure before changing AP archive state. Release
                # AP and metadata locks, then repeat admission in its original
                # lock order. A late native write will be closed on the next pass.
                if self._task_board_archive_hook(
                    archive_admission_session,
                    archive_targets
                    if archived
                    else [target for target in archive_targets if target.archived],
                    now if archived else None,
                ):
                    archive_admission_session.commit()
                    raise _TaskSpansCommitted
            if move_to_project is not None:
                if expected_archive_family_id is not None and guard_session is ap_sess:
                    self._clear_family_project_labels(ap_sess, archive_update_ids)
                guard_session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id.in_(archive_update_ids),
                    )
                    .values(project_id=move_to_project or None)
                )
            if family_pin_value is not None:
                self._write_family_pin(
                    ap_sess, archive_update_ids, family_pin_value, user_id=family_pin_user_id
                )
            for row in archive_targets:
                if archived is None:
                    continue
                if archived:
                    # An archived session's probes must not keep running; drop
                    # the waits for the root and every cascade target in this
                    # same transaction as the archive transition.
                    _delete_wait_labels(ap_sess, row.id)
                if archived is False and row.archived:
                    try:
                        _assert_conversation_restore_admits(
                            ap_sess, archive_admission_session or ap_sess, row.id
                        )
                    except ProjectArchivedError:
                        if row.id == conversation_id:
                            raise
                        continue
                # archived lives on the AP conversations row; a visible state change.
                if row.archived != archived:
                    if archived:
                        recovery = _read_session_recovery(ap_sess, row.id)
                        if recovery is not None:
                            _write_session_recovery(
                                ap_sess, row.id, replace(recovery, phase="stopped")
                            )
                        _upsert_labels(ap_sess, row.id, {ARCHIVED_AT_LABEL_KEY: str(now)}, now)
                        # Archive revokes every artifact link: old tokens then
                        # mismatch the missing stored key (410), and unarchive
                        # leaves it absent so the next mint creates a new key.
                        ap_sess.execute(
                            delete(SqlConversationLabel).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == row.id,
                                SqlConversationLabel.key == ARTIFACT_LINK_KEY_LABEL,
                            )
                        )
                    else:
                        ap_sess.execute(
                            delete(SqlConversationLabel).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == row.id,
                                SqlConversationLabel.key == ARCHIVED_AT_LABEL_KEY,
                            )
                        )
                    row.archived = archived
                    row.archived_at = now if archived else None
                    row.archive_revision += 1
                    # Keep an already-held lease until its worker settles. An
                    # unarchive supersedes the requested revision, so the old
                    # worker cannot mark success, while the retained token keeps
                    # new work fenced until in-flight teardown returns.
                    row.archive_close_last_error = None
                    if archived and close_cli_on_archive and row.id == conversation_id:
                        row.archive_close_requested_revision = row.archive_revision
                    elif not archived:
                        row.archive_close_requested_revision = None
                    if (
                        archived
                        and close_cli_on_archive
                        and defer_tree_close
                        and row.id == conversation_id
                    ):
                        # The deferral names this revision in the same commit as
                        # the transition, so recovery can never observe the
                        # archive without its idle marker.
                        _upsert_labels(
                            ap_sess,
                            row.id,
                            {ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY: str(row.archive_revision)},
                            now,
                        )
                    else:
                        # An archive without the flag and an unarchive both void
                        # the prior revision's deferral; drop the stale row.
                        ap_sess.execute(
                            delete(SqlConversationLabel).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == row.id,
                                SqlConversationLabel.key == ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY,
                            )
                        )
                    if archived and delete_worktree:
                        # Names this revision in the same commit as the
                        # transition, so the durable teardown can never observe
                        # the archive without its worktree-delete intent.
                        _upsert_labels(
                            ap_sess,
                            row.id,
                            {ARCHIVE_DELETE_WORKTREE_LABEL_KEY: str(row.archive_revision)},
                            now,
                        )
                        if worktree_archive_mode is not None:
                            mode_intent = f"{row.archive_revision}:{worktree_archive_mode}"
                            _upsert_labels(
                                ap_sess,
                                row.id,
                                {ARCHIVE_WORKTREE_MODE_LABEL_KEY: mode_intent},
                                now,
                            )
                    else:
                        # An archive without the flag and an unarchive both void
                        # the prior revision's delete intent; drop the stale row.
                        ap_sess.execute(
                            delete(SqlConversationLabel).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == row.id,
                                SqlConversationLabel.key == ARCHIVE_DELETE_WORKTREE_LABEL_KEY,
                            )
                        )
                        ap_sess.execute(
                            delete(SqlConversationLabel).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == row.id,
                                SqlConversationLabel.key == ARCHIVE_WORKTREE_MODE_LABEL_KEY,
                            )
                        )
                    if archived and keep_worktree:
                        _upsert_labels(
                            ap_sess,
                            row.id,
                            {ARCHIVE_KEEP_WORKTREE_LABEL_KEY: str(row.archive_revision)},
                            now,
                        )
                    else:
                        ap_sess.execute(
                            delete(SqlConversationLabel).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == row.id,
                                SqlConversationLabel.key == ARCHIVE_KEEP_WORKTREE_LABEL_KEY,
                            )
                        )
                    ap_changed = True
                elif archived and row.archived and keep_worktree:
                    _upsert_labels(
                        ap_sess,
                        row.id,
                        {ARCHIVE_KEEP_WORKTREE_LABEL_KEY: str(row.archive_revision)},
                        now,
                    )
                    ap_changed = True
                elif archived and row.archived and close_cli_on_archive and delete_worktree:
                    # A delete on an already-archived session is a delete-only
                    # close request for the current revision: no transition,
                    # but the teardown must run again to remove the worktree.
                    # Clearing the completed revision re-opens the close so the
                    # durable coordinator picks the work up; the label names
                    # the revision the teardown must act on.
                    _upsert_labels(
                        ap_sess,
                        row.id,
                        {ARCHIVE_DELETE_WORKTREE_LABEL_KEY: str(row.archive_revision)},
                        now,
                    )
                    if override_keep_worktree and row.id == conversation_id:
                        ap_sess.execute(
                            delete(SqlConversationLabel).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == row.id,
                                SqlConversationLabel.key == ARCHIVE_KEEP_WORKTREE_LABEL_KEY,
                            )
                        )
                    if worktree_archive_mode is not None:
                        mode_intent = f"{row.archive_revision}:{worktree_archive_mode}"
                        _upsert_labels(
                            ap_sess,
                            row.id,
                            {ARCHIVE_WORKTREE_MODE_LABEL_KEY: mode_intent},
                            now,
                        )
                    if row.id == conversation_id:
                        row.archive_close_requested_revision = row.archive_revision
                    row.archive_close_completed_revision = None
                    row.archive_close_last_error = None
                    ap_changed = True
                row.updated_at = now
            row = root_row
            if (
                archived is True
                and self._conv_engine is self._engine
                and self._task_board_archive_hook is not None
            ):
                self._task_board_archive_hook(ap_sess, archive_targets, None)
            if archived is True:
                archived_ids_committed = [
                    target.id for target in archive_targets if target.archived
                ]
            if archived is not None:
                ap_sess.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == row.id,
                        SqlConversationLabel.key.like(f"{ARCHIVE_CASCADE_LABEL_KEY}.%"),
                    )
                )
            if archived is True and row.archived and cascade_members:
                encoded_members = json.dumps(cascade_members)
                chunks = [
                    encoded_members[i : i + LABEL_VALUE_MAX_LEN]
                    for i in range(0, len(encoded_members), LABEL_VALUE_MAX_LEN)
                ]
                _upsert_labels(
                    ap_sess,
                    row.id,
                    {
                        ARCHIVE_CASCADE_LABEL_KEY: json.dumps(
                            {"revision": row.archive_revision, "chunks": len(chunks)}
                        ),
                        **{
                            f"{ARCHIVE_CASCADE_LABEL_KEY}.{i}": chunk
                            for i, chunk in enumerate(chunks)
                        },
                    },
                    now,
                )
            elif archived is False:
                ap_sess.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == current_workspace_id(),
                        SqlConversationLabel.conversation_id == row.id,
                        SqlConversationLabel.key == ARCHIVE_CASCADE_LABEL_KEY,
                    )
                )
            if ap_changed:
                row.updated_at = now
            if archived is not None and (not conditional_archive or ap_changed):
                if set_labels:
                    _upsert_labels(ap_sess, row.id, set_labels, now)
                    if set_labels.get(CLOSED_LABEL_KEY) == "true":
                        _delete_wait_labels(ap_sess, row.id)
                if remove_labels:
                    ap_sess.execute(
                        delete(SqlConversationLabel).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.conversation_id == row.id,
                            SqlConversationLabel.key.in_(remove_labels),
                        )
                    )
                if project_archive_batch is not None and archived and row.archived:
                    _upsert_labels(
                        ap_sess,
                        row.id,
                        {
                            PROJECT_ARCHIVE_LABEL_KEY: (
                                f"{project_archive_batch}:{row.archive_revision}"
                            ),
                            project_archive_batch_label_key(project_archive_batch): str(
                                row.archive_revision
                            ),
                        },
                        now,
                    )
            if label_updates:
                if label_updates.get(CLOSED_LABEL_KEY) == "true":
                    recovery = _read_session_recovery(ap_sess, conversation_id)
                    if recovery is not None:
                        _write_session_recovery(
                            ap_sess, conversation_id, replace(recovery, phase="stopped")
                        )
                _upsert_labels(ap_sess, conversation_id, label_updates, now)
                if label_updates.get(CLOSED_LABEL_KEY) == "true":
                    _delete_wait_labels(ap_sess, conversation_id)
                ap_changed = True
            if ap_changed:
                row.updated_at = now
            if self._conv_engine is self._engine and (
                ap_changed
                or title is not None
                or archived is not None
                or set_labels
                or remove_labels
                or label_updates
                or move_to_project is not None
            ):
                synced_ids: set[str] = {conversation_id}
                for target in archive_targets:
                    synced_ids.add(target.id)
                ap_sess.flush()
                ws_id = current_workspace_id()
                for sid in sorted(synced_ids):
                    self.search_index.sync_metadata_in_tx(ap_sess, ws_id, sid)
            labels = _fetch_labels(ap_sess, conversation_id)
            return (
                row,
                labels,
                reasoning_effort_changed,
                model_override_changed,
                "applied" if conditional_archive else None,
            )

        if (
            archived is False
            or archive_project_id is not None
            or expected_binding is not None
            or archive_updates_project_or_pin
            or (archived is True and self._task_board_archive_hook is not None)
        ) and self._conv_engine is not self._engine:

            def update_with_metadata_lock(meta_sess: Session):
                nonlocal archive_admission_session
                archive_admission_session = meta_sess
                return run_write_transaction(
                    self._conv_session_immediate,
                    "update_conversation",
                    update_ap,
                    # A failed project move must retry with a fresh metadata transaction too.
                    max_retries=0 if move_to_project is not None else 3,
                )

            ap_result = None
            for attempt in range(4):
                try:
                    ap_result = run_write_transaction(
                        self._session_immediate,
                        "check_conversation_settings_binding"
                        if expected_binding is not None
                        else "restore_conversation_project_admission",
                        update_with_metadata_lock,
                    )
                except _TaskSpansCommitted:
                    if attempt == 3:
                        raise OmnigentError(
                            "Task work is still changing; retry the archive operation",
                            code=ErrorCode.CONFLICT,
                        ) from None
                else:
                    break
        else:
            ap_result = run_write_transaction(
                self._conv_session_immediate,
                "update_conversation",
                update_ap,
            )
        if ap_result is None:
            return None
        row, labels, reasoning_effort_changed, model_override_changed, archive_outcome = ap_result
        if archive_outcome in ("conflict", "already"):
            conversation = _to_conversation(row, self._get_meta(conversation_id), labels)
            return ConversationUpdateResult(
                conversation=conversation,
                reasoning_effort_changed=False,
                model_override_changed=False,
                archive_outcome=archive_outcome,
            )
        if (
            move_to_project is not None
            and expected_archive_family_id is not None
            and self._conv_engine is not self._engine
        ):
            family_id = expected_archive_family_id

            def clear_labels(session: Session) -> None:
                self._lock_session_family(session, family_id)
                ids = self._family_member_ids(session, family_id)
                if conversation_id in ids:
                    # Keep the legacy labels until the split metadata write commits.
                    with self._profile_label_session(session) as labels_session:
                        self._clear_family_project_labels(labels_session, ids)
                    labels.pop(PROJECT_LABEL_KEY, None)

            run_write_transaction(
                self._session_immediate, "clear_family_project_labels", clear_labels
            )
        if terminal_launch_args is not None:
            recreated_metadata_kind = encode_conversation_kind(
                "sub_agent" if row.parent_conversation_id else "default"
            )

            def update_metadata(meta_sess: Session) -> SqlConversationMetadata:
                meta = meta_sess.get(
                    SqlConversationMetadata, (current_workspace_id(), conversation_id)
                )
                if meta is None:
                    # Orphaned conversation (a crash between the AP and
                    # metadata transactions during creation left no metadata
                    # row). Recreate it rather than silently dropping the
                    # update; kind derives from the parent pointer, same as
                    # at creation.
                    _logger.warning(
                        "conversation %s has no metadata row; recreating it",
                        conversation_id,
                    )
                    meta = SqlConversationMetadata(
                        id=conversation_id,
                        kind=recreated_metadata_kind,
                    )
                    meta_sess.add(meta)
                meta.terminal_launch_args = encoded_terminal_launch_args
                return meta

            meta = run_write_transaction(
                self._session_immediate,
                "update_conversation_metadata",
                update_metadata,
            )
        else:
            meta = self._get_meta(conversation_id)
        conversation = _to_conversation(row, meta, labels)
        if archived is not None:
            from omnigent.server.session_live_state import note_liveness_edge

            for session_id in sorted({conversation_id, *archived_ids_committed}):
                note_liveness_edge(session_id)
        if archived is True and archived_ids_committed and self._post_archive_hook is not None:
            try:
                self._post_archive_hook(list(archived_ids_committed))
            except Exception:
                _logger.warning(
                    "Post-archive attention hook failed for %s",
                    conversation_id,
                    exc_info=True,
                )
        return ConversationUpdateResult(
            conversation=conversation,
            reasoning_effort_changed=reasoning_effort_changed,
            model_override_changed=model_override_changed,
            archive_outcome=archive_outcome,
        )

    def set_task_board_archive_hook(
        self, callback: Callable[[Session, list[SqlConversation], int | None], int] | None
    ) -> None:
        self._task_board_archive_hook = callback

    def set_post_archive_hook(self, callback: Callable[[list[str]], None] | None) -> None:
        self._post_archive_hook = callback

    @contextmanager
    def fence_task_board_session(self, transaction: Session, session_id: str) -> Iterator[bool]:
        """Hold the live-session check until the task writer commits."""
        split = self._conv_engine is not self._engine
        with ExitStack() as stack:
            session = (
                stack.enter_context(self._conv_session_immediate("fence_native_task_session"))
                if split
                else transaction
            )
            row = session.get(
                SqlConversation, (current_workspace_id(), session_id), with_for_update=True
            )
            if row is None or row.archived:
                raise OmnigentError("Unknown source session", code=ErrorCode.FORBIDDEN)
            yield split

    def task_board_session_rows(
        self, transaction: Session, session_ids: set[str]
    ) -> list[tuple[str, str, int | None]]:
        """Fetch session identity and archived time for scoped task-board reads."""
        with ExitStack() as stack:
            session = (
                stack.enter_context(self._conv_session("read_task_board_sessions"))
                if self._conv_engine is not self._engine
                else transaction
            )
            ids = sorted(session_ids)
            return [
                (session_id, root_id or session_id, archived_at)
                for offset in range(0, len(ids), 500)
                for session_id, root_id, archived_at in session.execute(
                    select(
                        SqlConversation.id,
                        SqlConversation.root_conversation_id,
                        SqlConversation.archived_at,
                    ).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id.in_(ids[offset : offset + 500]),
                    )
                ).tuples()
            ]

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
        """Update a conversation, preserving the legacy return contract."""
        result = self.update_conversation_with_changes(
            conversation_id=conversation_id,
            title=title,
            reasoning_effort=reasoning_effort,
            _unset_reasoning_effort=_unset_reasoning_effort,
            model_override=model_override,
            _unset_model_override=_unset_model_override,
            cost_control_mode_override=cost_control_mode_override,
            _unset_cost_control_mode_override=_unset_cost_control_mode_override,
            subagent_routing_override=subagent_routing_override,
            _unset_subagent_routing_override=_unset_subagent_routing_override,
            harness_override=harness_override,
            _unset_harness_override=_unset_harness_override,
            share_workspace_files=share_workspace_files,
            terminal_launch_args=terminal_launch_args,
            archived=archived,
            close_cli_on_archive=close_cli_on_archive,
            archive_stop_when_idle=archive_stop_when_idle,
            delete_worktree=delete_worktree,
            keep_worktree=keep_worktree,
            worktree_archive_mode=worktree_archive_mode,
            override_keep_worktree=override_keep_worktree,
            reported_model=reported_model,
        )
        return result.conversation if result is not None else None

    def restore_session_settings_if_matches(
        self,
        conversation_id: str,
        *,
        previous: Conversation,
        attempted: Conversation,
        restore_effort: bool = True,
        restore_model: bool = False,
    ) -> bool:
        """Roll back refused settings under the row lock, retaining newer field values."""
        settings: dict[str, tuple[str | None, str | None]] = {}
        if restore_effort:
            settings["reasoning_effort"] = (attempted.reasoning_effort, previous.reasoning_effort)
        if restore_model:
            settings["model_override"] = (attempted.model_override, previous.model_override)
        if not settings:
            return False

        def restore(session: Session) -> bool:
            query = select(SqlConversation).where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                query = query.with_for_update()
            row = session.scalar(query)
            if row is None:
                return False
            overrides = _decode_session_overrides(row.session_overrides)
            changed = False
            for key, (expected, original) in settings.items():
                if overrides.get(key) == expected and expected != original:
                    overrides[key] = original
                    changed = True
            if changed:
                row.session_overrides = _encode_session_overrides(overrides)
                row.updated_at = now_epoch()
            return changed

        return run_write_transaction(
            self._conv_session_immediate, "restore_session_settings_if_matches", restore
        )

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

        Everything — locks, re-reads, reparenting, root rewrite, check-in state,
        succession labels and the receipt — commits in one AP transaction, so a crash leaves either
        the whole move or none of it. A child archived concurrently before its
        lock is simply left behind; when that leaves nothing to move, nothing
        at all is written unless ``allow_empty`` requests a receipt.

        :param old_id: Top-level session whose children move.
        :param new_id: Top-level successor session.
        :param receipt_id: Pre-generated id for the receipt row.
        :param allow_empty: Write the receipt even without live children.
        :param reverse_of: When ``True`` this move reverses an existing link
            (``new_id.succeeded_by == old_id``); the forward pair is removed
            in the same transaction, and only once the move is known to
            proceed, so a refusal leaves it intact.
        :returns: ``(direct_ids, moved_ids)``.
        :raises SuccessionRefusedError: With ``code`` ``same_session``,
            ``not_found``, ``not_top_level``, ``target_archived`` or
            ``title_clash``.
        """
        now = now_epoch()
        workspace_id = current_workspace_id()

        def move(ap_sess: Session) -> tuple[list[str], list[str]]:
            if old_id == new_id:
                raise SuccessionRefusedError("same_session", "a session cannot succeed itself")
            for session_id in sorted((old_id, new_id)):
                self._lock_conversation(ap_sess, session_id)
            new_row = ap_sess.get(SqlConversation, (workspace_id, new_id))
            if new_row is None:
                raise SuccessionRefusedError(
                    "not_found", f"successor conversation {new_id!r} does not exist"
                )
            old_row = ap_sess.get(SqlConversation, (workspace_id, old_id))
            if old_row is None:
                raise SuccessionRefusedError(
                    "not_found", f"conversation {old_id!r} does not exist"
                )
            existing = ap_sess.scalar(
                select(SqlSessionSuccession).where(
                    SqlSessionSuccession.workspace_id == workspace_id,
                    SqlSessionSuccession.old_id == old_id,
                    SqlSessionSuccession.new_id == new_id,
                )
            )
            if existing is not None:
                return json.loads(existing.direct_ids), json.loads(existing.moved_ids)
            old_labels = _fetch_labels(ap_sess, old_id)
            if require_stopped:
                # Check after the AP locks, before any move or forward pointer. In a
                # split deployment the activity snapshot lives on the metadata engine.
                meta = (meta_guard if meta_guard is not None else ap_sess).get(
                    SqlConversationMetadata,
                    (workspace_id, old_id),
                    with_for_update=self._meta_supports_for_update,
                )
                source = _to_conversation(old_row, meta, old_labels)
                if (
                    source.archived
                    or source.live_status in ("running", "waiting")
                    or source.task_board_liveness is None
                    or derive_liveness(source.task_board_liveness, now=now_epoch(), online=True)
                    not in ("stopped", "failed")
                ):
                    raise SuccessionRefusedError("source_active", "Session is no longer stopped")
            successor_id = old_labels.get(SUCCEEDED_BY_LABEL_KEY)
            competing = ap_sess.scalar(
                select(SqlSessionSuccession.new_id)
                .where(
                    SqlSessionSuccession.workspace_id == workspace_id,
                    SqlSessionSuccession.old_id == old_id,
                    SqlSessionSuccession.new_id != new_id,
                    SqlSessionSuccession.phase.not_in(("done", "void")),
                )
                .limit(1)
            )
            if (successor_id and successor_id != new_id) or competing:
                successor_id = (
                    successor_id if successor_id and successor_id != new_id else competing
                )
                raise SuccessionRefusedError(
                    "already_succeeded",
                    f"session already succeeded by {successor_id!r}",
                    successor_id=successor_id,
                )
            target_successor = _fetch_labels(ap_sess, new_id).get(SUCCEEDED_BY_LABEL_KEY)
            if target_successor and not (reverse_of and target_successor == old_id):
                raise SuccessionRefusedError(
                    "already_succeeded",
                    f"target session already succeeded by {target_successor!r}",
                    successor_id=target_successor,
                )
            if (
                new_row.parent_conversation_id is not None
                or old_row.parent_conversation_id is not None
            ):
                raise SuccessionRefusedError(
                    "not_top_level",
                    "succession requires top-level sessions on both sides",
                )
            # Stricter than the child-insert walk (which admits a plain archived
            # parent): children moved under an archived session inherit its fence.
            if new_row.archived:
                raise SuccessionRefusedError(
                    "target_archived", f"successor conversation {new_id!r} is archived"
                )

            candidates = list(
                ap_sess.scalars(
                    select(SqlConversation).where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.parent_conversation_id == old_id,
                    )
                )
            )
            kept: list[SqlConversation] = []
            can_move_scheduled_children: bool | None = None
            for candidate in candidates:
                # The lock serializes against an archive transition; the
                # re-read then sees whatever that transition committed.
                self._lock_conversation(ap_sess, candidate.id)
                ap_sess.refresh(candidate)
                if candidate.archived:
                    continue
                child_labels = _fetch_labels(ap_sess, candidate.id)
                if is_parent_owned_subagent_labels(child_labels):
                    continue
                if child_labels.get(SCHEDULED_TASK_PLACEMENT_LABEL_KEY) == "under_lead":
                    if can_move_scheduled_children is None:
                        if self._conv_engine is self._engine:
                            can_move_scheduled_children = self._same_private_owner(
                                ap_sess, old_id, new_id
                            )
                        else:
                            with self._session("check_scheduled_child_successor") as session:
                                can_move_scheduled_children = self._same_private_owner(
                                    session, old_id, new_id
                                )
                    if not can_move_scheduled_children:
                        continue
                kept.append(candidate)
            if not kept and not allow_empty:
                return ([], [])

            # Application-level uniqueness has no DB constraint: refuse
            # before writing rather than leaving two same-titled siblings.
            existing_titles = set(
                ap_sess.scalars(
                    select(SqlConversation.title).where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.parent_conversation_id == new_id,
                    )
                )
            )
            for child in kept:
                if child.title and child.title in existing_titles:
                    raise SuccessionRefusedError(
                        "title_clash",
                        f"successor conversation {new_id!r} already has a child "
                        f"titled {child.title!r}",
                    )

            kept_ids = [child.id for child in kept]
            moved_ids: list[str] = []
            seen: set[str] = set()
            frontier = kept_ids
            while frontier:
                level = [session_id for session_id in frontier if session_id not in seen]
                if not level:
                    break
                seen.update(level)
                moved_ids.extend(level)
                frontier = list(
                    ap_sess.scalars(
                        select(SqlConversation.id).where(
                            SqlConversation.workspace_id == workspace_id,
                            SqlConversation.parent_conversation_id.in_(level),
                        )
                    )
                )

            ap_sess.execute(
                update(SqlConversation)
                .where(
                    SqlConversation.workspace_id == workspace_id,
                    SqlConversation.id.in_(kept_ids),
                )
                .values(parent_conversation_id=new_id)
            )
            ap_sess.execute(
                update(SqlConversation)
                .where(
                    SqlConversation.workspace_id == workspace_id,
                    SqlConversation.id.in_(moved_ids),
                )
                .values(root_conversation_id=new_id)
            )
            if reverse_of:
                # Undo: drop the forward pair only now, when the inverse move
                # has passed every refusal; a refused move must keep it.
                ap_sess.execute(
                    update(SqlSessionSuccession)
                    .where(
                        SqlSessionSuccession.workspace_id == workspace_id,
                        SqlSessionSuccession.old_id == new_id,
                        SqlSessionSuccession.new_id == old_id,
                    )
                    .values(
                        phase="void",
                        deferred_runners=None,
                        error="succession reversed",
                        updated_at=now,
                    )
                )
                ap_sess.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id == new_id,
                        SqlConversationLabel.key == SUCCEEDED_BY_LABEL_KEY,
                        SqlConversationLabel.value == old_id,
                    )
                )
                ap_sess.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id == old_id,
                        SqlConversationLabel.key == SUCCEEDS_LABEL_KEY,
                        SqlConversationLabel.value == new_id,
                    )
                )
            old_updates = {SUCCEEDED_BY_LABEL_KEY: new_id}
            if extractive_handover and not reverse_of:
                old_updates[EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY] = receipt_id
            _upsert_labels(ap_sess, old_id, old_updates, now)
            successor_labels = {SUCCEEDS_LABEL_KEY: old_id}
            if candidates or SUCCESSION_PARENT_HISTORY_LABEL_KEY in old_labels:
                successor_labels[SUCCESSION_PARENT_HISTORY_LABEL_KEY] = "1"
            _upsert_labels(ap_sess, new_id, successor_labels, now)
            carried = _transfer_checkin_labels(ap_sess, old_id, new_id, now)
            shared_db = self._conv_engine is self._engine
            if shared_db:
                carried.extend(self._retarget_succession_tasks(ap_sess, old_id, new_id))
                ap_sess.flush()
                for moved_sid in moved_ids:
                    self.search_index.sync_metadata_in_tx(ap_sess, workspace_id, moved_sid)
            ap_sess.add(
                SqlSessionSuccession(
                    id=receipt_id,
                    old_id=old_id,
                    new_id=new_id,
                    phase="moved",
                    direct_ids=json.dumps(kept_ids),
                    moved_ids=json.dumps(moved_ids),
                    opening=(
                        json.dumps({"carried": carried, "tasks_captured": shared_db})
                        if carried
                        else None
                    ),
                    created_at=now,
                    updated_at=now,
                )
            )
            return (kept_ids, moved_ids)

        # Keep the split database's activity lock until the AP transaction commits.
        with ExitStack() as locks:
            meta_guard = (
                locks.enter_context(self._session_immediate("guard_stopped_succession"))
                if require_stopped and self._conv_engine is not self._engine
                else None
            )
            direct_ids, moved_ids = run_write_transaction(
                self._conv_session_immediate,
                "reassign_live_children",
                move,
            )
        if moved_ids:
            from omnigent.server.session_live_state import note_liveness_edge

            # The move walks breadth-first. Refresh its descendants bottom-up
            # and each root once to avoid rereading siblings for every child.
            for session_id in reversed(moved_ids):
                note_liveness_edge(session_id, propagate=False)
            note_liveness_edge(old_id)
            note_liveness_edge(new_id)
        return direct_ids, moved_ids

    def _same_private_owner(self, session: Session, old_id: str, new_id: str) -> bool:
        """Scheduled children inherit the new parent's grants after the move."""
        from omnigent.server.auth import LEVEL_OWNER

        projects = dict(
            session.execute(
                select(SqlConversationMetadata.id, SqlConversationMetadata.project_id).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_((old_id, new_id)),
                )
            )
            .tuples()
            .all()
        )
        if projects.get(new_id) != projects.get(old_id):
            return False
        owner = self._session_owner_authority(session, old_id, owner_only=True)
        grants = session.execute(
            select(SqlSessionPermission.user_id, SqlSessionPermission.level)
            .where(
                SqlSessionPermission.workspace_id == current_workspace_id(),
                SqlSessionPermission.conversation_id == new_id,
            )
            .limit(2)
        ).all()
        if owner is None:
            return not grants  # Local sessions have no explicit owner grants.
        return (
            len(grants) == 1
            and grants[0].user_id == owner.user_id
            and grants[0].level >= LEVEL_OWNER
        )

    def _retarget_succession_tasks(
        self, session: Session, old_id: str, new_id: str
    ) -> list[dict[str, Any]]:
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
            retarget_continued_tasks_in_session,
        )

        owner = self._session_owner_authority(session, old_id, owner_only=True)
        if owner != self._session_owner_authority(session, new_id, owner_only=True):
            return []
        return retarget_continued_tasks_in_session(
            session,
            old_id,
            new_id,
            user_id=owner.user_id if owner and owner.user_id != RESERVED_USER_LOCAL else None,
            generation=owner.generation if owner else None,
        )

    def get_succession(self, old_id: str, new_id: str) -> SessionSuccession | None:
        """Return the receipt for one ``(old_id, new_id)`` pair, or ``None``."""
        with self._conv_session("select_succession_by_pair") as session:
            row = session.scalar(
                select(SqlSessionSuccession).where(
                    SqlSessionSuccession.workspace_id == current_workspace_id(),
                    SqlSessionSuccession.old_id == old_id,
                    SqlSessionSuccession.new_id == new_id,
                )
            )
            return _to_session_succession(row) if row is not None else None

    def get_succession_by_id(self, receipt_id: str) -> SessionSuccession | None:
        """Return the succession receipt by id, or ``None``."""
        with self._conv_session("select_succession_by_id") as session:
            row = session.get(SqlSessionSuccession, (current_workspace_id(), receipt_id))
            return _to_session_succession(row) if row is not None else None

    def list_unfinished_successions(self, limit: int = 100) -> list[SessionSuccession]:
        """Return nonterminal receipts, oldest first."""
        with self._conv_session("list_unfinished_successions") as session:
            rows = session.scalars(
                select(SqlSessionSuccession)
                .where(
                    SqlSessionSuccession.workspace_id == current_workspace_id(),
                    SqlSessionSuccession.phase.not_in(("done", "void")),
                )
                .order_by(SqlSessionSuccession.created_at, SqlSessionSuccession.id)
                .limit(limit)
            )
            return [_to_session_succession(row) for row in rows]

    def list_deferred_successions(self) -> list[SessionSuccession]:
        """Include finished rotations with runner work still outstanding."""
        with self._conv_session("list_deferred_successions") as session:
            rows = session.scalars(
                select(SqlSessionSuccession)
                .where(
                    SqlSessionSuccession.workspace_id == current_workspace_id(),
                    SqlSessionSuccession.phase != "void",
                    SqlSessionSuccession.deferred_runners.is_not(None),
                )
                .order_by(SqlSessionSuccession.created_at, SqlSessionSuccession.id)
            )
            return [_to_session_succession(row) for row in rows]

    def update_succession(
        self,
        receipt_id: str,
        *,
        expected_phase: str,
        expected_snapshot: SessionSuccession | None = None,
        **fields: Any,
    ) -> bool:
        """Advance a receipt with a phase compare-and-set.

        Serializes concurrent resumers: the update lands only while the row
        still sits in ``expected_phase``. JSON columns (``opening``,
        ``dropped``, ``questions``) accept Python dicts/lists and are
        serialized here; ``updated_at`` is always refreshed.
        """
        values: dict[str, Any] = dict(fields)
        for key in ("opening", "dropped", "questions", "deferred_runners"):
            if key in values and values[key] is not None:
                values[key] = json.dumps(values[key])
        values["updated_at"] = now_epoch()

        def write(session: Session) -> bool:
            if expected_phase == "rekeyed" and (
                expected_snapshot is not None
                or {"opening", "questions", "dropped"} & fields.keys()
            ):
                # Several preparation writes share a phase. Compare decoded state under the
                # same lock as the write, independent of SQL text collation or clock precision.
                row = session.get(
                    SqlSessionSuccession,
                    (current_workspace_id(), receipt_id),
                    with_for_update=self._supports_for_update,
                )
                if row is None or row.phase != expected_phase:
                    return False
                saved = _to_session_succession(row)
                if expected_snapshot is not None and (
                    saved.id != expected_snapshot.id
                    or saved.old_id != expected_snapshot.old_id
                    or saved.new_id != expected_snapshot.new_id
                    or saved.opening != expected_snapshot.opening
                    or saved.questions != expected_snapshot.questions
                    or saved.dropped != expected_snapshot.dropped
                ):
                    return False
                if "text" in (saved.opening or {}) and any(
                    key in fields and fields[key] != getattr(saved, key)
                    for key in ("opening", "questions", "dropped")
                ):
                    return False
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlSessionSuccession)
                    .where(
                        SqlSessionSuccession.workspace_id == current_workspace_id(),
                        SqlSessionSuccession.id == receipt_id,
                        SqlSessionSuccession.phase == expected_phase,
                    )
                    .values(**values)
                ),
            )
            return result.rowcount == 1

        return run_write_transaction(
            self._conv_session_immediate,
            "update_succession",
            write,
        )

    def add_detached_card(self, card: DetachedCard) -> None:
        """Insert one detached card record after dropping expired ones."""
        workspace_id = current_workspace_id()

        def write(session: Session) -> None:
            session.execute(
                delete(SqlDetachedCard).where(
                    SqlDetachedCard.workspace_id == workspace_id,
                    SqlDetachedCard.expires_at <= now_epoch(),
                    # The existing expiry/restore handlers must reconcile
                    # guidance before an unrelated card can remove its row.
                    ~(
                        SqlDetachedCard.verdict.is_not(None)
                        & SqlDetachedCard.verdict.contains('"decline_guidance":')
                        & (
                            (SqlDetachedCard.state == "answered")
                            | SqlDetachedCard.verdict.contains('"state": "dispatch_started"')
                        )
                    ),
                )
            )
            session.add(
                SqlDetachedCard(
                    elicitation_id=card.elicitation_id,
                    session_id=card.session_id,
                    kind=card.kind,
                    state=card.state,
                    mirror=card.mirror,
                    params=json.dumps(card.params),
                    payload=json.dumps(card.payload),
                    grant_key=json.dumps(card.grant_key) if card.grant_key is not None else None,
                    verdict=json.dumps(card.verdict) if card.verdict is not None else None,
                    delivery_text=card.delivery_text,
                    created_at=card.created_at,
                    expires_at=card.expires_at,
                )
            )

        run_write_transaction(self._conv_session_immediate, "add_detached_card", write)

    def list_detached_cards(self) -> list[DetachedCard]:
        """Return every detached card record in the workspace, oldest first."""
        with self._conv_session("list_detached_cards") as session:
            rows = session.scalars(
                select(SqlDetachedCard)
                .where(SqlDetachedCard.workspace_id == current_workspace_id())
                .order_by(SqlDetachedCard.created_at, SqlDetachedCard.elicitation_id)
            )
            return [_to_detached_card(row) for row in rows]

    def get_detached_card(self, elicitation_id: str) -> DetachedCard | None:
        with self._conv_session("get_detached_card") as session:
            row = session.scalar(
                select(SqlDetachedCard).where(
                    SqlDetachedCard.workspace_id == current_workspace_id(),
                    SqlDetachedCard.elicitation_id == elicitation_id,
                )
            )
            return _to_detached_card(row) if row is not None else None

    def list_detached_cards_for_session(self, session_id: str) -> list[DetachedCard]:
        """Return detached card records for *session_id*, oldest first."""
        canonical = parse_uuid(session_id)
        if canonical is None:
            return []
        with self._conv_session("list_detached_cards_for_session") as session:
            rows = session.scalars(
                select(SqlDetachedCard)
                .where(
                    SqlDetachedCard.workspace_id == current_workspace_id(),
                    SqlDetachedCard.session_id == canonical,
                )
                .order_by(SqlDetachedCard.created_at, SqlDetachedCard.elicitation_id)
            )
            return [_to_detached_card(row) for row in rows]

    def update_detached_card(
        self,
        elicitation_id: str,
        *,
        expected_state: str | None = None,
        expected_verdict: dict[str, Any] | None = None,
        unexpired: bool = False,
        **fields: Any,
    ) -> bool:
        """Patch one detached card record."""
        superseded_ids = fields.pop("superseded_ids", ())
        values: dict[str, Any] = dict(fields)
        stamp = (values.get("verdict") or {}).get("answer_stamp", 0)
        if expected_verdict is not None and expected_verdict.get("answer_stamp") == stamp:
            # A delivery-state update is part of the same decision revision.
            stamp = 0
        if values.get("verdict") is not None:
            values["verdict"] = json.dumps(values["verdict"])
        if values.get("payload") is not None:
            values["payload"] = json.dumps(values["payload"])
        workspace_id = current_workspace_id()

        def write(session: Session) -> bool:
            target = (
                SqlDetachedCard.workspace_id == workspace_id,
                SqlDetachedCard.elicitation_id == elicitation_id,
            )
            conditions = list(target)
            if expected_state is not None:
                conditions.append(SqlDetachedCard.state == expected_state)
            if expected_verdict is not None:
                conditions.append(SqlDetachedCard.verdict == json.dumps(expected_verdict))
            if stamp:
                source_session = (
                    select(SqlDetachedCard.session_id).where(*target).scalar_subquery()
                )
                rows = list(
                    session.scalars(
                        select(SqlDetachedCard)
                        .where(
                            SqlDetachedCard.workspace_id == workspace_id,
                            SqlDetachedCard.session_id == source_session,
                        )
                        .order_by(SqlDetachedCard.elicitation_id)
                        .with_for_update()
                    )
                )
                current = next((row for row in rows if row.elicitation_id == elicitation_id), None)
                now = time.time()
                if (
                    current is None
                    or (expected_state is not None and current.state != expected_state)
                    or (unexpired and current.expires_at <= now)
                    or (
                        expected_verdict is not None
                        and current.verdict != json.dumps(expected_verdict)
                    )
                ):
                    return False
                matching = [
                    row
                    for row in rows
                    if row.elicitation_id != elicitation_id
                    and row.grant_key is not None
                    and current.grant_key is not None
                    and json.loads(row.grant_key) == json.loads(current.grant_key)
                ]
                if any(
                    (json.loads(row.verdict).get("answer_stamp", 0) if row.verdict else 0) > stamp
                    for row in matching
                ):
                    session.delete(current)
                    return False
                for row in matching:
                    if row.state != "pending" or row.elicitation_id in superseded_ids:
                        session.delete(row)
            else:
                now = time.time()
            if unexpired:
                conditions.append(SqlDetachedCard.expires_at > now)
            return bool(
                cast(
                    CursorResult[Any],
                    session.execute(update(SqlDetachedCard).where(*conditions).values(**values)),
                ).rowcount
            )

        return run_write_transaction(self._conv_session_immediate, "update_detached_card", write)

    def delete_detached_card(
        self,
        elicitation_id: str,
        *,
        expected_verdict: dict[str, Any] | None = None,
        expected_state: str | None = None,
    ) -> bool:
        """Delete one detached card record."""
        workspace_id = current_workspace_id()

        def write(session: Session) -> bool:
            stmt = delete(SqlDetachedCard).where(
                SqlDetachedCard.workspace_id == workspace_id,
                SqlDetachedCard.elicitation_id == elicitation_id,
            )
            if expected_verdict is not None:
                stmt = stmt.where(
                    SqlDetachedCard.verdict == json.dumps(expected_verdict),
                    SqlDetachedCard.expires_at > time.time(),
                )
            if expected_state is not None:
                stmt = stmt.where(SqlDetachedCard.state == expected_state)
            return bool(cast(CursorResult[Any], session.execute(stmt)).rowcount)

        return run_write_transaction(self._conv_session_immediate, "delete_detached_card", write)

    def delete_detached_grants(self, session_id: str, grant_key: list[str]) -> None:
        """Delete the session's answered or settled records carrying *grant_key*."""
        workspace_id = current_workspace_id()

        def write(session: Session) -> None:
            rows = session.scalars(
                select(SqlDetachedCard).where(
                    SqlDetachedCard.workspace_id == workspace_id,
                    SqlDetachedCard.session_id == session_id,
                    SqlDetachedCard.state != "pending",
                    SqlDetachedCard.grant_key.is_not(None),
                )
            )
            # Matched here, not in SQL: a case-insensitive collation must not
            # drop a grant for a command that differs only in case.
            for row in rows:
                if row.grant_key is not None and json.loads(row.grant_key) == grant_key:
                    session.delete(row)

        run_write_transaction(self._conv_session_immediate, "delete_detached_grants", write)

    def compare_and_set_model_resolution(
        self,
        conversation_id: str,
        expected_model: str | None,
        resolved_model: str | None,
        expected_labels: dict[str, str],
        replacements: dict[str, str],
    ) -> bool:
        """Commit a resume selection and its provenance against the same snapshot."""
        from omnigent.member_snapshot import MEMBER_LABEL_PREFIX

        prefix = "omnigent.model_resolution"
        workspace_id = current_workspace_id()

        def write(session: Session) -> bool:
            query = select(SqlConversation).where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.id == conversation_id,
            )
            if self._supports_for_update:
                query = query.with_for_update()
            row = session.scalar(query)
            if row is None:
                return False
            original = row.session_overrides
            overrides: dict[str, Any] = json.loads(original) if original else {}
            if overrides.get("model_override") != expected_model:
                return False
            conditions = (
                SqlConversationLabel.workspace_id == workspace_id,
                SqlConversationLabel.conversation_id == conversation_id,
            )
            current = dict(
                session.execute(
                    select(SqlConversationLabel.key, SqlConversationLabel.value).where(*conditions)
                )
                .tuples()
                .all()
            )
            relevant = {
                key: value
                for key, value in current.items()
                if key.startswith((MEMBER_LABEL_PREFIX, prefix + ".")) or key == prefix
            }
            if relevant != expected_labels:
                return False
            if resolved_model is None:
                overrides.pop("model_override", None)
            else:
                overrides["model_override"] = resolved_model
            encoded = json.dumps(overrides, separators=(",", ":")) if overrides else None
            unchanged = SqlConversation.session_overrides == original
            if self._conv_engine.dialect.name == "mysql":
                unchanged = SqlConversation.session_overrides.cast(LargeBinary) == (
                    original.encode("utf-8") if original is not None else None
                )
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.id == conversation_id,
                        unchanged,
                    )
                    .values(session_overrides=encoded, updated_at=now_epoch())
                ),
            )
            if result.rowcount != 1:
                return False
            stale = {
                key
                for key in relevant
                if (key == prefix or key.startswith(prefix + ".")) and key not in replacements
            }
            if stale:
                session.execute(
                    delete(SqlConversationLabel).where(
                        *conditions, SqlConversationLabel.key.in_(stale)
                    )
                )
            if replacements:
                _upsert_prepared_labels(session, conversation_id, replacements, now_epoch())
            return True

        return run_write_transaction(
            self._conv_session_immediate, "compare_and_set_model_resolution", write
        )

    def clear_model_override_if_matches(
        self,
        conversation_id: str,
        expected_model_override: str,
    ) -> bool:
        """Clear only a matching model selection with an atomic settings compare-and-swap."""
        workspace_id = current_workspace_id()
        with self._conv_session("clear_model_override_if_matches") as session:
            original = session.scalar(
                select(SqlConversation.session_overrides).where(
                    SqlConversation.workspace_id == workspace_id,
                    SqlConversation.id == conversation_id,
                )
            )
            overrides: dict[str, Any] = json.loads(original) if original else {}
            if overrides.get("model_override") != expected_model_override:
                return False
            del overrides["model_override"]
            encoded = json.dumps(overrides, separators=(",", ":")) if overrides else None
            unchanged = SqlConversation.session_overrides == original
            if self._conv_engine.dialect.name == "mysql":
                # MySQL text collations can equate distinct, case-only model selections.
                unchanged = SqlConversation.session_overrides.cast(LargeBinary) == (
                    original.encode("utf-8") if original is not None else None
                )
            # Comparing the whole blob preserves concurrent updates to sibling settings too.
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.id == conversation_id,
                        unchanged,
                    )
                    .values(session_overrides=encoded, updated_at=now_epoch())
                ),
            )
            if result.rowcount != 1:
                return False
            # Atomically drop session-level model-resolution notes tied to the
            # cleared override while preserving member:* notes in the same tx.
            res_prefix = "omnigent.model_resolution"
            res_conditions = (
                SqlConversationLabel.workspace_id == workspace_id,
                SqlConversationLabel.conversation_id == conversation_id,
                SqlConversationLabel.key.startswith(res_prefix, autoescape=True),
            )
            current_res = dict(
                session.execute(
                    select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                        *res_conditions
                    )
                )
                .tuples()
                .all()
            )
            if current_res:
                try:
                    raw_res = json.loads(current_res.get(res_prefix, "null"))
                    if isinstance(raw_res, dict) and "chunks" in raw_res:
                        chunk_count = raw_res["chunks"]
                        if type(chunk_count) is int and 1 <= chunk_count <= len(current_res):
                            raw_res = json.loads(
                                "".join(
                                    current_res[f"{res_prefix}.{idx}"]
                                    for idx in range(chunk_count)
                                )
                            )
                        else:
                            raw_res = None
                except (ValueError, KeyError, TypeError):
                    raw_res = None
                existing_notes = (
                    [note for note in raw_res if isinstance(note, dict)]
                    if isinstance(raw_res, list)
                    else []
                )
                remaining_notes = [
                    note
                    for note in existing_notes
                    if isinstance(note.get("setting"), str)
                    and note["setting"].startswith("member:")
                ]
                if not existing_notes or len(remaining_notes) != len(existing_notes):
                    replacement: dict[str, str] = {}
                    if remaining_notes:
                        encoded_notes = json.dumps(
                            remaining_notes, ensure_ascii=False, separators=(",", ":")
                        )
                        if len(encoded_notes) <= LABEL_VALUE_MAX_LEN:
                            replacement = {res_prefix: encoded_notes}
                        else:
                            chunks = [
                                encoded_notes[idx : idx + LABEL_VALUE_MAX_LEN]
                                for idx in range(0, len(encoded_notes), LABEL_VALUE_MAX_LEN)
                            ]
                            replacement = {
                                res_prefix: json.dumps({"chunks": len(chunks)}),
                                **{
                                    f"{res_prefix}.{idx}": chunk
                                    for idx, chunk in enumerate(chunks)
                                },
                            }
                    stale_keys = {
                        key
                        for key in current_res
                        if (key == res_prefix or key.startswith(f"{res_prefix}."))
                        and key not in replacement
                    }
                    if stale_keys:
                        session.execute(
                            delete(SqlConversationLabel).where(
                                *res_conditions,
                                SqlConversationLabel.key.in_(stale_keys),
                            )
                        )
                    if replacement:
                        _upsert_prepared_labels(session, conversation_id, replacement, now_epoch())
            return True

    def rename_conversation_if_title_matches(
        self,
        conversation_id: str,
        expected_title: str,
        title: str,
    ) -> Conversation | None:
        """Rename a conversation with an atomic title compare-and-swap."""
        updated_at = now_epoch()

        def write(session: Session) -> bool:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                        SqlConversation.title == expected_title,
                    )
                    .values(
                        title=title,
                        updated_at=updated_at,
                    )
                ),
            )
            return result.rowcount == 1

        if not run_write_transaction(
            self._conv_session_immediate,
            "rename_conversation_if_title_matches",
            write,
        ):
            return None
        # Bulk UPDATE leaves no in-session ORM row to reuse; re-read.
        return self.get_conversation(conversation_id)

    def set_task_summary(self, conversation_id: str, task_summary: str) -> Conversation | None:
        """Set a human-readable task summary on a sub-agent conversation."""

        def write(session: Session) -> bool:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                    )
                    .values(task_summary=task_summary)
                ),
            )
            return result.rowcount == 1

        if not run_write_transaction(self._session_immediate, "set_task_summary", write):
            return None
        return self.get_conversation(conversation_id)

    @_host_binding_admission
    def set_runner_id(
        self,
        conversation_id: str,
        runner_id: str,
        *,
        admission_host_id: str | None = None,
        admission_workspace: str | None = None,
    ) -> bool:
        """
        Pin a conversation to a runner via atomic
        ``UPDATE ... WHERE runner_id IS NULL``.

        See :meth:`ConversationStore.set_runner_id` for the
        contract. Implementation: a single ``UPDATE`` statement
        whose ``WHERE`` clause matches both the conversation id
        and ``runner_id IS NULL``. Concurrent first-dispatches
        racing to pin the same conversation are serialized by
        the database — exactly one wins, the other's UPDATE
        affects zero rows and returns ``False``. The caller can
        then re-read the row to discover the winning runner.

        :param conversation_id: Conversation to pin.
        :param runner_id: Runner UUID to pin to.
        :returns: ``True`` if this call won the race and
            transitioned the row from NULL → ``runner_id``;
            ``False`` if the row was already pinned or doesn't
            exist.
        """
        # The decorator consumed the proposed binding before this write.
        del admission_host_id, admission_workspace
        from sqlalchemy import update

        def write(session: Session) -> bool:
            stmt = (
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .where(SqlConversationMetadata.runner_id.is_(None))
                # A flag written while unbound is not the new runner's to report.
                .values(
                    runner_id=runner_id,
                    background_work_running=None,
                    background_work_reported_at=None,
                )
            )
            result = cast(_RowCountResult, session.execute(stmt))
            return result.rowcount == 1

        return run_write_transaction(self._session_immediate, "set_runner_id", write)

    def touch_runner_liveness(self, runner_ids: list[str], now: int) -> None:
        """
        Stamp ``runner_last_seen`` for sessions bound to live runners.

        One bulk ``UPDATE`` on ``omnigent_conversation_metadata``, so
        ``conversations.updated_at`` (sidebar ordering) is untouched by
        construction. See the abstract method.

        :param runner_ids: Runner ids with a live tunnel. Empty = no-op.
        :param now: Epoch seconds to stamp.
        """
        if not runner_ids:
            return
        from sqlalchemy import update

        def write(session: Session) -> None:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.runner_id.in_(runner_ids),
                )
                .values(runner_last_seen=now)
            )

        run_write_transaction(self._session_immediate, "touch_runner_liveness", write)

    def clear_runner_liveness(self, runner_id: str, not_after: int | None = None) -> None:
        """
        Clear ``runner_last_seen`` for sessions bound to a runner.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param runner_id: The disconnected runner's id.
        :param not_after: When given, skip a row whose stamp is newer —
            another replica already re-stamped it after the runner
            reconnected there.
        """
        from sqlalchemy import update

        def write(session: Session) -> None:
            stmt = update(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.runner_id == runner_id,
            )
            if not_after is not None:
                stmt = stmt.where(
                    or_(
                        SqlConversationMetadata.runner_last_seen.is_(None),
                        SqlConversationMetadata.runner_last_seen <= not_after,
                    )
                )
            session.execute(stmt.values(runner_last_seen=None))

        run_write_transaction(self._session_immediate, "clear_runner_liveness", write)

    def set_session_live_status(self, conversation_id: str, status: str) -> None:
        """
        Persist the relay-observed turn status for one session.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param conversation_id: Session/conversation identifier.
        :param status: One of ``enum_codecs.SESSION_LIVE_STATUS``.
        """
        from sqlalchemy import update

        encoded_status = encode_session_live_status(status)

        def write(session: Session) -> None:
            from omnigent.server.session_choice import SLOT_LABEL

            session.execute(
                delete(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key == SLOT_LABEL,
                    or_(
                        SqlConversationLabel.value.startswith("admitted@"),
                        SqlConversationLabel.value.startswith("releasing@"),
                    ),
                )
            )
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(live_status=encoded_status)
            )

        run_write_transaction(self._session_immediate, "set_session_live_status", write)

    def settle_intentionally_stopped_session(self, conversation_id: str, runner_id: str) -> bool:
        """Settle stop intent without overwriting a replacement runner or failure."""

        def write(session: Session) -> bool:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                        SqlConversationMetadata.runner_id == runner_id,
                        or_(
                            SqlConversationMetadata.live_status.is_(None),
                            SqlConversationMetadata.live_status.in_(
                                [
                                    encode_session_live_status("idle"),
                                    encode_session_live_status("running"),
                                    encode_session_live_status("waiting"),
                                ]
                            ),
                        ),
                    )
                    .values(live_status=encode_session_live_status("idle"))
                ),
            )
            return result.rowcount == 1

        changed = run_write_transaction(
            self._session_immediate, "settle_intentionally_stopped_session", write
        )
        if changed:
            from omnigent.server.session_live_state import note_liveness_edge

            note_liveness_edge(conversation_id)
        return changed

    def settle_orphaned_live_status(self, conversation_id: str, stale_before: int) -> bool:
        """Settle a stale running row with one conditional update."""

        def write(session: Session) -> bool:
            result = cast(
                _RowCountResult,
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                        SqlConversationMetadata.runner_id.is_not(None),
                        SqlConversationMetadata.live_status.in_(
                            [
                                encode_session_live_status("running"),
                                encode_session_live_status("waiting"),
                            ]
                        ),
                        or_(
                            SqlConversationMetadata.runner_last_seen.is_(None),
                            SqlConversationMetadata.runner_last_seen < stale_before,
                        ),
                    )
                    .values(live_status=encode_session_live_status("idle"))
                ),
            )
            return result.rowcount == 1

        return run_write_transaction(self._session_immediate, "settle_orphaned_live_status", write)

    def get_native_subagent_reconcile_fingerprint(
        self,
        conversation_id: str,
        label_keys: tuple[str, ...],
    ) -> NativeSubagentReconcileFingerprint | None:
        """Return the state a native sub-agent terminal probe must freeze."""
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return None
        latest = self.list_items(conversation_id, limit=1, order="desc")
        with self._conv_session("native_subagent_reconcile_label_fingerprint") as session:
            rows = session.execute(
                select(
                    SqlConversationLabel.key,
                    SqlConversationLabel.value,
                    SqlConversationLabel.updated_at,
                ).where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.conversation_id == conversation_id,
                    SqlConversationLabel.key.in_(label_keys),
                )
            ).all()
        present = {key: (value, updated_at) for key, value, updated_at in rows}
        return NativeSubagentReconcileFingerprint(
            conversation_id=conversation_id,
            parent_conversation_id=conv.parent_conversation_id,
            runner_id=conv.runner_id,
            host_id=conv.host_id,
            external_session_id=conv.external_session_id,
            live_status=conv.live_status,
            latest_item_id=latest.data[0].id if latest.data else None,
            label_states=tuple(
                (key, present[key][0], present[key][1]) if key in present else (key, None, None)
                for key in label_keys
            ),
        )

    def reconcile_native_subagent_status(
        self,
        expected: NativeSubagentReconcileFingerprint,
        *,
        expected_parent: NativeSubagentReconcileFingerprint | None = None,
        live_status: str | None,
        label_updates: dict[str, str],
    ) -> NativeSubagentReconcileWriteResult:
        """Conditionally persist a native child terminal state in one transaction."""
        # Conversation hierarchy/items/labels may be configured on a separate
        # Agent Platform database. There is no distributed transaction across
        # those engines, so refuse the repair instead of exposing a TOCTOU gap.
        if self._engine is not self._conv_engine:
            return "unsupported"

        workspace_id = current_workspace_id()
        with self._conv_session_immediate("reconcile_native_subagent_status") as session:

            def _read_locked(
                frozen: NativeSubagentReconcileFingerprint,
            ) -> tuple[SqlConversationMetadata, dict[str, tuple[str, int]]] | None:
                # append() takes this same lock, so the latest-item check and
                # repair are linearizable. Parent is read first for a stable
                # parent-then-child lock order.
                self._lock_conversation(session, frozen.conversation_id)
                row = session.get(SqlConversation, (workspace_id, frozen.conversation_id))
                if row is None or row.parent_conversation_id != frozen.parent_conversation_id:
                    return None
                meta_query = select(SqlConversationMetadata).where(
                    SqlConversationMetadata.workspace_id == workspace_id,
                    SqlConversationMetadata.id == frozen.conversation_id,
                )
                if self._meta_supports_for_update:
                    meta_query = meta_query.with_for_update()
                frozen_meta = session.scalars(meta_query).first()
                live_status = (
                    decode_session_live_status(frozen_meta.live_status)
                    if frozen_meta is not None and frozen_meta.live_status is not None
                    else None
                )
                if (
                    frozen_meta is None
                    or live_status != frozen.live_status
                    or frozen_meta.runner_id != frozen.runner_id
                    or frozen_meta.host_id != frozen.host_id
                    or frozen_meta.external_session_id != frozen.external_session_id
                ):
                    return None
                latest_item_id = session.execute(
                    select(SqlConversationItem.id)
                    .where(
                        SqlConversationItem.workspace_id == workspace_id,
                        SqlConversationItem.conversation_id == frozen.conversation_id,
                    )
                    .order_by(SqlConversationItem.position.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if latest_item_id != frozen.latest_item_id:
                    return None
                label_keys = tuple(key for key, _value, _stamp in frozen.label_states)
                label_query = select(SqlConversationLabel).where(
                    SqlConversationLabel.workspace_id == workspace_id,
                    SqlConversationLabel.conversation_id == frozen.conversation_id,
                    SqlConversationLabel.key.in_(label_keys),
                )
                if self._supports_for_update:
                    label_query = label_query.with_for_update()
                labels = {
                    row.key: (row.value, row.updated_at)
                    for row in session.scalars(label_query).all()
                }
                label_states = tuple(
                    (key, labels[key][0], labels[key][1]) if key in labels else (key, None, None)
                    for key in label_keys
                )
                return (frozen_meta, labels) if label_states == frozen.label_states else None

            parent_state = _read_locked(expected_parent) if expected_parent is not None else None
            if expected_parent is not None and parent_state is None:
                return "stale"
            current_state = _read_locked(expected)
            if current_state is None:
                return "stale"
            meta, current_labels = current_state
            if parent_state is not None and meta.runner_id != parent_state[0].runner_id:
                return "stale"

            stamp = now_epoch()

            def _reserve_missing_labels(
                conversation_id: str,
                updates: dict[str, str],
            ) -> NativeSubagentReconcileWriteResult:
                if not updates:
                    return "corrected"
                dialect = session.bind.dialect.name if session.bind is not None else ""
                if dialect not in ("sqlite", "postgresql"):
                    return "unsupported"
                rows = [
                    {
                        "conversation_id": conversation_id,
                        "key": key,
                        "value": value[:LABEL_VALUE_MAX_LEN],
                        "updated_at": stamp,
                    }
                    for key, value in updates.items()
                ]
                if dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert as guarded_insert
                else:
                    from sqlalchemy.dialects.postgresql import insert as guarded_insert

                insert_result = session.execute(
                    guarded_insert(SqlConversationLabel)
                    .values(rows)
                    .on_conflict_do_nothing(
                        index_elements=["workspace_id", "conversation_id", "key"]
                    )
                )
                # Existing label rows are protected by SELECT FOR UPDATE.
                # Missing rows need an insert-if-absent reservation: if a
                # concurrent status writer won any key, abort the entire CAS
                # rather than overwriting that newer edge via UPSERT below.
                if getattr(insert_result, "rowcount", -1) != len(rows):
                    session.rollback()
                    return "stale"
                return "corrected"

            parent_reservations: dict[str, str] = {}
            if expected_parent is not None and parent_state is not None:
                parent_reservations = {
                    key: "" for key, value, _stamp in expected_parent.label_states if value is None
                }
                reserve_result = _reserve_missing_labels(
                    expected_parent.conversation_id,
                    parent_reservations,
                )
                if reserve_result != "corrected":
                    return reserve_result

            missing_updates = {
                key: value for key, value in label_updates.items() if key not in current_labels
            }
            reserve_result = _reserve_missing_labels(expected.conversation_id, missing_updates)
            if reserve_result != "corrected":
                return reserve_result

            if live_status is not None:
                meta.live_status = encode_session_live_status(live_status)
            if label_updates:
                _upsert_labels(
                    session,
                    expected.conversation_id,
                    label_updates,
                    stamp,
                )
            if parent_reservations:
                # The short-lived rows make absent-label inserts conflict on
                # PostgreSQL, then disappear in the same commit so legacy
                # fallback semantics remain exactly "missing".
                assert expected_parent is not None
                session.execute(
                    delete(SqlConversationLabel).where(
                        SqlConversationLabel.workspace_id == workspace_id,
                        SqlConversationLabel.conversation_id == expected_parent.conversation_id,
                        SqlConversationLabel.key.in_(parent_reservations),
                    )
                )
            return "corrected"

    def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
        """
        Persist the outstanding elicitation count for one session.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param conversation_id: Session/conversation identifier.
        :param count: Outstanding elicitations, ``>= 0``.
        """
        from sqlalchemy import update

        def write(session: Session) -> None:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(pending_elicitation_count=count)
            )

        run_write_transaction(self._session_immediate, "set_pending_elicitation_count", write)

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

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param conversation_id: Session/conversation identifier.
        :param running: ``True`` while a background shell outlives the turn.
        :param runner_id: When set, write only while the session is bound to it.
        :param unseen_since: When set, write only while the runner was last seen
            before this epoch second, or never.
        :param reported_at: When set, write only if no newer report is stored.
        """
        from sqlalchemy import or_, update

        conditions = [
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.id == conversation_id,
        ]
        if runner_id is not None:
            conditions.append(SqlConversationMetadata.runner_id == runner_id)
        if unseen_since is not None:
            conditions.append(
                or_(
                    SqlConversationMetadata.runner_last_seen.is_(None),
                    SqlConversationMetadata.runner_last_seen < unseen_since,
                )
            )

        values: dict[str, object] = {"background_work_running": running}
        if reported_at is not None:
            conditions.append(
                or_(
                    SqlConversationMetadata.background_work_reported_at.is_(None),
                    SqlConversationMetadata.background_work_reported_at < reported_at,
                )
            )
            values["background_work_reported_at"] = reported_at

        def write(session: Session) -> None:
            session.execute(update(SqlConversationMetadata).where(*conditions).values(**values))

        run_write_transaction(self._session_immediate, "set_background_work_running", write)

    def set_blocked_on(self, conversation_id: str, blocked_on: str | None) -> None:
        """
        Persist why a running session's agent is parked on a terminal prompt.

        Lives on ``omnigent_conversation_metadata``, so ``conversations.updated_at``
        (sidebar ordering) is untouched by construction. See the abstract method.

        :param conversation_id: Session/conversation identifier.
        :param blocked_on: The reason, at most 128 characters, or ``None``.
        """
        from sqlalchemy import update

        def write(session: Session) -> None:
            session.execute(
                update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
                .values(blocked_on=blocked_on)
            )

        run_write_transaction(self._session_immediate, "set_blocked_on", write)

    @_host_binding_admission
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
        Atomically overwrite ``conversations.runner_id``.

        Public ``PATCH /v1/sessions/{id}`` callers validate
        session-scoped agent ownership in the route before calling
        this method. Internal sub-agent code may also use this to
        rebind child conversations to their parent's current runner.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param runner_id: New runner id, e.g. ``"runner_abc123"``.
        :param expected_runner: Require its runner (``None`` included) to still be
            the current one, whatever the host is now, checked under the row lock.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        :raises ValueError: If *expected_binding* or *expected_runner* no longer matches.
        """

        def write(session: Session) -> SqlConversationMetadata:
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=expected_binding is not None or expected_runner is not None,
            )
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if expected_binding is not None and (
                meta.runner_id != expected_binding.runner_id
                or meta.host_id != expected_binding.host_id
            ):
                raise ValueError("The session binding changed; retry the request")
            if expected_runner is not None and meta.runner_id != expected_runner.runner_id:
                raise ValueError("The session binding changed; retry the request")
            if expected_runner_id is None:
                _bind_runner(meta, runner_id)
            else:
                # The old runner's background work is not the new runner's to report.
                reset = (
                    {"background_work_running": None, "background_work_reported_at": None}
                    if runner_id != expected_runner_id
                    else {}
                )
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id == conversation_id,
                        SqlConversationMetadata.runner_id == expected_runner_id,
                    )
                    .values(runner_id=runner_id, **reset)
                )
                session.refresh(meta)
            return meta

        meta = run_write_transaction(self._session_immediate, "replace_runner_id", write)
        with self._conv_session("replace_runner_id") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

    def clear_runner_id(
        self,
        conversation_id: str,
        *,
        expected_binding: Conversation | None = None,
        expected_runner: Conversation | None = None,
    ) -> Conversation:
        """
        Null out ``conversations.runner_id``. Atomic last-write-wins.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param expected_binding: Require its runner and host to still be current.
        :param expected_runner: Require its runner (``None`` included) to still be
            the current one, whatever the host is now.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        """

        def write(session: Session) -> SqlConversationMetadata:
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=expected_binding is not None or expected_runner is not None,
            )
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if expected_binding is not None and (
                meta.runner_id != expected_binding.runner_id
                or meta.host_id != expected_binding.host_id
            ):
                raise ValueError("The session binding changed; retry the request")
            if expected_runner is not None and meta.runner_id != expected_runner.runner_id:
                raise ValueError("The session binding changed; retry the request")
            _bind_runner(meta, None)
            return meta

        meta = run_write_transaction(self._session_immediate, "clear_runner_id", write)
        with self._conv_session("clear_runner_id") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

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
        NULL ``host_id``/``workspace``/``worktree``/``git_branch``/``runner_id``
        together.

        Single-transaction full unbind — see
        :meth:`ConversationStore.clear_host_binding`. ``host_id`` and
        ``workspace`` are cleared together so the row never violates
        ``ck_conversations_workspace_required_for_host`` mid-update.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param expected_host_id: When supplied, clear only if the current host
            still matches this identity; otherwise leave every binding field unchanged.
        :param expected_runner_id: When supplied, clear only if the current
            runner is still this one; otherwise leave every binding field unchanged.
        :param keep_runner: Leave ``runner_id`` in place and clear only the host fields.
        :returns: The current :class:`Conversation` after the conditional clear.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        """

        if expected_host_id is not None:
            expected_host_id = uuid_to_bytes(expected_host_id).hex()

        def write(session: Session) -> SqlConversationMetadata:
            host = (
                session.get(
                    SqlHost, (current_workspace_id(), expected_host_id), with_for_update=True
                )
                if expected_host_id
                else None
            )

            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if expected_host_id is not None and meta.host_id != expected_host_id:
                return meta
            if expected_runner_id is not None and meta.runner_id != expected_runner_id:
                return meta
            if expected_sandbox_id is not None and (
                host is None or host.sandbox_id != expected_sandbox_id
            ):
                return meta
            if not clear_profile and meta.host_id is not None:
                with self._profile_label_session(session, read_only=True) as labels:
                    profiled = has_profile_reference(
                        _fetch_labels(labels, conversation_id, keys=PROFILE_LABEL_KEYS)
                    )
                host = session.get(SqlHost, (current_workspace_id(), meta.host_id))
                if profiled and host is not None and host.deleted_at is None:
                    return meta
            meta.host_id = None
            meta.workspace = None
            meta.worktree = None
            meta.git_branch = None
            if not keep_runner:
                _bind_runner(meta, None)
            if self._conv_engine is self._engine:
                session.flush()
                self.search_index.sync_metadata_in_tx(
                    session, current_workspace_id(), conversation_id
                )
            return meta

        meta = run_write_transaction(self._session_immediate, "clear_host_binding", write)
        with self._conv_session("clear_host_binding") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

    def list_runner_session_statuses(
        self, runner_id: str, *, after: str | None = None, limit: int = 200
    ) -> list[tuple[str, str | None]]:
        """Page teardown candidates through the workspace/runner/session-ID index."""
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        statement = select(SqlConversationMetadata.id, SqlConversationMetadata.live_status).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.runner_id == runner_id,
        )
        if after is not None:
            statement = statement.where(SqlConversationMetadata.id > after)
        statement = statement.order_by(SqlConversationMetadata.id).limit(limit)
        with self._session("list_runner_session_statuses") as session:
            rows = session.execute(statement).all()
        statuses: list[tuple[str, str | None]] = []
        for session_id, status in rows:
            try:
                decoded = decode_session_live_status(status) if status is not None else None
            except ValueError:
                # A newer replica's status must not discard the rest of this page.
                _logger.debug(
                    "Unknown live status %r for session %s during runner teardown",
                    status,
                    session_id,
                )
                decoded = None
            statuses.append((session_id, decoded))
        return statuses

    def get_runner_host_ids(self, runner_id: str) -> list[str]:
        """Resolve legacy runner-only clients through the existing runner index."""
        # One statement keeps a consistent snapshot during concurrent runner rotation.
        # Discovery has its own safety budget; mutation source lookups stay smaller.
        with self._session("resolve_runner_host") as session:
            rows = (
                session.execute(
                    select(SqlConversationMetadata.host_id)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.runner_id == runner_id,
                    )
                    .order_by(SqlConversationMetadata.id)
                    .limit(_RUNNER_HOST_LOOKUP_LIMIT + 1)
                )
                .scalars()
                .all()
            )
        host_ids = sorted({host_id for host_id in rows if host_id is not None})
        if len(host_ids) > 1:
            return host_ids[:2]
        if len(rows) > _RUNNER_HOST_LOOKUP_LIMIT:
            raise ValueError("Runner host lookup exceeds the safety limit; launch a new runner")
        return host_ids

    def touch_profile_runner_liveness(self, runner_id: str, now: int) -> None:
        def write(session: Session) -> None:
            ids = list(
                session.scalars(
                    select(SqlConversationMetadata.id)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.runner_id == runner_id,
                    )
                    .order_by(SqlConversationMetadata.id)
                    .limit(_RUNNER_HOST_LOOKUP_LIMIT + 1)
                    .with_for_update()
                )
            )
            if len(ids) > _RUNNER_HOST_LOOKUP_LIMIT:
                raise ValueError(
                    "Runner host lookup exceeds the safety limit; launch a new runner"
                )
            if ids:
                # Row locks retain each runner binding until its liveness stamp commits.
                session.execute(
                    update(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.id.in_(ids),
                    )
                    .values(runner_last_seen=now)
                )

        run_write_transaction(self._session_immediate, "admit_profile_runner", write)

    @staticmethod
    def _runner_binding_candidates(session: Session, runner_id: str | None) -> list[Any]:
        # Apply residual host/source checks in Python after this indexed, bounded read.
        statement = select(
            SqlConversationMetadata.id,
            SqlConversationMetadata.host_id,
            SqlConversationMetadata.workspace,
            SqlConversationMetadata.git_branch,
            SqlConversationMetadata.worktree,
        ).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.runner_id == runner_id,
        )
        return list(
            session.execute(
                statement.order_by(SqlConversationMetadata.id).limit(_RUNNER_BINDING_LIMIT + 1)
            )
        )

    @contextmanager
    def _profile_label_session(
        self, metadata_session: Session, *, read_only: bool = False, operation: str | None = None
    ) -> Iterator[Session]:
        if self._conv_engine is self._engine:
            yield metadata_session
        else:
            session_maker = self._conv_session if read_only else self._conv_session_immediate
            operation = operation or (
                "check_profile_host_affinity" if read_only else "accept_sandbox_profile"
            )
            with session_maker(operation) as session:
                yield session

    @staticmethod
    def _accept_profile_labels(
        session: Session, conversation_id: str, snapshot: dict[str, Any]
    ) -> None:
        row = session.get(
            SqlConversation, (current_workspace_id(), conversation_id), with_for_update=True
        )
        if row is None:
            raise ConversationNotFoundError(f"conversation {conversation_id!r} does not exist")
        saved = profile_from_labels(
            _fetch_labels(session, conversation_id, keys=PROFILE_LABEL_KEYS)
        )
        if saved is not None:
            if not same_profile_identity(saved, snapshot):
                raise ValueError("A session's sandbox profile cannot be changed")
            return
        _upsert_prepared_labels(session, conversation_id, profile_labels(snapshot), now_epoch())

    def accept_sandbox_profile(self, conversation_id: str, snapshot: dict[str, Any]) -> None:
        run_write_transaction(
            self._conv_session_immediate,
            "accept_sandbox_profile",
            lambda session: self._accept_profile_labels(session, conversation_id, snapshot),
        )

    @staticmethod
    def _can_bind_profile_host(session: Session, previous_host: str | None, host_id: str) -> bool:
        if previous_host in (None, host_id):
            return True
        previous = session.get(SqlHost, (current_workspace_id(), previous_host))
        return previous is None or previous.deleted_at is not None

    def can_bind_profile_host(self, conversation_id: str, host_id: str) -> bool:
        host_id = uuid_to_bytes(host_id).hex()
        with self._session("check_profile_host_affinity") as session:
            meta = session.get(SqlConversationMetadata, (current_workspace_id(), conversation_id))
            return meta is not None and self._can_bind_profile_host(session, meta.host_id, host_id)

    @_host_binding_admission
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
        """Validate the source before accepting labels and transferring its binding."""
        host_id = uuid_to_bytes(host_id).hex()

        def write(session: Session) -> None:
            host = session.get(SqlHost, (current_workspace_id(), host_id), with_for_update=True)
            if host is None or host.deleted_at is not None:
                raise ValueError("The runner's host is no longer available")
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(f"conversation {conversation_id!r} does not exist")
            if meta.runner_id != expected_runner_id or meta.host_id not in (None, host_id):
                raise ValueError("The session binding changed; retry the request")
            candidates = self._runner_binding_candidates(session, runner_id or expected_runner_id)
            source = next(
                (
                    row
                    for row in candidates
                    if row.host_id == host_id and row.id != conversation_id
                ),
                None,
            )
            if source is None:
                raise ValueError(
                    "Bind the replacement session before detaching the managed runner"
                )
            source_path = source.worktree or source.workspace
            if source_path and self._worktree_admission_fenced(host_id, source_path):
                raise OmnigentError("Worktree was removed", code=ErrorCode.CONFLICT)
            if profile_snapshot is not None:
                with self._profile_label_session(session) as labels:
                    self._accept_profile_labels(labels, conversation_id, profile_snapshot)
            if runner_id is not None and not keep_hostless:
                meta.host_id, meta.workspace, meta.git_branch = (
                    source.host_id,
                    source.workspace,
                    source.git_branch,
                )
                meta.worktree = source.worktree
            _bind_runner(meta, runner_id)

        run_write_transaction(self._session_immediate, "rotate_profiled_runner", write)

    @staticmethod
    def _profile_host_binding(
        meta: SqlConversationMetadata, snapshot: dict[str, Any] | None
    ) -> ProfileHostBinding:
        return ProfileHostBinding(
            meta.id,
            meta.host_id,
            meta.workspace,
            meta.git_branch,
            meta.runner_id,
            encode_snapshot(snapshot) if snapshot else None,
            meta.host_id if snapshot else None,
            meta.worktree,
        )

    def get_profile_host_binding(self, conversation_id: str) -> ProfileHostBinding:
        with self._conv_session("read_session_profile") as labels:
            snapshot = profile_from_labels(
                _fetch_labels(labels, conversation_id, keys=PROFILE_LABEL_KEYS)
            )
        with self._session("read_profile_host_binding") as session:
            meta = session.get(SqlConversationMetadata, (current_workspace_id(), conversation_id))
            if meta is None:
                raise ConversationNotFoundError(f"conversation {conversation_id!r} does not exist")
            return self._profile_host_binding(meta, snapshot)

    def get_profile_labels(self, conversation_ids: list[str]) -> dict[str, dict[str, str]]:
        with self._conv_session("read_host_session_profiles") as labels:
            return _fetch_labels_bulk(labels, conversation_ids, keys=PROFILE_LABEL_KEYS)

    @_host_binding_admission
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
        host_id = uuid_to_bytes(host_id).hex()

        def write(session: Session) -> ProfileHostBinding:
            lock_host_for_binding(session, host_id)
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(f"conversation {conversation_id!r} does not exist")
            if not self._can_bind_profile_host(session, meta.host_id, host_id):
                raise ValueError("The session binding changed; retry the request")
            if expected_runner_id is not None and (
                meta.runner_id != expected_runner_id
                or (meta.host_id is not None and meta.host_id != host_id)
            ):
                # A deleted or unregistered host passes the profile-affinity check above,
                # but a launch holding the claim never replaces another host's binding.
                raise ValueError("The session binding changed; retry the request")
            if runner_id is not None and meta.runner_id is not None:
                if (
                    not replace_stale_runner
                    or expected_binding is None
                    or meta.host_id != host_id
                    or meta.runner_id != expected_binding.runner_id
                ):
                    raise ValueError("The session binding changed; retry the request")
                if runner_seen_is_fresh(meta.runner_last_seen):
                    raise ValueError(
                        "The previous runner is still connected; retry after disconnect"
                    )
            with self._profile_label_session(session) as labels:
                saved = profile_from_labels(
                    _fetch_labels(labels, conversation_id, keys=PROFILE_LABEL_KEYS)
                )
                previous = self._profile_host_binding(meta, saved)
                if expected_binding is not None and previous != expected_binding:
                    raise ValueError("The session binding changed; retry the request")
                self._accept_profile_labels(labels, conversation_id, snapshot)
            if git_branch is not None or meta.host_id != host_id or meta.workspace != workspace:
                meta.git_branch = git_branch
            if worktree is not None or meta.host_id != host_id or meta.workspace != workspace:
                meta.worktree = worktree
            meta.host_id, meta.workspace = host_id, workspace
            if runner_id is not None:
                _bind_runner(meta, runner_id)
                meta.runner_last_seen = None
            if self._conv_engine is self._engine:
                session.flush()
                self.search_index.sync_metadata_in_tx(
                    session, current_workspace_id(), conversation_id
                )
            return previous

        return run_write_transaction(self._session_immediate, "bind_profiled_host", write)

    @_host_binding_admission
    def rollback_profiled_host(
        self, previous: ProfileHostBinding, *, expected_host_id: str, expected_runner_id: str
    ) -> bool:
        expected_host_id = uuid_to_bytes(expected_host_id).hex()

        def write(session: Session) -> bool:
            previous_host = (
                session.get(
                    SqlHost, (current_workspace_id(), previous.host_id), with_for_update=True
                )
                if previous.host_id is not None
                else None
            )
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), previous.session_id),
                with_for_update=True,
            )
            if meta is None:
                return False
            if meta.host_id != expected_host_id or meta.runner_id != expected_runner_id:
                return (
                    meta.host_id,
                    meta.workspace,
                    meta.git_branch,
                    meta.runner_id,
                    meta.worktree,
                ) == (
                    previous.host_id,
                    previous.workspace,
                    previous.git_branch,
                    previous.runner_id,
                    previous.worktree,
                )
            if previous.host_id is not None and (
                previous_host is None or previous_host.deleted_at is not None
            ):
                # A removed source host cannot be restored; leave the session
                # unbound so a failed transfer can be retried.
                meta.host_id = meta.workspace = meta.git_branch = meta.worktree = None
                _bind_runner(meta, None)
            else:
                meta.host_id, meta.workspace, meta.git_branch, meta.worktree = (
                    previous.host_id,
                    previous.workspace,
                    previous.git_branch,
                    previous.worktree,
                )
                _bind_runner(meta, previous.runner_id)
            # Split databases retain the accepted reference if metadata rolls back;
            # deleting it first could leave a live binding without its profile.
            if previous.profile_snapshot is None and self._conv_engine is self._engine:
                with self._profile_label_session(session) as labels:
                    labels.execute(
                        delete(SqlConversationLabel).where(
                            SqlConversationLabel.workspace_id == current_workspace_id(),
                            SqlConversationLabel.conversation_id == previous.session_id,
                            SqlConversationLabel.key.in_(PROFILE_LABEL_KEYS),
                        )
                    )
            return True

        return run_write_transaction(self._session_immediate, "rollback_profiled_host", write)

    @_host_binding_admission
    def rollback_runner_reassignment(
        self,
        previous: Conversation,
        *,
        expected_runner_id: str,
        expected_host_id: str | None,
    ) -> bool:
        """Undo a failed rotation without erasing a newer binding or the last host link."""

        def write(session: Session) -> bool:
            hosts = {
                host_id: session.get(
                    SqlHost, (current_workspace_id(), host_id), with_for_update=True
                )
                for host_id in sorted(
                    {value for value in (previous.host_id, expected_host_id) if value}
                )
            }
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), previous.id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(f"conversation {previous.id!r} does not exist")
            if meta.runner_id != expected_runner_id or meta.host_id != expected_host_id:
                return False
            if meta.host_id is not None:
                candidates = self._runner_binding_candidates(session, expected_runner_id)
                if not any(
                    row.host_id == expected_host_id and row.id != previous.id for row in candidates
                ):
                    return False
            if previous.runner_id is not None:
                previous_host = hosts.get(previous.host_id) if previous.host_id else None
                if previous_host is not None and previous_host.deleted_at is not None:
                    return False
                meta.host_id = previous.host_id
                meta.workspace = previous.workspace
                meta.git_branch = previous.git_branch
                meta.worktree = previous.worktree
            _bind_runner(meta, previous.runner_id)
            return True

        return run_write_transaction(self._session_immediate, "rollback_profiled_runner", write)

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

        :param runner_id: Runner identifier, e.g.
            ``"runner_token_a1b2c3d4..."``.
        :param limit: The maximum number of conversations to return, taking the first
            ones by id, in id order, e.g. ``51``. ``None`` returns all of them.
        :param after: Exclusive session-id cursor for bounded recovery scans.
        :param label_keys: Exact label keys to hydrate; ``None`` loads all labels.
        :returns: List of :class:`Conversation` entities.
        """
        query = select(SqlConversationMetadata).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.runner_id == runner_id,
        )
        if after is not None:
            query = query.where(SqlConversationMetadata.id > after)
        if limit is not None:
            query = query.order_by(SqlConversationMetadata.id).limit(limit)
        with self._session("list_conversations_by_runner_id") as session:
            meta_rows = session.execute(query).scalars().all()
        if not meta_rows:
            return []
        conv_ids = [m.id for m in meta_rows]
        meta_by_id = {m.id: m for m in meta_rows}
        with self._conv_session("list_conversations_by_runner_id") as ap_sess:
            ap_rows = (
                ap_sess.execute(
                    select(SqlConversation).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id.in_(conv_ids),
                    )
                )
                .scalars()
                .all()
            )
            # Hydrate labels (one batched query, no N+1): the runner
            # session-init envelope is built from ``conversation.labels``, and
            # the reconnect path (``_on_runner_connect``) sources its
            # conversations here. Without this the envelope ships empty labels,
            # so fork directives (carry-history / source transcript) never reach
            # the runner and a forked native session launches without history.
            labels_by_conv = _fetch_labels_bulk(ap_sess, conv_ids, keys=label_keys)
        if limit is not None:
            position = {conv_id: index for index, conv_id in enumerate(conv_ids)}
            ap_rows = sorted(ap_rows, key=lambda row: position[row.id])
        return [
            _to_conversation(r, meta_by_id.get(r.id), labels_by_conv.get(r.id, {}))
            for r in ap_rows
        ]

    @_host_binding_admission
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

        Last-write-wins — mirrors :meth:`replace_runner_id` — unless
        *expected_runner_id* is set.

        ``workspace`` is updated together with ``host_id`` when
        provided so the row never violates
        ``ck_conversations_workspace_required_for_host`` mid-update.
        Callers that already populated ``workspace`` at session
        create can pass ``None`` to leave it untouched.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param workspace: Optional canonical absolute workspace
            path to set alongside ``host_id``, e.g.
            ``"/Users/corey/projects/myapp"``. ``None`` (default)
            leaves the existing workspace value untouched —
            useful when the workspace was set at session create.
        :param git_branch: Optional git branch checked out in a
            server-created worktree, e.g. ``"feature/login"``. Set
            together with ``host_id``/``workspace`` when binding an
            existing session to a freshly created worktree (the fork
            resume path). ``None`` preserves the branch on the same
            host/workspace, but clears it when the host or an explicitly
            supplied workspace changes.
        :param worktree: Optional session working tree when it differs
            from ``workspace``, e.g. a worktree placed inside the
            project entry. Same ``None`` semantics as ``git_branch``: kept
            on the same host/workspace, cleared when the binding moves.
        :param expected_runner_id: Bind only while the session's runner is
            still this one and it has no other host, checked under the row lock.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        :raises ValueError: If *expected_runner_id* is set and the session
            has another runner or another host.
        :raises IntegrityError: If the resulting row violates
            ``ck_conversations_workspace_required_for_host`` (i.e.
            ``host_id`` is being set on a row with no ``workspace``
            and the caller did not supply one).
        """

        def write(session: Session) -> SqlConversationMetadata:
            lock_host_for_binding(session, host_id)
            meta = session.get(
                SqlConversationMetadata,
                (current_workspace_id(), conversation_id),
                with_for_update=True,
            )
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if expected_runner_id is not None and (
                meta.runner_id != expected_runner_id
                or (meta.host_id is not None and meta.host_id != host_id)
            ):
                raise ValueError("The session binding changed; retry the request")
            if meta.host_id is not None and meta.host_id != host_id:
                with self._profile_label_session(session, read_only=True) as labels:
                    profiled = has_profile_reference(
                        _fetch_labels(labels, conversation_id, keys=PROFILE_LABEL_KEYS)
                    )
                if profiled and not self._can_bind_profile_host(session, meta.host_id, host_id):
                    raise ValueError("A profiled session cannot be moved to a different host")
            binding_changed = meta.host_id != host_id or (
                workspace is not None and meta.workspace != workspace
            )
            meta.host_id = host_id
            if workspace is not None:
                meta.workspace = workspace
            if git_branch is not None or binding_changed:
                meta.git_branch = git_branch
            if worktree is not None or binding_changed:
                meta.worktree = worktree
            if self._conv_engine is self._engine:
                session.flush()
                self.search_index.sync_metadata_in_tx(
                    session, current_workspace_id(), conversation_id
                )
            return meta

        meta = run_write_transaction(self._session_immediate, "set_host_id", write)
        with self._conv_session("set_host_id") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

    @_host_binding_admission
    def set_worktree(
        self,
        conversation_id: str,
        worktree: str | None,
    ) -> Conversation:
        """
        Set (or clear) a session's recorded working tree.

        See :meth:`ConversationStore.set_worktree`. Unlike
        :meth:`set_host_id`, a caller here has no host bind to carry: a
        terminal transfer copies the worktree onto an unbound
        replacement row. ``None`` clears the column, so callers that
        mean "leave it" must not call this method.

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param worktree: Working tree path, or ``None`` to clear it.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        """

        def write(session: Session) -> SqlConversationMetadata:
            meta = session.get(SqlConversationMetadata, (current_workspace_id(), conversation_id))
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            meta.worktree = worktree
            if self._conv_engine is self._engine:
                session.flush()
                self.search_index.sync_metadata_in_tx(
                    session, current_workspace_id(), conversation_id
                )
            return meta

        meta = run_write_transaction(self._session_immediate, "set_worktree", write)
        with self._conv_session("set_worktree") as ap_sess:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            labels = _fetch_labels(ap_sess, conversation_id)
        return _to_conversation(ap_row, meta, labels)

    def set_external_session_id(
        self,
        conversation_id: str,
        value: str,
    ) -> Conversation:
        """
        Persist the runtime-native session id this conversation wraps.

        Idempotent on same-value writes; raises ``ValueError`` on
        attempted overwrite of an existing different value. See
        :meth:`ConversationStore.set_external_session_id` for the
        full contract.

        :param conversation_id: Conversation to update, e.g.
            ``"conv_abc123"``.
        :param value: Runtime-native session id, e.g.
            ``"a1b2c3d4-..."``.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            exists for ``conversation_id``.
        :raises ValueError: If the row already has a different
            ``external_session_id``.
        """
        updated_at = now_epoch()

        def update_metadata(session: Session) -> tuple[SqlConversationMetadata, bool]:
            meta_query = select(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == conversation_id,
            )
            if self._meta_supports_for_update:
                meta_query = meta_query.with_for_update()
            meta = session.scalar(meta_query)
            if meta is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            existing = meta.external_session_id
            if existing is not None and existing != value:
                raise ValueError(
                    f"conversation {conversation_id!r} already has "
                    f"external_session_id={existing!r}; refusing to "
                    f"overwrite with {value!r}",
                )
            changed = existing != value
            if changed:
                meta.external_session_id = value
            return meta, changed

        meta, changed = run_write_transaction(
            self._session_immediate,
            "set_external_session_id_metadata",
            update_metadata,
        )

        def update_ap(ap_sess: Session) -> tuple[SqlConversation, dict[str, str]]:
            ap_row = ap_sess.get(SqlConversation, (current_workspace_id(), conversation_id))
            if ap_row is None:
                raise ConversationNotFoundError(
                    f"conversation {conversation_id!r} does not exist",
                )
            if changed:
                ap_row.updated_at = updated_at
            labels = _fetch_labels(ap_sess, conversation_id)
            return ap_row, labels

        ap_row, labels = run_write_transaction(
            self._conv_session_immediate,
            "set_external_session_id_conversation",
            update_ap,
        )
        return _to_conversation(ap_row, meta, labels)

    @_host_binding_admission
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
        Insert a conversation row and session-scoped agent.

        The AP conversation phase commits before the Omnigent agent and
        metadata phase. Each transaction retries independently on CRDB;
        the split databases cannot provide one atomic commit across both.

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
            session for display, e.g.
            ``"/Users/corey/projects/myapp"``. CLI-launched
            sessions populate this with ``os.getcwd()``;
            multipart bundle uploads from the Web UI may pass
            ``None`` — but only when ``host_id`` is also unset (the
            ``ck_conversations_workspace_required_for_host``
            constraint requires the pair).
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
            inherit the parent's binding through this field so
            runner dispatch remains explicit in store state.
        :param host_id: Optional external host the session binds to,
            e.g. ``"host_a1b2c3d4..."``. Persisted at creation so a
            bundled create with a caller-supplied host can launch a
            runner on it, mirroring the JSON create path. Requires a
            non-``None`` ``workspace``.
        :param created_by: Identity of the creating user, recorded on the
            session-scoped agent so its code can only be mutated by the
            owner. ``None`` in single-user mode.
        :returns: A :class:`CreatedSession` with both entities.
        :raises ConversationNotFoundError: If
            ``parent_conversation_id`` is set but no such
            conversation exists.
        """
        return self._create_session_with_agent_with_id(
            generate_conversation_id(),
            agent_id=agent_id,
            agent_name=agent_name,
            agent_bundle_location=agent_bundle_location,
            agent_description=agent_description,
            title=title,
            labels=labels,
            reasoning_effort=reasoning_effort,
            model_override=model_override,
            workspace=workspace,
            worktree=worktree,
            git_branch=git_branch,
            terminal_launch_args=terminal_launch_args,
            parent_conversation_id=parent_conversation_id,
            runner_id=runner_id,
            project_id=project_id,
            project_admission=project_admission,
            host_id=host_id,
            inference_snapshot=inference_snapshot,
            created_by=created_by,
        )

    def _create_session_with_agent_with_id(
        self,
        conversation_id: str,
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
        """Body of :meth:`create_session_with_agent` under a caller-supplied
        ``conversation_id``. The public method generates a fresh id; this seam
        lets a subclass inject one (MAS's WHS-homed store injects the WHS node id)."""
        from omnigent.stores.conversation_store import ConversationNotFoundError

        now = now_epoch()
        encoded_overrides = _encode_session_overrides(
            {
                "reasoning_effort": reasoning_effort,
                "model_override": model_override,
            }
        )
        encoded_inference_snapshot = (
            json.dumps(inference_snapshot) if inference_snapshot is not None else None
        )
        prepared_labels: dict[str, str] = _prepare_label_updates(labels) if labels else {}

        # Conversation + labels go to AP; agent + metadata go to Omnigent.
        # Get parent root_id from AP first.
        root_conversation_id: str | None = None
        if parent_conversation_id is not None:
            with self._conv_session("create_session_with_agent") as ap_sess:
                parent_row = ap_sess.get(
                    SqlConversation, (current_workspace_id(), parent_conversation_id)
                )
                if parent_row is None:
                    raise ConversationNotFoundError(
                        f"parent conversation {parent_conversation_id!r} does not exist"
                    )
                root_conversation_id = parent_row.root_conversation_id
                role_labels = _fetch_labels(
                    ap_sess,
                    parent_conversation_id,
                    keys=(PROJECT_IDENTITY_LABEL_KEY, ROLE_APPROVAL_REQUIRED_LABEL_KEY),
                )
                if role_labels:
                    prepared_labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
            if inference_snapshot is None:
                parent_meta = self._get_meta(parent_conversation_id)
                encoded_inference_snapshot = (
                    parent_meta.inference_snapshot if parent_meta else None
                )

        _validate_inference_snapshot(encoded_inference_snapshot)

        def insert_ap(ap_sess: Session) -> SqlConversation:
            conversation_row = _new_session_conversation_row(
                conversation_id,
                now,
                title,
                parent_conversation_id=parent_conversation_id,
                root_conversation_id=root_conversation_id,
                agent_id=agent_id,
                session_overrides=encoded_overrides,
            )
            ap_sess.add(conversation_row)
            if prepared_labels:
                _upsert_prepared_labels(ap_sess, conversation_id, prepared_labels, now)
            return conversation_row

        def insert_metadata(
            session: Session,
        ) -> tuple[SqlConversationMetadata, SqlAgent]:
            resolved_project_id = admitted_project_id(
                session, project_id, admission=project_admission
            )
            if PROJECT_LABEL_KEY in prepared_labels:
                try:
                    assert_project_name_admits(
                        session, prepared_labels[PROJECT_LABEL_KEY], user_id=created_by
                    )
                except ProjectArchivedError:
                    if project_admission != "inherit":
                        raise
                    del prepared_labels[PROJECT_LABEL_KEY]
            lock_host_for_binding(session, host_id)
            agent_row = _new_session_agent_row(
                created_by=created_by,
                agent_id=agent_id,
                agent_name=agent_name,
                agent_bundle_location=agent_bundle_location,
                agent_description=agent_description,
                now=now,
            )
            meta_row = _new_session_metadata_row(
                conversation_id,
                parent_conversation_id=parent_conversation_id,
                runner_id=runner_id,
                project_id=resolved_project_id,
                workspace=workspace,
                worktree=worktree,
                git_branch=git_branch,
                terminal_launch_args=terminal_launch_args,
                host_id=host_id,
                inference_snapshot=encoded_inference_snapshot,
            )
            session.add(agent_row)
            session.add(meta_row)
            return meta_row, agent_row

        ap_committed: SqlConversation | None = None

        def insert_with_project_admission(session: Session):
            nonlocal ap_committed
            meta_row, agent_row = insert_metadata(session)
            session.flush()
            if self._conv_engine is self._engine:
                conversation_row = insert_ap(session)
            else:
                if ap_committed is None:
                    ap_committed = run_write_transaction(
                        self._conv_session_immediate,
                        "create_session_with_agent_conversation",
                        insert_ap,
                    )
                conversation_row = ap_committed
            return conversation_row, meta_row, agent_row

        try:
            conversation_row, meta_row, agent_row = run_write_transaction(
                self._session_immediate,
                "create_session_with_agent_project_admission",
                insert_with_project_admission,
            )
        except OmnigentError:
            if ap_committed is not None:
                self._discard_unbound_conversation(conversation_id)
            raise

        return _created_session_from_rows(
            conversation_row,
            meta_row,
            agent_row,
            prepared_labels,
        )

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

        Reads the source conversation and all its items in one
        transaction, creates a new top-level ``SqlConversation``
        (``kind="default"``, ``parent_conversation_id=None``)
        with the source's ``reasoning_effort``,
        ``terminal_launch_args``, and (unless overridden)
        ``agent_id``, copies each item with a fresh ID and position
        while preserving its original timestamp, and inserts FTS records
        for each copied item. Identity-bound
        columns (``external_session_id``, ``workspace``,
        ``git_branch``) are deliberately NOT copied — a fork is a
        fresh session that re-binds those on its own launch. Source
        ``workspace_missing`` errors become notices about that old binding.
        Labels are copied EXCEPT instance-scoped ones
        (:data:`_INSTANCE_SCOPED_LABEL_KEYS` — native bridge ids,
        context metrics), which belong to the source's running instance
        and would mis-route or mis-display on the clone.
        When the source had a ``workspace`` — or is a runner-bound native
        session whose workspace metadata was lost — the fork is additionally
        stamped with ``FORK_SOURCE_LABEL_KEY`` (value = source id) so the
        unbound clone reports offline until it rebinds a directory (see
        :class:`SessionConnectivity`).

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
            bundle into a new session-scoped agent row (id
            ``agent_id``) in the same Omnigent transaction as the fork
            metadata. ``None`` keeps the legacy bind-existing behavior.
        :param cloned_agent_description: Optional description for the
            cloned agent row. Ignored unless
            ``cloned_agent_bundle_location`` is set.
        :param copy_model_settings: When ``True`` (default), copy the
            source's ``model_override`` and ``reasoning_effort``. When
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
        :param override_model_override: Explicit ``model_override`` for the
            fork, applied only when ``override_model_override_set`` is
            ``True`` — then it supersedes the ``copy_model_settings`` copy
            (a value pins that model; ``None`` clears to the agent default).
        :param override_model_override_set: Whether the caller chose an
            explicit ``model_override`` (the fork dialog's model picker).
            ``False`` (default) inherits per ``copy_model_settings``.
        :param override_reasoning_effort: Explicit ``reasoning_effort`` for
            the fork, applied only when ``override_reasoning_effort_set`` is
            ``True``.
        :param override_reasoning_effort_set: Whether the caller chose an
            explicit ``reasoning_effort``. ``False`` (default) inherits per
            ``copy_model_settings``.
        :param override_terminal_launch_args: Explicit
            ``terminal_launch_args`` for the fork (e.g. the permission-mode
            selector's ``["--permission-mode", "auto"]``), applied only when
            ``override_terminal_launch_args_set`` is ``True`` — then it
            supersedes the ``copy_terminal_launch_args`` copy (``[]`` clears
            them, ``None`` also clears).
        :param override_terminal_launch_args_set: Whether the caller chose
            explicit launch args. ``False`` (default) inherits per
            ``copy_terminal_launch_args``.
        :param dropped_label_keys: Source labels to NOT copy onto the fork,
            beyond the always-dropped instance-scoped set. The fork route
            passes the permission-mode / codex-bypass label keys here when
            the dialog picks explicit launch args, so the stale copied label
            can't shadow the freshly chosen mode.
        :param extra_labels: Labels to stamp on the fork AFTER the copy /
            drop / presentation-label logic, so a deliberate opt-in wins over
            the always-drop rule. The fork route passes the DANGEROUS
            ``codex_native.bypass_sandbox`` label here when the dialog's
            approval selector explicitly re-arms bypass — the only path that
            sets it, since the source's own bypass label is always dropped.
        :param carry_history_into_native: When ``True``, stamp
            :data:`FORK_CARRY_HISTORY_LABEL_KEY` on the fork so a native
            target harness rebuilds its transcript instead of starting
            fresh. Set by the route only for native targets whose harness can
            replay fork history.
        :param resume_source_native_session: When ``True`` (default), a
            full fork of a source with a native session stamps
            :data:`FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY` so the runner
            clones the source's local native transcript. ``False`` on a
            cross-family agent switch: the source's native transcript is
            the wrong format for the target harness, so the directive is
            skipped and the runner builds the native transcript from the
            copied Omnigent items instead.
        :param presentation_labels: When not ``None``, drop the source's
            ``omnigent.ui`` / ``omnigent.wrapper`` labels from the clone
            and apply these instead, so the clone's Web UI mode matches the
            switched-to TARGET harness (native → ``{ui: terminal, wrapper:
            ...}``; SDK → ``{}``). ``None`` keeps the copied labels (same-
            agent fork).
        :param up_to_response_id: When set, copy only the items up to and
            including the last item of this response (by position), e.g.
            ``"resp_abc123"`` — a "fork from this response" truncation.
            A truncated fork skips the
            :data:`FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY` directive so a
            native target rebuilds its transcript from the truncated
            items (the carry-history fork-rebuild path) instead of
            resuming the source's full native transcript; when the
            response is the source's last one the copy is equivalent to a
            full fork, so the directive is kept. ``None`` (default)
            copies the full history.
        :param before_item_id: When set, copy only the items positioned
            before this item, e.g. ``"msg_abc123"``; the item and everything
            after it are dropped. Always a truncation, so the
            external-session directive is skipped. Mutually exclusive with
            *up_to_response_id*.
        :param copy_items: ``False`` copies no items at all, whatever the
            source holds when the fork commits. A truncation; exclusive with
            both cutoffs.
        :param copy_journal: ``False`` leaves the source's journal behind, so
            the fork starts with none, e.g. an automation run's copy of its
            source session, which plans its own work.
        :param continue_source: Also copy the source's workspace and branch,
            its host (in the same write that creates the fork, holding the
            host row lock; a deleted host is not copied), its routing
            switches and its workspace-file sharing, for a same-owner
            continuation of the source's work.
        :param project_id: First-class project to file the fork into
            (``metadata.project_id``), or ``None`` (default) to leave it
            unfiled. The caller resolves whether the fork keeps the
            source's project — projects are owner-private, so the route
            passes the source's id only when the forker owns it.
        :param file_id_map: Source file id → fork-owned file id for the
            session-scoped file resources the caller copies into the fork.
            Copied items referencing a mapped id are rewritten to the
            fork's copy; ``None`` or empty copies every payload verbatim.
        :param created_by: Identity of the forking user, recorded on the
            cloned session-scoped agent (when a clone is created) so its
            code can only be mutated by the owner. ``None`` in single-user
            mode, or when the fork binds an existing agent (no clone).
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
            *before_item_id* names no source item, or if both are set.
        """
        return self._fork_conversation_with_id(
            conversation_id or generate_conversation_id(),
            source_conversation_id,
            title=title,
            agent_id=agent_id,
            cloned_agent_name=cloned_agent_name,
            cloned_agent_bundle_location=cloned_agent_bundle_location,
            cloned_agent_description=cloned_agent_description,
            copy_model_settings=copy_model_settings,
            copy_terminal_launch_args=copy_terminal_launch_args,
            copy_inference_snapshot=copy_inference_snapshot,
            inference_snapshot=inference_snapshot,
            override_model_override=override_model_override,
            override_model_override_set=override_model_override_set,
            override_reasoning_effort=override_reasoning_effort,
            override_reasoning_effort_set=override_reasoning_effort_set,
            override_terminal_launch_args=override_terminal_launch_args,
            override_terminal_launch_args_set=override_terminal_launch_args_set,
            dropped_label_keys=dropped_label_keys,
            extra_labels=extra_labels,
            carry_history_into_native=carry_history_into_native,
            resume_source_native_session=resume_source_native_session,
            presentation_labels=presentation_labels,
            up_to_response_id=up_to_response_id,
            before_item_id=before_item_id,
            copy_items=copy_items,
            copy_journal=copy_journal,
            continue_source=continue_source,
            project_id=project_id,
            project_admission=project_admission,
            file_id_map=file_id_map,
            created_by=created_by,
            side_chat_parent_id=side_chat_parent_id,
        )

    def _fork_conversation_with_id(
        self,
        conversation_id: str,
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
        side_chat_parent_id: str | None = None,
    ) -> Conversation:
        """Body of :meth:`fork_conversation` under a caller-supplied
        ``conversation_id``. The public method generates a fresh id; this seam
        lets a subclass inject one (MAS's WHS-homed store injects the WHS node id
        so a forked session keeps a single identity across storage backends)."""
        now = now_epoch()
        new_conv_id = conversation_id
        creating_clone = cloned_agent_bundle_location is not None
        encoded_default_kind = encode_conversation_kind("default")
        encoded_session_agent_kind = encode_agent_kind("user")

        # Fetch source metadata (workspace, external_session_id, terminal_launch_args)
        # from the Omnigent DB before opening the AP session.
        with self._session("fork_conversation") as meta_sess:
            source_meta_ref: SqlConversationMetadata | None = meta_sess.get(
                SqlConversationMetadata, (current_workspace_id(), source_conversation_id)
            )

        encoded_snapshot = None
        if inference_snapshot is not None:
            encoded_snapshot = json.dumps(inference_snapshot)
        elif source_meta_ref is not None and copy_inference_snapshot:
            encoded_snapshot = source_meta_ref.inference_snapshot
        _validate_inference_snapshot(encoded_snapshot)

        with self._conv_session("prepare_fork_conversation") as session:
            if session.get(SqlConversation, (current_workspace_id(), new_conv_id)) is not None:
                raise ConversationAlreadyExistsError(
                    f"conversation id {new_conv_id!r} already exists"
                )
            source = session.get(SqlConversation, (current_workspace_id(), source_conversation_id))
            if source is None:
                raise LookupError(f"conversation not found: {source_conversation_id!r}")
            source_overrides = _decode_session_overrides(source.session_overrides)

            fork_title = (
                title
                if title is not None
                # A legacy closed child's title carries the closed marker,
                # which would seal the fork as well.
                else (
                    f"Fork of {title_without_closed_marker(source.title)}"
                    if source.title
                    else f"Fork of {source_conversation_id[:16]}…"
                )
            )
            # Model-family-bound overrides (reasoning_effort, model_override, and
            # — same gate — harness_override) copy only when copy_model_settings.
            # The routing switches (cost_control_mode_override,
            # subagent_routing_override) are carried only onto a continuation.
            # An explicit dialog pick (override_*_set) supersedes the inherited
            # value — the fork dialog seeds the picker from the source, so an
            # untouched picker sends nothing and inheritance stands.
            fork_effort = (
                override_reasoning_effort
                if override_reasoning_effort_set
                else (source_overrides["reasoning_effort"] if copy_model_settings else None)
            )
            fork_model = (
                override_model_override
                if override_model_override_set
                else (source_overrides["model_override"] if copy_model_settings else None)
            )
            fork_overrides = _encode_session_overrides(
                {
                    "reasoning_effort": fork_effort,
                    "model_override": fork_model,
                    "harness_override": (
                        source_overrides["harness_override"] if copy_model_settings else None
                    ),
                    # A continuation is the same chat in the same workspace, shared
                    # exactly as its source, so the file-sharing opt-in carries over.
                    **(
                        {
                            key: source_overrides[key]
                            for key in (
                                "cost_control_mode_override",
                                "subagent_routing_override",
                                "share_workspace_files",
                            )
                        }
                        if continue_source
                        else {}
                    ),
                }
            )
            new_conv_values: dict[str, Any] = {
                "id": new_conv_id,
                "created_at": now,
                "updated_at": now,
                "title": fork_title or "",  # None → empty string at DB layer
                # A fork is a fresh top-level conversation, so its
                # root mirrors its own id (matches the
                # ``_new_session_conversation_row`` invariant).
                "root_conversation_id": new_conv_id,
                # An explicit agent_id (clone or existing) beats inheriting the
                # source's binding.
                "agent_id": agent_id if agent_id is not None else source.agent_id,
                "session_overrides": fork_overrides,
            }

            # Resolve the truncation cutoff: the position of the LAST item
            # of the selected response, so the fork never ends mid-turn.
            # When the selected response is also the conversation's last
            # one, the "truncation" copies everything — treat it as a full
            # fork (``truncated`` stays False) so the native fork-resume
            # directive below is preserved and the runner can still clone
            # the source's native transcript verbatim.
            truncated = False
            cutoff_position: int | None = None
            if up_to_response_id is not None:
                cutoff_position = session.execute(
                    select(func.max(SqlConversationItem.position)).where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id == source_conversation_id,
                        SqlConversationItem.response_id == up_to_response_id,
                    )
                ).scalar_one()
                if cutoff_position is None:
                    raise ValueError(
                        f"response not found in conversation "
                        f"{source_conversation_id!r}: {up_to_response_id!r}"
                    )
                last_position = session.execute(
                    select(func.max(SqlConversationItem.position)).where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id == source_conversation_id,
                    )
                ).scalar_one()
                truncated = cutoff_position < last_position
            if before_item_id is not None:
                if up_to_response_id is not None:
                    raise ValueError("up_to_response_id and before_item_id are mutually exclusive")
                before_position = session.execute(
                    select(SqlConversationItem.position).where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.conversation_id == source_conversation_id,
                        SqlConversationItem.id == before_item_id,
                    )
                ).scalar_one_or_none()
                if before_position is None:
                    raise ValueError(
                        f"item not found in conversation "
                        f"{source_conversation_id!r}: {before_item_id!r}"
                    )
                cutoff_position = before_position - 1
                truncated = True
            if not copy_items:
                if cutoff_position is not None:
                    raise ValueError("copy_items=False excludes a history cutoff")
                truncated = True

            # Copy items ordered by position so the fork preserves
            # the original chronological order.
            items_query = (
                select(SqlConversationItem)
                .where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == source_conversation_id,
                    SqlConversationItem.response_id != PENDING_INPUT_RESPONSE_ID,
                )
                .order_by(SqlConversationItem.position.asc())
            )
            if cutoff_position is not None:
                items_query = items_query.where(SqlConversationItem.position <= cutoff_position)
            source_items = session.execute(items_query).scalars().all() if copy_items else []
            # The fork carries the journal its history wrote: all of it, or for a
            # truncated fork what was written by its last copied item. A side chat
            # is about the session, not a continuation, so it starts with none, as
            # does a fork whose caller leaves the journal behind.
            copy_journal = copy_journal and copy_items and side_chat_parent_id is None
            journal_through: list[str] | None = [] if cutoff_position is not None else None
            remapped_journal_data: dict[int, str] = {}
            if copy_journal:
                marker_positions = [
                    pos
                    for pos, item in enumerate(source_items)
                    if decode_item_type(item.type) == "resource_event"
                    and item.response_id.startswith("journal_")
                ]
                decoded_markers = (
                    self._decode_item_data_batch(
                        [source_items[pos].data for pos in marker_positions]
                    )
                    if marker_positions
                    else []
                )
                changed_positions: list[int] = []
                changed_markers: list[str] = []
                for pos, payload in zip(marker_positions, decoded_markers, strict=True):
                    data = json.loads(payload)
                    resource = data.get("resource")
                    if data.get("resource_type") != "journal" or not isinstance(resource, dict):
                        continue
                    entry_id = resource.get("entry_id")
                    if not isinstance(entry_id, str):
                        continue
                    try:
                        entry_id = uuid_to_bytes(entry_id).hex()
                    except ValueError:
                        continue
                    if journal_through is not None:
                        journal_through.append(entry_id)
                    resource["entry_id"] = fork_journal_entry_id(new_conv_id, entry_id)
                    if data.get("resource_id") == entry_id:
                        data["resource_id"] = resource["entry_id"]
                    changed_positions.append(pos)
                    changed_markers.append(json.dumps(data))
                if changed_markers:
                    remapped_journal_data = dict(
                        zip(
                            changed_positions,
                            self._encode_item_data_batch(changed_markers),
                            strict=True,
                        )
                    )
                if journal_through == []:
                    copy_journal = False

            # Compaction cursors refer to item IDs. Since every copied item gets
            # a fresh ID, build the complete mapping before copying any payloads
            # so compaction records can point at the fork's boundary item.
            copy_prefix = (
                new_conv_id[:SIDE_CHAT_COPY_ID_PREFIX_LEN]
                if side_chat_parent_id is not None
                else ""
            )
            copied_item_ids = {
                src_item.id: copy_prefix
                + generate_item_id(decode_item_type(src_item.type))[len(copy_prefix) :]
                for src_item in source_items
            }

            # A fork binds its own workspace. Keep the source diagnosis as a
            # historical notice, preserving item order and compaction cursors.
            error_positions = [
                pos
                for pos, item in enumerate(source_items)
                if decode_item_type(item.type) == "error"
            ]
            remapped_error_data: dict[int, str] = {}
            remapped_error_search_text: dict[int, str | None] = {}
            if error_positions:
                decoded_errors = self._decode_item_data_batch(
                    [source_items[pos].data for pos in error_positions]
                )
                changed_positions: list[int] = []
                changed_errors: list[str] = []
                for pos, payload in zip(error_positions, decoded_errors, strict=True):
                    error_data = json.loads(payload)
                    if error_data.get("code") != ErrorCode.WORKSPACE_MISSING:
                        continue
                    error_data.update(
                        code="source_workspace_missing",
                        level="info",
                        title="The original session’s workspace was unavailable.",
                        cause=None,
                        remediation=None,
                    )
                    changed_positions.append(pos)
                    changed_errors.append(json.dumps(error_data))
                    remapped_error_search_text[pos] = self._item_search_text(
                        NewConversationItem(
                            type="error",
                            response_id=source_items[pos].response_id,
                            data=parse_item_data("error", error_data),
                        )
                    )
                if changed_errors:
                    remapped_error_data = dict(
                        zip(
                            changed_positions,
                            self._encode_item_data_batch(changed_errors),
                            strict=True,
                        )
                    )
            # Payload rewrites use batch codecs before the insert transaction;
            # a CockroachDB retry repeats SQL only. Unchanged payloads reuse
            # their stored encoding, avoiding per-item codec round-trips.
            compaction_positions = [
                pos
                for pos, src_item in enumerate(source_items)
                if decode_item_type(src_item.type) == "compaction"
            ]
            remapped_compaction_data: dict[int, str] = {}
            if compaction_positions:
                decoded_compactions = self._decode_item_data_batch(
                    [source_items[pos].data for pos in compaction_positions]
                )
                remapped: list[str] = []
                for decoded_data in decoded_compactions:
                    compaction_data = json.loads(decoded_data)
                    boundary_id = compaction_data.get("last_item_id")
                    mapped_boundary_id = copied_item_ids.get(boundary_id)
                    if mapped_boundary_id is not None:
                        compaction_data["last_item_id"] = mapped_boundary_id
                    # Replay snapshots own attachment references just like message rows.
                    if file_id_map:
                        for message in compaction_data.get("compacted_messages") or []:
                            if isinstance(message, dict):
                                _remap_item_file_references(message, file_id_map, new_conv_id)
                    remapped.append(json.dumps(compaction_data))
                remapped_compaction_data = dict(
                    zip(
                        compaction_positions,
                        self._encode_item_data_batch(remapped),
                        strict=True,
                    )
                )

            # Copied items reference session-scoped files by file_id
            # (message attachment blocks, file resource events) that the
            # fork does not own. When the caller copied those files into
            # the fork, rewrite the references to the fork's own copies.
            remapped_file_data: dict[int, str] = {}
            if file_id_map:
                file_ref_positions = [
                    pos
                    for pos, src_item in enumerate(source_items)
                    if decode_item_type(src_item.type) in ("message", "resource_event")
                ]
                if file_ref_positions:
                    decoded_payloads = self._decode_item_data_batch(
                        [source_items[pos].data for pos in file_ref_positions]
                    )
                    changed_positions: list[int] = []
                    changed_payloads: list[str] = []
                    for ref_pos, decoded_payload in zip(
                        file_ref_positions, decoded_payloads, strict=True
                    ):
                        item_data = json.loads(decoded_payload)
                        if _remap_item_file_references(item_data, file_id_map, new_conv_id):
                            changed_positions.append(ref_pos)
                            changed_payloads.append(json.dumps(item_data))
                    if changed_payloads:
                        remapped_file_data = dict(
                            zip(
                                changed_positions,
                                self._encode_item_data_batch(changed_payloads),
                                strict=True,
                            )
                        )

            prepared_item_rows: list[dict[str, Any]] = []
            fts_rows: list[tuple[str, str, str]] = []
            for pos, src_item in enumerate(source_items):
                # Rewrite referenced IDs and historical workspace notices;
                # other payloads are copied verbatim.
                new_item_id = copied_item_ids[src_item.id]
                search_text = remapped_error_search_text.get(pos, src_item.search_text)
                # Forked items keep the source item's original timestamp
                # (#6924); only the conversation row itself is stamped `now`.
                prepared_item_rows.append(
                    {
                        "id": new_item_id,
                        # Complete primary keys let MySQL batch ORM inserts without RETURNING.
                        "workspace_id": src_item.workspace_id,
                        "conversation_id": new_conv_id,
                        "response_id": src_item.response_id,
                        "created_at": src_item.created_at,
                        "status": src_item.status,
                        "position": pos,
                        "type": src_item.type,
                        "data": remapped_compaction_data.get(
                            pos,
                            remapped_file_data.get(
                                pos,
                                remapped_journal_data.get(
                                    pos, remapped_error_data.get(pos, src_item.data)
                                ),
                            ),
                        ),
                        "search_text": search_text,
                        "created_by": src_item.created_by,
                    }
                )
                fts_rows.append((new_item_id, new_conv_id, search_text or ""))

            # The clone copied len(source_items) items at dense positions
            # 0..N-1, so its position allocator starts at N. Seed it from the
            # snapshot (not the source row's counter) so the fork is correct
            # even when the source predates the counter.
            new_conv_values["next_position"] = len(source_items)

            # Cloned agent: the row itself is written to the Omnigent DB after
            # the AP session commits (see the block below the with-statement);
            # the fork's binding already lives on new_conv.agent_id.
            if creating_clone:
                assert (
                    agent_id is not None
                    and cloned_agent_name is not None
                    and cloned_agent_bundle_location is not None
                )

            # Copy labels from the source conversation, minus the
            # instance-scoped ones (native bridge ids, context metrics)
            # — those belong to the source's running instance and would
            # mis-route or mis-display on the clone
            # (see _INSTANCE_SCOPED_LABEL_KEYS). When the source had a
            # working directory, also stamp the fork-source label: the
            # clone is unbound (workspace/host not copied) and must rebind
            # a directory before it can run, so the online-dot reports it
            # offline and the UI opens the directory picker on the first
            # message instead of dropping it. A runner-bound native source
            # with no workspace gets the same recovery treatment because
            # that combination reflects lost metadata, not a chat-only
            # session. Other workspace-less sources resume in-process like
            # a brand-new chat session.
            # Per-user pin keys (``omnigent.pinned.<user>``), per-user touch
            # keys (``omnigent.touched.<user>``) and per-repo sandbox
            # labels (``omnigent.sandbox.repo.<index>``) are dynamic-suffix, so
            # they're never in the exact-match drop sets — drop them by prefix
            # instead. A fork is a NEW conversation; inheriting the source's pins
            # would show the clone as pinned for the forker AND carry every other
            # user's pin key along as dead data, inheriting the source's touches
            # would surface the clone as recently used for users who never used
            # it, and inheriting the repo labels would re-clone the source's
            # repos even into a fork asked for empty.
            source_labels = _fetch_labels(session, source_conversation_id)
            from omnigent.server.session_reply_state import REPLY_STATE_KEYS

            source_workspace_missing = (
                source_labels.get("omnigent.last_task_error_code") == ErrorCode.WORKSPACE_MISSING
            )
            fork_labels = {
                key: value
                for key, value in source_labels.items()
                if not key.startswith(PROFILE_LABEL_PREFIX)
                if key not in {PROJECT_IDENTITY_LABEL_KEY, PROJECT_IDENTITY_PENDING_LABEL_KEY}
                if key
                not in (
                    _INSTANCE_SCOPED_LABEL_KEYS
                    | _FORK_ONLY_DROPPED_LABEL_KEYS
                    | dropped_label_keys
                    | REPLY_STATE_KEYS
                )
                and not key.startswith(f"{PINNED_LABEL_KEY}.")
                and not key.startswith(f"{TOUCHED_LABEL_KEY}.")
                and not key.startswith(f"{MUTED_LABEL_KEY}.")
                and not key.startswith(FAMILY_PIN_LABEL_PREFIX)
                # A loop's timer stays with its session; the fork has none.
                and not key.startswith(LOOP_TIMER_LABEL_PREFIX)
                and not key.startswith(SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX)
                and not key.startswith(f"{_SANDBOX_REPO_LABEL_KEY}.")
                and not key.startswith(f"{ARCHIVE_CASCADE_LABEL_KEY}.")
                and not key.startswith(CHECKIN_LABEL_PREFIX)
                and not key.startswith("omnigent.checkin_drift.")
                and not key.startswith("omnigent.timer_waits.")
                and not key.startswith("omnigent.aq_idem.")
                and not key.startswith("omnigent.auto_rotation_state.")
                and not key.startswith("omnigent.standing_approval.")
                and not key.startswith("omnigent.standing_pass.")
                and key != PROJECT_ARCHIVE_LABEL_KEY
                and not key.startswith(f"{PROJECT_ARCHIVE_LABEL_KEY}.")
                and not (source_workspace_missing and key.startswith("omnigent.last_task_error_"))
            }
            source_workspace = source_meta_ref.workspace if source_meta_ref else None
            source_ext_session = source_meta_ref.external_session_id if source_meta_ref else None
            # ``terminal_launch_args`` are CLI-specific launch flags. A fork
            # that switches CLI family (e.g. claude-code → pi) must NOT inherit
            # them: the source's flags are meaningless or rejected by the new
            # CLI — Claude Code's ``--permission-mode auto`` makes ``pi`` exit 1
            # at launch (unknown option), which surfaces as
            # ``required_terminal_exited``. Drop them on a switching fork.
            # An explicit dialog pick (the permission-/approval-mode selector)
            # supersedes the inherited launch args; an untouched picker sends
            # nothing, so the same-agent copy / switch-drop rule stands. The
            # metadata column stores the JSON-encoded string, so the copy path
            # reuses the source's already-encoded value while an override list
            # is encoded here (matching create_conversation).
            source_terminal_args = (
                (
                    json.dumps(override_terminal_launch_args)
                    if override_terminal_launch_args is not None
                    else None
                )
                if override_terminal_launch_args_set
                else (
                    source_meta_ref.terminal_launch_args
                    if source_meta_ref and copy_terminal_launch_args
                    else None
                )
            )
            source_has_bound_native_runner = bool(
                source_meta_ref
                and source_meta_ref.runner_id
                and native_coding_agent_for_wrapper_label(source_labels.get(WRAPPER_LABEL_KEY))
                is not None
            )
            if source_workspace is not None or source_has_bound_native_runner:
                fork_labels[FORK_SOURCE_LABEL_KEY] = source_conversation_id
            # Carry the source's native session id as a one-shot fork
            # directive so a native harness can resume + branch the source's
            # local transcript into the clone (see
            # FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY). external_session_id
            # itself stays NULL — the clone isn't that session yet. A
            # TRUNCATED fork must not resume the source's full transcript,
            # and a CROSS-FAMILY fork can't (wrong transcript format —
            # ``resume_source_native_session=False``); in both cases the
            # directive is skipped so the runner's carry-history
            # fork-rebuild path synthesizes the native transcript from the
            # copied items instead.
            if source_ext_session and not truncated and resume_source_native_session:
                fork_labels[FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY] = source_ext_session
            elif truncated or not resume_source_native_session:
                # A directive the source inherited from its own fork source
                # would resume that ancestor's full transcript instead.
                fork_labels.pop(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY, None)
            # When the fork binds a native target, mark it so the runner
            # rebuilds the native transcript (clone the source's native
            # transcript when same-family, else build from the copied
            # Omnigent items) rather than launching fresh (see
            # FORK_CARRY_HISTORY_LABEL_KEY).
            if carry_history_into_native:
                fork_labels[FORK_CARRY_HISTORY_LABEL_KEY] = "1"
            # On an agent switch, the harness-presentation labels
            # (omnigent.ui / omnigent.wrapper) must reflect the TARGET
            # harness, not the source's: copying the source's would leave an
            # SDK clone of a claude-native session wrongly in terminal-first
            # mode (a stale interactive terminal + the source's transcript).
            # Drop the source's and apply the route-computed target labels.
            if presentation_labels is not None:
                for _pkey in (UI_MODE_LABEL_KEY, WRAPPER_LABEL_KEY):
                    fork_labels.pop(_pkey, None)
                fork_labels.update(presentation_labels)
            # Caller-supplied labels stamped LAST so a deliberate opt-in beats
            # both the copy and the always-drop rules — e.g. the fork dialog
            # re-arming the DANGEROUS codex bypass. The source's own bypass
            # label was already dropped (it's instance-scoped), so this is the
            # only path that sets it, and only from an explicit request field.
            if extra_labels:
                fork_labels.update(extra_labels)

        def insert_ap(session: Session) -> SqlConversation:
            if (
                session.get(
                    SqlConversation,
                    (current_workspace_id(), source_conversation_id),
                )
                is None
            ):
                raise LookupError(f"conversation not found: {source_conversation_id!r}")
            new_conv = SqlConversation(**new_conv_values)
            session.add(new_conv)
            for item_values in prepared_item_rows:
                session.add(SqlConversationItem(**item_values))
            insert_fts_bulk(session, fts_rows)
            if fork_labels:
                _upsert_labels(session, new_conv_id, fork_labels, now)
            return new_conv

        # Write fork metadata (and cloned agent if any) to the Omnigent DB.
        def insert_metadata(
            meta_sess: Session,
        ) -> SqlConversationMetadata:
            resolved_project_id = admitted_project_id(
                meta_sess, project_id, admission=project_admission
            )
            if PROJECT_LABEL_KEY in fork_labels:
                try:
                    assert_project_name_admits(
                        meta_sess, fork_labels[PROJECT_LABEL_KEY], user_id=created_by
                    )
                except ProjectArchivedError:
                    if project_admission != "inherit":
                        raise
                    fork_labels.pop(PROJECT_LABEL_KEY, None)
            fork_meta = SqlConversationMetadata(
                id=new_conv_id,
                kind=encoded_default_kind,
                terminal_launch_args=source_terminal_args,
                inference_snapshot=encoded_snapshot,
                project_id=resolved_project_id,
                side_chat_parent_id=side_chat_parent_id,
            )
            if continue_source:
                current = meta_sess.get(
                    SqlConversationMetadata, (current_workspace_id(), source_conversation_id)
                )
                if current is not None:
                    fork_meta.workspace = current.workspace
                    fork_meta.git_branch = current.git_branch
                    # Born on the source's host under the host row lock that
                    # host deletion takes, so a teardown either sees this
                    # reference or already removed the host (left unplaced).
                    host = (
                        meta_sess.get(
                            SqlHost,
                            (current_workspace_id(), current.host_id),
                            with_for_update=True,
                        )
                        if current.host_id and current.workspace
                        else None
                    )
                    if host is not None and host.deleted_at is None:
                        fork_meta.host_id = current.host_id
            meta_sess.add(fork_meta)
            if creating_clone and agent_id is not None:
                assert cloned_agent_name is not None and cloned_agent_bundle_location is not None
                meta_sess.add(
                    SqlAgent(
                        id=agent_id,
                        created_at=now,
                        name=cloned_agent_name,
                        bundle_location=cloned_agent_bundle_location,
                        version=1,
                        kind=encoded_session_agent_kind,
                        description=cloned_agent_description,
                        created_by=created_by,
                    )
                )
            return fork_meta

        ap_committed: SqlConversation | None = None

        def insert_with_project_admission(meta_sess: Session):
            nonlocal ap_committed
            fork_meta = insert_metadata(meta_sess)
            meta_sess.flush()
            if self._conv_engine is self._engine:
                new_conv = insert_ap(meta_sess)
                meta_sess.flush()
                self.search_index.sync_metadata_in_tx(
                    meta_sess,
                    current_workspace_id(),
                    new_conv_id,
                    fallback_owner_id=created_by,
                )
            else:
                if ap_committed is None:
                    ap_committed = run_write_transaction(
                        self._conv_session_immediate, "insert_fork_conversation", insert_ap
                    )
                new_conv = ap_committed
            return new_conv, fork_meta

        # Stage the journal before either database publishes the new session.
        reserve_fork_journal(self._session_immediate, new_conv_id)
        try:
            if copy_journal:
                copy_journal_for_fork(
                    self._session_immediate,
                    source_conversation_id,
                    new_conv_id,
                    through_entry_ids=journal_through,
                )
            new_conv, fork_meta = run_write_transaction(
                self._session_immediate,
                "insert_fork_project_admission",
                insert_with_project_admission,
            )
        except BaseException:
            discard_fork_journal(self._session_immediate, new_conv_id)
            raise

        return _to_conversation(new_conv, fork_meta, fork_labels)

    def list_session_roots_for_agent(self, agent_id: str, limit: int) -> list[str]:
        """
        Up to *limit* distinct roots of sessions using *agent_id* (see the protocol docstring).

        Pages ``ix_conversations_agent_id`` in id order and dedupes as it goes, so
        one tree's children never crowd out other roots.
        """
        # ponytail: reads at most 1,000 rows, so an agent used by more sessions can
        # hide later roots; an index on (agent_id, root_conversation_id) lifts that.
        page_size, max_pages = 200, 5
        roots: dict[str, None] = {}
        after: str | None = None
        with self._conv_session("list_session_roots_for_agent") as session:
            for _ in range(max_pages):
                stmt = select(SqlConversation.id, SqlConversation.root_conversation_id).where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.agent_id == agent_id,
                )
                if after is not None:
                    stmt = stmt.where(SqlConversation.id > after)
                rows = session.execute(stmt.order_by(SqlConversation.id).limit(page_size)).all()
                roots.update(
                    dict.fromkeys(
                        row.root_conversation_id for row in rows if row.root_conversation_id
                    )
                )
                if len(rows) < page_size or len(roots) >= limit:
                    break
                after = rows[-1].id
        return list(roots)[:limit]

    def count_sessions_for_agent(self, agent_id: str, cap: int) -> int:
        """Unordered ``LIMIT`` over ``ix_conversations_agent_id``; reads at most *cap* rows."""
        with self._conv_session("count_sessions_for_agent") as session:
            rows = (
                select(SqlConversation.id)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.agent_id == agent_id,
                )
                .limit(cap)
                .subquery()
            )
            return session.execute(select(func.count()).select_from(rows)).scalar_one()

    def agent_ids_with_sessions(self, template_label_key: str) -> set[str]:
        """Distinct bound agent ids plus template labels, from the label table."""
        with self._conv_session("list_agents_with_sessions") as session:
            agent_ids = session.scalars(
                select(SqlConversation.agent_id)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.agent_id.is_not(None),
                )
                .distinct()
            ).all()
            template_ids = session.scalars(
                select(SqlConversationLabel.value)
                .where(
                    SqlConversationLabel.workspace_id == current_workspace_id(),
                    SqlConversationLabel.key == template_label_key,
                )
                .distinct()
            ).all()
        return {value for value in (*agent_ids, *template_ids) if value}

    def agent_template_labels_with_sessions(self, template_label_key: str) -> dict[str, str]:
        """Bound agent ids to template labels, from the conversation label index."""
        with self._conv_session("list_agent_template_labels") as session:
            rows = session.execute(
                select(SqlConversation.agent_id, SqlConversationLabel.value)
                .join(
                    SqlConversationLabel,
                    and_(
                        SqlConversationLabel.workspace_id == SqlConversation.workspace_id,
                        SqlConversationLabel.conversation_id == SqlConversation.id,
                    ),
                )
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversationLabel.key == template_label_key,
                    SqlConversation.agent_id.is_not(None),
                )
                .distinct()
            ).all()
        return {agent_id: label for agent_id, label in rows if agent_id and label}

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
        See the protocol docstring for the semantics.

        Compares each row's effective worktree ``worktree ?? workspace``: an
        entry-started session whose worktree is ``workspace`` shares that
        directory even though its launch directory is the entry, and counting
        its launch directory would mark every entry session a sharer.

        Two queries, not one: ``host_id`` / ``workspace`` live on the metadata
        table (Omnigent DB) while ``archived`` lives on ``conversations`` (AP
        DB, which may be a separate engine), so they cannot be joined. They
        are ordered so the overwhelmingly common answer — nothing else is in
        the directory — costs a single metadata query and returns before the AP
        DB is touched at all.
        """
        workspace_column: ColumnElement[str | None] = func.coalesce(
            SqlConversationMetadata.worktree, SqlConversationMetadata.workspace
        )
        workspace_match: ColumnElement[bool] = workspace_column == workspace
        windows_workspace = include_subdirectories and PureWindowsPath(workspace).is_absolute()
        if include_subdirectories:
            if windows_workspace:
                workspace = workspace.replace("\\", "/").lower()
            prefix = workspace.rstrip("/") + "/"
            if windows_workspace:
                # SQL lower() is not consistently Unicode-aware across databases.
                workspace_match = workspace_column.is_not(None)
            else:
                workspace_match = or_(
                    workspace_column == workspace,
                    # SQLite LIKE ignores ASCII case even for case-sensitive POSIX paths.
                    func.substr(workspace_column, 1, len(prefix)) == prefix,
                )
        with self._session("check_workspace_used_by_other_session") as meta_sess:
            candidates = list(
                meta_sess.execute(
                    select(SqlConversationMetadata.id, workspace_column)
                    .where(
                        SqlConversationMetadata.workspace_id == current_workspace_id(),
                        SqlConversationMetadata.host_id == host_id,
                        workspace_match,
                        SqlConversationMetadata.id != exclude_conversation_id,
                    )
                    .limit(_WORKSPACE_SHARER_SCAN_LIMIT)
                )
            )
        if not candidates:
            return False
        if len(candidates) >= _WORKSPACE_SHARER_SCAN_LIMIT:
            # The candidate bound was reached. "In use" is the safe
            # answer: a wrong "free" deletes a directory out from under a
            # running session, while a wrong "in use" only leaves it behind.
            return True
        if windows_workspace:
            candidate_ids = []
            prefix = workspace.rstrip("/") + "/"
            for candidate_id, candidate_workspace in candidates:
                normalized = (candidate_workspace or "").replace("\\", "/").lower()
                if normalized == workspace or normalized.startswith(prefix):
                    candidate_ids.append(candidate_id)
        else:
            candidate_ids = [candidate_id for candidate_id, _ in candidates]
        if not candidate_ids:
            return False
        if include_archived:
            return True
        with self._conv_session("check_workspace_sharers_are_archived") as conv_sess:
            in_use: ColumnElement[bool] = SqlConversation.archived.is_(False)
            if include_unclosed_archived:
                in_use = or_(
                    in_use,
                    SqlConversation.archive_close_completed_revision.is_(None),
                    SqlConversation.archive_close_completed_revision
                    != SqlConversation.archive_revision,
                )
            return (
                conv_sess.scalar(
                    select(SqlConversation.id)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id.in_(candidate_ids),
                        in_use,
                    )
                    .limit(1)
                )
                is not None
            )

    async def delete_conversation(
        self,
        conversation_id: str,
        *,
        preserve_host_binding: str | None = None,
        retention_guard: Any | None = None,
        deleted_blob_keys_out: set[str] | None = None,
    ) -> bool:
        """
        Delete a conversation and all of its descendants, cleaning up
        every related row explicitly (no DB-level CASCADE).

        Collects the full subtree of conversation IDs (the target plus
        all direct/indirect children), then deletes their items, labels,
        comments, policies, and session-permission rows before deleting
        the conversation rows themselves (children before parent), and
        finally their journals.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param preserve_host_binding: Keep the root's metadata reservation for
            same-host replacement. Creation consumes it under the host lock.
        :returns: ``True`` if the conversation existed,
            ``False`` otherwise.
        """
        # AP rows are deleted first so the conversation is immediately unreachable;
        # Omnigent-side rows (metadata/comments/policies/permissions) are cleaned up
        # second. A failure of the second transaction leaves orphaned Omnigent rows
        # for a conversation that no longer exists — an acceptable best-effort tradeoff.
        # Agent rows are never deleted here: agents outlive the sessions using them
        # and only an explicit agent removal deletes one.

        from omnigent.server.scheduled.schedule import continued_sandbox_host_id
        from omnigent.server.session_live_state import liveness_enabled, note_liveness_edge

        def subtree_ids_in(ap_sess: Session, start_id: str = conversation_id) -> list[str]:
            # One query per tree level, not a recursive CTE: MySQL 8.4 fails a recursive
            # CTE with error 1146 when its temporary table has to be created on disk.
            ids = [start_id]
            seen_ids = {start_id}
            level_ids = [start_id]
            while level_ids:
                children_by_parent = self._child_conversation_ids_by_parent(ap_sess, level_ids)
                level_ids = [
                    child_id
                    for child_ids in children_by_parent.values()
                    for child_id in child_ids
                    if child_id not in seen_ids
                ]
                seen_ids.update(level_ids)
                ids.extend(level_ids)
            return ids

        with self._conv_session("delete_conversation_subtree") as session:
            expected_ids = subtree_ids_in(session)
            parent_id = (
                session.scalar(
                    select(SqlConversation.parent_conversation_id).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == conversation_id,
                    )
                )
                if expected_ids and liveness_enabled()
                else None
            )
        if not expected_ids:
            return False
        with self._session("delete_conversation_hosts") as session:
            host_ids = sorted(
                {
                    host_id
                    for (host_id,) in session.execute(
                        select(SqlConversationMetadata.host_id).where(
                            SqlConversationMetadata.workspace_id == current_workspace_id(),
                            SqlConversationMetadata.id.in_(expected_ids),
                            SqlConversationMetadata.host_id.is_not(None),
                        )
                    )
                    if host_id is not None
                }
            )

        if retention_guard is not None and self._conv_engine is not self._engine:
            from omnigent.server.session_archive_tables import RetentionGuardError

            raise RetentionGuardError(
                "split_database",
                "Guarded retention deletion requires a single shared database.",
            )

        if retention_guard is None:
            from omnigent.server.session_archive_tables import preflight_discussion_delete_guards

            def preflight_discussions(meta_sess: Session) -> None:
                preflight_discussion_delete_guards(meta_sess, current_workspace_id(), expected_ids)

            run_write_transaction(
                self._session_immediate,
                "delete_conversation_discussion_preflight",
                preflight_discussions,
            )

        def delete_ap(ap_sess: Session) -> tuple[list[str], dict[str, str], bool] | None:
            workspace_id = current_workspace_id()
            verified_counts: dict[str, int] | None = None
            if retention_guard is not None:
                from omnigent.server.session_archive_tables import (
                    RetentionGuardError,
                    table_for_name,
                    verify_session_rows_against_guard,
                )

                retention_guard.deleted_blob_keys.clear()
                expected_remaining = {
                    uuid_to_bytes(sid).hex() for sid in retention_guard.remaining_member_ids
                }
                lock_ids = sorted(set(retention_guard.remaining_member_ids))
                locked_stmt = (
                    select(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == workspace_id,
                        SqlConversation.id.in_(lock_ids),
                    )
                    .order_by(SqlConversation.id)
                )
                if self._engine.dialect.name != "sqlite":
                    locked_stmt = locked_stmt.with_for_update()
                locked_rows = {
                    uuid_to_bytes(c.id).hex(): c for c in ap_sess.scalars(locked_stmt).all()
                }
                norm_target = uuid_to_bytes(conversation_id).hex()
                if norm_target not in locked_rows:
                    return None
                if set(locked_rows.keys()) != expected_remaining:
                    raise RetentionGuardError("membership_changed")

                # Re-traverse the entire tree from the archive root under the conversation
                # locks so any newly attached sibling anywhere in the tree aborts deletion.
                live_root_subtree = subtree_ids_in(ap_sess, start_id=retention_guard.root_id)
                if {uuid_to_bytes(s).hex() for s in live_root_subtree} != expected_remaining:
                    raise RetentionGuardError("membership_changed")

                norm_root = uuid_to_bytes(retention_guard.root_id).hex()
                root_conv = locked_rows.get(norm_root)
                if (
                    root_conv is None
                    or not root_conv.archived
                    or root_conv.archived_at != retention_guard.expected_archived_at
                    or root_conv.archived_at >= retention_guard.cutoff
                ):
                    raise RetentionGuardError("tree_no_longer_expired")
                for sid_hex, conv_row in locked_rows.items():
                    if (
                        conv_row.archive_locked
                        or conv_row.updated_at >= retention_guard.cutoff
                        or (
                            conv_row.archived_at is not None
                            and conv_row.archived_at >= retention_guard.cutoff
                        )
                    ):
                        raise RetentionGuardError("tree_no_longer_expired")
                    expected_fence = retention_guard.expected_fences.get(sid_hex)
                    actual_fence = (conv_row.next_position, int(conv_row.archive_revision or 0))
                    if expected_fence != actual_fence:
                        raise RetentionGuardError("fence_mismatch")

                subtree_ids = subtree_ids_in(ap_sess)
                if {uuid_to_bytes(s).hex() for s in subtree_ids} != (
                    retention_guard.expected_subtree_ids
                ):
                    raise RetentionGuardError("membership_changed")

                # Verify owned & shared rows matching conversation_id under row locks and
                # capture exact row counts so subsequent DELETEs catch phantom inserts.
                verified_counts = verify_session_rows_against_guard(
                    ap_sess,
                    workspace_id,
                    conversation_id,
                    retention_guard,
                    lock_rows=(self._engine.dialect.name != "sqlite"),
                )
            else:
                row = ap_sess.get(SqlConversation, (workspace_id, conversation_id))
                if not row:
                    return None
                subtree_ids = subtree_ids_in(ap_sess)
                if set(subtree_ids) != set(expected_ids):
                    raise OmnigentError(
                        "Session tree changed during deletion; retry",
                        code=ErrorCode.CONFLICT,
                    )
            labels_by_id: dict[str, dict[str, str]] = {}
            for session_id, key, value in ap_sess.execute(
                select(
                    SqlConversationLabel.conversation_id,
                    SqlConversationLabel.key,
                    SqlConversationLabel.value,
                ).where(
                    SqlConversationLabel.workspace_id == workspace_id,
                    SqlConversationLabel.conversation_id.in_(subtree_ids),
                    SqlConversationLabel.key.in_(
                        (
                            ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY,
                            ARCHIVE_REMOVED_WORKTREE_LABEL_KEY,
                        )
                    ),
                )
            ):
                labels_by_id.setdefault(session_id, {})[key] = value
            if any(
                ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY in labels
                and ARCHIVE_REMOVED_WORKTREE_LABEL_KEY not in labels
                for labels in labels_by_id.values()
            ):
                raise OmnigentError(
                    "Worktree removal is unresolved; retry deletion after host confirmation",
                    code=ErrorCode.CONFLICT,
                )
            # Keep origin capture in the same snapshot as the existing subtree deletion.
            origin_task_ids = ap_sess.scalars(
                select(SqlConversationLabel.value).where(
                    SqlConversationLabel.workspace_id == workspace_id,
                    SqlConversationLabel.conversation_id.in_(subtree_ids),
                    SqlConversationLabel.key == SCHEDULED_TASK_ORIGIN_LABEL_KEY,
                )
            ).all()
            retained_tasks = {
                continued_sandbox_host_id(task_id, workspace_id): task_id
                for task_id in origin_task_ids
                if task_id is not None
            }
            delete_fts_by_conversation_ids(ap_sess, list(subtree_ids))
            from omnigent.server.session_archive_tables import (
                RetentionGuardError,
                delete_conversation_base_rows,
                delete_discussion_base_rows,
                delete_omnigent_base_rows,
                table_for_name,
            )

            allowed_hashes = (
                retention_guard.packed_row_hashes if retention_guard is not None else None
            )
            delete_conversation_base_rows(
                ap_sess,
                workspace_id,
                subtree_ids,
                root_conversation_id=conversation_id,
                expected_owned_counts=verified_counts,
                allowed_row_hashes=allowed_hashes,
            )
            if self._conv_engine is self._engine and retention_guard is None:
                self.search_index.delete_sessions_in_tx(ap_sess, workspace_id, subtree_ids)
            cleaned_omnigent_atomically = False
            if retention_guard is not None and verified_counts is not None:
                # Capture host_ids BEFORE deleting omnigent_conversation_metadata so
                # scheduled-task retained-sandbox markers and unused host cleanup run intact.
                ap_host_ids = ap_sess.scalars(
                    select(SqlConversationMetadata.host_id)
                    .where(
                        SqlConversationMetadata.workspace_id == workspace_id,
                        SqlConversationMetadata.id.in_(subtree_ids),
                        SqlConversationMetadata.host_id.is_not(None),
                    )
                    .distinct()
                ).all()
                ap_hosts = []
                if ap_host_ids:
                    hosts_stmt = (
                        select(SqlHost)
                        .where(
                            SqlHost.workspace_id == workspace_id,
                            SqlHost.host_id.in_(ap_host_ids),
                        )
                        .order_by(SqlHost.host_id)
                    )
                    if self._engine.dialect.name != "sqlite":
                        hosts_stmt = hosts_stmt.with_for_update()
                    ap_hosts = list(ap_sess.scalars(hosts_stmt).all())

                def _live_in_same_tx(candidates: set[str]) -> set[str]:
                    if not candidates:
                        return set()
                    live_rows = ap_sess.scalars(
                        select(SqlConversation.id).where(
                            SqlConversation.workspace_id == workspace_id,
                            SqlConversation.id.in_(list(candidates)),
                        )
                    ).all()
                    return {uuid_to_bytes(sid).hex() for sid in live_rows}

                delete_omnigent_base_rows(
                    ap_sess,
                    workspace_id,
                    subtree_ids,
                    _live_in_same_tx,
                    root_conversation_id=conversation_id,
                    preserve_host_binding=preserve_host_binding,
                    expected_owned_counts=verified_counts,
                    allowed_row_hashes=allowed_hashes,
                )

                # Delete verified file rows inside the same transaction so no file row can
                # slip in post-verification or race a concurrent restore.
                file_blob_rows = ap_sess.execute(
                    select(SqlFile.id, SqlFile.blob_key).where(
                        SqlFile.workspace_id == workspace_id,
                        SqlFile.session_id.in_(subtree_ids),
                    )
                ).all()
                retention_guard.deleted_blob_keys.update(
                    str(blob_key or file_id) for file_id, blob_key in file_blob_rows
                )
                file_del_res = cast(
                    _RowCountResult,
                    ap_sess.execute(
                        delete(SqlFile).where(
                            SqlFile.workspace_id == workspace_id,
                            SqlFile.session_id.in_(subtree_ids),
                        )
                    ),
                )
                if (file_del_res.rowcount or 0) != verified_counts.get("files", 0):
                    raise RetentionGuardError(
                        "content_changed",
                        "Phantom file row detected during guarded deletion",
                    )

                head_table = table_for_name("session_journal_heads")
                head_del_res = cast(
                    _RowCountResult,
                    ap_sess.execute(
                        delete(head_table).where(
                            head_table.c["workspace_id"] == workspace_id,
                            head_table.c["conversation_id"].in_(subtree_ids),
                        )
                    ),
                )
                if (head_del_res.rowcount or 0) != verified_counts.get("session_journal_heads", 0):
                    raise RetentionGuardError(
                        "content_changed",
                        "Phantom journal head detected during guarded deletion",
                    )

                deleted_entries = 0
                while True:
                    batch_deleted = delete_journal_entries_batch(ap_sess, subtree_ids)
                    deleted_entries += batch_deleted
                    if batch_deleted < JOURNAL_DELETE_BATCH:
                        break
                if deleted_entries != verified_counts.get("session_journal_entries", 0):
                    raise RetentionGuardError(
                        "content_changed",
                        "Phantom journal entry detected during guarded deletion",
                    )

                delete_discussion_base_rows(
                    ap_sess,
                    workspace_id,
                    subtree_ids,
                    deleted_blob_keys=retention_guard.deleted_blob_keys,
                    expected_owned_counts=verified_counts,
                )

                for host in ap_hosts:
                    task_id = retained_tasks.get(host.host_id)
                    if task_id is not None:
                        key = (
                            workspace_id,
                            "__host_lifecycle__",
                            "retained_sandbox:" + host.host_id,
                        )
                        marker = ap_sess.get(SqlPreference, key, with_for_update=True)
                        if marker is None:
                            ap_sess.add(
                                SqlPreference(
                                    workspace_id=key[0],
                                    user_id=key[1],
                                    key=key[2],
                                    value=task_id,
                                )
                            )
                        else:
                            marker.value = task_id
                if ap_hosts:
                    ap_sess.flush()
                    for host in ap_hosts:
                        delete_unused_host_in_session(ap_sess, host)

                if self.search_index.enabled:
                    snap = retention_guard.member_index_snapshot
                    expected_cold_ids = {uuid_to_bytes(sid).hex() for sid in subtree_ids}
                    if (
                        snap is None
                        or getattr(snap, "workspace_id", None) != workspace_id
                        or uuid_to_bytes(str(getattr(snap, "session_id", ""))).hex()
                        not in expected_cold_ids
                    ):
                        raise RetentionGuardError(
                            "missing_index_snapshot",
                            "Cold search index snapshot missing or mismatched for guarded delete",
                        )
                    self.search_index.mark_member_cold_in_tx(ap_sess, snap)

                cleaned_omnigent_atomically = True
            return subtree_ids, retained_tasks, cleaned_omnigent_atomically

        with ExitStack() as host_leases:
            for host_id in host_ids:
                host_leases.enter_context(self._host_admission_lease(host_id))
            ap_result = run_write_transaction(
                self._conv_session_immediate,
                "delete_conversation_rows",
                delete_ap,
            )
        if ap_result is None:
            return False
        subtree_ids, retained_tasks, cleaned_omnigent_atomically = ap_result

        def delete_metadata(session: Session, batch_ids: tuple[str, ...]) -> None:
            host_ids = session.scalars(
                select(SqlConversationMetadata.host_id)
                .where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id.in_(batch_ids),
                    SqlConversationMetadata.host_id.is_not(None),
                )
                .distinct()
            ).all()
            hosts = session.scalars(
                select(SqlHost)
                .where(
                    SqlHost.workspace_id == current_workspace_id(),
                    SqlHost.host_id.in_(host_ids),
                )
                .order_by(SqlHost.host_id)
                .with_for_update()
            ).all()
            from omnigent.server.session_archive_tables import (
                delete_discussion_base_rows,
                delete_omnigent_base_rows,
            )

            def _live_sessions(candidates: set[str]) -> set[str]:
                if not candidates:
                    return set()
                if self._conv_engine is self._engine:
                    live_rows = session.scalars(
                        select(SqlConversation.id).where(
                            SqlConversation.workspace_id == current_workspace_id(),
                            SqlConversation.id.in_(list(candidates)),
                        )
                    ).all()
                else:
                    with self._conv_session("delete_conversation_live_check") as conv_sess:
                        live_rows = conv_sess.scalars(
                            select(SqlConversation.id).where(
                                SqlConversation.workspace_id == current_workspace_id(),
                                SqlConversation.id.in_(list(candidates)),
                            )
                        ).all()
                return {uuid_to_bytes(sid).hex() for sid in live_rows}

            if not cleaned_omnigent_atomically:
                delete_omnigent_base_rows(
                    session,
                    current_workspace_id(),
                    batch_ids,
                    _live_sessions,
                    root_conversation_id=conversation_id,
                    preserve_host_binding=preserve_host_binding,
                )
                delete_discussion_base_rows(
                    session,
                    current_workspace_id(),
                    batch_ids,
                    deleted_blob_keys=deleted_blob_keys_out,
                )

            for host in hosts:
                task_id = retained_tasks.get(host.host_id)
                if task_id is not None:
                    key = (
                        current_workspace_id(),
                        "__host_lifecycle__",
                        "retained_sandbox:" + host.host_id,
                    )
                    marker = session.get(SqlPreference, key, with_for_update=True)
                    if marker is None:
                        session.add(
                            SqlPreference(
                                workspace_id=key[0],
                                user_id=key[1],
                                key=key[2],
                                value=task_id,
                            )
                        )
                    else:
                        marker.value = task_id
            session.flush()
            for host in hosts:
                delete_unused_host_in_session(session, host)

        if not cleaned_omnigent_atomically:
            for batch_ids in batched(subtree_ids, _DELETE_METADATA_BATCH_SIZE):
                run_write_transaction(
                    self._session_immediate,
                    "delete_conversation_metadata",
                    lambda session, batch=batch_ids: delete_metadata(session, batch),
                )
            self._delete_session_journals(subtree_ids)

        if parent_id is not None:
            note_liveness_edge(parent_id)
        return True

    def _delete_session_journals(self, conversation_ids: list[str]) -> None:
        """Delete the sessions' journals, at most one batch of entries per transaction.

        Heads go first, so an append racing the deletion finds its session gone.
        """
        for batch_ids in batched(conversation_ids, _DELETE_METADATA_BATCH_SIZE):
            run_write_transaction(
                self._session_immediate,
                "delete_session_journal_heads",
                lambda session, batch=batch_ids: delete_journal_heads(session, batch),
            )
            while (
                run_write_transaction(
                    self._session_immediate,
                    "delete_session_journal_entries",
                    lambda session, batch=batch_ids: delete_journal_entries_batch(session, batch),
                )
                == JOURNAL_DELETE_BATCH
            ):
                pass
