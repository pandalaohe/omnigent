"""Persistent store of each session's append-only journal.

Entries are rows of ``session_journal_entries`` in the database that holds the
session's metadata. An append locks the session's ``session_journal_heads`` row,
which allocates positions, so one session's appends run one at a time while
other sessions' appends and the session's metadata updates don't wait. An
append carries an idempotency key, so a retried append returns the entry its
first attempt wrote instead of writing it twice.

An entry's content is the kind's compressed JSON, at most
:data:`~omnigent.db.db_models.MAX_STORED_VALUE_BYTES` bytes stored. The store
encodes it, not the column type: a deployment that encrypts journal content
overrides :meth:`SessionJournalStore._encode_contents` and
:meth:`SessionJournalStore._decode_contents` to transform a whole batch in one
call. The size check runs on the encoded bytes, so an agent gets
``entry_too_large`` before the write, encryption overhead included.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any, TypeVar

from sqlalchemy import Select, delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from omnigent.db import compression
from omnigent.db.db_models import (
    MAX_STORED_VALUE_BYTES,
    SqlConversationMetadata,
    SqlSessionJournalEntry,
    SqlSessionJournalHead,
    current_workspace_id,
)
from omnigent.db.enum_codecs import decode_journal_entry_kind, encode_journal_entry_kind
from omnigent.db.utils import (
    NamedManagedSessionMaker,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import work_blocks
from omnigent.entities.session_journal import (
    IDEMPOTENCY_KEY_MAX_CHARS,
    JOURNAL_KINDS,
    JOURNAL_MAX_ENTRIES,
    JOURNAL_PAGE_MAX,
    LINKED_SESSIONS_MAX,
    DroppedPlanStep,
    InvalidJournalEntryError,
    JournalAppend,
    JournalEntry,
    JournalEntryTooLargeError,
    JournalFullError,
    JournalPage,
    StepNotReadyError,
    WorkflowRunPage,
    is_cleared_plan,
    normalize_content,
    normalize_step_id,
)
from omnigent.errors import StaleCursorError
from omnigent.util.uuid import InvalidUuidError, parse_uuid, uuid_to_bytes

_PLAN_KIND = encode_journal_entry_kind("plan")
_STATUS_KIND = encode_journal_entry_kind("status")
_NOTE_KIND = encode_journal_entry_kind("note")
_DISPATCH_KIND = encode_journal_entry_kind("dispatch")
_DISPATCH_RESULT_KIND = encode_journal_entry_kind("dispatch_result")
_PLAN_STATUS_KIND = encode_journal_entry_kind("plan_status")
# A fork doesn't own the parent's workers, so their dispatches stay behind.
_KINDS_A_FORK_LEAVES = frozenset(
    encode_journal_entry_kind(kind) for kind in ("dispatch", "dispatch_result")
)
# Session deletion removes at most this many entries per transaction, and a
# statement's IN list names at most this many keys.
JOURNAL_DELETE_BATCH = 200
# Journal copies read and write at most this many entries per transaction.
JOURNAL_COPY_BATCH = 200

_Statement = TypeVar("_Statement", bound=Select[Any])


def _using(statement: _Statement, index: str) -> _Statement:
    """Pin a journal read to *index* on MySQL.

    The kind and kind-and-step indexes share their leading columns, and MySQL
    can pick the wrong one and sort, or walk the primary key and filter; the
    index audit caught both. SQLite and Postgres choose correctly unaided.
    """
    return statement.with_hint(SqlSessionJournalEntry, f"FORCE INDEX ({index})", "mysql")


def _page_index(*, kind: bool, step: bool) -> str:
    """The index that serves a page with these filters in position order."""
    if kind and step:
        return "ix_session_journal_entries_kind_step"
    if kind:
        return "ix_session_journal_entries_kind"
    if step:
        return "ix_session_journal_entries_step"
    return "PRIMARY"


class JournalSessionNotFoundError(Exception):
    """The session doesn't exist, or was deleted while the append ran."""


@dataclass(frozen=True)
class CurrentRunJournalSnapshot:
    """Active plan, latest per-step statuses, and wait entries for the current run."""

    plan: JournalEntry
    run_id: str
    latest_statuses: dict[str, JournalEntry]
    wait_entries: list[JournalEntry]


def _set_next_position(session: Session, conversation_id: str, next_position: int) -> None:
    """Advance a session's heads row, a primary-key update."""
    session.execute(
        update(SqlSessionJournalHead)
        .where(
            SqlSessionJournalHead.workspace_id == current_workspace_id(),
            SqlSessionJournalHead.conversation_id == conversation_id,
        )
        .values(next_position=next_position)
        .with_hint("FORCE INDEX (PRIMARY)", dialect_name="mysql")
    )


def _entry_id(value: str, name: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError as exc:
        raise ValueError(f"{name} must be an entry ID") from exc


def _workflow_id(value: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError as exc:
        raise InvalidJournalEntryError("workflow_id must be a workflow ID") from exc


def _run_cursor(plan: JournalEntry) -> str:
    """Where the next page of a workflow's runs starts, e.g. ``"1762900000.0123…cdef.4"``."""
    return f"{plan.created_at}.{plan.conversation_id}.{plan.position}"


def _parse_run_cursor(cursor: str) -> tuple[int, str, int]:
    """The ``(created_at, conversation_id, position)`` a runs cursor names."""
    parts = cursor.split(".")
    try:
        if len(parts) != 3:
            raise ValueError(cursor)
        return int(parts[0]), uuid_to_bytes(parts[1]).hex(), int(parts[2])
    except (ValueError, InvalidUuidError) as exc:
        raise ValueError("before must be a cursor from a previous page") from exc


def _plan_graph(content: Mapping[str, Any]) -> dict[str, set[str]]:
    return {step["id"]: set(step["depends_on"]) for step in content["steps"]}


class SessionJournalStore:
    """SQLAlchemy-backed store of each session's journal."""

    def __init__(self, storage_location: str) -> None:
        """Open the store.

        :param storage_location: SQLAlchemy URI of the database holding
            ``omnigent_conversation_metadata``, e.g. ``"sqlite:///omnigent.db"``.
        """
        self.storage_location = storage_location
        engine = get_or_create_engine(storage_location)
        self._dialect = engine.dialect.name
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.session_journal"
        )
        self._history_session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.session_journal", reuse_shared_reads=False
        )
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.session_journal", immediate=True
        )

    def _encode_contents(self, texts: Sequence[str]) -> list[bytes]:
        """Encode entries' JSON for the ``content`` column, one value per text, in order.

        Compressed and framed by default. A deployment that encrypts journal
        content overrides this and :meth:`_decode_contents`, transforming the
        whole batch in one call; its values must say they're encrypted
        (:func:`~omnigent.db.compression.encode_encrypted`) so a reader without
        the key fails closed.
        """
        return [compression.encode(text) or b"" for text in texts]

    def _decode_contents(self, stored: Sequence[bytes]) -> list[str]:
        """Decode a batch of ``content`` values, the inverse of :meth:`_encode_contents`.

        An encrypted value raises here: only the deployment that wrote it can read it.
        """
        return [compression.decode(bytes(value)) or "" for value in stored]

    def _stored_contents(self, contents: Sequence[Mapping[str, Any]]) -> list[bytes]:
        """The entries' encoded ``content``, refused when one doesn't fit the column."""
        stored = self._encode_contents(
            [
                json.dumps(content, ensure_ascii=False, separators=(",", ":"))
                for content in contents
            ]
        )
        for value in stored:
            if len(value) > MAX_STORED_VALUE_BYTES:
                raise JournalEntryTooLargeError(
                    "the stored entry", len(value), MAX_STORED_VALUE_BYTES
                )
        return stored

    def _entries(self, rows: Sequence[SqlSessionJournalEntry]) -> list[JournalEntry]:
        """Decode rows into entries, their contents in one batch."""
        contents = self._decode_contents([row.content for row in rows]) if rows else []
        return [
            JournalEntry(
                id=row.id,
                conversation_id=row.conversation_id,
                position=row.position,
                created_at=row.created_at,
                kind=decode_journal_entry_kind(row.kind),
                step=row.step,
                scheduled_task_run_id=row.scheduled_task_run_id,
                content=json.loads(content),
                workflow_id=row.workflow_id,
            )
            for row, content in zip(rows, contents, strict=True)
        ]

    # ── Appends ───────────────────────────────────────

    def validate_initial_plan(self, content: Mapping[str, Any]) -> None:
        """Check a first plan and its run marker, including storage codec overhead."""
        fields = normalize_content("plan", content)
        self._stored_contents(
            [{"version": 1, **fields, "graph_revision": uuid.uuid4().hex}, {"status": "started"}]
        )

    def _lock_head(self, session: Session, conversation_id: str) -> int:
        """Lock the session's heads row, creating it on the first append.

        :returns: The position the next entry gets.
        """
        values = {
            "workspace_id": current_workspace_id(),
            "conversation_id": conversation_id,
            "next_position": 0,
        }
        if self._dialect == "mysql":
            statement = (
                mysql_insert(SqlSessionJournalHead)
                .values(**values)
                .on_duplicate_key_update(next_position=SqlSessionJournalHead.next_position)
            )
        elif self._dialect == "sqlite":
            statement = (
                sqlite_insert(SqlSessionJournalHead).values(**values).on_conflict_do_nothing()
            )
        else:
            statement = pg_insert(SqlSessionJournalHead).values(**values).on_conflict_do_nothing()
        session.execute(statement)
        # SQLite has no FOR UPDATE; its immediate transaction already holds the write lock.
        return session.execute(
            select(SqlSessionJournalHead.next_position)
            .where(
                SqlSessionJournalHead.workspace_id == current_workspace_id(),
                SqlSessionJournalHead.conversation_id == conversation_id,
            )
            .with_for_update()
            .with_hint(SqlSessionJournalHead, "FORCE INDEX (PRIMARY)", "mysql")
        ).scalar_one()

    @staticmethod
    def _session_exists(session: Session, conversation_id: str) -> bool:
        """Whether the session's metadata row exists; a plain read that locks nothing."""
        return (
            session.execute(
                select(SqlConversationMetadata.id).where(
                    SqlConversationMetadata.workspace_id == current_workspace_id(),
                    SqlConversationMetadata.id == conversation_id,
                )
            ).first()
            is not None
        )

    @staticmethod
    def _newest_kind_row(
        session: Session, conversation_id: str, kind: int, *, before_position: int | None = None
    ) -> SqlSessionJournalEntry | None:
        statement = (
            select(SqlSessionJournalEntry)
            .where(
                SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                SqlSessionJournalEntry.conversation_id == conversation_id,
                SqlSessionJournalEntry.kind == kind,
            )
            .order_by(SqlSessionJournalEntry.position.desc())
            .limit(1)
        )
        if before_position is not None:
            statement = statement.where(SqlSessionJournalEntry.position < before_position)
        return session.execute(
            _using(statement, "ix_session_journal_entries_kind")
        ).scalar_one_or_none()

    @staticmethod
    def _oldest_kind_row(
        session: Session, conversation_id: str, kind: int, *, after_position: int | None = None
    ) -> SqlSessionJournalEntry | None:
        statement = (
            select(SqlSessionJournalEntry)
            .where(
                SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                SqlSessionJournalEntry.conversation_id == conversation_id,
                SqlSessionJournalEntry.kind == kind,
            )
            .order_by(SqlSessionJournalEntry.position)
            .limit(1)
        )
        if after_position is not None:
            statement = statement.where(SqlSessionJournalEntry.position > after_position)
        return session.execute(
            _using(statement, "ix_session_journal_entries_kind")
        ).scalar_one_or_none()

    def _owns_its_plan(self, session: Session, conversation_id: str) -> bool:
        """Whether the session planned before any run served it.

        A session's first non-cleared plan written with no run and no saved
        workflow is the session's own: a run serving it continues that plan and
        its replans keep the marks of the steps they keep. Leading ``clear``
        entries don't claim ownership; a session whose first real plan is
        written by a run starts fresh progress on each run.
        """
        after_position: int | None = None
        while True:
            first = self._oldest_kind_row(
                session, conversation_id, _PLAN_KIND, after_position=after_position
            )
            if first is None:
                return False
            if not is_cleared_plan(self._entries([first])[0].content):
                return first.scheduled_task_run_id is None and first.workflow_id is None
            after_position = first.position

    @staticmethod
    def _run_end_row(
        session: Session, conversation_id: str, *, position: int, run_id: str | None
    ) -> SqlSessionJournalEntry | None:
        """The entry that ends the run a plan at *position* belongs to.

        The session's next run begins at its next boundary, and a run serving a
        session that keeps its own plan writes none, so the first entry the
        session stamps with another run ends the plan's run too.
        """
        entries = SqlSessionJournalEntry
        return session.execute(
            _using(
                select(entries)
                .where(
                    entries.workspace_id == current_workspace_id(),
                    entries.conversation_id == conversation_id,
                    entries.position > position,
                    or_(
                        entries.kind == _PLAN_STATUS_KIND,
                        entries.scheduled_task_run_id.is_distinct_from(run_id),
                    ),
                )
                .order_by(entries.position)
                .limit(1),
                "PRIMARY",
            )
        ).scalar_one_or_none()

    @staticmethod
    def _default_step(steps: list[dict[str, Any]] | None) -> str:
        """The step a status names when it names none: the only step of a one-step plan.

        :param steps: The current plan's steps, or None when the session has no plan.
        """
        if steps is None or len(steps) != 1:
            raise InvalidJournalEntryError(
                "step is required unless the current plan has exactly one step"
                if steps is not None
                else "step is required: the session has no plan"
            )
        return steps[0]["id"]

    def _unfinished_dependencies(
        self,
        session: Session,
        conversation_id: str,
        steps: list[dict[str, Any]] | None,
        step: str,
        *,
        start_position: int | None = None,
        since: Mapping[str, int] | None = None,
    ) -> list[str]:
        """The steps *step* depends on whose newest status isn't ``done``, in plan order.

        A step that isn't in the current plan, or a session with no plan, waits on
        nothing here.
        """
        current = next((item for item in steps or [] if item["id"] == step), None)
        if current is None or not current["depends_on"]:
            return []
        # A saved workflow starts fresh; replans retain progress within that run.
        if start_position is None:
            run = self._newest_kind_row(session, conversation_id, _PLAN_STATUS_KIND)
            start_position = run.position if run is not None else None
        newest = [
            self._newest_status_row(
                session,
                conversation_id,
                dependency,
                start_position=start_position,
            )
            for dependency in current["depends_on"]
        ]
        done = {
            entry.step
            for entry in self._entries([row for row in newest if row is not None])
            if entry.content.get("status") == "done"
            and entry.position >= (since or {}).get(entry.step or "", 0)
        }
        return [dependency for dependency in current["depends_on"] if dependency not in done]

    @staticmethod
    def _newest_status_row(
        session: Session,
        conversation_id: str,
        step: str,
        *,
        start_position: int | None = None,
        end_position: int | None = None,
    ) -> SqlSessionJournalEntry | None:
        """The step's newest status, optionally within ``[start_position, end_position)``."""
        entries = SqlSessionJournalEntry
        statement = select(entries).where(
            entries.workspace_id == current_workspace_id(),
            entries.conversation_id == conversation_id,
            entries.kind == _STATUS_KIND,
            entries.step == step,
        )
        if start_position is not None:
            statement = statement.where(entries.position >= start_position)
        if end_position is not None:
            statement = statement.where(entries.position < end_position)
        return session.execute(
            _using(
                statement.order_by(entries.position.desc()).limit(1),
                "ix_session_journal_entries_kind_step",
            )
        ).scalar_one_or_none()

    def _dispatches_after(
        self,
        session: Session,
        conversation_id: str,
        step: str,
        *,
        after_position: int,
    ) -> list[str]:
        """Session IDs dispatched for *step* strictly after *after_position*, oldest first."""
        entries = SqlSessionJournalEntry
        rows = (
            session.execute(
                _using(
                    select(entries)
                    .where(
                        entries.workspace_id == current_workspace_id(),
                        entries.conversation_id == conversation_id,
                        entries.kind == _DISPATCH_KIND,
                        entries.step == step,
                        entries.position > after_position,
                    )
                    .order_by(entries.position),
                    "ix_session_journal_entries_kind_step",
                )
            )
            .scalars()
            .all()
        )
        return [
            sid
            for entry in self._entries(rows)
            if entry.content.get("wait_kind") in (None, "session")
            and isinstance((sid := entry.content.get("session_id")), str)
            and sid
        ]

    def _dropped_unfinished_steps(
        self,
        session: Session,
        conversation_id: str,
        *,
        previous_content: Mapping[str, Any] | None,
        new_steps: Sequence[Mapping[str, Any]],
        boundary_position: int | None,
        end_position: int | None = None,
    ) -> tuple[DroppedPlanStep, ...]:
        """Steps from *previous_content* omitted by *new_steps* whose status isn't ``done``."""
        if previous_content is None or is_cleared_plan(previous_content):
            return ()
        kept = {step["id"] for step in new_steps}
        removed = [step for step in previous_content.get("steps", []) if step["id"] not in kept]
        if not removed:
            return ()
        rows = [
            self._newest_status_row(
                session,
                conversation_id,
                step["id"],
                start_position=boundary_position,
                end_position=end_position,
            )
            for step in removed
        ]
        decoded = iter(self._entries([row for row in rows if row is not None]))
        dropped: list[DroppedPlanStep] = []
        for step, row in zip(removed, rows, strict=True):
            status = (
                "not_started"
                if row is None
                else str(next(decoded).content.get("status") or "not_started")
            )
            if status != "done":
                dropped.append(DroppedPlanStep(id=step["id"], name=step["name"], status=status))
        return tuple(dropped)

    def _require_current_recheck_wait(
        self,
        session: Session,
        conversation_id: str,
        wait_id: str,
        *,
        step: str,
        scheduled_task_run_id: str | None,
        steps: list[dict[str, Any]],
        boundary_position: int | None,
    ) -> None:
        """Compare inside the append's session-head lock, before recording the result."""
        if not any(item["id"] == step for item in steps):
            raise InvalidJournalEntryError(
                f"recheck_of names a wait for step {step!r}, which isn't in the current plan"
            )
        latest = self._newest_status_row(
            session, conversation_id, step, start_position=boundary_position
        )
        if latest is None or latest.id != wait_id:
            raise InvalidJournalEntryError("recheck_of must name the current wait for this step")
        if latest.scheduled_task_run_id != scheduled_task_run_id:
            raise InvalidJournalEntryError("recheck_of names a wait from another run")
        if self._entries([latest])[0].content.get("status") != "needs_input":
            raise InvalidJournalEntryError("recheck_of must name a needs_input wait")

    def _input_plan(self, session: Session, sid: str, base_id: str) -> JournalEntry:
        entries = SqlSessionJournalEntry
        row = session.scalar(
            _using(
                select(entries)
                .where(
                    entries.workspace_id == current_workspace_id(),
                    entries.conversation_id == sid,
                    entries.id == base_id,
                    entries.kind == _PLAN_KIND,
                )
                .limit(1),
                "ix_session_journal_entries_id",
            )
        )
        if row is None:
            raise work_blocks.WorkConflict("base unavailable")
        return self._entries([row])[0]

    def _work_plan(
        self,
        session: Session,
        previous: SqlSessionJournalEntry,
        current: dict[str, Any],
        boundary: SqlSessionJournalEntry | None,
        base_id: str,
        ops: list[work_blocks.Operation],
    ) -> dict[str, Any]:
        """Resolve the caller's snapshot inside the locked journal and current run."""
        sid = previous.conversation_id
        start = boundary.position if boundary else -1
        base = current
        if previous.id != base_id:
            original = self._input_plan(session, sid, base_id)
            if original.position <= start or is_cleared_plan(original.content):
                raise work_blocks.WorkConflict("base unavailable")
            base = original.content
        lineage = current.get("lineage_id")
        if not lineage:
            first = self._oldest_kind_row(session, sid, _PLAN_KIND, after_position=start)
            assert first is not None
            lineage = (
                previous.id if is_cleared_plan(self._entries([first])[0].content) else first.id
            )
        blocks, steps = work_blocks.edit_layout(base, current, sid, ops)
        return {
            **{k: current[k] for k in ("name", "source", "description") if k in current},
            "steps": steps,
            work_blocks.KEY: blocks,
            "work_session": sid,
            "lineage_id": lineage,
            "work_request": work_blocks.fingerprint(base_id, ops),
        }

    def append(
        self,
        conversation_id: str,
        kind: str,
        content: Mapping[str, Any],
        *,
        idempotency_key: str,
        step: str | None = None,
        scheduled_task_run_id: str | None = None,
        workflow_id: str | None = None,
        start_run: bool = True,
        require_plan_id: str | None = None,
        work_ops: list[work_blocks.Operation] | None = None,
        result_plan_id: str | None = None,
    ) -> JournalAppend:
        """Append an entry to the session's journal.

        :param conversation_id: The session, e.g. ``"0123…cdef"``.
        :param kind: One of :data:`~omnigent.entities.session_journal.JOURNAL_KINDS`.
        :param content: The kind's fields, checked with
            :func:`~omnigent.entities.session_journal.normalize_content`. A plan's
            version increments here; its graph revision changes only for a new
            invocation or changed step dependencies.
        :param idempotency_key: Names the write, e.g. ``"tool:toolu_01…"``. A
            retry with the same key returns the entry the first attempt wrote.
        :param step: The plan step the entry is about. A status without one
            names the only step of a one-step plan; a plan never has one.
        :param scheduled_task_run_id: The automation run the session is serving.
            Its first write starts fresh progress, copying the current plan if
            the write isn't itself a plan. A session that planned before any run
            keeps its plan's progress, so a run serving it starts nothing.
        :param workflow_id: The saved workflow a plan starts a run of, e.g.
            ``"0123…cdef"``. Only a plan names one; a status or note takes the
            current plan's.
        :param start_run: False to associate a saved workflow with ongoing work.
        :returns: The entry, and whether this call appended it.
        :raises InvalidJournalEntryError: If a field is invalid.
        :raises JournalEntryTooLargeError: If the stored content is too large.
        :raises JournalFullError: If the journal already holds
            :data:`~omnigent.entities.session_journal.JOURNAL_MAX_ENTRIES` entries.
        :raises StepNotReadyError: If a status names a step whose dependencies in
            the current plan aren't all done.
        :raises JournalSessionNotFoundError: If the session doesn't exist.
        """
        if work_ops is not None:
            if kind != "plan" or content or not require_plan_id or workflow_id or not work_ops:
                raise InvalidJournalEntryError(
                    "work edits require only a base plan and operations"
                )
            require_plan_id = _entry_id(require_plan_id, "require_plan_id")
            fields: dict[str, Any] = {}
        else:
            fields = normalize_content(kind, content)
        if result_plan_id is not None:
            if (
                kind != "status"
                or not step
                or fields["status"] not in {"done", "failed"}
                or set(fields) - {"status", "text"}
            ):
                raise InvalidJournalEntryError(
                    "a work result needs a step, done or failed and text"
                )
            result_plan_id = _entry_id(result_plan_id, "result_plan_id")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise InvalidJournalEntryError("idempotency_key must not be empty")
        if len(idempotency_key) > IDEMPOTENCY_KEY_MAX_CHARS:
            raise InvalidJournalEntryError(
                f"idempotency_key must be at most {IDEMPOTENCY_KEY_MAX_CHARS} characters"
            )
        if step is not None:
            if kind == "plan":
                raise InvalidJournalEntryError("a plan names no step; its steps are in the graph")
            step = normalize_step_id(step)
        elif kind in ("dispatch", "dispatch_result"):
            raise InvalidJournalEntryError(f"{kind} requires a step")
        recheck_of = fields.get("recheck_of") if kind == "status" else None
        if recheck_of is not None:
            # A resumed agent may retry the same evidence check with a new tool call ID.
            idempotency_key = f"recheck:{recheck_of}"
        clearing = kind == "plan" and is_cleared_plan(fields)
        if workflow_id is not None:
            if kind != "plan":
                raise InvalidJournalEntryError("only a plan names a workflow")
            if clearing:
                raise InvalidJournalEntryError("a cleared plan cannot name a workflow")
            workflow_id = _workflow_id(workflow_id)
        # Plan and status revision metadata is known only under the lock.
        stored = None if kind in ("plan", "status") else self._stored_contents([fields])[0]
        code = encode_journal_entry_kind(kind)

        def write(
            session: Session,
        ) -> tuple[
            SqlSessionJournalEntry,
            bool,
            dict[str, Any] | None,
            bool,
            tuple[DroppedPlanStep, ...],
        ]:
            position = self._lock_head(session, conversation_id)
            if not self._session_exists(session, conversation_id):
                raise JournalSessionNotFoundError(f"session {conversation_id!r} not found")
            earlier = session.execute(
                _using(
                    select(SqlSessionJournalEntry)
                    .where(
                        SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                        SqlSessionJournalEntry.conversation_id == conversation_id,
                        SqlSessionJournalEntry.idempotency_key == idempotency_key,
                    )
                    .order_by(SqlSessionJournalEntry.position)
                    .limit(1),
                    "ix_session_journal_entries_idempotency_key",
                )
            ).scalar_one_or_none()
            if earlier is not None:
                if kind == "status" and earlier.kind == encode_journal_entry_kind("note"):
                    archived = self._entries([earlier])[0]
                    if (
                        "result_status" in archived.content
                        and archived.content.get("result_plan_id") == result_plan_id
                        and archived.content["result_status"] == fields["status"]
                        and archived.content["body"] == fields["text"]
                        and (step is None or step == archived.step)
                    ):
                        return earlier, False, archived.content, False, ()
                if result_plan_id is not None:
                    saved = self._entries([earlier])[0]
                    if (
                        saved.content.get("result_plan_id") != result_plan_id
                        or saved.step != step
                        or saved.content.get("result_status", saved.content.get("status"))
                        != fields["status"]
                        or saved.content.get("body", saved.content.get("text")) != fields["text"]
                    ):
                        raise work_blocks.WorkConflict("request_id")
                    return earlier, False, saved.content, False, ()
                if earlier.kind != code:
                    raise InvalidJournalEntryError(
                        "idempotency_key was already used for a different kind of entry"
                    )
                if kind in ("dispatch", "dispatch_result"):
                    saved = self._entries([earlier])[0]
                    if saved.content != fields or saved.step != step:
                        raise InvalidJournalEntryError(
                            f"idempotency_key was already used for a different {kind} entry"
                        )
                if recheck_of is not None:
                    saved = self._entries([earlier])[0]
                    ignored_keys = {"graph_revision"}
                    if "linked_sessions" not in fields:
                        ignored_keys.add("linked_sessions")
                    previous_fields = {
                        k: v for k, v in saved.content.items() if k not in ignored_keys
                    }
                    if (
                        previous_fields != fields
                        or saved.scheduled_task_run_id != scheduled_task_run_id
                        or (step is not None and saved.step != step)
                    ):
                        raise InvalidJournalEntryError(
                            "recheck_of names a wait that is no longer current"
                        )
                if kind == "plan":
                    saved = self._entries([earlier])[0]
                    if work_ops is not None or "work_request" in saved.content:
                        if (
                            work_ops is None
                            or require_plan_id is None
                            or saved.content.get("work_request")
                            != work_blocks.fingerprint(require_plan_id, work_ops)
                        ):
                            raise work_blocks.WorkConflict("request_id")
                        return earlier, False, saved.content, False, ()
                    if not is_cleared_plan(saved.content):
                        prev_row = self._newest_kind_row(
                            session,
                            conversation_id,
                            _PLAN_KIND,
                            before_position=earlier.position,
                        )
                        prev_content = (
                            self._entries([prev_row])[0].content if prev_row is not None else None
                        )
                        prev_boundary = self._newest_kind_row(
                            session,
                            conversation_id,
                            _PLAN_STATUS_KIND,
                            before_position=earlier.position,
                        )
                        # A plan write that started a run inserted its own plan_status row
                        # directly before earlier (a fork remaps earlier.id without rewriting
                        # the run marker's idempotency_key).
                        if (
                            prev_boundary is not None
                            and prev_boundary.position == earlier.position - 1
                            and prev_boundary.idempotency_key is not None
                            and prev_boundary.idempotency_key.startswith("run:")
                            and earlier.idempotency_key
                            != f"plan:{prev_boundary.idempotency_key[4:]}"
                        ):
                            prev_boundary = self._newest_kind_row(
                                session,
                                conversation_id,
                                _PLAN_STATUS_KIND,
                                before_position=prev_boundary.position,
                            )
                        dropped = self._dropped_unfinished_steps(
                            session,
                            conversation_id,
                            previous_content=prev_content,
                            new_steps=saved.content.get("steps", []),
                            boundary_position=(
                                prev_boundary.position if prev_boundary is not None else None
                            ),
                            end_position=earlier.position,
                        )
                        return earlier, False, saved.content, False, dropped
                return earlier, False, None, False, ()
            entry_text, entry_content = stored, fields
            run_started_text = None
            copied_plan_text = None
            previous = self._newest_kind_row(session, conversation_id, _PLAN_KIND)
            boundary = self._newest_kind_row(session, conversation_id, _PLAN_STATUS_KIND)
            previous_content = (
                self._entries([previous])[0].content if previous is not None else None
            )
            has_active_plan = previous_content is not None and not is_cleared_plan(
                previous_content
            )
            if clearing and has_active_plan and previous is not None:
                run_origin = self._oldest_kind_row(
                    session,
                    conversation_id,
                    _PLAN_KIND,
                    after_position=None if boundary is None else boundary.position,
                )
                active_origin = (
                    run_origin is not None
                    and run_origin.workflow_id is not None
                    and self._run_end_row(
                        session,
                        conversation_id,
                        position=run_origin.position,
                        run_id=run_origin.scheduled_task_run_id,
                    )
                    is None
                )
                active_previous = (
                    previous.workflow_id is not None
                    and self._run_end_row(
                        session,
                        conversation_id,
                        position=previous.position,
                        run_id=previous.scheduled_task_run_id,
                    )
                    is None
                )
                if active_previous or active_origin:
                    raise InvalidJournalEntryError("cannot clear a saved workflow run")
            if require_plan_id is not None:
                if not has_active_plan or previous is None or previous_content is None:
                    raise InvalidJournalEntryError("the session has no plan; write one first")
                if previous.id != require_plan_id and work_ops is None:
                    raise InvalidJournalEntryError(
                        "the current plan changed before input was requested"
                    )
                if step is not None and not any(
                    item["id"] == step for item in previous_content["steps"]
                ):
                    raise InvalidJournalEntryError(f"step {step!r} isn't in the current plan")
            run_changed = (
                boundary.scheduled_task_run_id if boundary else None
            ) != scheduled_task_run_id and not self._owns_its_plan(session, conversation_id)
            starts_run = clearing or (
                (kind == "plan" or has_active_plan)
                and ((kind == "plan" and workflow_id is not None and start_run) or run_changed)
            )
            graph_revision = (
                uuid.uuid4().hex
                if starts_run
                else previous_content.get("graph_revision")
                if has_active_plan and previous_content is not None
                else None
            )
            dropped_steps: tuple[DroppedPlanStep, ...] = ()
            if kind == "plan":
                plan_fields: dict[str, Any] = fields
                if work_ops is not None:
                    assert previous is not None and previous_content is not None
                    assert require_plan_id is not None
                    if starts_run:
                        raise work_blocks.WorkConflict("run changed")
                    plan_fields = self._work_plan(
                        session, previous, previous_content, boundary, require_plan_id, work_ops
                    )
                elif previous_content and work_blocks.KEY in previous_content and not starts_run:
                    blocks = work_blocks.layout(previous_content, conversation_id)
                    retained = {item["id"] for item in fields["steps"]}
                    if any(step not in retained for block in blocks for step in block["steps"]):
                        raise work_blocks.WorkConflict(
                            "unlink removed steps before replacing plan"
                        )
                    plan_fields = {
                        **fields,
                        work_blocks.KEY: blocks,
                        "work_session": conversation_id,
                        "lineage_id": previous_content["lineage_id"],
                    }
                if (
                    previous_content
                    and has_active_plan
                    and not starts_run
                    and workflow_id is None
                    and previous is not None
                    and previous.workflow_id is None
                ):
                    # An ungrouped step can also own a live timer or pending reply.
                    boundaries = work_blocks.input_boundaries(
                        previous_content, plan_fields, conversation_id, position
                    )
                    # An added ID only needs a fence if it could inherit earlier
                    # progress or dispatches. Keep first-time completions valid
                    # without accumulating removed IDs in every plan snapshot.
                    added = boundaries.keys() - {item["id"] for item in previous_content["steps"]}
                    if added:
                        entries = SqlSessionJournalEntry
                        reused = session.scalars(
                            select(entries.step)
                            .where(
                                entries.workspace_id == current_workspace_id(),
                                entries.conversation_id == conversation_id,
                                entries.kind.in_(
                                    (_STATUS_KIND, _DISPATCH_KIND, _DISPATCH_RESULT_KIND)
                                ),
                                entries.step.in_(added),
                                entries.position > (boundary.position if boundary else -1),
                            )
                            .distinct()
                        )
                        for fresh in added.difference(reused):
                            del boundaries[fresh]
                    if boundaries or work_blocks.KEY in plan_fields:
                        plan_fields = {**plan_fields, "work_session": conversation_id}
                        plan_fields["work_since"] = boundaries
                        plan_fields["work_transfers"] = work_blocks.transfer_boundaries(
                            previous_content, plan_fields, conversation_id, position
                        )
                if not clearing and has_active_plan:
                    dropped_steps = self._dropped_unfinished_steps(
                        session,
                        conversation_id,
                        previous_content=previous_content,
                        new_steps=plan_fields["steps"],
                        boundary_position=boundary.position if boundary is not None else None,
                    )
                version = 1 if previous_content is None else previous_content["version"] + 1
                graph_revision = uuid.uuid4().hex
                if has_active_plan and previous_content is not None and not starts_run:
                    if _plan_graph(plan_fields) == _plan_graph(previous_content):
                        graph_revision = previous_content.get("graph_revision")
                entry_content = {
                    "version": version,
                    **plan_fields,
                    "graph_revision": graph_revision,
                }
                boundary_status = {"status": "cleared"} if clearing else {"status": "started"}
                encoded = self._stored_contents(
                    [entry_content, *([boundary_status] if starts_run else [])]
                )
                entry_text = encoded[0]
                run_started_text = encoded[1] if starts_run else None
            elif starts_run:
                assert previous_content is not None
                copied_plan_text, run_started_text = self._stored_contents(
                    [
                        {
                            **{
                                k: v
                                for k, v in previous_content.items()
                                if k not in work_blocks.PRIVATE_FIELDS
                            },
                            "version": previous_content["version"] + 1,
                            "graph_revision": graph_revision,
                        },
                        {"status": "started"},
                    ]
                )
            entry_step = step
            entry_workflow_id = (
                workflow_id
                if kind == "plan"
                else previous.workflow_id
                if previous is not None and has_active_plan
                else None
            )
            entry_code = code
            since = work_blocks.since(previous_content or {}, conversation_id)
            current = previous_content or {}
            transfers = (
                current.get("work_transfers", {})
                if current.get("work_session") == conversation_id
                else {}
            )
            if kind == "status" and entry_step is None:
                entry_step = self._default_step(current.get("steps") if has_active_plan else None)
            fence = max(since.get(entry_step or "", 0), transfers.get(entry_step or "", 0))
            stale = False
            if result_plan_id is not None:
                assert step is not None
                original = self._input_plan(session, conversation_id, result_plan_id)
                if not any(item["id"] == step for item in original.content["steps"]):
                    raise work_blocks.WorkConflict("step unavailable")
                if starts_run:
                    raise work_blocks.WorkConflict("run changed")
                latest = self._newest_status_row(session, conversation_id, step)
                stale = (
                    (boundary is not None and original.position < boundary.position)
                    or original.position < fence
                    or not any(item["id"] == step for item in current.get("steps", []))
                    # A removed step may have no prior status or dispatch. Compare
                    # the submitted plan's inputs too, including its block outcome.
                    or (
                        previous is not None
                        and previous.id != original.id
                        and work_blocks.input_boundaries(
                            original.content, current, conversation_id, position
                        ).get(step)
                        == position
                    )
                    or (
                        latest is not None
                        and latest.position > original.position
                        and self._entries([latest])[0].content["status"] in {"done", "failed"}
                    )
                )
            elif (
                entry_step
                and kind == "status"
                and not starts_run
                and fence
                and fields["status"] in {"done", "failed"}
                and not recheck_of
            ):
                # A later start cannot identify the writer of an unversioned
                # completion. Keep the evidence until its input is confirmed.
                stale = True
            if stale:
                # A note preserves attribution without becoming the newest status.
                entry_code = encode_journal_entry_kind("note")
                entry_content = {
                    "body": fields["text"],
                    "result_status": fields["status"],
                    "result_plan_id": result_plan_id,
                }
                entry_text = self._stored_contents([entry_content])[0]
            if entry_code == _STATUS_KIND:
                steps = (
                    previous_content["steps"]
                    if has_active_plan and previous_content is not None
                    else None
                )
                assert entry_step is not None
                # Only waits and link snapshots for the current inputs can be inherited.
                # A transfer alone preserves evidence held by the previous owner.
                status_start = max(
                    boundary.position if boundary is not None else 0, since.get(entry_step, 0)
                )
                if fields.get("user_action") and not any(
                    item["id"] == entry_step for item in steps or []
                ):
                    raise InvalidJournalEntryError(
                        "user_action requires a step in the current plan"
                    )
                if recheck_of is not None:
                    if steps is None:
                        raise InvalidJournalEntryError(
                            "recheck_of requires an active current plan"
                        )
                    self._require_current_recheck_wait(
                        session,
                        conversation_id,
                        recheck_of,
                        step=entry_step,
                        scheduled_task_run_id=scheduled_task_run_id,
                        steps=steps,
                        boundary_position=status_start,
                    )
                waiting = self._unfinished_dependencies(
                    session,
                    conversation_id,
                    steps,
                    entry_step,
                    start_position=position if starts_run else None,
                    since=since,
                )
                if waiting:
                    raise StepNotReadyError(entry_step, waiting)
                carried_links: list[str] | None = None
                # Relinking or annotating a completed step does not restart its 48h window.
                keep_completion = work_blocks.KEY in current and fields["status"] == "done"
                completed_at = None
                if not starts_run and ("linked_sessions" not in fields or keep_completion):
                    prior_status = self._newest_status_row(
                        session,
                        conversation_id,
                        entry_step,
                        start_position=status_start,
                    )
                    if prior_status is not None:
                        prior_content = self._entries([prior_status])[0].content
                        if (
                            keep_completion
                            and prior_content["status"] == "done"
                            and prior_status.scheduled_task_run_id == scheduled_task_run_id
                        ):
                            completed_at = prior_content.get(
                                "work_completed_at", prior_status.created_at
                            )
                        if "linked_sessions" not in fields and "linked_sessions" in prior_content:
                            raw_prior = prior_content["linked_sessions"]
                            prior_list = (
                                [s for s in raw_prior if isinstance(s, str) and s]
                                if isinstance(raw_prior, list)
                                else []
                            )
                            newer = self._dispatches_after(
                                session,
                                conversation_id,
                                entry_step,
                                after_position=prior_status.position,
                            )
                            carried_links = list(dict.fromkeys([*prior_list, *newer]))[
                                :LINKED_SESSIONS_MAX
                            ]
                entry_content = {
                    **fields,
                    **({"work_completed_at": completed_at} if completed_at is not None else {}),
                    **({"result_plan_id": result_plan_id} if result_plan_id else {}),
                    **({"linked_sessions": carried_links} if carried_links is not None else {}),
                    **({"graph_revision": graph_revision} if graph_revision is not None else {}),
                }
                entry_text = self._stored_contents([entry_content])[0]
            if (
                position + 1 + int(starts_run) + int(copied_plan_text is not None)
                > JOURNAL_MAX_ENTRIES
            ):
                raise JournalFullError(JOURNAL_MAX_ENTRIES)
            stamp = now_epoch()
            entry_id = uuid.uuid4().hex
            if starts_run:
                session.add(
                    SqlSessionJournalEntry(
                        workspace_id=current_workspace_id(),
                        conversation_id=conversation_id,
                        position=position,
                        created_at=stamp,
                        id=uuid.uuid4().hex,
                        kind=_PLAN_STATUS_KIND,
                        scheduled_task_run_id=scheduled_task_run_id,
                        workflow_id=entry_workflow_id,
                        step=None,
                        idempotency_key=f"run:{entry_id}",
                        content=run_started_text,
                    )
                )
                position += 1
            if copied_plan_text is not None:
                session.add(
                    SqlSessionJournalEntry(
                        workspace_id=current_workspace_id(),
                        conversation_id=conversation_id,
                        position=position,
                        created_at=stamp,
                        id=uuid.uuid4().hex,
                        kind=_PLAN_KIND,
                        scheduled_task_run_id=scheduled_task_run_id,
                        workflow_id=entry_workflow_id,
                        step=None,
                        idempotency_key=f"plan:{entry_id}",
                        content=copied_plan_text,
                    )
                )
                position += 1
            row = SqlSessionJournalEntry(
                workspace_id=current_workspace_id(),
                conversation_id=conversation_id,
                position=position,
                created_at=stamp,
                id=entry_id,
                kind=entry_code,
                scheduled_task_run_id=scheduled_task_run_id,
                workflow_id=entry_workflow_id,
                step=entry_step,
                idempotency_key=idempotency_key,
                content=entry_text,
            )
            session.add(row)
            _set_next_position(session, conversation_id, position + 1)
            cleared_todos = (
                self._clear_session_todos(session, conversation_id) if clearing else False
            )
            return row, True, entry_content, cleared_todos, dropped_steps

        row, created, entry_content, cleared_todos, dropped_steps = run_write_transaction(
            self._session_immediate, "append", write
        )
        if entry_content is None:
            return JournalAppend(
                entry=self._entries([row])[0],
                created=created,
                dropped_unfinished_steps=dropped_steps,
            )
        entry = JournalEntry(
            id=row.id,
            conversation_id=row.conversation_id,
            position=row.position,
            created_at=row.created_at,
            kind=decode_journal_entry_kind(row.kind),
            step=row.step,
            scheduled_task_run_id=row.scheduled_task_run_id,
            content=entry_content,
            workflow_id=row.workflow_id,
        )
        return JournalAppend(
            entry=entry,
            created=created,
            cleared_todos=cleared_todos,
            dropped_unfinished_steps=dropped_steps,
        )

    def _clear_session_todos(self, session: Session, conversation_id: str) -> bool:
        """Drop any persisted native todo snapshot atomically inside a plan clear."""
        query = select(SqlConversationMetadata).where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlConversationMetadata.id == conversation_id,
        )
        if self._dialect != "sqlite":
            query = query.with_for_update()
        meta = session.scalars(query).first()
        if meta is None or not meta.session_state:
            return False
        state = json.loads(meta.session_state)
        if not isinstance(state, dict):
            return False
        # Matches sqlalchemy_store._SESSION_TODOS_STATE_KEY without circular import.
        previous = state.pop("_omnigent_native_plan_snapshot_v1", None)
        if not previous:
            return False
        meta.session_state = json.dumps(state, separators=(",", ":"))
        return True

    # ── Reads ─────────────────────────────────────────

    @staticmethod
    def _position(session: Session, conversation_id: str, entry_id: str) -> int:
        position = session.execute(
            _using(
                select(SqlSessionJournalEntry.position)
                .where(
                    SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                    SqlSessionJournalEntry.conversation_id == conversation_id,
                    SqlSessionJournalEntry.id == entry_id,
                )
                .order_by(SqlSessionJournalEntry.position)
                .limit(1),
                "ix_session_journal_entries_id",
            )
        ).scalar_one_or_none()
        if position is None:
            raise StaleCursorError(entry_id)
        return position

    def list_entries(
        self,
        conversation_id: str,
        *,
        limit: int = 100,
        order: str = "asc",
        after: str | None = None,
        before: str | None = None,
        kind: str | None = None,
        step: str | None = None,
    ) -> JournalPage:
        """One page of the session's journal, ordered by position.

        Cursors follow conversation items: ``after`` continues in the sort
        direction, ``before`` goes against it, and both may be given.

        :param conversation_id: The session.
        :param limit: Page size, 1 to
            :data:`~omnigent.entities.session_journal.JOURNAL_PAGE_MAX`.
        :param order: ``"asc"`` (oldest first) or ``"desc"`` (newest first).
        :param after: An entry ID; only entries after it in sort order.
        :param before: An entry ID; only entries before it in sort order.
        :param kind: Only entries of this kind, e.g. ``"plan"``.
        :param step: Only entries about this step, e.g. ``"propose"``.
        :raises ValueError: If an argument is invalid.
        :raises StaleCursorError: If a cursor names no entry of this journal.
        """
        if not 1 <= limit <= JOURNAL_PAGE_MAX:
            raise ValueError(f"limit must be between 1 and {JOURNAL_PAGE_MAX}")
        if order not in ("asc", "desc"):
            raise ValueError("order must be 'asc' or 'desc'")
        if kind is not None and kind not in JOURNAL_KINDS:
            raise ValueError(f"kind must be one of {', '.join(JOURNAL_KINDS)}")
        if step is not None:
            step = normalize_step_id(step)
        after_id = _entry_id(after, "after") if after is not None else None
        before_id = _entry_id(before, "before") if before is not None else None
        ascending = order == "asc"
        position = SqlSessionJournalEntry.position
        stmt = select(SqlSessionJournalEntry).where(
            SqlSessionJournalEntry.workspace_id == current_workspace_id(),
            SqlSessionJournalEntry.conversation_id == conversation_id,
        )
        if kind is not None:
            stmt = stmt.where(SqlSessionJournalEntry.kind == encode_journal_entry_kind(kind))
        if step is not None:
            stmt = stmt.where(SqlSessionJournalEntry.step == step)
        with self._session("read_page") as session:
            if after_id is not None:
                cut = self._position(session, conversation_id, after_id)
                stmt = stmt.where(position > cut if ascending else position < cut)
            if before_id is not None:
                cut = self._position(session, conversation_id, before_id)
                stmt = stmt.where(position < cut if ascending else position > cut)
            stmt = stmt.order_by(position.asc() if ascending else position.desc())
            stmt = _using(stmt, _page_index(kind=kind is not None, step=step is not None))
            rows = list(session.execute(stmt.limit(limit + 1)).scalars())
        return JournalPage(entries=self._entries(rows[:limit]), has_more=len(rows) > limit)

    def current_plan(self, conversation_id: str) -> JournalEntry | None:
        """The session's newest plan entry, or ``None`` when it has no plan."""
        with self._session("read_current_plan") as session:
            row = self._newest_kind_row(session, conversation_id, _PLAN_KIND)
        return None if row is None else self._entries([row])[0]

    def work_statuses(self, plan: JournalEntry, steps: set[str]) -> dict[str, JournalEntry]:
        """Read one newest status per requested step in a single bounded result set."""
        if not steps:
            return {}
        entries = SqlSessionJournalEntry
        with self._session("work_statuses") as session:
            boundary = self._newest_kind_row(
                session, plan.conversation_id, _PLAN_STATUS_KIND, before_position=plan.position
            )
            scope = (
                entries.workspace_id == current_workspace_id(),
                entries.conversation_id == plan.conversation_id,
                entries.kind == _STATUS_KIND,
            )
            latest = (
                select(func.max(entries.position))
                .where(
                    *scope,
                    entries.step.in_(steps),
                    entries.position > (boundary.position if boundary else -1),
                )
                .group_by(entries.step)
                .correlate(None)
            )
            rows = session.scalars(
                select(entries).where(*scope, entries.position.in_(latest))
            ).all()
            current = self._newest_kind_row(session, plan.conversation_id, _PLAN_KIND)
            if current is None or current.id != plan.id:
                raise work_blocks.WorkConflict("plan changed")
        since = work_blocks.since(plan.content, plan.conversation_id)
        return {
            e.step: e for e in self._entries(rows) if e.step and e.position >= since.get(e.step, 0)
        }

    def _current_run_wait_rows(
        self,
        session: Session,
        conversation_id: str,
        *,
        after_position: int | None,
    ) -> list[SqlSessionJournalEntry]:
        """Read current-run dispatch and dispatch_result rows using equality kind scans."""
        rows: list[SqlSessionJournalEntry] = []
        for kind_code in (_DISPATCH_KIND, _DISPATCH_RESULT_KIND):
            statement = select(SqlSessionJournalEntry).where(
                SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                SqlSessionJournalEntry.conversation_id == conversation_id,
                SqlSessionJournalEntry.kind == kind_code,
            )
            if after_position is not None:
                statement = statement.where(SqlSessionJournalEntry.position > after_position)
            rows.extend(
                session.execute(
                    _using(
                        statement.order_by(SqlSessionJournalEntry.position),
                        "ix_session_journal_entries_kind",
                    )
                ).scalars()
            )
        rows.sort(key=lambda row: row.position)
        return rows

    def _wait_entries_for_plan(
        self, rows: Sequence[SqlSessionJournalEntry], plan: JournalEntry | None
    ) -> list[JournalEntry]:
        if plan is None:
            return self._entries(rows)
        since = work_blocks.since(plan.content, plan.conversation_id)
        steps = {step["id"] for step in plan.content.get("steps", [])}
        return self._entries(
            [
                row
                for row in rows
                if row.step is not None
                and row.step in steps
                and row.position >= since.get(row.step, 0)
            ]
        )

    def current_run_wait_entries(self, conversation_id: str) -> list[JournalEntry]:
        """Current dispatches and settlements for the active inputs of each step."""
        with self._session("read_current_run_waits") as session:
            boundary = self._newest_kind_row(session, conversation_id, _PLAN_STATUS_KIND)
            after_position = boundary.position if boundary is not None else None
            rows = self._current_run_wait_rows(
                session, conversation_id, after_position=after_position
            )
            if not rows:
                return []
            latest = self._newest_kind_row(session, conversation_id, _PLAN_KIND)
            plan = self._entries([latest])[0] if latest is not None else None
            return self._wait_entries_for_plan(rows, plan)

    def entry_for_idempotency_key(
        self, conversation_id: str, idempotency_key: str
    ) -> JournalEntry | None:
        """Return the entry written with *idempotency_key* in *conversation_id*, if any."""
        with self._session("read_entry_by_idempotency_key") as session:
            row = session.execute(
                _using(
                    select(SqlSessionJournalEntry)
                    .where(
                        SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                        SqlSessionJournalEntry.conversation_id == conversation_id,
                        SqlSessionJournalEntry.idempotency_key == idempotency_key,
                    )
                    .order_by(SqlSessionJournalEntry.position)
                    .limit(1),
                    "ix_session_journal_entries_idempotency_key",
                )
            ).scalar_one_or_none()
            return None if row is None else self._entries([row])[0]

    def current_run_plan_snapshot(self, conversation_id: str) -> CurrentRunJournalSnapshot | None:
        """Active non-cleared plan, latest step statuses, and current-run wait entries."""
        with self._session("read_current_run_plan_snapshot") as session:
            plan_row = self._newest_kind_row(session, conversation_id, _PLAN_KIND)
            if plan_row is None:
                return None
            plan = self._entries([plan_row])[0]
            if is_cleared_plan(plan.content):
                return None
            boundary = self._newest_kind_row(session, conversation_id, _PLAN_STATUS_KIND)
            # Initial manual plans have no boundary until the first clear or run change.
            run_id = boundary.id if boundary is not None else conversation_id
            start_position = boundary.position if boundary is not None else None
            step_ids = {
                step_id
                for step in plan.content.get("steps", [])
                if isinstance((step_id := step.get("id")), str) and step_id
            }
            status_rows: list[SqlSessionJournalEntry] = []
            if step_ids:
                stmt = select(SqlSessionJournalEntry).where(
                    SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                    SqlSessionJournalEntry.conversation_id == conversation_id,
                    SqlSessionJournalEntry.kind == _STATUS_KIND,
                )
                if start_position is not None:
                    stmt = stmt.where(SqlSessionJournalEntry.position > start_position)
                latest_status_row: dict[str, SqlSessionJournalEntry] = {}
                for row in session.execute(
                    _using(
                        stmt.order_by(SqlSessionJournalEntry.position),
                        "ix_session_journal_entries_kind",
                    )
                ).scalars():
                    if row.step is not None and row.step in step_ids:
                        latest_status_row[row.step] = row
                status_rows = list(latest_status_row.values())
            wait_rows = self._current_run_wait_rows(
                session, conversation_id, after_position=start_position
            )
            statuses = self._entries(status_rows)
            waits = self._wait_entries_for_plan(wait_rows, plan)
        since = work_blocks.since(plan.content, conversation_id)
        latest_statuses = {
            entry.step: entry
            for entry in statuses
            if entry.step and entry.position >= since.get(entry.step, 0)
        }
        return CurrentRunJournalSnapshot(
            plan=plan, run_id=run_id, latest_statuses=latest_statuses, wait_entries=waits
        )

    def list_journal_head_conversation_ids(self) -> list[str]:
        """Return conversation IDs that have a journal head row in the workspace."""
        with self._session("list_journal_head_conversation_ids") as session:
            return list(
                session.scalars(
                    select(SqlSessionJournalHead.conversation_id).where(
                        SqlSessionJournalHead.workspace_id == current_workspace_id()
                    )
                ).all()
            )

    def list_active_plan_conversation_ids(
        self, *, candidate_ids: Sequence[str] | None = None
    ) -> list[str]:
        """Return conversation IDs whose newest plan entry is active (not cleared)."""
        if candidate_ids is None:
            candidates = self.list_journal_head_conversation_ids()
        else:
            candidates = sorted(
                {cid for raw in candidate_ids if (cid := parse_uuid(raw)) is not None}
            )
        if not candidates:
            return []
        active: list[str] = []
        with self._session("list_active_plan_conversation_ids") as session:
            workspace_id = current_workspace_id()
            for chunk in batched(candidates, 200):
                latest_positions = _using(
                    select(
                        SqlSessionJournalEntry.conversation_id.label("conversation_id"),
                        func.max(SqlSessionJournalEntry.position).label("max_pos"),
                    )
                    .where(
                        SqlSessionJournalEntry.workspace_id == workspace_id,
                        SqlSessionJournalEntry.conversation_id.in_(chunk),
                        SqlSessionJournalEntry.kind == _PLAN_KIND,
                    )
                    .group_by(SqlSessionJournalEntry.conversation_id),
                    "ix_session_journal_entries_kind",
                ).subquery()
                plan_rows = list(
                    session.execute(
                        select(SqlSessionJournalEntry).join(
                            latest_positions,
                            (SqlSessionJournalEntry.workspace_id == workspace_id)
                            & (
                                SqlSessionJournalEntry.conversation_id
                                == latest_positions.c.conversation_id
                            )
                            & (SqlSessionJournalEntry.position == latest_positions.c.max_pos),
                        )
                    ).scalars()
                )
                for entry in self._entries(plan_rows):
                    if not is_cleared_plan(entry.content):
                        active.append(entry.conversation_id)
        return active

    def run_latest_plans(self, plans: Sequence[JournalEntry]) -> list[JournalEntry]:
        """Each run's latest plan before the next run starts, in input order.

        One indexed lookup per run keeps replans while isolating later runs. The
        starting entries still identify the runs and guard their actions, and the
        run's end bounds the plan in the same statement, so a run that starts
        meanwhile can't put its own plan in an earlier run's row.
        """
        entries = SqlSessionJournalEntry
        rows: list[SqlSessionJournalEntry | None] = []
        with self._session("read_run_latest_plans") as session:
            for plan in plans:
                end_of_run = (
                    _using(
                        select(func.min(entries.position)).where(
                            entries.workspace_id == current_workspace_id(),
                            entries.conversation_id == plan.conversation_id,
                            entries.position > plan.position,
                            or_(
                                entries.kind == _PLAN_STATUS_KIND,
                                entries.scheduled_task_run_id.is_distinct_from(
                                    plan.scheduled_task_run_id
                                ),
                            ),
                        ),
                        "PRIMARY",
                    )
                    .correlate(None)
                    .scalar_subquery()
                )
                row = session.execute(
                    _using(
                        select(entries)
                        .prefix_with("/*+ MAX_EXECUTION_TIME(1000) */", dialect="mysql")
                        .where(
                            entries.workspace_id == current_workspace_id(),
                            entries.conversation_id == plan.conversation_id,
                            entries.kind == _PLAN_KIND,
                            entries.position >= plan.position,
                            entries.position < func.coalesce(end_of_run, JOURNAL_MAX_ENTRIES),
                        )
                        .order_by(entries.position.desc())
                        .limit(1),
                        "ix_session_journal_entries_kind",
                    )
                ).scalar_one_or_none()
                rows.append(row)
            found = iter(self._entries([row for row in rows if row is not None]))
        return [
            plan if row is None else next(found) for plan, row in zip(plans, rows, strict=True)
        ]

    def plan_graph_revisions(self, plans: Sequence[JournalEntry]) -> list[str | int]:
        """Stable graph IDs, or the earliest unchanged legacy graph's position.

        Legacy history is read in bounded batches and stops at a changed graph
        or invocation boundary. Metadata-only saves don't reopen completed work.
        """
        entries = SqlSessionJournalEntry
        revisions: list[str | int] = []
        for plan in plans:
            revision = plan.content.get("graph_revision")
            if isinstance(revision, str):
                revisions.append(revision)
                continue
            with self._history_session("read_plan_graph_boundary") as session:
                boundary = self._newest_kind_row(
                    session, plan.conversation_id, _PLAN_STATUS_KIND, before_position=plan.position
                )
                boundary_position = boundary.position if boundary else -1
            graph = _plan_graph(plan.content)
            position = plan.position
            while True:
                with self._history_session("read_plan_graph_revisions") as session:
                    rows = list(
                        session.execute(
                            _using(
                                select(entries)
                                .prefix_with("/*+ MAX_EXECUTION_TIME(1000) */", dialect="mysql")
                                .where(
                                    entries.workspace_id == current_workspace_id(),
                                    entries.conversation_id == plan.conversation_id,
                                    entries.kind == _PLAN_KIND,
                                    entries.position < position,
                                    entries.position > boundary_position,
                                )
                                .order_by(entries.position.desc())
                                .limit(JOURNAL_COPY_BATCH),
                                "ix_session_journal_entries_kind",
                            )
                        ).scalars()
                    )
                for previous in self._entries(rows):
                    if _plan_graph(previous.content) != graph:
                        break
                    position = previous.position
                else:
                    if len(rows) == JOURNAL_COPY_BATCH:
                        continue
                break
            revisions.append(position)
        return revisions

    def current_run_plan_ids(self, plans: Sequence[JournalEntry]) -> set[str]:
        """Which plans belong to their session's latest run, including its replans.

        One indexed run-end lookup per plan in the page.
        """
        with self._session("read_current_run_plans") as session:
            return {
                plan.id
                for plan in plans
                if self._run_end_row(
                    session,
                    plan.conversation_id,
                    position=plan.position,
                    run_id=plan.scheduled_task_run_id,
                )
                is None
            }

    def is_current_run(
        self, conversation_id: str, plan_id: str, scheduled_task_run_id: str | None
    ) -> bool:
        """Check a run action without decrypting the plan's content."""
        with self._session("read_run_current") as session:
            plan = session.execute(
                _using(
                    select(
                        SqlSessionJournalEntry.kind,
                        SqlSessionJournalEntry.position,
                        SqlSessionJournalEntry.scheduled_task_run_id,
                    )
                    .where(
                        SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                        SqlSessionJournalEntry.conversation_id == conversation_id,
                        SqlSessionJournalEntry.id == _entry_id(plan_id, "workflow_run_id"),
                    )
                    .order_by(SqlSessionJournalEntry.position)
                    .limit(1),
                    "ix_session_journal_entries_id",
                )
            ).one_or_none()
            if (
                plan is None
                or plan.kind != _PLAN_KIND
                or plan.scheduled_task_run_id != scheduled_task_run_id
            ):
                return False
            return (
                self._run_end_row(
                    session,
                    conversation_id,
                    position=plan.position,
                    run_id=plan.scheduled_task_run_id,
                )
                is None
            )

    def list_workflow_runs(
        self, workflow_id: str, *, limit: int = 20, before: str | None = None
    ) -> WorkflowRunPage:
        """A saved workflow's runs in every session, newest first.

        A run is the plan entry that named the workflow. Replans name none, so a
        session that ran the workflow twice has two runs, and a replan none.

        :param workflow_id: The workflow, e.g. ``"0123…cdef"``.
        :param limit: Page size, 1 to
            :data:`~omnigent.entities.session_journal.JOURNAL_PAGE_MAX`.
        :param before: The previous page's ``next_cursor``.
        :raises ValueError: If an argument is invalid.
        """
        if not 1 <= limit <= JOURNAL_PAGE_MAX:
            raise ValueError(f"limit must be between 1 and {JOURNAL_PAGE_MAX}")
        try:
            workflow = uuid_to_bytes(workflow_id).hex()
        except InvalidUuidError as exc:
            raise ValueError("workflow_id must be a workflow ID") from exc
        entries = SqlSessionJournalEntry
        stmt = (
            select(entries)
            .where(
                entries.workspace_id == current_workspace_id(),
                entries.workflow_id == workflow,
                entries.kind == _PLAN_KIND,
            )
            .order_by(
                entries.created_at.desc(), entries.conversation_id.desc(), entries.position.desc()
            )
        )
        ranges = [stmt]
        if before is not None:
            created_at, conversation_id, position = _parse_run_cursor(before)
            # Disjoint ranges seek to each cursor component, including deep timestamp ties.
            ranges = [
                stmt.where(
                    entries.created_at == created_at,
                    entries.conversation_id == conversation_id,
                    entries.position < position,
                ),
                stmt.where(
                    entries.created_at == created_at,
                    entries.conversation_id < conversation_id,
                ),
                stmt.where(entries.created_at < created_at),
            ]
        rows: list[SqlSessionJournalEntry] = []
        with self._session("list_workflow_runs") as session:
            for candidate_range in ranges:
                rows.extend(
                    session.execute(
                        _using(
                            candidate_range.limit(limit + 1 - len(rows)),
                            "ix_session_journal_entries_workflow",
                        )
                    ).scalars()
                )
                if len(rows) > limit:
                    break
        plans = self._entries(rows[:limit])
        return WorkflowRunPage(
            plans=plans, next_cursor=_run_cursor(plans[-1]) if len(rows) > limit else None
        )

    def get_entry(self, conversation_id: str, entry_id: str) -> JournalEntry | None:
        """One of a session's entries by its ID, e.g. the plan that started a run."""
        with self._session("read_journal_entry") as session:
            row = session.execute(
                _using(
                    select(SqlSessionJournalEntry)
                    .where(
                        SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                        SqlSessionJournalEntry.conversation_id == conversation_id,
                        SqlSessionJournalEntry.id == entry_id,
                    )
                    .limit(1),
                    "ix_session_journal_entries_id",
                )
            ).scalar_one_or_none()
        return None if row is None else self._entries([row])[0]

    def next_run_starts(self, plans: Sequence[JournalEntry]) -> list[int | None]:
        """When each plan's session began its next run, if it has.

        One single-row index read per plan, e.g. for a page of workflow runs.

        :param plans: Plans that started runs.
        :returns: Unix epoch seconds when each plan's run ended, in order: its
            session's next boundary or its next entry under another run, or
            ``None`` while the plan's run is its session's latest.
        """
        with self._session("read_next_run_starts") as session:
            ends = [
                self._run_end_row(
                    session,
                    plan.conversation_id,
                    position=plan.position,
                    run_id=plan.scheduled_task_run_id,
                )
                for plan in plans
            ]
        return [None if end is None else end.created_at for end in ends]

    def first_workflow_runs(self, conversation_ids: Sequence[str]) -> dict[str, JournalEntry]:
        """The workflow run each session began with: its first plan, if that named a workflow.

        One single-row index read per session.

        :param conversation_ids: The sessions, e.g. those a run's session started.
        :returns: Each such session's first plan, by session ID.
        """
        with self._session("read_first_workflow_runs") as session:
            rows = [
                row
                for conversation_id in dict.fromkeys(conversation_ids)
                if (row := self._oldest_kind_row(session, conversation_id, _PLAN_KIND)) is not None
                and row.workflow_id is not None
            ]
        return {entry.conversation_id: entry for entry in self._entries(rows)}

    def current_workflow_run(self, conversation_id: str) -> JournalEntry | None:
        """The plan that began the session's current run, if that run follows a saved workflow.

        Reads the newest run boundary, then the first plan after it, while no
        later entry starts another run.

        :param conversation_id: The session, e.g. one whose Tasks tab is open.
        """
        with self._session("read_current_workflow_run") as session:
            boundary = self._newest_kind_row(session, conversation_id, _PLAN_STATUS_KIND)
            row = self._oldest_kind_row(
                session,
                conversation_id,
                _PLAN_KIND,
                after_position=None if boundary is None else boundary.position,
            )
            if row is not None and self._run_end_row(
                session,
                conversation_id,
                position=row.position,
                run_id=row.scheduled_task_run_id,
            ):
                row = None
        if row is None or row.workflow_id is None:
            return None
        return self._entries([row])[0]

    def run_start_plans(self, runs: Sequence[tuple[str, str]]) -> list[JournalEntry | None]:
        """Each automation run's first plan: the one it started with.

        One run-index lookup per run, e.g. for a page of an automation's runs.

        :param runs: ``(scheduled_task_run_id, conversation_id)`` pairs; each
            run serves one session.
        :returns: Each run's first plan entry in order, or ``None`` for a run
            that wrote no plan.
        """
        entries = SqlSessionJournalEntry
        rows: list[SqlSessionJournalEntry | None] = []
        with self._session("read_run_start_plans") as session:
            for run_id, conversation_id in runs:
                row = session.execute(
                    _using(
                        select(entries)
                        .where(
                            entries.workspace_id == current_workspace_id(),
                            entries.scheduled_task_run_id == run_id,
                            entries.conversation_id == conversation_id,
                            entries.kind == _PLAN_KIND,
                        )
                        .order_by(entries.position)
                        .limit(1),
                        "ix_session_journal_entries_scheduled_task_run_id",
                    )
                ).scalar_one_or_none()
                rows.append(row)
            found = iter(self._entries([row for row in rows if row is not None]))
        return [None if row is None else next(found) for row in rows]

    def plan_step_statuses(self, plans: Sequence[JournalEntry]) -> list[dict[str, JournalEntry]]:
        """For each plan, its steps' newest statuses before its run ends.

        One run-end and one run-start lookup per plan and one kind-and-step lookup
        per step keep runs with reused step IDs separate while retaining progress
        through replans.

        :param plans: Plan entries, e.g. a page of a workflow's runs.
        :returns: One ``{step: entry}`` per plan, in order, e.g. the ``done``
            status of ``"tests"``; a step with no status yet is left out.
        """
        found: list[tuple[int, str, SqlSessionJournalEntry]] = []
        with self._session("read_plan_step_statuses") as session:
            for index, plan in enumerate(plans):
                boundary = self._newest_kind_row(
                    session, plan.conversation_id, _PLAN_STATUS_KIND, before_position=plan.position
                )
                end = self._run_end_row(
                    session,
                    plan.conversation_id,
                    position=plan.position,
                    run_id=plan.scheduled_task_run_id,
                )
                for step in plan.content.get("steps", []):
                    row = self._newest_status_row(
                        session,
                        plan.conversation_id,
                        step["id"],
                        start_position=boundary.position if boundary is not None else None,
                        end_position=None if end is None else end.position,
                    )
                    if row is not None and row.position >= work_blocks.since(
                        plan.content, plan.conversation_id
                    ).get(step["id"], 0):
                        found.append((index, step["id"], row))
            decoded = self._entries([row for _, _, row in found])
        statuses: list[dict[str, JournalEntry]] = [{} for _ in plans]
        for (index, step_id, _), entry in zip(found, decoded, strict=True):
            statuses[index][step_id] = entry
        return statuses


# ── Deletion with the session ─────────────────────────


def fork_journal_entry_id(fork_id: str, entry_id: str) -> str:
    """Give a copied entry and its transcript references the same new ID."""
    return uuid.uuid5(uuid.UUID(fork_id), entry_id).hex


def reserve_fork_journal(sessions: NamedManagedSessionMaker, fork_id: str) -> None:
    """Claim an unused journal before staging a fork or enabling failure cleanup."""

    def reserve(session: Session) -> None:
        if session.get(SqlConversationMetadata, (current_workspace_id(), fork_id)) or (
            session.execute(
                _using(
                    select(SqlSessionJournalEntry.position)
                    .where(
                        SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                        SqlSessionJournalEntry.conversation_id == fork_id,
                    )
                    .order_by(SqlSessionJournalEntry.position)
                    .limit(1),
                    "PRIMARY",
                )
            ).first()
            is not None
        ):
            raise ValueError(f"fork journal already exists: {fork_id!r}")
        # The unique head also excludes a concurrent fork of an empty journal.
        session.add(
            SqlSessionJournalHead(
                workspace_id=current_workspace_id(),
                conversation_id=fork_id,
                next_position=0,
            )
        )

    run_write_transaction(sessions, "reserve_fork_journal", reserve)


def copy_journal_for_fork(
    sessions: NamedManagedSessionMaker,
    source_id: str,
    fork_id: str,
    *,
    through_entry_ids: Sequence[str] | None = None,
    decode_contents: Callable[[Sequence[bytes]], list[str]] | None = None,
    encode_contents: Callable[[Sequence[str]], list[bytes]] | None = None,
) -> int:
    """Stage a fixed journal prefix in bounded transactions before publishing the fork.

    The fork's entries get their own IDs and positions from 0, keep their times,
    steps and contents, and drop their automation run and workflow, so a run's or
    a workflow's history lists each entry once. Internal plan-status markers
    retain the run boundaries. Dispatches and their results stay with the parent.

    :param source_id: The session being forked.
    :param fork_id: The new fork, whose journal this caller has reserved.
    :param through_entry_ids: Journal checkpoints in the copied transcript.
        Copy through their newest entry; ``None`` copies the whole journal.
    :returns: How many entries the fork starts with, including run boundaries.
    """
    scope = (
        SqlSessionJournalEntry.workspace_id == current_workspace_id(),
        SqlSessionJournalEntry.conversation_id == source_id,
    )
    with sessions("snapshot_fork_journal") as session:
        source = session.get(
            SqlConversationMetadata, (current_workspace_id(), source_id), with_for_update=True
        )
        last_position = session.execute(
            _using(
                select(SqlSessionJournalEntry.position)
                .where(*scope)
                .order_by(SqlSessionJournalEntry.position.desc())
                .limit(1),
                "PRIMARY",
            )
        ).scalar()
        if last_position is None:
            return 0
        if source is None:
            raise JournalSessionNotFoundError(source_id)

    if through_entry_ids is not None:
        boundary = None
        for batch in batched(through_entry_ids, JOURNAL_COPY_BATCH):
            with sessions("read_fork_journal_boundary") as session:
                positions = session.scalars(
                    _using(
                        select(SqlSessionJournalEntry.position)
                        .where(*scope, SqlSessionJournalEntry.id.in_(batch))
                        .order_by(SqlSessionJournalEntry.id)
                        .limit(len(batch)),
                        "ix_session_journal_entries_id",
                    )
                ).all()
            if positions:
                boundary = max(boundary if boundary is not None else -1, *positions)
        if boundary is None:
            return 0
        last_position = min(last_position, boundary)

    after = -1
    copied = 0
    plan_positions: dict[int, int] = {}

    def copy_batch(session: Session) -> tuple[int, int, bool]:
        rows = session.scalars(
            _using(
                select(SqlSessionJournalEntry)
                .where(
                    *scope,
                    SqlSessionJournalEntry.position > after,
                    SqlSessionJournalEntry.position <= last_position,
                )
                .order_by(SqlSessionJournalEntry.position)
                .limit(JOURNAL_COPY_BATCH),
                "PRIMARY",
            )
        ).all()
        cursor, position = after, copied
        kept: list[SqlSessionJournalEntry] = []
        for row in rows:
            if row.position != cursor + 1:
                raise JournalSessionNotFoundError(source_id)
            cursor = row.position
            if row.kind not in _KINDS_A_FORK_LEAVES:
                if row.kind == _PLAN_KIND:
                    plan_positions[row.position] = position + len(kept)
                kept.append(row)
        status_rows = [row for row in kept if row.kind in (_STATUS_KIND, _PLAN_KIND, _NOTE_KIND)]
        rewritten_status: dict[str, bytes] = {}
        if status_rows:
            decode_fn = decode_contents or (
                lambda batch: [compression.decode(bytes(value)) or "" for value in batch]
            )
            encode_fn = encode_contents or (
                lambda texts: [compression.encode(text) or b"" for text in texts]
            )
            decoded = decode_fn([row.content for row in status_rows])
            to_encode_ids: list[str] = []
            to_encode_texts: list[str] = []
            for row, raw_json in zip(status_rows, decoded, strict=True):
                content_obj = json.loads(raw_json)
                omit = (
                    work_blocks.PRIVATE_FIELDS if row.kind == _PLAN_KIND else {"linked_sessions"}
                )
                if isinstance(content_obj, dict) and (
                    omit.intersection(content_obj) or content_obj.get("result_plan_id")
                ):
                    stripped = {k: v for k, v in content_obj.items() if k not in omit}
                    if row.kind == _PLAN_KIND and content_obj.get("work_session") == source_id:
                        if boundaries := content_obj.get("work_since"):
                            stripped["work_session"] = fork_id
                            stripped["work_since"] = {
                                key: plan_positions[pos] for key, pos in boundaries.items()
                            }
                    if row.kind in (_STATUS_KIND, _NOTE_KIND) and content_obj.get(
                        "result_plan_id"
                    ):
                        stripped["result_plan_id"] = fork_journal_entry_id(
                            fork_id, content_obj["result_plan_id"]
                        )
                    to_encode_ids.append(row.id)
                    to_encode_texts.append(
                        json.dumps(stripped, ensure_ascii=False, separators=(",", ":"))
                    )
            if to_encode_texts:
                for row_id, encoded in zip(to_encode_ids, encode_fn(to_encode_texts), strict=True):
                    rewritten_status[row_id] = encoded
        for row in kept:
            session.add(
                SqlSessionJournalEntry(
                    workspace_id=row.workspace_id,
                    conversation_id=fork_id,
                    position=position,
                    created_at=row.created_at,
                    id=fork_journal_entry_id(fork_id, row.id),
                    kind=row.kind,
                    scheduled_task_run_id=None,
                    workflow_id=None,
                    step=row.step,
                    idempotency_key=row.idempotency_key,
                    content=rewritten_status.get(row.id, row.content),
                )
            )
            position += 1
        if cursor == after:
            raise JournalSessionNotFoundError(source_id)
        return cursor, position, cursor == last_position

    done = False
    while not done:
        after, copied, done = run_write_transaction(
            sessions, "copy_fork_journal_batch", copy_batch
        )
    with sessions("finish_fork_journal") as session:
        _set_next_position(session, fork_id, copied)
    return copied


def discard_fork_journal(sessions: NamedManagedSessionMaker, fork_id: str) -> None:
    """Remove an unpublished fork's staged journal after a failed copy or insert."""
    while (
        run_write_transaction(
            sessions,
            "discard_fork_journal_batch",
            lambda session: delete_journal_entries_batch(session, [fork_id]),
        )
        == JOURNAL_DELETE_BATCH
    ):
        pass
    # Keep the reservation until no staged rows remain, excluding competing retries.
    with sessions("discard_fork_journal_head") as session:
        delete_journal_heads(session, [fork_id])


def delete_journal_heads(session: Session, conversation_ids: Sequence[str]) -> None:
    """Delete the sessions' heads rows, waiting for any append that holds one.

    Runs before :func:`delete_journal_entries_batch`: an append that starts
    afterwards finds the session gone and writes nothing.
    """
    session.execute(
        delete(SqlSessionJournalHead).where(
            SqlSessionJournalHead.workspace_id == current_workspace_id(),
            SqlSessionJournalHead.conversation_id.in_(conversation_ids),
        )
    )


def delete_journal_entries_batch(session: Session, conversation_ids: Sequence[str]) -> int:
    """Delete up to :data:`JOURNAL_DELETE_BATCH` of the sessions' entries.

    The batch's primary keys are read in key order and deleted by key, so the
    delete touches only the rows it read.

    :returns: How many were deleted; fewer than a batch means none are left.
    """
    entries = SqlSessionJournalEntry
    keys = []
    # Equality fixes the PK prefix; PostgreSQL can filter an IN list after a workspace scan.
    for conversation_id in sorted(set(conversation_ids)):
        if len(keys) == JOURNAL_DELETE_BATCH:
            break
        keys.extend(
            session.execute(
                _using(
                    select(entries.conversation_id, entries.position, entries.created_at)
                    .where(
                        entries.workspace_id == current_workspace_id(),
                        entries.conversation_id == conversation_id,
                    )
                    .order_by(entries.position)
                    .limit(JOURNAL_DELETE_BATCH - len(keys)),
                    "PRIMARY",
                )
            ).all()
        )
    if keys:
        session.execute(
            delete(entries)
            .where(
                entries.workspace_id == current_workspace_id(),
                tuple_(entries.conversation_id, entries.position, entries.created_at).in_(
                    [tuple(key) for key in keys]
                ),
            )
            .execution_options(synchronize_session=False)
        )
    return len(keys)
