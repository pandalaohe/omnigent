"""Resolve only explicit, currently visible board identities for journal work blocks."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from itertools import batched
from typing import Any

from sqlalchemy import and_, select, tuple_
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlTaskBoardItem, SqlTaskBoardSource, current_workspace_id
from omnigent.stores.task_board_snapshots import is_counter_visible
from omnigent.stores.task_board_store import TaskBoardStore

Pair = tuple[str, str]
Mirrors = set[frozenset[Pair]]


def verified(wanted: set[Pair], rows: Iterable[tuple[Pair, str]]) -> dict[Pair, str]:
    """Never complete a partial or ambiguous match using labels or relatedTo."""
    found = [(pair, state) for pair, state in rows if pair in wanted]
    counts = Counter(pair for pair, _ in found)
    return {pair: state for pair, state in found if counts[pair] == 1}


def read_refs(
    board: TaskBoardStore, owner: str, wanted: set[Pair]
) -> tuple[dict[Pair, str], Mirrors]:
    """Read the item and source in the same board snapshot, including visibility."""
    item, source = SqlTaskBoardItem, SqlTaskBoardSource

    def read(session: Session) -> tuple[dict[Pair, str], Mirrors]:
        rows = []
        origins: dict[Pair, tuple[str, str | None]] = {}
        for batch in batched(sorted(wanted), 50):
            statement = (
                select(item.source_id, item.uid, item.progress, item.body, source)
                .join(
                    source,
                    and_(
                        source.workspace_id == item.workspace_id,
                        source.owner_id == item.owner_id,
                        source.source_id == item.source_id,
                    ),
                )
                .where(
                    item.workspace_id == current_workspace_id(),
                    item.owner_id == owner,
                    item.gone_at.is_(None),
                    tuple_(item.source_id, item.uid).in_(batch),
                )
            )
            for sid, uid, progress, body, origin in session.execute(statement):
                if not is_counter_visible(origin):
                    continue
                rows.append(((sid, uid), progress))
                # A legacy publication does not retain the Group header. Require
                # matching creation evidence and a published root on its twin.
                state = origin.snapshot_state or {}
                if (
                    body.get("@type") == "Task"
                    and body.get("uid") == uid
                    and body.get("omnigent.ai:key")
                    and body.get("created")
                ):
                    origins[sid, uid] = (body["created"], state.get("manifest", {}).get("uid"))
        visible = verified(wanted, rows)
        mirrors: Mirrors = set()
        for pair, (created, group) in origins.items():
            sid, uid = pair
            family, _, root = sid.partition("-")
            partner = ("kit-" + root, uid)
            if (
                family == "kit2"
                and root
                and uid.endswith("@" + root)
                and group == "collab-root:" + root
                and pair in visible
                and partner in visible
                and origins.get(partner) in ((created, None), (created, group))
            ):
                mirrors.add(frozenset((pair, partner)))
        return visible, mirrors

    return board._read("work_block_refs", read)


def display_refs(
    refs: list[dict[str, Any]],
    visible: dict[Pair, str],
    mirrors: Mirrors | None = None,
) -> list[dict[str, Any]]:
    """Collapse verified parallel publications only. Never synthesize a missing partner."""
    grouped: dict[Pair, dict[str, Any]] = {}
    canonical = {
        p: min(group) for group in mirrors or () if group <= visible.keys() for p in group
    }
    for ref in refs:
        source, uid = ref["source_id"], ref["uid"]
        pair = source, uid
        if pair not in visible:
            continue
        key = canonical.get(pair, pair)
        if key not in grouped:
            grouped[key] = {**ref, "progress": visible[pair]}
            continue
        item = grouped[key]
        item.setdefault("mirrors", []).append(ref)
        if item["progress"] != visible[pair]:
            item["progress"] = "unknown"
        if ref["relation"] == "primary" or item["relation"] == "reference":
            item["relation"] = ref["relation"]
    return list(grouped.values())
