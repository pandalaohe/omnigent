"""Ownership registry for every SQLAlchemy table touched by session pack/delete.

Every table registered on :class:`ConversationBase` or :class:`OmnigentBase`
must appear in either :data:`SESSION_TABLES` or :data:`NOT_SESSION_SCOPED`.
Both cold-archive packing and session deletion read the same selectors and
dispositions from this module.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from sqlalchemy import ColumnElement, Table, and_, delete, func, or_, select, update
from sqlalchemy.orm import Session

# Ensure every model module registers its tables on the declarative bases.
from omnigent.db import check_handback_models as _check_handback_models  # noqa: F401
from omnigent.db import discussion_models as _discussion_models  # noqa: F401
from omnigent.db import subagent_retry as _subagent_retry  # noqa: F401
from omnigent.db.db_models import (
    ConversationBase,
    OmnigentBase,
    SqlConversation,
    SqlSubtreeCancelOp,
    SqlSubtreeCancelTarget,
    uuid_to_bytes,
)
from omnigent.errors import ErrorCode, OmnigentError

TableDisposition = Literal["owned", "shared", "reference", "stays"]
TableBase = Literal["conversation", "omnigent"]

CONVERSATION_TRANSIENT_CLAIM_COLUMNS: frozenset[str] = frozenset(
    {
        "deletion_claim_token",
        "deletion_claimed_at",
        "archive_close_claim_token",
        "archive_close_claimed_at",
    }
)


class RetentionGuardError(OmnigentError):
    """Raised when a retention deletion guard detects concurrent state drift."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(
            message or f"Session retention guard failed: {reason}",
            code=ErrorCode.CONFLICT,
        )


@dataclass(frozen=True)
class RetentionDeleteGuard:
    """Fences, membership, and owned-row digests enforced inside deletion."""

    root_id: str
    expected_subtree_ids: frozenset[str]
    remaining_member_ids: tuple[str, ...]
    expected_fences: dict[str, tuple[int | None, int]]
    expected_archived_at: int
    cutoff: int
    expected_owned_digest: str
    packed_row_hashes: frozenset[str]
    deleted_blob_keys: set[str] = field(default_factory=set)
    io_lock_factory: Callable[[], AbstractContextManager[None]] | None = None
    member_index_snapshot: Any | None = None


@dataclass(frozen=True)
class TableRule:
    """Pack and delete policy for one session-related table."""

    selectors: tuple[str, ...]
    disposition: TableDisposition
    base: TableBase
    string_id: bool = False
    delete_via_file_store: bool = False
    delete_via_journal_store: bool = False
    delete_via_discussion_store: bool = False
    skip_active_cancel: bool = False


SESSION_TABLES: dict[str, TableRule] = {
    # ── ConversationBase ──────────────────────────────────────────────────
    "conversations": TableRule(
        selectors=("id",),
        disposition="owned",
        base="conversation",
    ),
    "conversation_items": TableRule(
        selectors=("conversation_id",),
        disposition="owned",
        base="conversation",
    ),
    "conversation_labels": TableRule(
        selectors=("conversation_id",),
        disposition="owned",
        base="conversation",
    ),
    "cli_release_intents": TableRule(
        selectors=("root_session_id", "target_session_id"),
        disposition="owned",
        base="conversation",
    ),
    "detached_cards": TableRule(
        selectors=("session_id",),
        disposition="owned",
        base="conversation",
    ),
    "session_successions": TableRule(
        selectors=("old_id", "new_id"),
        disposition="shared",
        base="conversation",
    ),
    "subtree_cancel_ops": TableRule(
        selectors=("root_id",),
        disposition="owned",
        base="conversation",
        skip_active_cancel=True,
    ),
    "subtree_cancel_targets": TableRule(
        selectors=("root_id", "target_id", "parent_id", "owner_id"),
        disposition="shared",
        base="conversation",
        skip_active_cancel=True,
    ),
    # ── OmnigentBase (owned / shared) ─────────────────────────────────────
    "omnigent_conversation_metadata": TableRule(
        selectors=("id",),
        disposition="owned",
        base="omnigent",
    ),
    "comments": TableRule(
        selectors=("conversation_id",),
        disposition="owned",
        base="omnigent",
    ),
    "policies": TableRule(
        selectors=("session_id",),
        disposition="owned",
        base="omnigent",
    ),
    "session_permissions": TableRule(
        selectors=("conversation_id",),
        disposition="owned",
        base="omnigent",
    ),
    "files": TableRule(
        selectors=("session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_file_store=True,
    ),
    "session_journal_entries": TableRule(
        selectors=("conversation_id",),
        disposition="owned",
        base="omnigent",
        delete_via_journal_store=True,
    ),
    "session_journal_heads": TableRule(
        selectors=("conversation_id",),
        disposition="owned",
        base="omnigent",
        delete_via_journal_store=True,
    ),
    "session_handoffs": TableRule(
        selectors=("sender_session_id", "receiver_session_id"),
        disposition="shared",
        base="omnigent",
    ),
    "session_peer_messages": TableRule(
        selectors=("sender_session_id", "receiver_session_id"),
        disposition="shared",
        base="omnigent",
    ),
    "annotation_captures": TableRule(
        selectors=("session_id",),
        disposition="owned",
        base="omnigent",
    ),
    "annotation_receipts": TableRule(
        selectors=("session_id",),
        disposition="owned",
        base="omnigent",
    ),
    "inbox_items": TableRule(
        selectors=("source_session_id",),
        disposition="owned",
        base="omnigent",
    ),
    "usage_turn_admissions": TableRule(
        selectors=("session_id",),
        disposition="owned",
        base="omnigent",
        string_id=True,
    ),
    "subagent_retry_controls": TableRule(
        selectors=("child_id",),
        disposition="owned",
        base="omnigent",
    ),
    "subagent_retry_inputs": TableRule(
        selectors=("target_id",),
        disposition="owned",
        base="omnigent",
    ),
    # ── OmnigentBase (discussions — starter-owned + focus/release stays) ─
    "discussions": TableRule(
        selectors=("starting_session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    "discussion_seats": TableRule(
        selectors=("starting_session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    "discussion_wakes": TableRule(
        selectors=("starting_session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    "discussion_contributions": TableRule(
        selectors=("starting_session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    "discussion_evidence": TableRule(
        selectors=("starting_session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    "discussion_asks": TableRule(
        selectors=("starting_session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    "discussion_late_submissions": TableRule(
        selectors=("starting_session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    "discussion_active_starters": TableRule(
        selectors=("starting_session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    "discussion_active_seats": TableRule(
        selectors=("session_id",),
        disposition="owned",
        base="omnigent",
        delete_via_discussion_store=True,
    ),
    # ── OmnigentBase (reference — may point at a cold session) ────────────
    "annotation_receivers": TableRule(
        selectors=("session_id",),
        disposition="reference",
        base="omnigent",
    ),
    "scheduled_tasks": TableRule(
        selectors=("last_run_conversation_id", "session_id", "source_session_id"),
        disposition="reference",
        base="omnigent",
    ),
    "scheduled_task_runs": TableRule(
        selectors=("conversation_id",),
        disposition="reference",
        base="omnigent",
    ),
    "scheduled_run_lead_notices": TableRule(
        selectors=("conversation_id",),
        disposition="reference",
        base="omnigent",
    ),
    "workflows": TableRule(
        selectors=("planning_session_id",),
        disposition="reference",
        base="omnigent",
    ),
    # Ticket-board and role rows belong to their project: the ticket store drops them
    # with the ticket, and a session id on them is a record of who acted, not ownership.
    "project_ticket_events": TableRule(
        selectors=("session_id",),
        disposition="reference",
        base="omnigent",
    ),
    "project_ticket_sessions": TableRule(
        selectors=("session_id",),
        disposition="reference",
        base="omnigent",
    ),
    "project_identities": TableRule(
        selectors=("active_session_id", "created_by_session_id"),
        disposition="reference",
        base="omnigent",
    ),
    # ── OmnigentBase (stays — aggregates, task board, memories) ───────────
    "memories": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "session_search_index": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_sources": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_items": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_history": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_close_hours": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_scope_counts": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_project_counts": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_session_tasks": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_work_labels": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_item_work_labels": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_files": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_file_counts": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_file_series_counts": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "user_daily_cost": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_hours": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_hour_agents": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_project_days": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_project_day_sessions": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_account_relations": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_feeds": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_units": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_call_allocations": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_events": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_cutover_holds": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_cutover_receipts": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_account_binding_revisions": TableRule(
        selectors=(), disposition="stays", base="omnigent"
    ),
    "usage_account_binding_activation": TableRule(
        selectors=(), disposition="stays", base="omnigent"
    ),
    "usage_route_attestations": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_producers": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_price_evidence": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_price_aliases": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_speed_points": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_source_status": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_source_events": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_request_rows": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_request_hours": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_price_overrides": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_pricing_defaults": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_pricing_cards": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_quota_closings": TableRule(selectors=(), disposition="stays", base="omnigent"),
    # Discussion release obligations and held inputs must remain intact across archive
    # or deletion until focus_state reaches "open" and ordered replay finishes.
    "discussion_held_inputs": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "discussion_release_obligations": TableRule(
        selectors=(), disposition="stays", base="omnigent"
    ),
}

NOT_SESSION_SCOPED: frozenset[str] = frozenset(
    {
        "users",
        "account_tokens",
        "user_api_keys",
        "device_grants",
        "connections",
        "preferences",
        "agents",
        "custom_agents",
        "global_instruction_revisions",
        "hosts",
        "host_model_catalog_cache",
        "projects",
        "project_repositories",
        "project_host_bindings",
        "project_host_entries",
        "project_tickets",
        "project_shares",
        # Beta Factory documents, event streams and worker leases are project-scoped and
        # carry session ids only inside their payloads; their own purge jobs drop them.
        "beta_factory_docs",
        "beta_factory_events",
        "beta_factory_queue",
        "workflow_shares",
        "scheduled_task_shares",
        "annotation_grant_owners",
        "inbox_system_owners",
        "task_board_attention",
        "task_board_attention_events",
        "task_board_follows",
        "task_board_asks",
        "task_board_ask_links",
        "task_board_acceptance_offers",
        "task_board_organizer_queue",
        "attention_reminders",
        "attention_deliveries",
        "check_handback_cases",
        "check_handback_defaults",
        "check_handback_watches",
        "check_handback_deliveries",
    }
)

PACKED_TABLE_ORDER: tuple[str, ...] = tuple(
    name for name, rule in SESSION_TABLES.items() if rule.disposition in ("owned", "shared")
)


def all_base_tables() -> dict[str, Table]:
    """Return every SQLAlchemy table registered on both declarative bases."""
    return {**ConversationBase.metadata.tables, **OmnigentBase.metadata.tables}


def table_for_name(name: str) -> Table:
    """Resolve *name* from ``ConversationBase`` or ``OmnigentBase``."""
    rule = SESSION_TABLES[name]
    metadata = ConversationBase.metadata if rule.base == "conversation" else OmnigentBase.metadata
    return metadata.tables[name]


def _normalize_id(value: str) -> str:
    """Normalize a conversation id to its bare 32-char lowercase hex form."""
    try:
        return uuid_to_bytes(value).hex()
    except ValueError:
        return value


def session_id_match_values(session_ids: Sequence[str], *, string_id: bool) -> list[str]:
    """Return bind values matching *session_ids* for either ``Uuid16`` or ``String`` columns."""
    if not string_id:
        return list(dict.fromkeys(session_ids))
    values: list[str] = []
    seen: set[str] = set()
    for raw in session_ids:
        candidates = [raw]
        normalized = _normalize_id(raw)
        if normalized != raw:
            candidates.append(normalized)
        prefixed = f"conv_{normalized}"
        if len(normalized) == 32 and prefixed not in candidates:
            candidates.append(prefixed)
        for candidate in candidates:
            if candidate not in seen:
                seen.add(candidate)
                values.append(candidate)
    return values


def table_match_predicate(
    table: Table,
    rule: TableRule,
    workspace_id: int,
    session_ids: Sequence[str],
) -> ColumnElement[bool]:
    """Build the workspace-scoped WHERE predicate selecting a table's rows for *session_ids*."""
    match_values = session_id_match_values(session_ids, string_id=rule.string_id)
    clauses = [table.c[col].in_(match_values) for col in rule.selectors]
    selector_clause = clauses[0] if len(clauses) == 1 else or_(*clauses)
    return and_(table.c["workspace_id"] == workspace_id, selector_clause)


def _delete_shared_table_rows(
    session: Session,
    table: Table,
    rule: TableRule,
    workspace_id: int,
    session_ids: Sequence[str],
    live_session_lookup: Callable[[set[str]], set[str]],
    *,
    extra_predicate: ColumnElement[bool] | None = None,
    allowed_row_hashes: frozenset[str] | None = None,
) -> int:
    """Delete rows from a ``shared`` table only when every referenced session is gone."""
    pk_cols = list(table.primary_key.columns)
    predicate = table_match_predicate(table, rule, workspace_id, session_ids)
    if extra_predicate is not None:
        predicate = and_(predicate, extra_predicate)
    if allowed_row_hashes is not None:
        rows = session.execute(select(table).where(predicate)).mappings().all()
    else:
        selector_cols = [table.c[col] for col in rule.selectors]
        query_cols = list(dict.fromkeys([*pk_cols, *selector_cols]))
        rows = session.execute(select(*query_cols).where(predicate)).mappings().all()
    if not rows:
        return 0
    if allowed_row_hashes is not None:
        for row in rows:
            if canonical_row_hash(table.name, dict(row)) not in allowed_row_hashes:
                raise RetentionGuardError(
                    "content_changed",
                    f"Shared row in {table.name} changed before deletion",
                )
    referenced: set[str] = set()
    for row in rows:
        for col in rule.selectors:
            value = row[col]
            if isinstance(value, str) and value:
                referenced.add(_normalize_id(value))
    live_ids = live_session_lookup(referenced) if referenced else set()
    deletable_pks: list[dict[str, Any]] = []
    for row in rows:
        still_live = False
        for col in rule.selectors:
            value = row[col]
            if isinstance(value, str) and value and _normalize_id(value) in live_ids:
                still_live = True
                break
        if not still_live:
            deletable_pks.append({col.name: row[col.name] for col in pk_cols})
    deleted = 0
    for pk_values in deletable_pks:
        pk_clause = and_(*(col == pk_values[col.name] for col in pk_cols))
        result = cast(Any, session.execute(delete(table).where(pk_clause)))
        deleted += result.rowcount or 0
    return deleted


def _canonical_encode_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return {"$b": bytes(value).hex()}
    if isinstance(value, dict):
        return {str(k): _canonical_encode_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_encode_value(item) for item in value]
    return value


_LIVENESS_PROJECTION_COLUMNS = frozenset(
    {
        "liveness_state",
        "idle_since",
        "next_wake_at",
        "child_idle_until",
        "child_next_wake_at",
        "liveness_owner_id",
        "liveness_root_id",
        "liveness_archived",
        "liveness_last_activity",
        "liveness_seeded",
    }
)


def canonical_row_hash(table_name: str, row: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest for one packed table row.

    Transient deletion/archive-close claim columns on ``conversations`` are
    excluded so acquiring a deletion claim does not perturb the packed digest.
    Liveness projections are excluded so deleting a child can update a surviving
    parent without invalidating that parent's packed content.
    """
    if table_name == "conversations":
        excluded = CONVERSATION_TRANSIENT_CLAIM_COLUMNS
    elif table_name == "omnigent_conversation_metadata":
        excluded = _LIVENESS_PROJECTION_COLUMNS
    else:
        excluded = frozenset()
    cleaned: dict[str, Any] = {}
    for key, value in row.items():
        if key in excluded:
            continue
        cleaned[key] = _canonical_encode_value(value)
    payload = f"{table_name}\0" + json.dumps(
        cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def combine_row_hashes(hashes: Sequence[str]) -> str:
    """Combine a multiset of canonical row hashes into one order-independent digest."""
    joined = "\n".join(sorted(hashes))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def compute_digests_from_table_rows(
    table_rows: Mapping[str, Sequence[Mapping[str, Any]]],
    member_ids: Sequence[str],
) -> tuple[dict[str, str], frozenset[str]]:
    """Compute per-member single-selector digests and all packed row hashes."""
    norm_members = [_normalize_id(sid) for sid in member_ids]
    per_member: dict[str, list[str]] = {sid: [] for sid in norm_members}
    all_hashes: set[str] = set()
    for table_name in PACKED_TABLE_ORDER:
        rule = SESSION_TABLES[table_name]
        rows = table_rows.get(table_name)
        if not rows:
            continue
        single_selector = rule.selectors[0] if len(rule.selectors) == 1 else None
        for row in rows:
            row_hash = canonical_row_hash(table_name, dict(row))
            all_hashes.add(row_hash)
            if single_selector is not None:
                raw_sid = row.get(single_selector)
                if isinstance(raw_sid, str) and raw_sid:
                    norm_sid = _normalize_id(raw_sid)
                    if norm_sid in per_member:
                        per_member[norm_sid].append(row_hash)
    digests = {sid: combine_row_hashes(hashes) for sid, hashes in per_member.items()}
    return digests, frozenset(all_hashes)


def verify_session_rows_against_guard(
    session: Session,
    workspace_id: int,
    session_id: str,
    guard: RetentionDeleteGuard,
    *,
    lock_rows: bool,
) -> dict[str, int]:
    """Verify every packed table row for *session_id* matches *guard* inside a transaction.

    Returns exact verified row counts per table so subsequent ``DELETE``
    statements can reject any phantom row inserted between scan and delete.
    """
    live_single_hashes: list[str] = []
    verified_counts: dict[str, int] = {}
    for table_name in PACKED_TABLE_ORDER:
        rule = SESSION_TABLES[table_name]
        table = table_for_name(table_name)
        stmt = select(table).where(table_match_predicate(table, rule, workspace_id, [session_id]))
        if lock_rows:
            stmt = stmt.with_for_update()
        rows = session.execute(stmt).mappings().all()
        verified_counts[table_name] = len(rows)
        is_single = len(rule.selectors) == 1
        for row in rows:
            row_hash = canonical_row_hash(table_name, dict(row))
            if is_single:
                live_single_hashes.append(row_hash)
            elif row_hash not in guard.packed_row_hashes:
                raise RetentionGuardError(
                    "content_changed",
                    f"Shared or multi-selector row in {table_name} changed after packing",
                )
    actual_digest = combine_row_hashes(live_single_hashes)
    if actual_digest != guard.expected_owned_digest:
        raise RetentionGuardError(
            "content_changed",
            f"Owned rows for session {session_id} changed after packing",
        )
    return verified_counts


def delete_conversation_base_rows(
    ap_sess: Session,
    workspace_id: int,
    subtree_ids: Sequence[str],
    *,
    root_conversation_id: str | None = None,
    expected_owned_counts: Mapping[str, int] | None = None,
    allowed_row_hashes: frozenset[str] | None = None,
) -> None:
    """Delete every ``ConversationBase`` row owned by *subtree_ids* per :data:`SESSION_TABLES`.

    Deletes ``conversations`` before ``shared`` tables (including settled
    ``subtree_cancel_targets``) so shared-row liveness checks see only
    surviving sessions as live while active cancel operations stay untouched.
    When *expected_owned_counts* is provided, every owned-table ``DELETE``
    asserts its exact rowcount so phantom inserts roll back the transaction.
    """
    if not subtree_ids:
        return
    target_table = table_for_name("subtree_cancel_targets")
    target_rule = SESSION_TABLES["subtree_cancel_targets"]
    candidate_targets = (
        ap_sess.execute(
            select(target_table).where(
                table_match_predicate(target_table, target_rule, workspace_id, subtree_ids)
            )
        )
        .mappings()
        .all()
    )
    if allowed_row_hashes is not None:
        for row in candidate_targets:
            if canonical_row_hash("subtree_cancel_targets", dict(row)) not in allowed_row_hashes:
                raise RetentionGuardError(
                    "content_changed",
                    "Shared row in subtree_cancel_targets changed before deletion",
                )
    settled_ops = ap_sess.execute(
        select(SqlSubtreeCancelOp.root_id, SqlSubtreeCancelOp.root_generation).where(
            SqlSubtreeCancelOp.workspace_id == workspace_id,
            SqlSubtreeCancelOp.root_id.in_(subtree_ids),
            SqlSubtreeCancelOp.state != "active",
        )
    ).all()
    target_op_roots = {
        str(row["root_id"]) for row in candidate_targets if isinstance(row.get("root_id"), str)
    }
    active_ops: set[tuple[str, int]] = set()
    if target_op_roots:
        for active_root_id, active_root_gen in ap_sess.execute(
            select(SqlSubtreeCancelOp.root_id, SqlSubtreeCancelOp.root_generation).where(
                SqlSubtreeCancelOp.workspace_id == workspace_id,
                SqlSubtreeCancelOp.root_id.in_(list(target_op_roots)),
                SqlSubtreeCancelOp.state == "active",
            )
        ).all():
            active_ops.add((_normalize_id(active_root_id), int(active_root_gen)))

    # Owned conversation-base tables (except conversations and cancel tables).
    for name, rule in SESSION_TABLES.items():
        if rule.base != "conversation" or rule.disposition != "owned":
            continue
        if name == "conversations" or rule.skip_active_cancel:
            continue
        table = table_for_name(name)
        res = cast(
            Any,
            ap_sess.execute(
                delete(table).where(table_match_predicate(table, rule, workspace_id, subtree_ids))
            ),
        )
        if expected_owned_counts is not None:
            actual = res.rowcount or 0
            expected = expected_owned_counts.get(name, 0)
            if actual != expected:
                raise RetentionGuardError(
                    "content_changed",
                    f"Phantom write detected in {name} during deletion ({actual} != {expected})",
                )

    # Delete the conversation rows themselves so shared-table live checks see them gone.
    conv_table = table_for_name("conversations")
    deleted_convs = 0
    if root_conversation_id is not None:
        other_res = cast(
            Any,
            ap_sess.execute(
                delete(conv_table).where(
                    conv_table.c["workspace_id"] == workspace_id,
                    conv_table.c["id"].in_(subtree_ids),
                    conv_table.c["id"] != root_conversation_id,
                )
            ),
        )
        deleted_convs += other_res.rowcount or 0
        root_row = ap_sess.get(SqlConversation, (workspace_id, root_conversation_id))
        if root_row is not None:
            ap_sess.delete(root_row)
            deleted_convs += 1
        ap_sess.flush()
    else:
        all_res = cast(
            Any,
            ap_sess.execute(
                delete(conv_table).where(
                    conv_table.c["workspace_id"] == workspace_id,
                    conv_table.c["id"].in_(subtree_ids),
                )
            ),
        )
        deleted_convs += all_res.rowcount or 0
        ap_sess.flush()
    if expected_owned_counts is not None:
        expected_convs = expected_owned_counts.get("conversations", 0)
        if deleted_convs != expected_convs:
            raise RetentionGuardError(
                "content_changed",
                f"Conversation count changed ({deleted_convs} != {expected_convs})",
            )

    def _live_in_ap(candidates: set[str]) -> set[str]:
        if not candidates:
            return set()
        rows = ap_sess.scalars(
            select(SqlConversation.id).where(
                SqlConversation.workspace_id == workspace_id,
                SqlConversation.id.in_(list(candidates)),
            )
        ).all()
        return {_normalize_id(sid) for sid in rows}

    # Settled subtree_cancel_targets obey the shared-row liveness predicate across all refs.
    ops_to_check: set[tuple[str, int]] = {
        (str(settled_root_id), int(settled_root_gen))
        for settled_root_id, settled_root_gen in settled_ops
    }
    if candidate_targets:
        settled_targets = [
            row
            for row in candidate_targets
            if (_normalize_id(str(row["root_id"])), int(row["root_generation"])) not in active_ops
        ]
        if settled_targets:
            ref_candidates: set[str] = set()
            for row in settled_targets:
                for col in target_rule.selectors:
                    val = row.get(col)
                    if isinstance(val, str) and val:
                        ref_candidates.add(val)
            live_target_refs = _live_in_ap(ref_candidates)
            pk_cols = list(target_table.primary_key.columns)
            for row in settled_targets:
                still_live = any(
                    isinstance(row.get(col), str)
                    and bool(row.get(col))
                    and _normalize_id(str(row[col])) in live_target_refs
                    for col in target_rule.selectors
                )
                if not still_live:
                    pk_clause = and_(*(col == row[col.name] for col in pk_cols))
                    ap_sess.execute(delete(target_table).where(pk_clause))
                    op_root = str(row["root_id"])
                    if _normalize_id(op_root) not in live_target_refs:
                        ops_to_check.add((op_root, int(row["root_generation"])))

    # Delete settled subtree_cancel_ops once their root is gone and no targets remain.
    for settled_root_id, settled_root_gen in ops_to_check:
        remaining_target = ap_sess.execute(
            select(SqlSubtreeCancelTarget.target_id)
            .where(
                SqlSubtreeCancelTarget.workspace_id == workspace_id,
                SqlSubtreeCancelTarget.root_id == settled_root_id,
                SqlSubtreeCancelTarget.root_generation == settled_root_gen,
            )
            .limit(1)
        ).first()
        if remaining_target is None:
            ap_sess.execute(
                delete(SqlSubtreeCancelOp).where(
                    SqlSubtreeCancelOp.workspace_id == workspace_id,
                    SqlSubtreeCancelOp.root_id == settled_root_id,
                    SqlSubtreeCancelOp.root_generation == settled_root_gen,
                    SqlSubtreeCancelOp.state != "active",
                )
            )

    # Shared conversation-base tables (e.g. session_successions).
    for name, rule in SESSION_TABLES.items():
        if rule.base != "conversation" or rule.disposition != "shared":
            continue
        if rule.skip_active_cancel:
            continue
        table = table_for_name(name)
        _delete_shared_table_rows(
            ap_sess,
            table,
            rule,
            workspace_id,
            subtree_ids,
            _live_in_ap,
            allowed_row_hashes=allowed_row_hashes,
        )


def delete_omnigent_base_rows(
    meta_sess: Session,
    workspace_id: int,
    batch_ids: Sequence[str],
    live_session_lookup: Callable[[set[str]], set[str]],
    *,
    root_conversation_id: str | None = None,
    preserve_host_binding: str | None = None,
    expected_owned_counts: Mapping[str, int] | None = None,
    allowed_row_hashes: frozenset[str] | None = None,
) -> None:
    """Delete every ``OmnigentBase`` row owned by *batch_ids* per :data:`SESSION_TABLES`.

    ``files`` and ``session_journal_*`` keep their dedicated batched/blob cleanup
    paths; ``omnigent_conversation_metadata`` preserves *preserve_host_binding*
    when requested. When *expected_owned_counts* is supplied, every owned-table
    ``DELETE`` checks its rowcount so phantom inserts roll back the transaction.
    """
    if not batch_ids:
        return
    for name, rule in SESSION_TABLES.items():
        if rule.base != "omnigent":
            continue
        if rule.disposition not in ("owned", "shared"):
            continue
        if (
            rule.delete_via_file_store
            or rule.delete_via_journal_store
            or rule.delete_via_discussion_store
        ):
            continue
        table = table_for_name(name)
        if name == "omnigent_conversation_metadata":
            stmt = delete(table).where(table_match_predicate(table, rule, workspace_id, batch_ids))
            if preserve_host_binding is not None and root_conversation_id is not None:
                stmt = stmt.where(
                    or_(
                        table.c["id"] != root_conversation_id,
                        table.c["host_id"].is_(None),
                        table.c["host_id"] != preserve_host_binding,
                    )
                )
            res = cast(Any, meta_sess.execute(stmt))
            if expected_owned_counts is not None and preserve_host_binding is None:
                actual = res.rowcount or 0
                expected = expected_owned_counts.get(name, 0)
                if actual != expected:
                    raise RetentionGuardError(
                        "content_changed",
                        f"Phantom write in {name} ({actual} != {expected})",
                    )
        elif rule.disposition == "owned":
            res = cast(
                Any,
                meta_sess.execute(
                    delete(table).where(
                        table_match_predicate(table, rule, workspace_id, batch_ids)
                    )
                ),
            )
            if expected_owned_counts is not None:
                actual = res.rowcount or 0
                expected = expected_owned_counts.get(name, 0)
                if actual != expected:
                    raise RetentionGuardError(
                        "content_changed",
                        f"Phantom write in {name} ({actual} != {expected})",
                    )
        else:
            _delete_shared_table_rows(
                meta_sess,
                table,
                rule,
                workspace_id,
                batch_ids,
                live_session_lookup,
                allowed_row_hashes=allowed_row_hashes,
            )


def preflight_discussion_delete_guards(
    meta_sess: Session,
    workspace_id: int,
    batch_ids: Sequence[str],
    *,
    expected_owned_counts: Mapping[str, int] | None = None,
) -> tuple[list[str], list[str]]:
    """Fence discussion writes and check seat/obligation/writer guards before deleting."""
    norm_sids = [_normalize_id(sid) for sid in batch_ids]
    if not norm_sids:
        return [], []

    from omnigent.db.discussion_models import (
        SqlDiscussion,
        SqlDiscussionActiveSeat,
        SqlDiscussionContribution,
        SqlDiscussionEvidence,
        SqlDiscussionReleaseObligation,
    )

    now_ms = int(time.time() * 1000)
    # Collect discussions owned by the deleted session subtree.
    owned_disc_ids = list(
        meta_sess.scalars(
            select(SqlDiscussion.id).where(
                SqlDiscussion.workspace_id == workspace_id,
                SqlDiscussion.starting_session_id.in_(norm_sids),
            )
        ).all()
    )

    # A reused member seat belonging to an active discussion owned by another starter
    # must NOT drop its SqlDiscussionActiveSeat guard or delete starter-owned rows.
    foreign_stmt = select(SqlDiscussionActiveSeat.discussion_id).where(
        SqlDiscussionActiveSeat.workspace_id == workspace_id,
        SqlDiscussionActiveSeat.session_id.in_(norm_sids),
    )
    if owned_disc_ids:
        foreign_stmt = foreign_stmt.where(
            ~SqlDiscussionActiveSeat.discussion_id.in_(owned_disc_ids)
        )
    foreign_active = meta_sess.scalar(foreign_stmt.limit(1))
    if foreign_active is not None:
        raise RetentionGuardError(
            "content_changed",
            "Session is an active seat in another starter's discussion; adjourn before deleting",
        )

    # Refuse deletion if any obligation touching these sessions or owned discussions is < OPEN.
    unresolved_session = meta_sess.scalar(
        select(SqlDiscussionReleaseObligation.session_id)
        .where(
            SqlDiscussionReleaseObligation.workspace_id == workspace_id,
            SqlDiscussionReleaseObligation.session_id.in_(norm_sids),
            SqlDiscussionReleaseObligation.focus_state != 3,
        )
        .limit(1)
    )
    if unresolved_session is not None:
        raise RetentionGuardError(
            "content_changed",
            "Session has unresolved discussion release obligations; drain before deleting",
        )

    if not owned_disc_ids:
        if expected_owned_counts is not None:
            for tbl in (
                "discussions",
                "discussion_seats",
                "discussion_wakes",
                "discussion_contributions",
                "discussion_evidence",
                "discussion_asks",
                "discussion_late_submissions",
                "discussion_active_starters",
                "discussion_active_seats",
            ):
                if expected_owned_counts.get(tbl, 0) != 0:
                    raise RetentionGuardError(
                        "content_changed",
                        f"Phantom write in {tbl} (0 != {expected_owned_counts.get(tbl, 0)})",
                    )
        return norm_sids, []

    # 1. Fence new writes on owned discussions first.
    meta_sess.execute(
        update(SqlDiscussion)
        .where(
            SqlDiscussion.workspace_id == workspace_id,
            SqlDiscussion.id.in_(owned_disc_ids),
        )
        .values(
            delete_fenced_at=func.coalesce(SqlDiscussion.delete_fenced_at, now_ms),
            updated_at=now_ms,
        )
    )

    # 2. Refuse deletion while any owned discussion has unresolved obligations (< OPEN = 3).
    unresolved = meta_sess.scalar(
        select(SqlDiscussionReleaseObligation.session_id)
        .where(
            SqlDiscussionReleaseObligation.workspace_id == workspace_id,
            SqlDiscussionReleaseObligation.discussion_id.in_(owned_disc_ids),
            SqlDiscussionReleaseObligation.focus_state != 3,
        )
        .limit(1)
    )
    if unresolved is not None:
        raise RetentionGuardError(
            "content_changed",
            "Discussion has unresolved release obligations; wait for release before deleting",
        )

    # 3. Wait for any in-flight WRITING evidence or contribution artifact writers to settle.
    writing_ev = meta_sess.scalar(
        select(SqlDiscussionEvidence.ev_num)
        .where(
            SqlDiscussionEvidence.workspace_id == workspace_id,
            SqlDiscussionEvidence.discussion_id.in_(owned_disc_ids),
            SqlDiscussionEvidence.artifact_state == 1,
        )
        .limit(1)
    )
    writing_contrib = meta_sess.scalar(
        select(SqlDiscussionContribution.id)
        .where(
            SqlDiscussionContribution.workspace_id == workspace_id,
            SqlDiscussionContribution.discussion_id.in_(owned_disc_ids),
            SqlDiscussionContribution.artifact_state == 1,
        )
        .limit(1)
    )
    if writing_ev is not None or writing_contrib is not None:
        raise RetentionGuardError(
            "content_changed",
            "Discussion artifact upload still in progress; retry deletion after settlement",
        )
    return norm_sids, owned_disc_ids


def delete_discussion_base_rows(
    meta_sess: Session,
    workspace_id: int,
    batch_ids: Sequence[str],
    *,
    deleted_blob_keys: set[str] | None = None,
    expected_owned_counts: Mapping[str, int] | None = None,
    batch_limit: int = 200,
) -> None:
    """Fence, verify release/writer settlement, collect blob keys, and delete discussion rows."""
    if not batch_ids:
        return

    from omnigent.db.discussion_models import (
        SqlDiscussion,
        SqlDiscussionActiveSeat,
        SqlDiscussionActiveStarter,
        SqlDiscussionAsk,
        SqlDiscussionContribution,
        SqlDiscussionEvidence,
        SqlDiscussionLateSubmission,
        SqlDiscussionSeat,
        SqlDiscussionWake,
    )

    _norm_sids, owned_disc_ids = preflight_discussion_delete_guards(
        meta_sess,
        workspace_id,
        batch_ids,
        expected_owned_counts=expected_owned_counts,
    )
    if not owned_disc_ids:
        return

    # 4. Mark evidence + contributions DELETING and collect blob keys in bounded batches.
    actual_counts: dict[str, int] = {}
    ev_deleted = 0
    while True:
        rows = meta_sess.execute(
            select(
                SqlDiscussionEvidence.discussion_id,
                SqlDiscussionEvidence.ev_num,
                SqlDiscussionEvidence.full_artifact_key,
            )
            .where(
                SqlDiscussionEvidence.workspace_id == workspace_id,
                SqlDiscussionEvidence.discussion_id.in_(owned_disc_ids),
            )
            .limit(batch_limit)
        ).all()
        if not rows:
            break
        for did, ev_num, key in rows:
            if deleted_blob_keys is not None and key:
                deleted_blob_keys.add(str(key))
            res = cast(
                Any,
                meta_sess.execute(
                    delete(SqlDiscussionEvidence).where(
                        SqlDiscussionEvidence.workspace_id == workspace_id,
                        SqlDiscussionEvidence.discussion_id == did,
                        SqlDiscussionEvidence.ev_num == ev_num,
                    )
                ),
            )
            ev_deleted += res.rowcount or 0
    actual_counts["discussion_evidence"] = ev_deleted

    contrib_deleted = 0
    while True:
        crows = meta_sess.execute(
            select(SqlDiscussionContribution.id, SqlDiscussionContribution.text_artifact_key)
            .where(
                SqlDiscussionContribution.workspace_id == workspace_id,
                SqlDiscussionContribution.discussion_id.in_(owned_disc_ids),
            )
            .limit(batch_limit)
        ).all()
        if not crows:
            break
        cids = [str(r[0]) for r in crows]
        for _, key in crows:
            if deleted_blob_keys is not None and key:
                deleted_blob_keys.add(str(key))
        res = cast(
            Any,
            meta_sess.execute(
                delete(SqlDiscussionContribution).where(
                    SqlDiscussionContribution.workspace_id == workspace_id,
                    SqlDiscussionContribution.id.in_(cids),
                )
            ),
        )
        contrib_deleted += res.rowcount or 0
    actual_counts["discussion_contributions"] = contrib_deleted

    # 5. Delete remaining discussion-owned tables in bounded batches, scoped by owned_disc_ids.
    for tname, model, disc_col in (
        ("discussion_wakes", SqlDiscussionWake, SqlDiscussionWake.discussion_id),
        ("discussion_asks", SqlDiscussionAsk, SqlDiscussionAsk.discussion_id),
        (
            "discussion_late_submissions",
            SqlDiscussionLateSubmission,
            SqlDiscussionLateSubmission.discussion_id,
        ),
        ("discussion_seats", SqlDiscussionSeat, SqlDiscussionSeat.discussion_id),
        (
            "discussion_active_starters",
            SqlDiscussionActiveStarter,
            SqlDiscussionActiveStarter.discussion_id,
        ),
        (
            "discussion_active_seats",
            SqlDiscussionActiveSeat,
            SqlDiscussionActiveSeat.discussion_id,
        ),
        ("discussions", SqlDiscussion, SqlDiscussion.id),
    ):
        res = cast(
            Any,
            meta_sess.execute(
                delete(model).where(
                    model.workspace_id == workspace_id,
                    disc_col.in_(owned_disc_ids),
                )
            ),
        )
        actual_counts[tname] = res.rowcount or 0

    if expected_owned_counts is not None:
        for tname, actual in actual_counts.items():
            expected = expected_owned_counts.get(tname, 0)
            if actual != expected:
                raise RetentionGuardError(
                    "content_changed",
                    f"Phantom write in {tname} ({actual} != {expected})",
                )
