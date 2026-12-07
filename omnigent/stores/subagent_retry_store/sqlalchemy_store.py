"""Database-owned fencing and phase receipts; no timers or network effects."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationLabel,
    SqlConversationMetadata,
    current_workspace_id,
)
from omnigent.db.subagent_retry import SqlRetryControl, SqlRetryInput
from omnigent.db.utils import (
    get_or_create_conversation_engine,
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.entities.subagent_retry import (
    InputExecutionClaim,
    InputExecutionReceipt,
    RetryControl,
    RetryInput,
)
from omnigent.stores.subagent_retry_store import SubagentRetryStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

_JournalRow = TypeVar("_JournalRow")


def _current(db: Session, model: type[_JournalRow], identity: tuple) -> _JournalRow | None:
    # Locking reads see current rows even under MySQL REPEATABLE READ.
    return db.get(model, identity, with_for_update=True, populate_existing=True)


def _identifier(value: str) -> None:
    if not isinstance(value, str) or not 0 < len(value) <= 256:
        raise ValueError("Source identity must contain 1 to 256 characters")


def _input(row: SqlRetryInput) -> RetryInput:
    return RetryInput.model_validate(
        {field: getattr(row, field) for field in RetryInput.model_fields}
    )


def _abandon_recovery_attempt(row: SqlRetryInput, claim: InputExecutionClaim) -> None:
    now = time.time()
    refused = {
        turn: deadline
        for turn, deadline in (row.reason or {}).get("refused_turns", {}).items()
        if deadline is None or deadline > now
    }
    if claim.turn_id is not None:
        refused[claim.turn_id] = claim.admission_deadline
    deadlines = list(refused.values())
    row.reason = {
        "code": "acceptance_unknown",
        "refused_turns": refused,
        "retry_after": max((value for value in deadlines if value is not None), default=None)
        if None not in deadlines
        else None,
    }


def _control(row: SqlRetryControl) -> RetryControl:
    return RetryControl.model_validate(
        {field: getattr(row, field) for field in RetryControl.model_fields}
    )


class SqlAlchemySubagentRetryStore(SubagentRetryStore):
    """Serialize on persisted session bindings, never a process-local mutex.

    All mutations lock metadata session IDs in sorted order, then journal rows.
    SQLite uses BEGIN IMMEDIATE; other backends use row locks and the repository's
    whole-transaction retry for serialization/deadlock victims.
    """

    def __init__(
        self, storage_location: str, conversation_storage_location: str | None = None
    ) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.subagent_retry_store", immediate=True
        )
        self._read = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.subagent_retry_store"
        )
        conv_engine = (
            get_or_create_conversation_engine(conversation_storage_location)
            if conversation_storage_location and conversation_storage_location != storage_location
            else engine
        )
        self._conversation_session = make_named_managed_session_maker(
            conv_engine, query_name_prefix="omnigent.subagent_retry_store", immediate=True
        )
        self._conversation_read = make_named_managed_session_maker(
            conv_engine, query_name_prefix="omnigent.subagent_retry_store"
        )

    def _execution_write(
        self,
        child_id: str,
        write: Callable[[Session], InputExecutionReceipt],
        *,
        recovery_id: str | None = None,
    ) -> InputExecutionReceipt:
        """Hold AP ancestor locks through the metadata admission commit.

        A split database does not share a transaction. Holding its AP locks
        until the journal commits still orders admission before retirement;
        same-engine mode uses one transaction to avoid a nested SQLite writer.
        """

        def locked(ap: Session) -> InputExecutionReceipt:
            lineage: list[tuple[str, str | None]] = []
            target: str | None = child_id
            seen: set[str] = set()
            while target is not None:
                if target in seen or len(seen) >= 256:
                    return InputExecutionReceipt(reason="invalid_ancestry")
                seen.add(target)
                row = ap.get(SqlConversation, (current_workspace_id(), target))
                if row is None:
                    return InputExecutionReceipt(reason="invalid_ancestry")
                lineage.append((row.id, row.parent_conversation_id))
                target = row.parent_conversation_id
            for identity, expected_parent in reversed(lineage):
                row = _current(ap, SqlConversation, (current_workspace_id(), identity))
                if row is None or row.parent_conversation_id != expected_parent:
                    return InputExecutionReceipt(reason="invalid_ancestry")
                closed_row = _current(
                    ap, SqlConversationLabel, (current_workspace_id(), identity, CLOSED_LABEL_KEY)
                )
                closed = closed_row.value if closed_row else None
                if (
                    row.archived
                    or row.archive_close_requested_revision is not None
                    or row.archive_close_claim_token is not None
                    or row.cancel_fenced_generation is not None
                    or is_session_closed({CLOSED_LABEL_KEY: closed} if closed else {}, row.title)
                ):
                    return InputExecutionReceipt(reason="child_retired")
                if recovery_id is not None:
                    from omnigent.server.host_load_queue import LABEL as LOAD_LABEL
                    from omnigent.server.session_choice import SLOT_LABEL
                    from omnigent.server.turn_recovery import RECOVERY_INPUT_LABEL

                    labels = dict(
                        ap.execute(
                            select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                                SqlConversationLabel.workspace_id == current_workspace_id(),
                                SqlConversationLabel.conversation_id == identity,
                            )
                        )
                        .tuples()
                        .all()
                    )
                    if (
                        labels.get("omnigent.startup") == "cancelled"
                        or any(
                            labels.get(name, "").startswith(("queued@", "releasing@"))
                            for name in (LOAD_LABEL, SLOT_LABEL)
                        )
                        or (
                            identity == child_id
                            and labels.get(RECOVERY_INPUT_LABEL) != recovery_id
                        )
                    ):
                        return InputExecutionReceipt(reason="recovery_superseded")
            if self._conversation_session.engine is self._session.engine:
                return write(ap)
            return run_write_transaction(self._session, "admit_execution", write)

        return run_write_transaction(self._conversation_session, "lock_execution_lineage", locked)

    def admit_execution(
        self, child_id: str, claim: InputExecutionClaim, *, runner_id: str | None
    ) -> InputExecutionReceipt:
        """Called only by the authenticated receiver at its final input boundary."""

        def write(db: Session) -> InputExecutionReceipt:
            binding = self._bindings(db, {child_id}).get(child_id)
            if binding is None or binding.runner_id != runner_id:
                return InputExecutionReceipt(reason="stale_runner")
            pending_control = db.scalar(
                select(SqlRetryInput.input_id)
                .where(
                    SqlRetryInput.workspace_id == current_workspace_id(),
                    SqlRetryInput.target_id == child_id,
                    SqlRetryInput.kind == "control",
                    SqlRetryInput.state == "prepared",
                )
                .with_for_update()
            )
            prior_receipt = _current(db, SqlRetryInput, (current_workspace_id(), claim.input_id))
            if pending_control is not None and (
                (prior_receipt is None or prior_receipt.state != "accepted")
                and claim.boundary not in {"injection_accept", "injection_refuse"}
            ):
                return InputExecutionReceipt(state="pending", reason="control_pending")
            if claim.boundary.startswith("injection_"):
                if claim.kind != "ordinary" or claim.turn_id is None:
                    return InputExecutionReceipt(reason="invalid_injection_input")
                return self._admit_injection(db, child_id, claim)
            if claim.boundary != "receiver":
                return InputExecutionReceipt(reason="invalid_native_admission")
            receipt = _current(db, SqlRetryInput, (current_workspace_id(), claim.input_id))
            if receipt is not None:
                original_turn = (receipt.reason or {}).get("execution_turn_id", receipt.turn_id)
                injection_refused = (
                    claim.kind == "ordinary"
                    and receipt.kind == "human"
                    and receipt.state == "closed"
                    and receipt.payload.get("injection") is True
                    and (receipt.reason or {}).get("code") == "injection_refused"
                )
                if (
                    receipt.target_id != child_id
                    or receipt.kind not in {"human", "control"}
                    or receipt.payload.get("workflow_answer_digest")
                    != claim.workflow_answer_digest
                    or (
                        original_turn != claim.turn_id
                        and not (claim.kind == "recovery" and receipt.state == "closed")
                        and not injection_refused
                    )
                ):
                    return InputExecutionReceipt(reason="input_identity_conflict")
                if receipt.state != "accepted":
                    retry_after = (receipt.reason or {}).get("retry_after")
                    if (
                        (claim.kind != "recovery" and not injection_refused)
                        or receipt.state != "closed"
                        or claim.admission_deadline is None
                        or (
                            claim.admission_deadline is not None
                            and time.time() >= claim.admission_deadline
                        )
                        or original_turn == claim.turn_id
                        or claim.turn_id in (receipt.reason or {}).get("refused_turns", {})
                        or (
                            not injection_refused
                            and (retry_after is None or time.time() < retry_after)
                        )
                    ):
                        return InputExecutionReceipt(
                            reason="input_closed", receipt=_input(receipt)
                        )
                    receipt.state = "accepted"
                    control = self._child_control(db, child_id)
                    receipt.expected_input_generation = control.generation
                    control.generation += 1
                    control.turn_id, control.input_id = claim.turn_id, claim.input_id
                    receipt.input_generation = control.generation
                    receipt.turn_id, receipt.reason = claim.turn_id, None
                    receipt.version += 1
                return InputExecutionReceipt(
                    state="accepted", reason="accepted", receipt=_input(receipt)
                )
            control = self._child_control(db, child_id)
            if claim.admission_deadline is not None and time.time() >= claim.admission_deadline:
                return InputExecutionReceipt(reason="input_expired")
            previous = (
                _current(db, SqlRetryInput, (current_workspace_id(), control.input_id))
                if control.input_id
                else None
            )
            native_floor = (previous.payload if previous else {}).get("native_floor")
            if claim.native_generation is not None:
                if (
                    native_floor
                    and native_floor.get("runner_id") == runner_id
                    and native_floor["generation"] >= claim.native_generation
                ):
                    return InputExecutionReceipt(reason="superseded")
                native_floor = {"runner_id": runner_id, "generation": claim.native_generation}
            previous_generation = control.generation
            control.generation += 1
            control.turn_id, control.input_id = claim.turn_id, claim.input_id
            payload: dict[str, Any] = {"native_floor": native_floor} if native_floor else {}
            if claim.workflow_answer_digest is not None:
                payload["workflow_answer_digest"] = claim.workflow_answer_digest
            receipt = SqlRetryInput(
                input_id=claim.input_id,
                chain_id=None,
                target_id=child_id,
                kind="human" if claim.turn_id is not None else "control",
                attempt=0,
                state="accepted",
                payload=payload,
                version=0,
                expected_input_generation=previous_generation,
                turn_id=claim.turn_id,
                input_generation=control.generation,
                reason=None,
            )
            db.add(receipt)
            return InputExecutionReceipt(
                state="accepted", reason="accepted", receipt=_input(receipt)
            )

        return self._execution_write(
            child_id, write, recovery_id=claim.input_id if claim.kind == "recovery" else None
        )

    def _admit_injection(
        self, db: Session, child_id: str, claim: InputExecutionClaim
    ) -> InputExecutionReceipt:
        """Keep an input reserved until delivery is accepted or explicitly refused."""
        control = self._child_control(db, child_id)
        receipt = _current(db, SqlRetryInput, (current_workspace_id(), claim.input_id))
        if claim.boundary == "injection_reserve":
            if receipt is not None:
                # Even the same turn cannot submit the same reservation twice.
                return InputExecutionReceipt(reason="input_already_reserved")
            if control.turn_id != claim.turn_id:
                return InputExecutionReceipt(reason="superseded")
            if claim.admission_deadline is None or time.time() >= claim.admission_deadline:
                return InputExecutionReceipt(reason="input_expired")
            receipt = SqlRetryInput(
                input_id=claim.input_id,
                chain_id=None,
                target_id=child_id,
                kind="human",
                attempt=0,
                state="reserved",
                payload={
                    "injection": True,
                    **(
                        {"workflow_answer_digest": claim.workflow_answer_digest}
                        if claim.workflow_answer_digest is not None
                        else {}
                    ),
                },
                version=0,
                expected_input_generation=control.generation,
                turn_id=claim.turn_id,
                input_generation=None,
                reason=None,
            )
            db.add(receipt)
            return InputExecutionReceipt(
                state="reserved", reason="reserved", receipt=_input(receipt)
            )
        if (
            receipt is None
            or receipt.target_id != child_id
            or receipt.chain_id is not None
            or receipt.kind != "human"
            or receipt.payload.get("injection") is not True
            or receipt.payload.get("workflow_answer_digest") != claim.workflow_answer_digest
            or receipt.turn_id != claim.turn_id
        ):
            return InputExecutionReceipt(reason="input_identity_conflict")
        if receipt.state == "accepted" and claim.boundary == "injection_accept":
            return InputExecutionReceipt(
                state="accepted", reason="accepted", receipt=_input(receipt)
            )
        if receipt.state != "reserved":
            return InputExecutionReceipt(reason="input_closed", receipt=_input(receipt))
        if claim.boundary == "injection_refuse":
            receipt.state, receipt.reason = "closed", {"code": "injection_refused"}
            receipt.version += 1
            return InputExecutionReceipt(reason="injection_refused", receipt=_input(receipt))
        if (
            control.turn_id != claim.turn_id
            or control.generation != receipt.expected_input_generation
        ):
            return InputExecutionReceipt(reason="superseded", receipt=_input(receipt))
        control.generation += 1
        control.input_id = claim.input_id
        receipt.state, receipt.input_generation = "accepted", control.generation
        receipt.version += 1
        return InputExecutionReceipt(state="accepted", reason="accepted", receipt=_input(receipt))

    def resolve_execution(
        self, child_id: str, claim: InputExecutionClaim, *, runner_id: str, close: bool
    ) -> InputExecutionReceipt:
        """Close the same ID before a timed-out receiver can refuse consumption."""

        def write(db: Session) -> InputExecutionReceipt:
            binding = self._bindings(db, {child_id}).get(child_id)
            if binding is None or binding.runner_id != runner_id:
                return InputExecutionReceipt(reason="stale_runner")
            receipt = _current(db, SqlRetryInput, (current_workspace_id(), claim.input_id))
            if receipt is not None:
                if (
                    receipt.target_id != child_id
                    or receipt.payload.get("workflow_answer_digest")
                    != claim.workflow_answer_digest
                ):
                    return InputExecutionReceipt(reason="input_identity_conflict")
                if receipt.state in {"closed", "rejected"}:
                    if close and claim.kind == "recovery" and receipt.state == "closed":
                        _abandon_recovery_attempt(receipt, claim)
                        receipt.version += 1
                    return InputExecutionReceipt(
                        reason=(receipt.reason or {}).get("code", "input_closed"),
                        receipt=_input(receipt),
                    )
                if receipt.state == "reserved" and receipt.turn_id != claim.turn_id:
                    return InputExecutionReceipt(reason="input_identity_conflict")
                if receipt.state == "accepted":
                    original = (receipt.reason or {}).get("execution_turn_id", receipt.turn_id)
                    if original != claim.turn_id:
                        return InputExecutionReceipt(reason="input_identity_conflict")
                    return InputExecutionReceipt(
                        state="accepted", reason="accepted", receipt=_input(receipt)
                    )
                if not close:
                    return InputExecutionReceipt(
                        state="pending", reason="acceptance_unknown", receipt=_input(receipt)
                    )
                receipt.state, receipt.reason = (
                    "closed",
                    {
                        "code": "acceptance_unknown",
                        "retry_after": claim.admission_deadline,
                    },
                )
                receipt.turn_id = claim.turn_id
                if claim.kind == "recovery":
                    _abandon_recovery_attempt(receipt, claim)
                receipt.version += 1
            elif close:
                receipt = SqlRetryInput(
                    input_id=claim.input_id,
                    chain_id=None,
                    target_id=child_id,
                    kind="human" if claim.turn_id is not None else "control",
                    attempt=0,
                    state="closed",
                    payload=(
                        {"workflow_answer_digest": claim.workflow_answer_digest}
                        if claim.workflow_answer_digest is not None
                        else {}
                    ),
                    version=0,
                    expected_input_generation=None,
                    turn_id=claim.turn_id,
                    input_generation=None,
                    reason={"code": "acceptance_unknown", "retry_after": claim.admission_deadline},
                )
                db.add(receipt)
                if claim.kind == "recovery":
                    _abandon_recovery_attempt(receipt, claim)
            else:
                return InputExecutionReceipt(state="pending", reason="acceptance_unknown")
            return InputExecutionReceipt(reason="input_closed", receipt=_input(receipt))

        return run_write_transaction(self._session, "resolve_receiver_execution", write)

    def begin_control(self, child_id: str, input_id: str, *, runner_id: str | None) -> bool:
        """Reserve control ordering without claiming that the control succeeded."""

        def write(db: Session) -> bool:
            binding = self._bindings(db, {child_id}).get(child_id)
            if binding is None or binding.runner_id != runner_id:
                return False
            receipt = _current(db, SqlRetryInput, (current_workspace_id(), input_id))
            if receipt is not None:
                return (
                    receipt.target_id == child_id
                    and receipt.kind == "control"
                    and receipt.state == "prepared"
                )
            control = self._child_control(db, child_id)
            db.add(
                SqlRetryInput(
                    input_id=input_id,
                    chain_id=None,
                    target_id=child_id,
                    kind="control",
                    attempt=0,
                    state="prepared",
                    payload={},
                    version=0,
                    expected_input_generation=control.generation,
                    turn_id=None,
                    input_generation=None,
                    reason=None,
                )
            )
            return True

        return run_write_transaction(self._session, "reserve_control_order", write)

    def finish_control(self, child_id: str, input_id: str, *, accepted: bool) -> bool:
        def write(db: Session) -> bool:
            binding = self._bindings(db, {child_id}).get(child_id)
            receipt = _current(db, SqlRetryInput, (current_workspace_id(), input_id))
            if receipt is None or receipt.target_id != child_id or receipt.kind != "control":
                return False
            if receipt.state != "prepared":
                return receipt.state == "accepted"
            if not accepted or binding is None:
                receipt.state, receipt.reason = "rejected", {"code": "control_refused"}
                receipt.version += 1
                return False
            # The reservation orders a control on the session, including a
            # receiver rebind while its transport is in flight.
            control = self._child_control(db, child_id)
            previous = (
                _current(db, SqlRetryInput, (current_workspace_id(), control.input_id))
                if control.input_id
                else None
            )
            floor = (previous.payload if previous else {}).get("native_floor")
            control.generation += 1
            control.turn_id, control.input_id = None, input_id
            receipt.state, receipt.input_generation = "accepted", control.generation
            receipt.payload = {"native_floor": floor} if floor else {}
            receipt.version += 1
            return True

        return run_write_transaction(self._session, "settle_control_order", write)

    def list_controls(self, child_id: str) -> list[RetryInput]:
        with self._read("list_unresolved_controls") as db:
            return [
                _input(row)
                for row in db.scalars(
                    select(SqlRetryInput).where(
                        SqlRetryInput.workspace_id == current_workspace_id(),
                        SqlRetryInput.target_id == child_id,
                        SqlRetryInput.kind == "control",
                        SqlRetryInput.state == "prepared",
                    )
                )
            ]

    def retire_control(self, child_id: str, input_id: str, *, expected_version: int) -> bool:
        """Unknown delivery stays unknown until recovery retires it."""

        def write(db: Session) -> bool:
            if child_id not in self._bindings(db, {child_id}):
                return False
            receipt = _current(db, SqlRetryInput, (current_workspace_id(), input_id))
            if receipt is None or receipt.target_id != child_id or receipt.kind != "control":
                return False
            if receipt.state != "prepared":
                return receipt.state == "closed"
            if receipt.version != expected_version:
                return False
            receipt.state = "closed"
            receipt.reason = {"code": "control_outcome_unknown"}
            receipt.version += 1
            control = self._child_control(db, child_id)
            if control.generation == receipt.expected_input_generation:
                previous = (
                    _current(db, SqlRetryInput, (current_workspace_id(), control.input_id))
                    if control.input_id
                    else None
                )
                floor = (previous.payload if previous else {}).get("native_floor")
                control.generation += 1
                control.turn_id, control.input_id = None, input_id
                receipt.input_generation = control.generation
                receipt.payload = {"native_floor": floor} if floor else {}
            return True

        return run_write_transaction(self._session, "retire_reconciled_control", write)

    def bind_native_turn(
        self,
        child_id: str,
        *,
        input_id: str,
        turn_id: str,
        runner_id: str,
        native_generation: int | None = None,
    ) -> InputExecutionReceipt:
        """Join an existing receiver admission to its real native turn once."""
        _identifier(turn_id)

        def write(db: Session) -> InputExecutionReceipt:
            binding = self._bindings(db, {child_id}).get(child_id)
            if binding is None or binding.runner_id != runner_id:
                return InputExecutionReceipt(reason="stale_runner")
            receipt = _current(db, SqlRetryInput, (current_workspace_id(), input_id))
            if (
                receipt is None
                or receipt.target_id != child_id
                or receipt.state not in {"reserved", "accepted"}
            ):
                return InputExecutionReceipt(reason="execution_not_admitted")
            original = receipt.turn_id
            if receipt.state == "reserved":
                return InputExecutionReceipt(reason="superseded")
            if receipt.turn_id != turn_id and (
                receipt.kind == "control" or (receipt.reason or {}).get("native_turn_id")
            ):
                return InputExecutionReceipt(reason="input_identity_conflict")
            if receipt.turn_id != turn_id:
                receipt.reason = {"execution_turn_id": original, "native_turn_id": turn_id}
                receipt.turn_id = turn_id
                receipt.version += 1
            control = self._child_control(db, child_id)
            current_input = (
                _current(db, SqlRetryInput, (current_workspace_id(), control.input_id))
                if control.input_id
                else None
            )
            floor = (current_input.payload if current_input else {}).get("native_floor")
            if (
                native_generation is not None
                and current_input is not None
                and (
                    not floor
                    or floor.get("runner_id") != runner_id
                    or floor["generation"] < native_generation
                )
            ):
                current_input.payload = {
                    **current_input.payload,
                    "native_floor": {"runner_id": runner_id, "generation": native_generation},
                }
            if (control.input_id, control.turn_id) == (input_id, original):
                control.turn_id = turn_id
            return InputExecutionReceipt(
                state="accepted", reason="accepted", receipt=_input(receipt)
            )

        # Binding is historical evidence, including a terminal after retirement.
        return run_write_transaction(self._session, "bind_native_execution_turn", write)

    @staticmethod
    def _bindings(db: Session, ids: set[str]) -> dict[str, SqlConversationMetadata]:
        rows = db.scalars(
            select(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id.in_(sorted(ids)),
            )
            .order_by(SqlConversationMetadata.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        return {row.id: row for row in rows}

    @staticmethod
    def _child_control(db: Session, child_id: str) -> SqlRetryControl:
        row = _current(db, SqlRetryControl, (current_workspace_id(), child_id))
        if row is None:
            row = SqlRetryControl(child_id=child_id, generation=0, turn_id=None, input_id=None)
            db.add(row)
        return row

    def get_control(self, child_id: str) -> RetryControl | None:
        with self._read("read_input_generation") as db:
            row = db.get(SqlRetryControl, (current_workspace_id(), child_id))
            return _control(row) if row else None

    def get_input(self, input_id: str) -> RetryInput | None:
        with self._read("read_input_receipt") as db:
            row = db.get(SqlRetryInput, (current_workspace_id(), input_id))
            return _input(row) if row else None
