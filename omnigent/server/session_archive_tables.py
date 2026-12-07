"""Ownership registry for every SQLAlchemy table touched by session pack/delete.

Every table registered on :class:`ConversationBase` or :class:`OmnigentBase`
must appear in either :data:`SESSION_TABLES` or :data:`NOT_SESSION_SCOPED`.
Both cold-archive packing and session deletion read the same selectors and
dispositions from this module.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from sqlalchemy import ColumnElement, Table, and_, delete, or_, select
from sqlalchemy.orm import Session

# Ensure every model module registers its tables on the declarative bases.
from omnigent.db import session_startup as _session_startup  # noqa: F401
from omnigent.db import subagent_retry as _subagent_retry  # noqa: F401
from omnigent.db.db_models import (
    ConversationBase,
    OmnigentBase,
    SqlConversation,
    SqlSubtreeCancelOp,
    SqlSubtreeCancelTarget,
    uuid_to_bytes,
)

TableDisposition = Literal["owned", "shared", "reference", "stays"]
TableBase = Literal["conversation", "omnigent"]


@dataclass(frozen=True)
class TableRule:
    """Pack and delete policy for one session-related table."""

    selectors: tuple[str, ...]
    disposition: TableDisposition
    base: TableBase
    string_id: bool = False
    delete_via_file_store: bool = False
    delete_via_journal_store: bool = False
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
        selectors=("root_id", "target_id", "owner_id"),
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
    "session_startups": TableRule(
        selectors=("session_id",),
        disposition="owned",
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
    "assignments": TableRule(
        selectors=("source_session_id",),
        disposition="owned",
        base="omnigent",
    ),
    "assignment_attempts": TableRule(
        selectors=("session_id",),
        disposition="owned",
        base="omnigent",
    ),
    "assignment_messages": TableRule(
        selectors=("sender_session_id",),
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
    "subagent_retry_owners": TableRule(
        selectors=("parent_id",),
        disposition="owned",
        base="omnigent",
    ),
    "subagent_retry_controls": TableRule(
        selectors=("child_id",),
        disposition="owned",
        base="omnigent",
    ),
    "subagent_retry_chains": TableRule(
        selectors=("child_id", "parent_id"),
        disposition="shared",
        base="omnigent",
    ),
    "subagent_retry_terminals": TableRule(
        selectors=("child_id",),
        disposition="owned",
        base="omnigent",
    ),
    "subagent_retry_inputs": TableRule(
        selectors=("target_id",),
        disposition="owned",
        base="omnigent",
    ),
    "subagent_retry_finals": TableRule(
        selectors=("child_id", "parent_id", "inbox_parent_id"),
        disposition="shared",
        base="omnigent",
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
    "workflows": TableRule(
        selectors=("planning_session_id",),
        disposition="reference",
        base="omnigent",
    ),
    # ── OmnigentBase (stays — aggregates, task board, memories) ───────────
    "memories": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_sources": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_items": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "task_board_history": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "user_daily_cost": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_hours": TableRule(selectors=(), disposition="stays", base="omnigent"),
    "usage_hour_agents": TableRule(selectors=(), disposition="stays", base="omnigent"),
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
        "workflow_shares",
        "scheduled_task_shares",
        "annotation_grant_owners",
        "session_startup_budgets",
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
) -> int:
    """Delete rows from a ``shared`` table only when every referenced session is gone."""
    pk_cols = list(table.primary_key.columns)
    selector_cols = [table.c[col] for col in rule.selectors]
    query_cols = list(dict.fromkeys([*pk_cols, *selector_cols]))
    predicate = table_match_predicate(table, rule, workspace_id, session_ids)
    if extra_predicate is not None:
        predicate = and_(predicate, extra_predicate)
    rows = session.execute(select(*query_cols).where(predicate)).mappings().all()
    if not rows:
        return 0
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


def delete_conversation_base_rows(
    ap_sess: Session,
    workspace_id: int,
    subtree_ids: Sequence[str],
    *,
    root_conversation_id: str | None = None,
) -> None:
    """Delete every ``ConversationBase`` row owned by *subtree_ids* per :data:`SESSION_TABLES`.

    Deletes ``conversations`` first (or after dependent tables, keeping the
    root row removal explicit when requested) so ``shared`` tables see only
    surviving sessions as live.
    """
    if not subtree_ids:
        return
    # Settled subtree cancel ops + their targets are deleted before active ops are spared.
    settled_ops = ap_sess.execute(
        select(SqlSubtreeCancelOp.root_id, SqlSubtreeCancelOp.root_generation).where(
            SqlSubtreeCancelOp.workspace_id == workspace_id,
            SqlSubtreeCancelOp.root_id.in_(subtree_ids),
            SqlSubtreeCancelOp.state != "active",
        )
    ).all()
    for settled_root_id, settled_root_gen in settled_ops:
        ap_sess.execute(
            delete(SqlSubtreeCancelTarget).where(
                SqlSubtreeCancelTarget.workspace_id == workspace_id,
                SqlSubtreeCancelTarget.root_id == settled_root_id,
                SqlSubtreeCancelTarget.root_generation == settled_root_gen,
            )
        )
        ap_sess.execute(
            delete(SqlSubtreeCancelOp).where(
                SqlSubtreeCancelOp.workspace_id == workspace_id,
                SqlSubtreeCancelOp.root_id == settled_root_id,
                SqlSubtreeCancelOp.root_generation == settled_root_gen,
            )
        )

    # Owned conversation-base tables (except conversations and cancel tables handled above).
    for name, rule in SESSION_TABLES.items():
        if rule.base != "conversation" or rule.disposition != "owned":
            continue
        if name == "conversations" or rule.skip_active_cancel:
            continue
        table = table_for_name(name)
        ap_sess.execute(
            delete(table).where(table_match_predicate(table, rule, workspace_id, subtree_ids))
        )

    # Delete the conversation rows themselves so shared-table live checks see them gone.
    conv_table = table_for_name("conversations")
    if root_conversation_id is not None:
        ap_sess.execute(
            delete(conv_table).where(
                conv_table.c["workspace_id"] == workspace_id,
                conv_table.c["id"].in_(subtree_ids),
                conv_table.c["id"] != root_conversation_id,
            )
        )
        root_row = ap_sess.get(SqlConversation, (workspace_id, root_conversation_id))
        if root_row is not None:
            ap_sess.delete(root_row)
        ap_sess.flush()
    else:
        ap_sess.execute(
            delete(conv_table).where(
                conv_table.c["workspace_id"] == workspace_id,
                conv_table.c["id"].in_(subtree_ids),
            )
        )
        ap_sess.flush()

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

    # Shared conversation-base tables (e.g. session_successions).
    for name, rule in SESSION_TABLES.items():
        if rule.base != "conversation" or rule.disposition != "shared":
            continue
        if rule.skip_active_cancel:
            continue
        table = table_for_name(name)
        _delete_shared_table_rows(ap_sess, table, rule, workspace_id, subtree_ids, _live_in_ap)


def delete_omnigent_base_rows(
    meta_sess: Session,
    workspace_id: int,
    batch_ids: Sequence[str],
    live_session_lookup: Callable[[set[str]], set[str]],
    *,
    root_conversation_id: str | None = None,
    preserve_host_binding: str | None = None,
) -> None:
    """Delete every ``OmnigentBase`` row owned by *batch_ids* per :data:`SESSION_TABLES`.

    ``files`` and ``session_journal_*`` keep their dedicated batched/blob cleanup
    paths; ``omnigent_conversation_metadata`` preserves *preserve_host_binding*
    when requested.
    """
    if not batch_ids:
        return
    for name, rule in SESSION_TABLES.items():
        if rule.base != "omnigent":
            continue
        if rule.disposition not in ("owned", "shared"):
            continue
        if rule.delete_via_file_store or rule.delete_via_journal_store:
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
            meta_sess.execute(stmt)
        elif rule.disposition == "owned":
            meta_sess.execute(
                delete(table).where(table_match_predicate(table, rule, workspace_id, batch_ids))
            )
        else:
            _delete_shared_table_rows(
                meta_sess, table, rule, workspace_id, batch_ids, live_session_lookup
            )
