"""Optional, ordered work assignments on a journal plan.

The journal head serializes writes. Each block and primary step occurs at most
once in a snapshot. Display order never participates in step identity.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from copy import deepcopy
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from omnigent.entities.session_journal import (
    PLAN_MAX_STEPS,
    InvalidJournalEntryError,
    normalize_step_id,
)

Id = Annotated[str, Field(min_length=1, max_length=128)]
BlockId = Annotated[str, Field(pattern="^[a-f0-9]{32}$")]
KEY = "work_blocks_v1"
PRIVATE_FIELDS = frozenset(
    {KEY, "work_session", "lineage_id", "work_request", "work_since", "work_transfers"}
)


class WorkConflict(InvalidJournalEntryError):
    """The same field changed after the caller read the plan."""


class _Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class TaskRef(_Fields):
    source_id: Annotated[str, Field(min_length=1, max_length=64)]
    uid: Id
    relation: Literal["primary", "required", "reference"] = "primary"


class Member(_Fields):
    session_id: BlockId
    role: Id
    scope: Id


class Block(_Fields):
    block_id: BlockId
    project_id: Id
    series_id: Id
    title: Id
    outcome: Annotated[str, Field(min_length=1, max_length=512)]
    kind: Literal["delivery", "management"] = "delivery"
    owner_session: BlockId
    owner_epoch: int = Field(ge=1)
    members: list[Member] = Field(default_factory=list, max_length=16)
    task_refs: list[TaskRef] = Field(default_factory=list, max_length=100)
    steps: list[str] = Field(default_factory=list, max_length=PLAN_MAX_STEPS)
    hold_refs: list[Id] = Field(default_factory=list, max_length=16)


class Create(_Fields):
    op: Literal["create"]
    project_id: Id
    series_id: Id
    title: Id
    outcome: Annotated[str, Field(min_length=1, max_length=512)]
    kind: Literal["delivery", "management"] = "delivery"
    steps: list[str] = Field(default_factory=list, max_length=PLAN_MAX_STEPS)
    task_refs: list[TaskRef] = Field(default_factory=list, max_length=100)


class Edit(_Fields):
    op: Literal["edit"]
    block_id: BlockId
    title: Id | None = None
    outcome: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    project_id: Id | None = None
    series_id: Id | None = None
    kind: Literal["delivery", "management"] | None = None
    steps: list[str] | None = Field(default=None, max_length=PLAN_MAX_STEPS)
    task_refs: list[TaskRef] | None = Field(default=None, max_length=100)
    members: list[Member] | None = Field(default=None, max_length=16)


class Transfer(_Fields):
    op: Literal["transfer"]
    block_id: BlockId
    owner_session: BlockId


class Hold(_Fields):
    op: Literal["hold_reference"]
    block_id: BlockId
    reference: Id


class Remove(_Fields):
    op: Literal["remove"]
    block_id: BlockId


class RemoveStep(_Fields):
    op: Literal["remove_step"]
    step: Id


class Reorder(_Fields):
    op: Literal["reorder"]
    order: list[BlockId] = Field(min_length=1, max_length=PLAN_MAX_STEPS)


Operation = Annotated[
    Create | Edit | Transfer | Hold | Remove | RemoveStep | Reorder, Field(discriminator="op")
]
_operations = TypeAdapter(Annotated[list[Operation], Field(min_length=1, max_length=200)])


def parse_ops(raw: object) -> list[Operation]:
    """Validate the full batch before checking references or entering the transaction."""
    try:
        return _operations.validate_python(raw, strict=True)
    except ValidationError as exc:
        raise InvalidJournalEntryError("invalid work block operation") from exc


def fingerprint(base_id: str, ops: list[Operation]) -> str:
    body = [base_id, [op.model_dump(exclude_none=True) for op in ops]]
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _validate(blocks: list[dict[str, Any]], steps: set[str]) -> None:
    if len(blocks) > PLAN_MAX_STEPS:
        raise InvalidJournalEntryError("too many work blocks")
    claimed: set[str] = set()
    primary: set[tuple[str, str]] = set()
    for raw in blocks:
        block = Block.model_validate(raw)
        if len({m.session_id for m in block.members}) != len(block.members):
            raise InvalidJournalEntryError("duplicate work block member")
        for step in block.steps:
            if normalize_step_id(step) != step or step not in steps or step in claimed:
                raise InvalidJournalEntryError("missing or duplicate primary step")
            claimed.add(step)
        seen: set[tuple[str, str]] = set()
        for ref in block.task_refs:
            key = ref.source_id, ref.uid
            if key in seen or (ref.relation == "primary" and key in primary):
                raise InvalidJournalEntryError("duplicate primary task or task reference")
            seen.add(key)
            if ref.relation == "primary":
                primary.add(key)


def layout(plan: Mapping[str, Any], session_id: str) -> list[dict[str, Any]]:
    """A successor seed contains only unfinished steps and a source plan ID."""
    blocks = deepcopy(plan.get(KEY, []))
    if plan.get("source_plan_id") and plan.get("work_session") != session_id and blocks:
        active = {step["id"] for step in plan["steps"]}
        for block in blocks:
            block["steps"] = [step for step in block["steps"] if step in active]
            if block["owner_session"] == plan.get("work_session"):
                block["owner_session"] = session_id
                block["owner_epoch"] += 1
    return blocks


def since(plan: Mapping[str, Any], session_id: str) -> dict[str, int]:
    """Journal positions are local to one session, including after succession."""
    return plan.get("work_since", {}) if plan.get("work_session") == session_id else {}


def input_boundaries(
    old: Mapping[str, Any], new: Mapping[str, Any], session_id: str, position: int
) -> dict[str, int]:
    """Keep evidence across layout edits. Reset only steps whose inputs changed."""
    previous = {step["id"]: step for step in old["steps"]}
    boundaries = since(old, session_id).copy()
    outcomes = {b["block_id"]: b["outcome"] for b in old.get(KEY, [])}
    changed = {
        step
        for block in new.get(KEY, [])
        if block["block_id"] in outcomes and block["outcome"] != outcomes[block["block_id"]]
        for step in block["steps"]
    }
    for step in new["steps"]:
        before = previous.get(step["id"])
        if (
            before is None
            or before.get("goal") != step.get("goal")
            or set(before["depends_on"]) != set(step["depends_on"])
            or step["id"] in changed
        ):
            boundaries[step["id"]] = position
    return {s["id"]: boundaries[s["id"]] for s in new["steps"] if s["id"] in boundaries}


def transfer_boundaries(
    old: Mapping[str, Any], new: Mapping[str, Any], session_id: str, position: int
) -> dict[str, int]:
    """Assignment changes fence delayed completions, never existing evidence."""

    def owners(plan: Mapping[str, Any]) -> dict[str, str]:
        return {step: b["owner_session"] for b in plan.get(KEY, []) for step in b["steps"]}

    before, after = owners(old), owners(new)
    boundaries = old.get("work_transfers", {}) if old.get("work_session") == session_id else {}
    result = {}
    for item in new["steps"]:
        step = item["id"]
        if before.get(step, session_id) != after.get(step, session_id):
            result[step] = position
        elif step in boundaries:
            result[step] = boundaries[step]
    return result


def edit_layout(
    base: Mapping[str, Any],
    current: Mapping[str, Any],
    session_id: str,
    ops: list[Operation],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Replay only touched fields, validating primary membership after *all* moves."""
    original = {b["block_id"]: b for b in layout(base, session_id)}
    latest = {b["block_id"]: b for b in layout(current, session_id)}
    result = deepcopy(latest)
    removed: set[str] = set()
    for op in ops:
        if isinstance(op, RemoveStep):
            before_step = next((s for s in base["steps"] if s["id"] == op.step), None)
            if not before_step or before_step not in current["steps"]:
                raise WorkConflict("step")
            removed.add(op.step)
            continue
        if isinstance(op, Create):
            key = uuid.uuid4().hex
            result[key] = Block(
                block_id=key,
                owner_session=session_id,
                owner_epoch=1,
                **op.model_dump(exclude={"op"}),
            ).model_dump()
            continue
        if isinstance(op, Reorder):
            if set(op.order) != set(original) or len(op.order) != len(original):
                raise InvalidJournalEntryError("order must list each original block once")
            retained = [key for key in latest if key in original]
            if retained != list(original) and retained != op.order:
                raise WorkConflict("order")
            ordered = iter(key for key in op.order if key in result)
            keys = [next(ordered) if key in original else key for key in result]
            result = {key: result[key] for key in keys}
            continue
        key = op.block_id
        if key not in original or key not in result:
            raise WorkConflict("block unavailable")
        block = result[key]
        if isinstance(op, Remove):
            if original[key] != latest[key]:
                raise WorkConflict("block changed")
            del result[key]
        elif isinstance(op, Hold):
            if op.reference not in block["hold_refs"]:
                if len(block["hold_refs"]) >= 16:
                    raise InvalidJournalEntryError("too many hold references")
                block["hold_refs"].append(op.reference)
        elif isinstance(op, Transfer):
            if original[key]["owner_epoch"] != latest[key]["owner_epoch"]:
                raise WorkConflict("owner")
            if block["owner_session"] != op.owner_session:
                block["owner_epoch"] += 1
                block["owner_session"] = op.owner_session
        else:
            for field, value in op.model_dump(
                exclude={"op", "block_id"}, exclude_none=True
            ).items():
                before, now = original[key][field], latest[key][field]
                if before != now and value != now:
                    if (
                        field == "steps"
                        and len(value) == len(before)
                        and set(before) == set(value)
                        and [step for step in now if step in before] == before
                    ):
                        # Rearranging A must not discard concurrently added B.
                        reordered = iter(value)
                        value = [next(reordered) if step in before else step for step in now]
                    else:
                        raise WorkConflict(field)
                block[field] = value
    blocks = list(result.values())
    steps = [step for step in current["steps"] if step["id"] not in removed]
    if removed:
        if not steps:
            raise InvalidJournalEntryError("use clear to remove the last step")
        if any(removed.intersection(step["depends_on"]) for step in steps):
            raise WorkConflict("replace dependencies before removing their steps")
        for block in blocks:
            block["steps"] = [step for step in block["steps"] if step not in removed]
    _validate(blocks, {step["id"] for step in steps})
    return blocks, steps
