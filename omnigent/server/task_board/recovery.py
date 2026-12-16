"""Owner-scoped recovery signals shared by the two task board views."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Collection
from typing import Any

from sqlalchemy import or_, select, tuple_

from omnigent.db.db_models import SqlConversationMetadata as Metadata
from omnigent.entities.conversation import Conversation
from omnigent.server.child_keep_warm import keep_warm_family_for_harness, warm_state_for_labels
from omnigent.server.routes._host_worktree import batch_worktree_states_for_sessions
from omnigent.server.task_board.models import ReportError
from omnigent.session_liveness import MOVING_LIVENESS, derive_liveness, is_keep_warm_label_active
from omnigent.stores.conversation_store import (
    OPEN_USER_TERMINALS_LABEL_KEY,
    QUOTA_STOPPED_AT_LABEL_KEY,
    RUN_INTERRUPTED_AT_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
)
from omnigent.stores.session_liveness_store import SessionLivenessStore

_BATCH = 200


def window_cursor(cursor: str | None) -> tuple[str | None, str | None]:
    """Separate the root keyset from ranked rows within a bounded window."""
    if not cursor or not cursor.startswith("roots:"):
        return None, cursor
    match = re.fullmatch(r"roots:([a-f0-9]{32}):(.*)", cursor)
    if not match:
        raise ReportError("bad_value", "cursor", "Invalid stopped-session cursor")
    return match[1], match[2] or None


def _number(raw: str | None) -> int | None:
    return int(raw) if raw and re.fullmatch(r"[0-9]{1,12}", raw) else None


def _taken_over(
    store: SessionLivenessStore,
    owner: str,
    hosts: Collection[str],
    sessions: Collection[Conversation],
    now: float,
) -> set[str]:
    """Check only the candidate host/tree pairs, including in split DB deployments."""
    pairs = {(c.host_id, c.worktree) for c in sessions if c.host_id and c.worktree}
    if not pairs:
        return set()
    with store._conversations._session("read_active_worktrees") as db:
        ids = db.scalars(
            select(Metadata.id)
            .where(
                *store._scope(owner, hosts),
                Metadata.liveness_root_id == Metadata.id,
                Metadata.liveness_state.not_in(("failed", "archived")),
                tuple_(Metadata.host_id, Metadata.worktree).in_(list(pairs)),
            )
            .limit(_BATCH + len(sessions))
        ).all()
    newer: dict[tuple[str | None, str | None], int] = {}
    for other in store._conversations.get_conversations(list(ids)).values():
        if (
            other.archived
            or other.parent_conversation_id
            or not other.task_board_liveness
            or other.labels.get(SUCCEEDED_BY_LABEL_KEY)
        ):
            continue
        state = derive_liveness(other.task_board_liveness, now=now, online=True)
        if state in MOVING_LIVENESS or state in {"keep_warm", "inbox"}:
            pair = (other.host_id, other.worktree)
            newer[pair] = max(newer.get(pair, 0), other.created_at)
    return {c.id for c in sessions if newer.get((c.host_id, c.worktree), 0) > c.created_at}


def recovery_candidates(
    store: SessionLivenessStore,
    owner: str,
    hosts: Collection[str],
    now: float,
    app_state: Any = None,
    after: str | None = None,
) -> tuple[dict[str, dict[str, Any]], list[Conversation], str | None]:
    """Resolve eligible roots in batches. Never expose raw labels in the digest."""
    from omnigent.server.routes.sessions.routes_succession import _ROTATION_NATIVE_HARNESSES

    # Bound raw rows, not matches. In split deployments the second engine only
    # sees this window and sparse pages can advance past folded roots.
    split = store._conversations._conv_engine is not store._conversations._engine
    query = select(Metadata.id, Metadata.liveness_last_activity).where(
        *store._scope(owner, hosts),
        store._no_moving_child(now),
        Metadata.side_chat_parent_id.is_(None),
        Metadata.liveness_root_id == Metadata.id,
        or_(store._stopped_idle(now), Metadata.liveness_state.in_(("failed", "background"))),
    )
    if not split:
        query = query.where(
            *store._single_db_candidate_filters(top_level_only=True, exclude_mirrors=True)
        )
    if after:
        query = query.where(Metadata.id > after)
    with store._conversations._session("board_recovery_roots") as db:
        window = db.execute(query.order_by(Metadata.id).limit(_BATCH + 1)).all()
    next_root = window[_BATCH - 1].id if len(window) > _BATCH else None
    activity_by_id = {r.id: r.liveness_last_activity for r in window[:_BATCH]}
    ids = set(activity_by_id)
    if split:
        ids, _ = store._filter_split_candidates(
            list(ids), top_level_only=True, exclude_mirrors=True
        )
    if not ids:
        return {}, [], next_root
    sessions = store._conversations.get_conversations(sorted(ids))
    taken = _taken_over(store, owner, hosts, sessions.values(), now)
    sweeper = getattr(app_state, "child_keep_warm", None)
    cold_after = (
        sweeper.cold_after_for_many(
            list(sessions.values()), getattr(app_state, "user_preferences_store", None)
        )
        if sweeper
        else {}
    )
    agent_store = getattr(app_state, "agent_store", None)
    agents = (
        agent_store.get_many(list({c.agent_id for c in sessions.values() if c.agent_id}))
        if agent_store
        else {}
    )
    plans = {
        c.id
        for c in sessions.values()
        if any(todo.get("status") in {"pending", "in_progress"} for todo in c.session_todos)
    }
    children = store.children_liveness_for_parents(owner, plans, hosts, now=now) if plans else {}
    result = {}
    trees = []
    for sid, conv in sessions.items():
        labels = conv.labels
        activity = conv.task_board_liveness
        if (
            sid in taken
            or conv.archived
            or conv.parent_conversation_id
            or not activity
            or labels.get(SUCCEEDED_BY_LABEL_KEY)
        ):
            continue
        state = derive_liveness(
            activity, now=now, online=not conv.host_id or conv.host_id in hosts
        )
        if state not in {"stopped", "failed", "background"}:
            continue
        if state != "failed" and is_keep_warm_label_active(labels.get("omnigent.keep_warm")):
            continue
        held = _number(labels.get(OPEN_USER_TERMINALS_LABEL_KEY)) or 0
        if state == "background":
            last = activity_by_id[sid]
            if last is not None and last <= now - 600:
                held += max(conv.task_board_shell_count, int(bool(conv.background_work_running)))
            if not held:
                continue
        interrupted = bool(
            labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)
            or labels.get(QUOTA_STOPPED_AT_LABEL_KEY)
            or re.fullmatch(
                r"[0-9a-fA-F]{32}", labels.get("omnigent.interrupted_turn.recovery_id", "")
            )
        )
        harness = conv.harness_override
        if conv.agent_id and conv.agent_id in agents:
            from omnigent.server.routes._sessions.helpers import _resolve_harness

            harness = _resolve_harness(
                conv, agents_by_id=agents, agent_cache=getattr(app_state, "agent_cache", None)
            )
        result[sid] = {
            "can_hand_over": bool(
                conv.agent_id and conv.runner_id and harness in _ROTATION_NATIVE_HARNESSES
            ),
            "session_title": conv.title or sid,
            "session_project": conv.project_id,
            "agent_id": conv.agent_id,
            "host_id": conv.host_id,
            "liveness": state,
            "idle_since": activity.idle_since,
            "session_updated_at": conv.updated_at,
            "warm_state": warm_state_for_labels(
                labels,
                archived=False,
                busy=False,
                now=int(now),
                family=keep_warm_family_for_harness(harness),
                cold_after_s=cold_after.get(sid),
            ),
            "context_tokens": _number(labels.get("omnigent.last_context_tokens")),
            "context_window": _number(labels.get("omnigent.last_context_window")),
            "held_terminal_count": held,
            "has_dirty_worktree": False,
            "interrupted": interrupted,
            "open_plan": sid in plans
            and not any(
                child in MOVING_LIVENESS or child in {"keep_warm", "inbox"}
                for child in children.get(sid, {}).values()
            ),
        }
        if conv.host_id and conv.worktree:
            trees.append(conv)
    return result, trees, next_root


async def load_recovery_signals(
    store: SessionLivenessStore,
    owner: str,
    hosts: Collection[str],
    now: float,
    app_state: Any,
    after: str | None,
    *,
    show_stopped: bool,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    signals, trees, next_root = await asyncio.to_thread(
        recovery_candidates, store, owner, hosts, now, app_state, after
    )
    if trees:
        states = await batch_worktree_states_for_sessions(
            trees,
            host_registry=getattr(app_state, "host_registry", None),
            ttl_s=60,
            wait_budget_s=0.35 if show_stopped else 0.05,
        )
        for sid, state in states.items():
            signals[sid]["has_dirty_worktree"] = state == "dirty"
    return signals, next_root


def recovery_rows(
    signals: dict[str, dict[str, Any]],
    linked: dict[str, dict[str, Any]],
    project: str | None,
) -> list[dict[str, Any]]:
    rows = []
    for sid, signal in signals.items():
        task = linked.get(sid)
        pk = task["project_key"] if task else signal["session_project"] or ""
        if project is not None and project != pk:
            continue
        failed = signal["liveness"] == "failed"
        if failed:
            category = "failed_unowned"
        elif signal["interrupted"]:
            category = "interrupted_mid_turn"
        elif signal["liveness"] == "stopped" and (task or signal["open_plan"]):
            category = "unfinished_work_idle"
        elif signal["held_terminal_count"] or signal["has_dirty_worktree"]:
            category = "leftover_resources"
        else:
            continue
        entry = task or {
            "session_id": sid,
            "project_key": pk,
            "kind": "session_recovery",
            "ask_id": None,
            "source": None,
            "uid": None,
            "title": signal["session_title"],
            "status": "not_moving",
            "reason_code": "session_failed" if failed else "session_stopped",
            "reason_text": category,
            "waiting_note": None,
            "blocker_title": None,
            "current_sessions": [sid],
            "pending_offer": None,
            "affected_count": 0,
            "actions": ["close_session"],
            "_ts": signal["session_updated_at"],
        }
        actions = ["close_session"]
        if failed:
            actions.append("view_failed_session")
        if task:
            actions.append("shelve")
        if signal["liveness"] != "background":
            actions.append("resume")
            if signal["can_hand_over"]:
                actions.append("handover")
        rows.append({**entry, **signal, "category": category, "actions": actions})
    return rows
