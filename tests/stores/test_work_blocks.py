"""Plan compatibility and atomic work block edits on the journal storage boundary."""

from typing import Any

import pytest

from omnigent.entities.session_journal import (
    InvalidJournalEntryError,
    JournalEntry,
    StepNotReadyError,
)
from omnigent.entities.work_blocks import KEY, WorkConflict, layout, parse_ops
from omnigent.stores.session_journal_store import SessionJournalStore
from tests.stores.test_session_journal_store import SESSION, conversations, journal

__all__ = ["conversations", "journal"]


def _create(*steps: str) -> dict[str, Any]:
    return {
        "op": "create",
        "project_id": "example",
        "series_id": "tools",
        "title": "Build",
        "outcome": "Publish artifacts",
        "steps": list(steps),
    }


def _edit(
    store: SessionJournalStore, base: JournalEntry, key: str, *ops: dict[str, Any]
) -> JournalEntry:
    return store.append(
        SESSION,
        "plan",
        {},
        require_plan_id=base.id,
        work_ops=parse_ops(list(ops)),
        idempotency_key=key,
    ).entry


def test_group_existing_plan_without_rewriting_status_or_edges(journal: SessionJournalStore):
    steps = [
        {"id": f"s{i}", "name": f"Task {i}", "depends_on": [f"s{i - 1}"] if i else []}
        for i in range(94)
    ]
    original = journal.append(
        SESSION, "plan", {"name": "Build", "steps": steps}, idempotency_key="initial"
    ).entry
    done = journal.append(
        SESSION, "status", {"status": "done", "text": "Built"}, step="s0", idempotency_key="done"
    ).entry
    ops = [_create(*(f"s{i}" for i in range(n, 94, 22))) for n in range(22)]
    grouped = _edit(journal, original, "group", *ops)
    assert len({block["block_id"] for block in grouped.content[KEY]}) == 22
    assert grouped.content["lineage_id"] == original.id
    assert grouped.content["steps"] == original.content["steps"]
    assert grouped.content["graph_revision"] == original.content["graph_revision"]
    assert _edit(journal, original, "group", *ops) == grouped
    with pytest.raises(WorkConflict, match="request_id"):
        _edit(journal, original, "group", _create("s1"))
    legacy = journal.append(
        SESSION,
        "plan",
        {"name": "New title", "steps": list(reversed(steps))},
        idempotency_key="legacy",
    ).entry
    assert legacy.content[KEY] == grouped.content[KEY]
    assert journal.plan_step_statuses([legacy]) == [{"s0": done}]
    with pytest.raises(WorkConflict, match="unlink"):
        journal.append(
            SESSION, "plan", {"name": "Cut", "steps": steps[:-1]}, idempotency_key="cut"
        )
    assert journal.current_plan(SESSION) == legacy
    assert journal.get_entry(SESSION, original.id) == original
    assert journal.get_entry(SESSION, done.id) == done


def test_concurrent_reorder_merge_split_and_transfer(journal: SessionJournalStore):
    plan = journal.append(
        SESSION,
        "plan",
        {"name": "P", "steps": [{"id": i, "name": i} for i in "ac"]},
        idempotency_key="initial",
    ).entry
    journal.append(
        SESSION, "status", {"status": "done", "text": "Built"}, step="a", idempotency_key="ok"
    )
    grouped = _edit(journal, plan, "group", _create("a", "c"))
    key = grouped.content[KEY][0]["block_id"]
    updated = journal.append(
        SESSION,
        "plan",
        {"name": "P", "steps": [{"id": i, "name": i} for i in "abc"]},
        idempotency_key="add",
    ).entry
    edit = {"op": "edit", "block_id": key}
    _edit(journal, updated, "include", dict(edit, steps=["a", "b", "c"], title="New"))
    ordered = _edit(journal, grouped, "order", dict(edit, steps=["c", "a"]))
    assert ordered.content[KEY][0]["steps"] == ["c", "b", "a"]
    assert ordered.content[KEY][0]["title"] == "New"
    with pytest.raises(WorkConflict, match="title"):
        _edit(journal, grouped, "conflict", dict(edit, title="Stale"))
    with pytest.raises(InvalidJournalEntryError, match="duplicate"):
        _edit(journal, ordered, "duplicate", _create("b"))
    assert journal.current_plan(SESSION) == ordered
    split = _edit(journal, ordered, "split", _create("b"), dict(edit, steps=["c", "a"]))
    assert set(journal.plan_step_statuses([split])[0]) == {"a"}
    owner = "a" * 32
    transfer = {"op": "transfer", "block_id": key, "owner_session": owner}
    moved = _edit(journal, split, "transfer", transfer)
    assert _edit(journal, split, "transfer", transfer) == moved
    assert moved.content[KEY][0]["owner_epoch"] == 2
    with pytest.raises(WorkConflict, match="owner"):
        _edit(journal, split, "stale", dict(transfer, owner_session="b" * 32))
    # A succession seed preserves plan fields and removes completed steps.
    seed = {**split.content, "source_plan_id": split.id, "steps": split.content["steps"][1:]}
    carried = layout(seed, owner)
    assert [block["steps"] for block in carried] == [["c"], ["b"]]
    assert carried[0]["owner_session"] == owner
    assert carried[0]["owner_epoch"] == 2
    assert split.content[KEY][0]["steps"] == ["c", "a"]


def test_waits_and_drift_follow_changed_inputs_across_reordering(journal: SessionJournalStore):
    steps = [{"id": "a", "name": "Build", "goal": "First"}, {"id": "b", "name": "Docs"}]
    initial = journal.append(
        SESSION, "plan", {"name": "P", "steps": steps}, idempotency_key="start"
    ).entry
    _edit(journal, initial, "group", _create("a", "b"))
    for key in ("a", "b"):
        journal.append(
            SESSION,
            "dispatch",
            {"wait_kind": "user_card", "elicitation_id": f"elicit_{key}", "qid": "q111111"},
            step=key,
            idempotency_key=f"card-{key}",
        )
    journal.append(SESSION, "plan", {"name": "New", "steps": steps[::-1]}, idempotency_key="move")
    assert [e.step for e in journal.current_run_wait_entries(SESSION)] == ["a", "b"]
    journal.append(
        SESSION, "status", {"status": "done", "text": "Built"}, step="a", idempotency_key="ok"
    )
    steps[0]["goal"] = "Second"
    journal.append(SESSION, "plan", {"name": "New", "steps": steps}, idempotency_key="change")
    snapshot = journal.current_run_plan_snapshot(SESSION)
    assert snapshot is not None
    assert not snapshot.latest_statuses
    assert [e.step for e in snapshot.wait_entries] == ["b"]
    assert journal.current_run_wait_entries(SESSION) == snapshot.wait_entries
    assert journal.entry_for_idempotency_key(SESSION, "card-a") is not None


def test_changed_inputs_invalidate_only_the_affected_result(journal: SessionJournalStore):
    steps = [
        {"id": "a", "name": "A", "goal": "First"},
        {"id": "b", "name": "B"},
        {"id": "c", "name": "C", "depends_on": ["a"]},
    ]
    initial = journal.append(
        SESSION, "plan", {"name": "P", "steps": steps}, idempotency_key="start"
    ).entry
    base = _edit(journal, initial, "group", _create("a", "b", "c"))
    for step in ("a", "b"):
        journal.append(
            SESSION, "status", {"status": "done", "text": step}, step=step, idempotency_key=step
        )
    steps[0]["goal"] = "Second"
    changed = journal.append(
        SESSION, "plan", {"name": "P", "steps": steps}, idempotency_key="change"
    ).entry
    assert set(journal.plan_step_statuses([changed])[0]) == {"b"}
    with pytest.raises(StepNotReadyError):
        journal.append(
            SESSION, "status", {"status": "started"}, step="c", idempotency_key="blocked"
        )
    for _ in range(2):
        late = journal.append(
            SESSION,
            "status",
            {"status": "done", "text": "First results"},
            step="a",
            result_plan_id=base.id,
            idempotency_key="old",
        )
        assert late.entry.kind == "note"
        assert late.entry.content["result_plan_id"] == base.id
    assert set(journal.plan_step_statuses([changed])[0]) == {"b"}
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Second results"},
        step="a",
        result_plan_id=changed.id,
        idempotency_key="new",
    )
    journal.append(SESSION, "status", {"status": "started"}, step="c", idempotency_key="ready")
    moved = _edit(
        journal,
        changed,
        "handover",
        {
            "op": "transfer",
            "block_id": changed.content[KEY][0]["block_id"],
            "owner_session": "d" * 32,
        },
    )
    old = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Prior owner"},
        step="c",
        result_plan_id=changed.id,
        idempotency_key="late",
    )
    assert old.entry.kind == "note"
    assert journal.plan_step_statuses([moved])[0]["c"].content["status"] == "started"
    legacy = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Unknown origin"},
        step="c",
        idempotency_key="legacy-late",
    )
    assert legacy.entry.kind == "note"
    journal.append(SESSION, "status", {"status": "started"}, step="c", idempotency_key="restart")
    delayed = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Before handover"},
        step="c",
        idempotency_key="unbound",
    )
    assert delayed.entry.kind == "note"
    assert journal.plan_step_statuses([moved])[0]["c"].content["status"] == "started"
    accepted = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Current"},
        step="c",
        idempotency_key="bound",
        result_plan_id=moved.id,
    )
    assert accepted.entry.kind == "status"
    revised = _edit(
        journal,
        moved,
        "criteria",
        {
            "op": "edit",
            "block_id": moved.content[KEY][0]["block_id"],
            "outcome": "New criteria",
        },
    )
    assert journal.plan_step_statuses([revised]) == [{}]
    assert not journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Unknown origin"},
        step="c",
        idempotency_key="legacy-late",
    ).created


def test_grouping_preserves_running_result_and_fork_respects_new_goal(
    journal: SessionJournalStore,
):
    from omnigent.stores.session_journal_store import (
        copy_journal_for_fork,
        fork_journal_entry_id,
        reserve_fork_journal,
    )

    plan = {"name": "P", "steps": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}]}
    original = journal.append(SESSION, "plan", plan, idempotency_key="start").entry
    journal.append(
        SESSION, "dispatch", {"session_id": "e" * 32}, step="a", idempotency_key="dispatch"
    )
    grouped = _edit(journal, original, "group", _create("a", "b"))
    result = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Original"},
        step="a",
        result_plan_id=original.id,
        idempotency_key="completed",
    )
    assert result.entry.kind == "status"
    updated = {
        "name": "P",
        "steps": [{"id": "a", "name": "A", "goal": "new"}, {"id": "b", "name": "B"}],
    }
    changed = journal.append(SESSION, "plan", updated, idempotency_key="change").entry
    assert journal.plan_step_statuses([changed]) == [{}]
    late = journal.append(
        SESSION,
        "status",
        {"status": "failed", "text": "Old attempt"},
        step="a",
        result_plan_id=original.id,
        idempotency_key="late",
    )
    assert late.entry.kind == "note"
    fork = "f" * 32
    reserve_fork_journal(journal._session_immediate, fork)
    copy_journal_for_fork(journal._session_immediate, SESSION, fork)
    copy = journal.current_plan(fork)
    assert copy and KEY not in copy.content
    assert journal.plan_step_statuses([copy]) == [{}]
    for entry in (result.entry, late.entry):
        copied = journal.get_entry(fork, fork_journal_entry_id(fork, entry.id))
        assert copied and copied.content["result_plan_id"] == fork_journal_entry_id(
            fork, original.id
        )
        assert journal.get_entry(fork, copied.content["result_plan_id"])
    removed = _edit(journal, changed, "remove", {"op": "remove_step", "step": "b"})
    assert [s["id"] for s in removed.content["steps"]] == ["a"]
    assert removed.content[KEY][0]["steps"] == ["a"]
    assert grouped.content[KEY][0]["steps"] == ["a", "b"]


def test_new_step_accepts_completion_but_reused_ids_do_not_inherit_work(
    journal: SessionJournalStore,
):
    steps = [{"id": "a", "name": "Build"}]
    initial = {"name": "Build", "steps": steps}
    extended: dict[str, Any] = {
        "name": "Build",
        "steps": [
            *steps,
            {"id": "b", "name": "Ship"},
            {"id": "c", "name": "Check"},
            {"id": "d", "name": "Prepare", "goal": "Draft"},
        ],
    }
    journal.append(SESSION, "plan", initial, idempotency_key="start")
    added = journal.append(SESSION, "plan", extended, idempotency_key="add").entry
    journal.append(
        SESSION, "status", {"status": "done", "text": "Shipped"}, step="b", idempotency_key="done"
    )
    journal.append(
        SESSION,
        "dispatch",
        {"wait_kind": "user_card", "elicitation_id": "elicit_c", "qid": "q111111"},
        step="c",
        idempotency_key="wait",
    )
    assert journal.plan_step_statuses([added])[0]["b"].content["status"] == "done"
    assert [e.step for e in journal.current_run_wait_entries(SESSION)] == ["c"]
    journal.append(SESSION, "plan", initial, idempotency_key="drop")
    revised = {
        **extended,
        "steps": [*extended["steps"][:-1], {"id": "d", "name": "Prepare", "goal": "Final"}],
    }
    restored = journal.append(SESSION, "plan", revised, idempotency_key="restore").entry
    assert journal.plan_step_statuses([restored]) == [{}]
    assert journal.current_run_wait_entries(SESSION) == []
    late = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Old answer"},
        step="c",
        result_plan_id=added.id,
        idempotency_key="late",
    )
    assert late.entry.kind == "note"
    unstarted = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Draft"},
        step="d",
        result_plan_id=added.id,
        idempotency_key="draft",
    )
    assert unstarted.entry.kind == "note"
