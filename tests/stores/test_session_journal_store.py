"""Tests for :class:`SessionJournalStore` against a migrated database."""

from __future__ import annotations

import asyncio
import random
import string
import threading
from collections.abc import Sequence

import pytest
import sqlalchemy as sa

from omnigent.db import current_query_name
from omnigent.db.compression import EncryptedTextPayload, decode, encode_encrypted
from omnigent.db.db_models import MAX_STORED_VALUE_BYTES, SqlSessionJournalEntry
from omnigent.db.utils import get_or_create_engine, shared_read_scope
from omnigent.entities import MessageData, NewConversationItem
from omnigent.entities.session_journal import (
    DroppedPlanStep,
    InvalidJournalEntryError,
    JournalFullError,
    StepNotReadyError,
)
from omnigent.errors import StaleCursorError
from omnigent.server.journal_markers import (
    record_journal_checkpoint,
    record_plan_marker,
    record_status_marker,
)
from omnigent.stores import session_journal_store
from omnigent.stores.conversation_store import ConversationAlreadyExistsError
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_journal_store import (
    JOURNAL_DELETE_BATCH,
    JournalEntryTooLargeError,
    JournalSessionNotFoundError,
    SessionJournalStore,
    copy_journal_for_fork,
    reserve_fork_journal,
)

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
OTHER = "5d29bee4350489d66feafecfebd94a97"
MISSING = "f" * 32
RUN = "0b6c5f0d8a7e4c3b9a1d2e3f4a5b6c7d"


@pytest.fixture()
def conversations(db_uri: str) -> SqlAlchemyConversationStore:
    conversations = SqlAlchemyConversationStore(db_uri)
    for session in (SESSION, OTHER):
        conversations.create_conversation(conversation_id=session)
    return conversations


@pytest.fixture()
def journal(db_uri: str, conversations: SqlAlchemyConversationStore) -> SessionJournalStore:
    del conversations
    return SessionJournalStore(db_uri)


def _plan(*steps: str) -> dict[str, object]:
    return {"name": "The plan", "steps": [{"id": step, "name": step.title()} for step in steps]}


def _note(
    journal: SessionJournalStore, key: str, *, session: str = SESSION, step: str | None = None
):
    return journal.append(session, "note", {"body": f"note {key}"}, idempotency_key=key, step=step)


def _count(db_uri: str, table: str, session: str) -> int:
    with sa.create_engine(db_uri).connect() as conn:
        return conn.execute(
            sa.text(f"SELECT COUNT(*) FROM {table} WHERE conversation_id = :id"),
            {"id": bytes.fromhex(session)},
        ).scalar_one()


def test_appends_take_consecutive_positions_and_plans_count_versions(
    journal: SessionJournalStore,
) -> None:
    first = journal.append(
        SESSION,
        "plan",
        _plan("baseline", "goal"),
        idempotency_key="tool:1",
        scheduled_task_run_id=RUN,
    )
    status = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "p95 430 ms"},
        idempotency_key="tool:2",
        step="baseline",
        scheduled_task_run_id=RUN,
    )
    second = journal.append(
        SESSION,
        "plan",
        _plan("baseline", "opt", "goal"),
        idempotency_key="tool:3",
        scheduled_task_run_id=RUN,
    )

    assert [first.entry.position, status.entry.position, second.entry.position] == [1, 2, 3]
    assert first.entry.content["version"] == 1 and second.entry.content["version"] == 2
    assert first.entry.step is None and first.entry.content["source"] == "agent"
    assert status.entry.content == {
        "status": "done",
        "text": "p95 430 ms",
        "graph_revision": first.entry.content["graph_revision"],
    }
    assert status.entry.scheduled_task_run_id == RUN
    assert all(result.created for result in (first, status, second))
    assert len(status.entry.id) == 32 and status.entry.created_at > 0
    # Another session's journal counts from zero.
    assert _note(journal, "tool:1", session=OTHER).entry.position == 0
    current = journal.current_plan(SESSION)
    assert current is not None and current.id == second.entry.id
    assert current.content["version"] == 2
    assert first.entry.content["graph_revision"] != second.entry.content["graph_revision"]
    for index, starts_run in enumerate([False, False, True]):
        saved = journal.append(
            SESSION,
            "plan",
            {**_plan("goal", "opt", "baseline"), "name": "Saved workflow"},
            idempotency_key=f"save:{index}",
            workflow_id="a" * 32,
            scheduled_task_run_id=RUN,
            start_run=starts_run,
        ).entry
        assert (
            saved.content["graph_revision"] != second.entry.content["graph_revision"]
        ) == starts_run


def test_a_retried_append_returns_the_first_attempts_entry(journal: SessionJournalStore) -> None:
    first = _note(journal, "tool:call_1")
    retry = _note(journal, "tool:call_1")
    assert retry.created is False
    assert retry.entry == first.entry
    assert _note(journal, "tool:call_2").entry.position == 1
    with pytest.raises(InvalidJournalEntryError, match="different kind of entry"):
        journal.append(SESSION, "plan", _plan("a"), idempotency_key="tool:call_1")


def test_a_status_without_a_step_names_the_only_step_of_the_plan(
    journal: SessionJournalStore,
) -> None:
    started = {"status": "started"}
    with pytest.raises(InvalidJournalEntryError, match="the session has no plan"):
        journal.append(SESSION, "status", started, idempotency_key="tool:1")
    journal.append(SESSION, "plan", _plan("nightly"), idempotency_key="tool:2")
    status = journal.append(SESSION, "status", started, idempotency_key="tool:3")
    assert status.entry.step == "nightly"
    journal.append(SESSION, "plan", _plan("nightly", "ship"), idempotency_key="tool:4")
    with pytest.raises(InvalidJournalEntryError, match="exactly one step"):
        journal.append(SESSION, "status", started, idempotency_key="tool:5")
    with pytest.raises(InvalidJournalEntryError, match="a plan names no step"):
        journal.append(SESSION, "plan", _plan("a"), idempotency_key="tool:6", step="a")


@pytest.mark.parametrize("saved_workflow", [False, True])
def test_a_step_takes_a_status_only_after_its_dependencies_are_done(
    journal: SessionJournalStore,
    conversations: SqlAlchemyConversationStore,
    saved_workflow: bool,
) -> None:
    steps = [
        {"id": "deploy", "name": "Deploy"},
        {"id": "verify", "name": "Verify routing", "depends_on": ["deploy"]},
        {"id": "video", "name": "Record the video", "depends_on": ["verify"]},
    ]
    plan = {"name": "Demo", "steps": steps}
    journal.append(
        SESSION,
        "plan",
        plan,
        idempotency_key="k0",
        workflow_id=WORKFLOW if saved_workflow else None,
    )

    def status(key: str, step: str, value: str, text: str | None = "x") -> None:
        content = {"status": value, **({"text": text} if value != "started" else {})}
        journal.append(SESSION, "status", content, idempotency_key=key, step=step)

    with pytest.raises(StepNotReadyError, match="verify waits on deploy") as raised:
        status("k1", "verify", "started")
    assert raised.value.waiting == ["deploy"]
    # Waiting for the user and failed need them done too.
    with pytest.raises(StepNotReadyError, match="video waits on verify"):
        status("k1b", "video", "needs_input", "Which region should the video show?")
    with pytest.raises(StepNotReadyError, match="video waits on verify"):
        status("k2", "video", "failed", "The swap never came up")
    status("k3", "deploy", "started")
    status("k4", "deploy", "failed", "Build broke")
    with pytest.raises(StepNotReadyError):
        status("k5", "verify", "started")
    status("k6", "deploy", "done", "Pod 1/1")
    status("k7", "verify", "done", "Routed")
    status("k7b", "video", "needs_input", "Which region should the video show?")
    status("k8", "video", "started")
    # A step outside the current plan waits on nothing here.
    status("k9", "extra", "started")
    # A retry of a write that went through returns it, whatever changed since.
    status("k8", "video", "started")
    assert [entry.step for entry in journal.list_entries(SESSION).entries][-1] == "extra"

    # Replanning keeps completed dependencies from this run.
    journal.append(SESSION, "plan", plan, idempotency_key="replan")
    status("after-replan", "video", "started")
    journal.append(SESSION, "plan", plan, idempotency_key="next-run", workflow_id=WORKFLOW)
    for replanned in (False, True):
        if replanned:
            journal.append(SESSION, "plan", plan, idempotency_key="next-run-replan")
        for value in ("started", "done", "needs_input", "failed"):
            with pytest.raises(StepNotReadyError, match="verify waits on deploy"):
                status(f"next-run-{replanned}-{value}", "verify", value)
    fork = conversations.fork_conversation(SESSION)
    nested = conversations.fork_conversation(fork.id)
    for session_id in (fork.id, nested.id):
        with pytest.raises(StepNotReadyError, match="verify waits on deploy"):
            journal.append(
                session_id,
                "status",
                {"status": "started"},
                idempotency_key="verify",
                step="verify",
            )
        journal.append(
            session_id,
            "status",
            {"status": "done", "text": "Deployed in fork"},
            idempotency_key="deploy",
            step="deploy",
        )
        journal.append(
            session_id, "status", {"status": "started"}, idempotency_key="verify", step="verify"
        )
        assert all(entry.workflow_id is None for entry in journal.list_entries(session_id).entries)
    assert {plan.conversation_id for plan in journal.list_workflow_runs(WORKFLOW).plans} == {
        SESSION
    }
    status("next-run-deployed", "deploy", "done")
    status("next-run-verify", "verify", "started")


def test_a_recheck_records_its_result_only_for_the_current_wait(
    journal: SessionJournalStore,
) -> None:
    plan = journal.append(
        SESSION, "plan", _plan("deploy"), idempotency_key="plan", scheduled_task_run_id=RUN
    ).entry
    wait = journal.append(
        SESSION,
        "status",
        {
            "status": "needs_input",
            "text": "Release the deploy in VPS",
            "user_action": "manual_receipt",
            "message_id": "msg_123",
        },
        idempotency_key="wait",
        step="deploy",
        scheduled_task_run_id=RUN,
    ).entry
    assert wait.content["user_action"] == "manual_receipt"
    assert wait.content["message_id"] == "msg_123"

    for wrong_id in ("f" * 32, plan.id):
        with pytest.raises(InvalidJournalEntryError, match="current wait for this step"):
            journal.append(
                SESSION,
                "status",
                {"status": "done", "text": "Released", "recheck_of": wrong_id},
                idempotency_key="recheck-missing",
                step="deploy",
                scheduled_task_run_id=RUN,
            )

    result = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Released", "recheck_of": wait.id},
        idempotency_key="recheck",
        step="deploy",
        scheduled_task_run_id=RUN,
    )
    assert result.created is True
    assert result.entry.content["recheck_of"] == wait.id
    retry = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Released", "recheck_of": wait.id},
        idempotency_key="recheck",
        step="deploy",
        scheduled_task_run_id=RUN,
    )
    assert retry.created is False and retry.entry == result.entry

    resumed = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Released", "recheck_of": wait.id},
        idempotency_key="new-call",
        step="deploy",
        scheduled_task_run_id=RUN,
    )
    assert not resumed.created and resumed.entry == result.entry
    # A different outcome cannot overwrite the accepted result.
    with pytest.raises(InvalidJournalEntryError, match="no longer current"):
        journal.append(
            SESSION,
            "status",
            {"status": "started", "recheck_of": wait.id},
            idempotency_key="recheck-again",
            step="deploy",
            scheduled_task_run_id=RUN,
        )
    with pytest.raises(InvalidJournalEntryError, match="must name a needs_input wait"):
        journal.append(
            SESSION,
            "status",
            {"status": "started", "recheck_of": result.entry.id},
            idempotency_key="recheck-result",
            step="deploy",
            scheduled_task_run_id=RUN,
        )


def test_a_retry_wait_is_a_checked_transition(journal: SessionJournalStore) -> None:
    action = {"status": "needs_input", "text": "Check the file", "user_action": "manual_receipt"}
    with pytest.raises(InvalidJournalEntryError, match="current plan"):
        journal.append(SESSION, "status", action, idempotency_key="orphan", step="check")
    journal.append(SESSION, "plan", _plan("check"), idempotency_key="plan")
    wait = journal.append(SESSION, "status", action, idempotency_key="wait").entry
    retry = journal.append(
        SESSION, "status", {**action, "recheck_of": wait.id}, idempotency_key="retry"
    ).entry
    assert retry.id != wait.id
    with pytest.raises(InvalidJournalEntryError, match="no longer current"):
        journal.append(
            SESSION,
            "status",
            {"status": "done", "text": "OK", "recheck_of": wait.id},
            idempotency_key="raced",
        )
    assert journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "OK", "recheck_of": retry.id},
        idempotency_key="settled",
    ).created


def test_a_recheck_stays_in_the_current_plan_run_and_step(
    journal: SessionJournalStore, conversations: SqlAlchemyConversationStore
) -> None:
    session = conversations.create_conversation().id
    journal.append(
        session,
        "plan",
        _plan("deploy", "verify"),
        idempotency_key="plan",
        scheduled_task_run_id=RUN,
    )
    waits = {
        step: journal.append(
            session,
            "status",
            {"status": "needs_input", "text": step, "user_action": "reply_only"},
            idempotency_key=f"wait-{step}",
            step=step,
            scheduled_task_run_id=RUN,
        ).entry
        for step in ("deploy", "verify")
    }

    with pytest.raises(InvalidJournalEntryError, match="current wait for this step"):
        journal.append(
            session,
            "status",
            {"status": "done", "text": "Done", "recheck_of": waits["verify"].id},
            idempotency_key="wrong-step",
            step="deploy",
            scheduled_task_run_id=RUN,
        )
    with pytest.raises(InvalidJournalEntryError, match="from another run"):
        journal.append(
            session,
            "status",
            {"status": "done", "text": "Done", "recheck_of": waits["deploy"].id},
            idempotency_key="wrong-run",
            step="deploy",
            scheduled_task_run_id="b" * 32,
        )

    journal.append(session, "plan", _plan("verify"), idempotency_key="replan")
    with pytest.raises(InvalidJournalEntryError, match="isn't in the current plan"):
        journal.append(
            session,
            "status",
            {"status": "done", "text": "Done", "recheck_of": waits["deploy"].id},
            idempotency_key="superseded-plan",
            step="deploy",
            scheduled_task_run_id=RUN,
        )


def test_an_append_to_a_missing_session_writes_nothing(
    db_uri: str, journal: SessionJournalStore
) -> None:
    with pytest.raises(JournalSessionNotFoundError):
        _note(journal, "tool:1", session=MISSING)
    assert _count(db_uri, "session_journal_heads", MISSING) == 0
    assert _count(db_uri, "session_journal_entries", MISSING) == 0


def test_the_stored_content_limit_counts_compressed_bytes(
    journal: SessionJournalStore,
) -> None:
    # Random text barely compresses: within the raw limit, but not the stored one.
    noise = random.Random(7)
    goal = lambda: "".join(noise.choices(string.ascii_letters + string.digits, k=300))  # noqa: E731
    steps = [{"id": f"s{index}", "name": f"Step {index}", "goal": goal()} for index in range(90)]
    with pytest.raises(JournalEntryTooLargeError) as raised:
        journal.append(
            SESSION, "plan", {"name": "The plan", "steps": steps}, idempotency_key="tool:1"
        )
    assert raised.value.limit == MAX_STORED_VALUE_BYTES == 16 * 1024 - 1
    assert raised.value.size > MAX_STORED_VALUE_BYTES
    assert journal.list_entries(SESSION).entries == []


def test_pages_follow_cursors_in_both_directions_and_filter(journal: SessionJournalStore) -> None:
    journal.append(SESSION, "plan", _plan("a", "b"), idempotency_key="k0")
    for index in range(1, 7):
        _note(journal, f"k{index}", step="a" if index % 2 else "b")
    journal.append(
        SESSION, "status", {"status": "done", "text": "ok"}, idempotency_key="k7", step="a"
    )
    everything = journal.list_entries(SESSION, limit=100).entries
    assert [entry.position for entry in everything] == list(range(8))
    ids = [entry.id for entry in everything]

    newest = journal.list_entries(SESSION, limit=3, order="desc")
    assert [entry.position for entry in newest.entries] == [7, 6, 5] and newest.has_more
    older = journal.list_entries(SESSION, limit=3, order="desc", after=newest.entries[-1].id)
    assert [entry.position for entry in older.entries] == [4, 3, 2]
    caught_up = journal.list_entries(SESSION, order="asc", after=ids[5])
    assert [entry.position for entry in caught_up.entries] == [6, 7] and not caught_up.has_more
    window = journal.list_entries(SESSION, order="asc", after=ids[1], before=ids[5])
    assert [entry.position for entry in window.entries] == [2, 3, 4]
    reverse_window = journal.list_entries(SESSION, order="desc", after=ids[5], before=ids[1])
    assert [entry.position for entry in reverse_window.entries] == [4, 3, 2]

    step_a = journal.list_entries(SESSION, step="a")
    assert [entry.position for entry in step_a.entries] == [1, 3, 5, 7]
    notes_a = journal.list_entries(SESSION, kind="note", step="a", order="desc", limit=2)
    assert [entry.position for entry in notes_a.entries] == [5, 3] and notes_a.has_more
    plans = journal.list_entries(SESSION, kind="plan", order="desc", limit=1)
    assert [entry.content["version"] for entry in plans.entries] == [1] and not plans.has_more


def test_page_arguments_are_checked(journal: SessionJournalStore) -> None:
    _note(journal, "k1")
    with pytest.raises(StaleCursorError):
        journal.list_entries(SESSION, after="a" * 32)
    with pytest.raises(ValueError, match="before must be an entry ID"):
        journal.list_entries(SESSION, before="not-an-id")
    with pytest.raises(ValueError, match="limit must be between 1 and 1000"):
        journal.list_entries(SESSION, limit=1001)
    with pytest.raises(ValueError, match="order must be"):
        journal.list_entries(SESSION, order="newest")
    with pytest.raises(ValueError, match="kind must be one of"):
        journal.list_entries(SESSION, kind="objective")
    # A cursor from another session's journal doesn't resolve here.
    other = _note(journal, "k1", session=OTHER).entry.id
    with pytest.raises(StaleCursorError):
        journal.list_entries(SESSION, after=other)


def test_concurrent_appends_get_unique_positions_without_gaps(
    journal: SessionJournalStore,
) -> None:
    errors: list[BaseException] = []

    def append_many(worker: int) -> None:
        try:
            for index in range(10):
                _note(journal, f"tool:{worker}-{index}")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=append_many, args=(worker,)) for worker in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    positions = [entry.position for entry in journal.list_entries(SESSION, limit=1000).entries]
    assert positions == list(range(60))


def test_deleting_a_session_deletes_its_journal_in_batches(
    db_uri: str, conversations: SqlAlchemyConversationStore, journal: SessionJournalStore
) -> None:
    for index in range(JOURNAL_DELETE_BATCH + 7):
        _note(journal, f"k{index}")
    _note(journal, "k0", session=OTHER)

    assert asyncio.run(conversations.delete_conversation(SESSION)) is True
    assert _count(db_uri, "session_journal_entries", SESSION) == 0
    assert _count(db_uri, "session_journal_heads", SESSION) == 0
    assert [entry.position for entry in journal.list_entries(OTHER).entries] == [0]
    with pytest.raises(JournalSessionNotFoundError):
        _note(journal, "late")
    assert _count(db_uri, "session_journal_heads", SESSION) == 0


def test_journal_deletion_removes_ranges_across_sessions_in_key_order(
    db_uri: str, journal: SessionJournalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_journal_store, "JOURNAL_DELETE_BATCH", 3)
    for index in range(4):
        _note(journal, f"a{index}")
        _note(journal, f"b{index}", session=OTHER)
    engine = sa.create_engine(db_uri)
    per_session = 4

    def check_scan(_connection, cursor, statement, parameters, _context, _executemany):
        if not statement.startswith("SELECT") or "FROM session_journal_entries" not in statement:
            return
        cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters)
        nodes = [cursor.fetchone()[0][0]["Plan"]]
        while nodes:
            node = nodes.pop()
            assert node.get("Rows Removed by Filter", 0) <= 3, node
            nodes.extend(node.get("Plans", []))

    if engine.dialect.name == "postgresql":
        # Late target IDs expose a PK scan that filters out unrelated conversations.
        per_session = 100
        with engine.begin() as connection:
            template = dict(
                connection.execute(sa.select(SqlSessionJournalEntry.__table__).limit(1))
                .mappings()
                .one()
            )
            keys = [
                (f"{index + 1:032x}", position)
                for index in range(98)
                for position in range(per_session)
            ] + [
                (session_id, position)
                for session_id in (SESSION, OTHER)
                for position in range(4, per_session)
            ]
            connection.execute(
                sa.insert(SqlSessionJournalEntry),
                [
                    {
                        **template,
                        "conversation_id": session_id,
                        "position": position,
                        "id": f"{index + 1:032x}",
                        "idempotency_key": f"scan:{position}",
                    }
                    for index, (session_id, position) in enumerate(keys)
                ],
            )
            connection.exec_driver_sql("ANALYZE session_journal_entries")
        sa.event.listen(engine, "before_cursor_execute", check_scan)
    try:
        with sa.orm.Session(engine) as session:
            removed = [
                session_journal_store.delete_journal_entries_batch(session, [OTHER, SESSION])
                for _ in range((2 * per_session + 2) // 3 + 1)
            ]
            session.commit()
    finally:
        if engine.dialect.name == "postgresql":
            sa.event.remove(engine, "before_cursor_execute", check_scan)
        engine.dispose()
    assert removed == [3] * (2 * per_session // 3) + [2 * per_session % 3, 0]
    assert _count(db_uri, "session_journal_entries", SESSION) == 0
    assert _count(db_uri, "session_journal_entries", OTHER) == 0
    if per_session == 100:
        assert _count(db_uri, "session_journal_entries", f"{1:032x}") == per_session


@pytest.mark.parametrize("failure", [None, "copy", "publish"])
def test_a_fork_carries_the_journal_and_continues_it(
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
    db_uri: str,
) -> None:
    monkeypatch.setattr("omnigent.stores.session_journal_store.JOURNAL_COPY_BATCH", 2)
    journal.append(
        SESSION,
        "plan",
        _plan("deploy", "video"),
        idempotency_key="k0",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Pod 1/1"},
        idempotency_key="k1",
        step="deploy",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        SESSION,
        "note",
        {"body": "Swap is up"},
        idempotency_key="k2",
        step="video",
        scheduled_task_run_id=RUN,
    )
    source = journal.list_entries(SESSION).entries

    reads = 0

    def inspect_batch(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal reads
        if (current_query_name() or "").endswith(
            "copy_fork_journal_batch"
        ) and statement.startswith("SELECT"):
            reads += 1
            assert "LIMIT" in statement
            if reads == 2 and failure == "copy":
                raise RuntimeError("copy interrupted")
        if (
            failure == "publish"
            and (current_query_name() or "").endswith(
                ("insert_fork_project_admission", "insert_fork_conversation")
            )
            and statement.startswith("INSERT INTO conversations ")
        ):
            raise RuntimeError("publish interrupted")

    sa.event.listen(conversations._engine, "before_cursor_execute", inspect_batch)
    try:
        if failure:
            with pytest.raises(RuntimeError, match=f"{failure} interrupted"):
                conversations.fork_conversation(SESSION)
            assert {c.id for c in conversations.list_conversations().data} == {SESSION, OTHER}
            with sa.create_engine(db_uri).connect() as connection:
                assert (
                    connection.execute(
                        sa.text("SELECT COUNT(*) FROM session_journal_entries")
                    ).scalar_one()
                    == 4
                )
                assert (
                    connection.execute(
                        sa.text("SELECT COUNT(*) FROM session_journal_heads")
                    ).scalar_one()
                    == 1
                )
            return
        fork = conversations.fork_conversation(SESSION)
    finally:
        sa.event.remove(conversations._engine, "before_cursor_execute", inspect_batch)
    assert reads == 2
    copied = journal.list_entries(fork.id).entries
    assert [(e.position, e.kind, e.step, e.content) for e in copied] == [
        (e.position, e.kind, e.step, e.content) for e in source
    ]
    assert [e.created_at for e in copied] == [e.created_at for e in source]
    assert not {e.id for e in copied} & {e.id for e in source}
    # A run's history lists each entry once, under the session that served it.
    assert [e.scheduled_task_run_id for e in copied] == [None, None, None, None]
    assert journal.current_plan(fork.id).content == journal.current_plan(SESSION).content
    # Retrying a caller-supplied target must preserve its published journal,
    # including when the new source has no journal to stage.
    for source_id in (SESSION, OTHER):
        with pytest.raises(ConversationAlreadyExistsError):
            conversations._fork_conversation_with_id(fork.id, source_id)
        assert journal.list_entries(fork.id).entries == copied
    # The fork goes on from where its copy ends; the parent is untouched.
    started = journal.append(
        fork.id, "status", {"status": "started"}, idempotency_key="k3", step="video"
    )
    assert started.entry.position == 4
    assert (
        started.entry.content["graph_revision"]
        == journal.current_plan(fork.id).content["graph_revision"]
    )
    assert len(journal.list_entries(SESSION).entries) == 4


@pytest.mark.parametrize("copy_journal", [False, True])
@pytest.mark.parametrize("state", ["reserved", "staged", "orphaned"])
def test_a_competing_fork_leaves_another_attempts_staged_journal(
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
    db_uri: str,
    copy_journal: bool,
    state: str,
) -> None:
    _note(journal, "source")
    reserve_fork_journal(conversations._session_immediate, MISSING)
    if state != "reserved":
        assert copy_journal_for_fork(conversations._session_immediate, SESSION, MISSING) == 1
    if state == "orphaned":
        with sa.create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.text("DELETE FROM session_journal_heads WHERE conversation_id = :id"),
                {"id": bytes.fromhex(MISSING)},
            )

    with pytest.raises(sa.exc.IntegrityError if state == "reserved" else ValueError):
        conversations._fork_conversation_with_id(MISSING, SESSION, copy_journal=copy_journal)
    assert _count(db_uri, "session_journal_entries", MISSING) == int(state != "reserved")
    assert _count(db_uri, "session_journal_heads", MISSING) == int(state != "orphaned")
    assert {c.id for c in conversations.list_conversations().data} == {SESSION, OTHER}


def test_a_side_chat_or_an_empty_fork_starts_with_no_journal(
    conversations: SqlAlchemyConversationStore, journal: SessionJournalStore
) -> None:
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="k0")
    side_chat = conversations.fork_conversation(SESSION, side_chat_parent_id=SESSION)
    empty = conversations.fork_conversation(SESSION, copy_items=False)
    for fork in (side_chat, empty):
        assert journal.list_entries(fork.id).entries == []
        assert journal.current_plan(fork.id) is None


def test_a_fork_that_leaves_the_journal_keeps_its_history_and_starts_one(
    conversations: SqlAlchemyConversationStore, journal: SessionJournalStore
) -> None:
    # An automation run's copy of its source session plans its own work.
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="k0")
    fork = conversations.fork_conversation(SESSION, copy_journal=False)
    assert journal.list_entries(fork.id).entries == []
    first = journal.append(fork.id, "plan", _plan("b"), idempotency_key="k1")
    assert first.entry.position == 0
    assert [e.kind for e in journal.list_entries(SESSION).entries] == ["plan"]


@pytest.mark.asyncio
async def test_a_truncated_fork_copies_only_what_its_history_wrote(
    monkeypatch: pytest.MonkeyPatch,
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
) -> None:
    monkeypatch.setattr("omnigent.stores.session_journal_store.now_epoch", lambda: 100)
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: 100
    )

    def reply(response_id: str) -> None:
        conversations.append(
            SESSION,
            [
                NewConversationItem(
                    type="message",
                    response_id=response_id,
                    data=MessageData(
                        role="assistant",
                        agent="agent",
                        content=[{"type": "text", "text": "Ready"}],
                    ),
                )
            ],
        )

    reply("before-plan")
    first = journal.append(SESSION, "plan", _plan("a"), idempotency_key="plan").entry
    await record_plan_marker(conversations, SESSION, first, None)
    note = _note(journal, "note").entry
    await record_journal_checkpoint(conversations, SESSION, note)
    reply("copied")
    later = journal.append(SESSION, "plan", _plan("a", "b"), idempotency_key="later").entry
    await record_plan_marker(conversations, SESSION, later, first)
    done = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "After the cutoff"},
        idempotency_key="done",
        step="a",
    ).entry
    await record_status_marker(conversations, SESSION, done, later)
    reply("left-behind")

    empty = conversations.fork_conversation(SESSION, up_to_response_id="before-plan")
    assert journal.list_entries(empty.id).entries == []
    fork = conversations.fork_conversation(SESSION, up_to_response_id="copied")
    nested = conversations.fork_conversation(fork.id, up_to_response_id="copied")
    for session_id in (fork.id, nested.id):
        copied = journal.list_entries(session_id).entries
        assert [(entry.kind, entry.content) for entry in copied] == [
            (first.kind, first.content),
            (note.kind, note.content),
        ]
        assert {entry.created_at for entry in copied} == {100}
        markers = [
            item.data.resource["entry_id"]
            for item in conversations.list_items(session_id).data
            if item.type == "resource_event"
        ]
        assert markers == [entry.id for entry in copied]
    assert len(journal.list_entries(SESSION).entries) == 4
    full = conversations.fork_conversation(SESSION)
    assert journal.current_plan(full.id).content == later.content
    assert journal.plan_step_statuses([journal.current_plan(full.id)])[0]["a"].content == (
        done.content
    )


WORKFLOW = "9a3c1e5b7d2f4a6c8e0b1d3f5a7c9e2b"
OTHER_WORKFLOW = "1f2e3d4c5b6a79881726354453627180"


def test_a_plan_names_its_workflow_and_the_entries_under_it_carry_it(
    journal: SessionJournalStore,
) -> None:
    run = journal.append(
        SESSION, "plan", _plan("tests"), idempotency_key="k0", workflow_id=WORKFLOW.upper()
    )
    status = journal.append(
        SESSION, "status", {"status": "started"}, idempotency_key="k1", step="tests"
    )
    note = _note(journal, "k2")
    replan = journal.append(SESSION, "plan", _plan("tests", "docs"), idempotency_key="k3")
    after = _note(journal, "k4")

    assert run.entry.workflow_id == WORKFLOW
    assert [status.entry.workflow_id, note.entry.workflow_id] == [WORKFLOW, WORKFLOW]
    # A replan names no workflow, so what follows it carries none.
    assert [replan.entry.workflow_id, after.entry.workflow_id] == [None, None]
    assert [e.workflow_id for e in journal.list_entries(SESSION).entries] == [
        WORKFLOW,
        WORKFLOW,
        WORKFLOW,
        WORKFLOW,
        None,
        None,
    ]
    with pytest.raises(InvalidJournalEntryError, match="only a plan names a workflow"):
        journal.append(
            SESSION,
            "note",
            {"body": "x"},
            idempotency_key="k5",
            workflow_id=WORKFLOW,
        )
    with pytest.raises(InvalidJournalEntryError, match="workflow_id must be a workflow ID"):
        journal.append(SESSION, "plan", _plan("tests"), idempotency_key="k6", workflow_id="nope")


def test_a_workflows_runs_page_newest_first_across_sessions(
    monkeypatch: pytest.MonkeyPatch,
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
) -> None:
    times = iter((100, 200, 300, 400, 500, 500, 600))
    monkeypatch.setattr("omnigent.stores.session_journal_store.now_epoch", lambda: next(times))
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="k0", workflow_id=WORKFLOW)
    journal.append(OTHER, "plan", _plan("a"), idempotency_key="k1", workflow_id=WORKFLOW)
    journal.append(SESSION, "plan", _plan("a", "b"), idempotency_key="k2")  # a replan
    journal.append(OTHER, "plan", _plan("x"), idempotency_key="k3", workflow_id=OTHER_WORKFLOW)
    # The same second: the session ID, then the position, breaks the tie.
    journal.append(SESSION, "plan", _plan("c"), idempotency_key="k4", workflow_id=WORKFLOW)
    journal.append(OTHER, "plan", _plan("c"), idempotency_key="k5", workflow_id=WORKFLOW)
    journal.append(
        SESSION, "status", {"status": "done", "text": "ok"}, idempotency_key="k6", step="c"
    )
    conversations.fork_conversation(SESSION)  # A copy isn't a run.

    first = journal.list_workflow_runs(WORKFLOW, limit=2)
    rest = journal.list_workflow_runs(WORKFLOW, limit=2, before=first.next_cursor)

    assert [(p.conversation_id, p.created_at) for p in first.plans] == [
        (OTHER, 500),
        (SESSION, 500),
    ]
    assert [(p.conversation_id, p.created_at) for p in rest.plans] == [
        (OTHER, 200),
        (SESSION, 100),
    ]
    assert rest.next_cursor is None
    assert [p.content["steps"][0]["id"] for p in rest.plans] == ["a", "a"]
    assert journal.list_workflow_runs(OTHER_WORKFLOW).plans[0].conversation_id == OTHER
    with pytest.raises(ValueError, match="cursor"):
        journal.list_workflow_runs(WORKFLOW, before="100.nope.1")
    with pytest.raises(ValueError, match="workflow_id"):
        journal.list_workflow_runs("nope")

    if journal._dialect == "sqlite":
        engine = session_journal_store.get_or_create_engine(journal.storage_location)
        instructions, connections = [], set()

        def capture(connection, cursor, statement, parameters, context, executemany):
            if statement.startswith("SELECT"):
                raw = connection.connection.driver_connection
                connections.add(raw)
                raw.set_progress_handler(lambda: instructions.append(1) or 0, 1)

        def measured_page():
            instructions.clear()
            sa.event.listen(engine, "before_cursor_execute", capture)
            try:
                page = journal.list_workflow_runs(WORKFLOW, limit=2, before=first.next_cursor)
                assert instructions
                return page, len(instructions)
            finally:
                sa.event.remove(engine, "before_cursor_execute", capture)
                for connection in connections:
                    connection.set_progress_handler(None, 0)

        baseline_page, baseline_cost = measured_page()
        # Many other sessions share the cursor's second but precede it in the index.
        with engine.begin() as connection:
            template = dict(
                connection.execute(
                    sa.select(SqlSessionJournalEntry.__table__).where(
                        SqlSessionJournalEntry.id == first.plans[0].id
                    )
                )
                .mappings()
                .one()
            )
            connection.execute(
                sa.insert(SqlSessionJournalEntry),
                [
                    {**template, "conversation_id": f"{2**127 + index:032x}"}
                    for index in range(2000)
                ],
            )
        deep_page, deep_cost = measured_page()
        assert deep_page == baseline_page
        assert deep_cost <= baseline_cost + 100, (baseline_cost, deep_cost)


@pytest.mark.parametrize("encrypted", [False, True])
def test_legacy_graph_revisions_ignore_saves_and_isolate_replans_and_invocations(
    journal: SessionJournalStore, monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    if encrypted:
        journal = _SealedJournal(journal.storage_location)
    monkeypatch.setattr(session_journal_store, "JOURNAL_COPY_BATCH", 2)
    first = journal.append(SESSION, "plan", _plan("a", "b"), idempotency_key="first").entry
    for index in range(3):
        saved = journal.append(
            SESSION,
            "plan",
            {**_plan("b", "a"), "name": f"Renamed {index}"},
            idempotency_key=f"save:{index}",
            workflow_id=WORKFLOW,
            start_run=False,
        ).entry
    changed_content = {
        "name": "Changed dependencies",
        "steps": [
            {"id": "a", "name": "A"},
            {"id": "b", "name": "B", "depends_on": ["a"]},
        ],
    }
    changed = journal.append(SESSION, "plan", changed_content, idempotency_key="changed").entry
    renamed = journal.append(
        SESSION, "plan", {**changed_content, "name": "Renamed"}, idempotency_key="renamed"
    ).entry
    next_run = journal.append(
        SESSION, "plan", changed_content, idempotency_key="next-run", workflow_id=WORKFLOW
    ).entry
    latest = journal.append(SESSION, "plan", changed_content, idempotency_key="latest").entry
    assert journal.plan_graph_revisions([saved, renamed, latest]) == [
        entry.content["graph_revision"] for entry in (first, changed, next_run)
    ]

    # Old journals lack revision IDs, including across later saves and invocations.
    plans = journal.list_entries(SESSION, kind="plan").entries
    with sa.create_engine(journal.storage_location).begin() as connection:
        for plan in plans:
            content = {
                key: value for key, value in plan.content.items() if key != "graph_revision"
            }
            connection.execute(
                sa.update(SqlSessionJournalEntry)
                .where(SqlSessionJournalEntry.id == plan.id)
                .values(content=journal._stored_contents([content])[0])
            )
    legacy = {entry.id: entry for entry in journal.list_entries(SESSION, kind="plan").entries}
    transactions: list[object] = []

    def capture(connection, _cursor, statement, _parameters, _context, _executemany):
        if "session_journal_entries" in statement:
            transaction = connection.get_transaction()
            assert transaction is not None
            transactions.append(transaction)

    engine = get_or_create_engine(journal.storage_location)
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        with shared_read_scope():
            assert journal.plan_graph_revisions(
                [legacy[entry.id] for entry in (saved, renamed, latest, first)]
            ) == [first.position, changed.position, next_run.position, first.position]
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
    assert len(transactions) > 4
    assert len({id(transaction) for transaction in transactions}) == len(transactions)


@pytest.mark.parametrize("next_workflow", [None, WORKFLOW, OTHER_WORKFLOW])
def test_plan_step_statuses_reads_each_steps_newest_status(
    journal: SessionJournalStore, next_workflow: str | None
) -> None:
    plan = journal.append(
        SESSION, "plan", _plan("a", "b", "c"), idempotency_key="k0", workflow_id=WORKFLOW
    ).entry
    for key, step, status in (("k1", "a", "started"), ("k2", "a", "done"), ("k3", "b", "failed")):
        journal.append(
            SESSION, "status", {"status": status, "text": "x"}, idempotency_key=key, step=step
        )
    other = journal.append(OTHER, "plan", _plan("a"), idempotency_key="k4").entry
    assert journal.run_latest_plans([plan, other]) == [plan, other]

    statuses = journal.plan_step_statuses([plan, other])
    assert [{step: e.content["status"] for step, e in s.items()} for s in statuses] == [
        {"a": "done", "b": "failed"},
        {},
    ]
    assert statuses[0]["a"].kind == "status" and statuses[0]["a"].step == "a"

    later = journal.append(
        SESSION,
        "plan",
        _plan("a", "b", "c"),
        idempotency_key="k5",
        workflow_id=next_workflow,
    ).entry
    assert journal.run_latest_plans([plan, other, later]) == [
        later if next_workflow is None else plan,
        other,
        later,
    ]
    assert journal.plan_step_statuses([later]) == (
        [statuses[0]] if next_workflow is None else [{}]
    )
    journal.append(SESSION, "status", {"status": "started"}, idempotency_key="k6", step="a")
    journal.append(
        SESSION, "status", {"status": "done", "text": "Finished c"}, idempotency_key="k7", step="c"
    )

    # Replans keep updating a run; a new invocation isolates reused step IDs.
    original_statuses = (
        {"a": "started", "b": "failed", "c": "done"}
        if next_workflow is None
        else {"a": "done", "b": "failed"}
    )
    assert [
        {step: entry.content["status"] for step, entry in current.items()}
        for current in journal.plan_step_statuses([later, other, plan])
    ] == [
        original_statuses if next_workflow is None else {"a": "started", "c": "done"},
        {},
        original_statuses,
    ]


@pytest.mark.parametrize("continuation_kind", ["plan", "status", "note"])
@pytest.mark.parametrize("encrypted", [False, True])
def test_an_automation_runs_start_plan_is_its_first(
    journal: SessionJournalStore, continuation_kind: str, encrypted: bool
) -> None:
    if encrypted:
        journal = _SealedJournal(journal.storage_location)
    other_run = "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f"
    # The run began this session's plan, so each run below starts fresh progress.
    content = {
        "name": "The plan",
        "steps": [
            {"id": "a", "name": "First"},
            {"id": "b", "name": "Second", "depends_on": ["a"]},
        ],
    }
    first = journal.append(
        SESSION, "plan", content, idempotency_key="k1", scheduled_task_run_id=RUN
    ).entry
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Finished a"},
        idempotency_key="a-done",
        step="a",
        scheduled_task_run_id=RUN,
    )
    replan = journal.append(
        SESSION, "plan", content, idempotency_key="k2", scheduled_task_run_id=RUN
    ).entry
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Finished b"},
        idempotency_key="b-done",
        step="b",
        scheduled_task_run_id=RUN,
    )
    journal.append(OTHER, "note", {"body": "x"}, idempotency_key="k3", scheduled_task_run_id=RUN)

    plans = journal.run_start_plans([(RUN, SESSION), (other_run, SESSION), (RUN, OTHER)])
    assert [plan.id if plan else None for plan in plans] == [first.id, None, None]
    assert journal.run_latest_plans([first]) == [replan]
    assert journal.is_current_run(SESSION, first.id, RUN)
    assert not journal.is_current_run(OTHER, first.id, RUN)
    assert not journal.is_current_run(SESSION, MISSING, RUN)
    assert not journal.is_current_run(SESSION, first.id, other_run)
    completed = journal.plan_step_statuses([first])
    assert {step: entry.content["status"] for step, entry in completed[0].items()} == {
        "a": "done",
        "b": "done",
    }
    if continuation_kind != "plan":
        # A continuation may reuse the graph without writing another plan.
        before = journal.list_entries(SESSION).entries
        with pytest.raises(StepNotReadyError, match="b waits on a"):
            journal.append(
                SESSION,
                "status",
                {"status": "started"},
                idempotency_key="blocked",
                step="b",
                scheduled_task_run_id=other_run,
            )
        assert journal.list_entries(SESSION).entries == before
    continuation_content = (
        content
        if continuation_kind == "plan"
        else {"status": "started"}
        if continuation_kind == "status"
        else {"body": "Starting the next occurrence"}
    )
    started = journal.append(
        SESSION,
        continuation_kind,
        continuation_content,
        idempotency_key="k4",
        step="a" if continuation_kind == "status" else None,
        scheduled_task_run_id=other_run,
    ).entry
    second = journal.run_start_plans([(other_run, SESSION)])[0]
    assert second is not None
    assert second.content["steps"] == first.content["steps"]
    assert journal.run_latest_plans([first, second]) == [replan, second]
    assert not journal.is_current_run(SESSION, first.id, RUN)
    assert journal.is_current_run(SESSION, second.id, other_run)
    with pytest.raises(StepNotReadyError, match="b waits on a"):
        journal.append(
            SESSION,
            "status",
            {"status": "started"},
            idempotency_key="next-b",
            step="b",
            scheduled_task_run_id=other_run,
        )
    journal.append(
        SESSION,
        "status",
        {"status": "started"},
        idempotency_key="next-a",
        step="a",
        scheduled_task_run_id=other_run,
    )
    assert journal.plan_step_statuses([first]) == completed
    assert journal.plan_step_statuses([second])[0]["a"].content["status"] == "started"
    # Retrying the start must not insert another boundary or reset dependencies.
    retry = journal.append(
        SESSION,
        continuation_kind,
        continuation_content,
        idempotency_key="k4",
        step="a" if continuation_kind == "status" else None,
        scheduled_task_run_id=other_run,
    )
    assert not retry.created and retry.entry == started
    assert len(journal.list_entries(SESSION, kind="plan_status").entries) == 2


def test_each_run_of_a_saved_workflow_starts_fresh_progress(
    journal: SessionJournalStore,
) -> None:
    workflow_id = "a" * 32
    other_run = "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f"
    content = {"name": "Triage", "steps": [{"id": "read", "name": "Read"}]}
    first = journal.append(
        SESSION,
        "plan",
        content,
        idempotency_key="k0",
        workflow_id=workflow_id,
        scheduled_task_run_id=RUN,
    ).entry
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "read the queue"},
        idempotency_key="read-done",
        step="read",
        scheduled_task_run_id=RUN,
    )
    # The next run brings the workflow's plan again, so it starts from nothing done.
    second = journal.append(
        SESSION,
        "plan",
        content,
        idempotency_key="k1",
        workflow_id=workflow_id,
        scheduled_task_run_id=other_run,
    ).entry
    assert [
        entry.content["status"]
        for entry in journal.list_entries(SESSION, kind="plan_status").entries
    ] == ["started", "started"]
    assert journal.plan_step_statuses([first])[0]["read"].content["status"] == "done"
    assert journal.plan_step_statuses([second]) == [{}]
    assert journal.is_current_run(SESSION, second.id, other_run)
    assert not journal.is_current_run(SESSION, first.id, RUN)


def test_a_sessions_own_plan_keeps_its_progress_while_a_run_serves_it(
    journal: SessionJournalStore,
) -> None:
    # The session's owner planned and finished a step before any run served it.
    journal.append(SESSION, "plan", _plan("baseline", "goal"), idempotency_key="k0")
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "p95 430 ms"},
        idempotency_key="baseline-done",
        step="baseline",
    )
    # A scheduled run serves the session, which restates its plan inside the run.
    journal.append(
        SESSION,
        "plan",
        _plan("baseline", "goal"),
        idempotency_key="k1",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "PR merged"},
        idempotency_key="goal-done",
        step="goal",
        scheduled_task_run_id=RUN,
    )
    # The run is over; the session replans, keeping both steps and adding one.
    replanned = journal.append(
        SESSION, "plan", _plan("baseline", "goal", "opt"), idempotency_key="k2"
    ).entry
    assert journal.list_entries(SESSION, kind="plan_status").entries == []
    statuses = journal.plan_step_statuses([replanned])[0]
    assert {step: entry.content["status"] for step, entry in statuses.items()} == {
        "baseline": "done",
        "goal": "done",
    }


def test_a_runs_history_ends_where_the_next_occurrence_starts(
    journal: SessionJournalStore,
) -> None:
    other_run = "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f"
    # The session's own plan, then two occurrences that each restate and replan it.
    journal.append(SESSION, "plan", _plan("baseline"), idempotency_key="k0")
    first = journal.append(
        SESSION,
        "plan",
        _plan("baseline", "goal"),
        idempotency_key="k1",
        scheduled_task_run_id=RUN,
    ).entry
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "PR merged"},
        idempotency_key="goal-done",
        step="goal",
        scheduled_task_run_id=RUN,
    )
    replanned = journal.append(
        SESSION,
        "plan",
        _plan("baseline", "goal", "opt"),
        idempotency_key="k2",
        scheduled_task_run_id=RUN,
    ).entry
    later = journal.append(
        SESSION,
        "plan",
        _plan("baseline", "goal", "opt", "ship"),
        idempotency_key="k3",
        scheduled_task_run_id=other_run,
    ).entry
    journal.append(
        SESSION,
        "status",
        {"status": "started", "text": "shipped"},
        idempotency_key="goal-restarted",
        step="goal",
        scheduled_task_run_id=other_run,
    )
    assert journal.run_latest_plans([first]) == [replanned]
    previous = journal.plan_step_statuses([replanned])[0]["goal"]
    assert (previous.content["status"], previous.content["text"]) == ("done", "PR merged")
    assert journal.run_latest_plans([later]) == [later]
    assert journal.plan_step_statuses([later])[0]["goal"].content["status"] == "started"


def test_a_run_that_another_run_served_stops_being_current(
    journal: SessionJournalStore,
) -> None:
    # The session keeps its own plan and starts a saved workflow interactively.
    journal.append(SESSION, "plan", _plan("baseline"), idempotency_key="k0")
    started = journal.append(
        SESSION,
        "plan",
        {"name": "Triage", "steps": [{"id": "read", "name": "Read"}]},
        idempotency_key="k1",
        workflow_id="a" * 32,
    ).entry
    assert journal.current_workflow_run(SESSION).id == started.id
    assert journal.is_current_run(SESSION, started.id, None)
    # An occurrence serves the session, then the session works on its own again.
    journal.append(
        SESSION,
        "status",
        {"status": "started", "text": "read"},
        idempotency_key="read-started",
        step="read",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "read"},
        idempotency_key="read-done",
        step="read",
    )
    assert not journal.is_current_run(SESSION, started.id, None)
    assert journal.current_workflow_run(SESSION) is None
    assert journal.current_run_plan_ids([started]) == set()
    assert journal.next_run_starts([started]) != [None]


class _SealedJournal(SessionJournalStore):
    """A deployment that encrypts journal content with a key service, one call per batch."""

    def __init__(self, storage_location: str, *, overhead: int = 4) -> None:
        super().__init__(storage_location)
        self.overhead = overhead
        self.calls: list[tuple[str, int]] = []

    def _encode_contents(self, texts: Sequence[str]) -> list[bytes]:
        self.calls.append(("encrypt", len(texts)))
        return [
            encode_encrypted(
                EncryptedTextPayload(text.encode()[::-1], {"key": "k" * self.overhead})
            )
            for text in texts
        ]

    def _decode_contents(self, stored: Sequence[bytes]) -> list[str]:
        self.calls.append(("decrypt", len(stored)))
        return [
            decode(bytes(value), decrypt=lambda payload: payload.ciphertext[::-1].decode()) or ""
            for value in stored
        ]


def test_a_deployment_encrypts_content_a_batch_at_a_time(
    db_uri: str, conversations: SqlAlchemyConversationStore
) -> None:
    del conversations
    sealed = _SealedJournal(db_uri)
    steps = [{"id": "a", "name": "A"}, {"id": "b", "name": "B", "depends_on": ["a"]}]
    sealed.append(SESSION, "plan", {"name": "The plan", "steps": steps}, idempotency_key="k1")
    sealed.append(
        SESSION, "status", {"status": "done", "text": "ok"}, idempotency_key="k2", step="a"
    )
    sealed.calls.clear()
    # Revision metadata comes from the plan before encrypting the new status.
    sealed.append(SESSION, "status", {"status": "started"}, idempotency_key="k3", step="b")
    assert sealed.calls == [("decrypt", 1), ("decrypt", 1), ("encrypt", 1)]

    sealed.calls.clear()
    entries = sealed.list_entries(SESSION).entries
    assert [entry.content.get("status") for entry in entries] == [None, "done", "started"]
    statuses = sealed.plan_step_statuses([entries[0]])
    assert {step: entry.content["status"] for step, entry in statuses[0].items()} == {
        "a": "done",
        "b": "started",
    }
    assert sealed.calls == [("decrypt", 3), ("decrypt", 2)]

    # Stored values say they're encrypted, so a store without the key fails closed.
    with sa.create_engine(db_uri).connect() as conn:
        stored = conn.execute(
            sa.text("SELECT content FROM session_journal_entries WHERE conversation_id = :id"),
            {"id": bytes.fromhex(SESSION)},
        ).scalars()
        assert {bytes(value)[:2] for value in stored} == {b"\x00\x02"}
    with pytest.raises(ValueError, match="decryptor"):
        SessionJournalStore(db_uri).list_entries(SESSION)

    # The limit counts the encrypted envelope, not just the compressed text.
    bloated = _SealedJournal(db_uri, overhead=MAX_STORED_VALUE_BYTES)
    with pytest.raises(JournalEntryTooLargeError):
        _note(bloated, "k4")


def test_a_full_journal_refuses_new_entries_but_returns_retried_ones(
    journal: SessionJournalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_journal_store, "JOURNAL_MAX_ENTRIES", 3)
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="k0", start_run=False)
    _note(journal, "k1")
    _note(journal, "k2")
    with pytest.raises(JournalFullError):
        _note(journal, "k3")
    assert _note(journal, "k1").created is False
    assert [entry.position for entry in journal.list_entries(SESSION).entries] == [0, 1, 2]
    # A continued occurrence needs room for its boundary, copied plan and status.
    other_run = "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f"
    monkeypatch.setattr(session_journal_store, "JOURNAL_MAX_ENTRIES", 5)
    journal.append(OTHER, "plan", _plan("a"), idempotency_key="k0", scheduled_task_run_id=RUN)
    journal.append(
        OTHER, "note", {"body": "note k1"}, idempotency_key="k1", scheduled_task_run_id=RUN
    )
    with pytest.raises(JournalFullError):
        journal.append(
            OTHER,
            "status",
            {"status": "started"},
            idempotency_key="next-run",
            scheduled_task_run_id=other_run,
        )
    assert [entry.position for entry in journal.list_entries(OTHER).entries] == [0, 1, 2]
    monkeypatch.setattr(session_journal_store, "JOURNAL_MAX_ENTRIES", 6)
    next_run = journal.append(
        OTHER,
        "status",
        {"status": "started"},
        idempotency_key="next-run",
        scheduled_task_run_id=other_run,
    )
    retry = journal.append(
        OTHER,
        "status",
        {"status": "started"},
        idempotency_key="next-run",
        scheduled_task_run_id=other_run,
    )
    assert next_run.entry.position == 5
    assert retry.entry == next_run.entry and not retry.created


def test_explicit_plan_clear_preserves_history_and_resets_reused_step_ids(
    journal: SessionJournalStore,
) -> None:
    dependent_plan = {
        "name": "The plan",
        "steps": [
            {"id": "a", "name": "A"},
            {"id": "b", "name": "B", "depends_on": ["a"]},
        ],
    }
    first = journal.append(
        SESSION,
        "plan",
        dependent_plan,
        idempotency_key="p1",
    ).entry
    journal.append(
        SESSION, "status", {"status": "done", "text": "Finished a"}, idempotency_key="s1", step="a"
    )
    with pytest.raises(InvalidJournalEntryError, match="cannot name a workflow"):
        journal.append(
            SESSION, "plan", {"clear": True}, idempotency_key="bad-clear", workflow_id=WORKFLOW
        )

    cleared = journal.append(SESSION, "plan", {"clear": True}, idempotency_key="clear-1")
    assert cleared.created is True
    assert cleared.entry.content["cleared"] is True
    assert cleared.entry.content["steps"] == []
    assert cleared.entry.content["version"] == 2
    assert (
        journal.append(SESSION, "plan", {"clear": True}, idempotency_key="clear-1").created
        is False
    )

    # Earlier revision stays intact in history, while the current run ends.
    assert journal.current_plan(SESSION) == cleared.entry
    assert journal.is_current_run(SESSION, first.id, None) is False
    assert {
        step: entry.content["status"]
        for step, entry in journal.plan_step_statuses([first])[0].items()
    } == {"a": "done"}
    with pytest.raises(InvalidJournalEntryError, match="the session has no plan"):
        journal.append(SESSION, "status", {"status": "started"}, idempotency_key="s-no-step")
    with pytest.raises(InvalidJournalEntryError, match="the session has no plan"):
        journal.append(
            SESSION,
            "status",
            {"status": "needs_input", "text": "Proceed?"},
            idempotency_key="s-stale-wait",
            step="a",
            require_plan_id=first.id,
        )

    # A later plan reusing step ID "a" does not inherit the pre-clear "done" status.
    reused = journal.append(SESSION, "plan", dependent_plan, idempotency_key="p2").entry
    assert reused.content["version"] == 3
    assert journal.plan_step_statuses([reused]) == [{}]
    with pytest.raises(StepNotReadyError) as exc:
        journal.append(SESSION, "status", {"status": "started"}, idempotency_key="s2", step="b")
    assert exc.value.waiting == ["a"]


def test_explicit_plan_clear_rejects_active_saved_workflow_run(
    journal: SessionJournalStore,
) -> None:
    journal.append(
        SESSION,
        "plan",
        _plan("a", "b"),
        idempotency_key="wf-p1",
        workflow_id=WORKFLOW,
    )
    with pytest.raises(InvalidJournalEntryError, match="cannot clear a saved workflow run"):
        journal.append(SESSION, "plan", {"clear": True}, idempotency_key="wf-clear-1")
    # Even after an agent replan that omits workflow_id, the run is still a saved workflow run.
    journal.append(SESSION, "plan", _plan("a", "b", "c"), idempotency_key="wf-replan")
    with pytest.raises(InvalidJournalEntryError, match="cannot clear a saved workflow run"):
        journal.append(SESSION, "plan", {"clear": True}, idempotency_key="wf-clear-2")
    assert journal.current_workflow_run(SESSION) is not None


def test_explicit_plan_clear_atomically_resets_persisted_native_todos(
    journal: SessionJournalStore, db_uri: str
) -> None:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_session_todos(
        SESSION,
        [{"content": "Old native todo", "status": "in_progress", "activeForm": "Working"}],
    )
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="p-todos")
    cleared = journal.append(SESSION, "plan", {"clear": True}, idempotency_key="clear-todos")
    assert cleared.created is True
    assert cleared.cleared_todos is True
    assert conversations.get_conversation(SESSION).session_todos == []

    # Fresh native todos written afterwards survive an idempotent clear replay.
    conversations.set_session_todos(
        SESSION,
        [{"content": "Fresh native todo", "status": "pending", "activeForm": "Starting"}],
    )
    replay = journal.append(SESSION, "plan", {"clear": True}, idempotency_key="clear-todos")
    assert replay.created is False
    assert replay.cleared_todos is False
    assert [t["content"] for t in conversations.get_conversation(SESSION).session_todos] == [
        "Fresh native todo"
    ]


def test_leading_clear_does_not_claim_plan_ownership_for_scheduled_runs(
    journal: SessionJournalStore,
) -> None:
    # An interactive clear before any real plan must not suppress fresh boundaries
    # for later scheduled occurrences.
    journal.append(SESSION, "plan", {"clear": True}, idempotency_key="initial-clear")
    steps = [{"id": "a", "name": "A"}, {"id": "b", "name": "B", "depends_on": ["a"]}]
    journal.append(
        SESSION,
        "plan",
        {"name": "Scheduled", "steps": steps},
        idempotency_key="run-a-plan",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "a done"},
        idempotency_key="run-a-done-a",
        step="a",
        scheduled_task_run_id=RUN,
    )
    # A second scheduled occurrence must start fresh and reject queueing `b`
    # before completing `a` in its own run.
    other_run = "9" * 32
    with pytest.raises(StepNotReadyError) as exc_info:
        journal.append(
            SESSION,
            "status",
            {"status": "queued", "text": "queue b"},
            idempotency_key="run-b-queue-b",
            step="b",
            scheduled_task_run_id=other_run,
        )
    assert exc_info.value.waiting == ["a"]


def test_ended_saved_workflow_does_not_block_clearing_replacement_plan(
    journal: SessionJournalStore,
) -> None:
    # Session owns its plan, runs a saved workflow interactively, and still cannot
    # clear while that workflow run (including an interactive replan) is active.
    journal.append(SESSION, "plan", _plan("baseline"), idempotency_key="own-0")
    journal.append(
        SESSION,
        "plan",
        {"name": "Workflow", "steps": [{"id": "w1", "name": "W1"}]},
        idempotency_key="wf-start",
        workflow_id=WORKFLOW,
    )
    journal.append(
        SESSION,
        "plan",
        {
            "name": "Workflow replan",
            "steps": [{"id": "w1", "name": "W1"}, {"id": "w2", "name": "W2"}],
        },
        idempotency_key="wf-replan",
    )
    with pytest.raises(InvalidJournalEntryError, match="cannot clear a saved workflow run"):
        journal.append(SESSION, "plan", {"clear": True}, idempotency_key="clear-during-wf")

    # Once a scheduled occurrence replaces the graph with an unrelated plan, the
    # saved workflow run has ended and clearing the replacement plan succeeds.
    journal.append(
        SESSION,
        "plan",
        {"name": "Replacement", "steps": [{"id": "r1", "name": "R1"}]},
        idempotency_key="run-replace",
        scheduled_task_run_id=RUN,
    )
    assert journal.current_workflow_run(SESSION) is None
    cleared = journal.append(
        SESSION,
        "plan",
        {"clear": True},
        idempotency_key="clear-replacement",
    )
    assert cleared.created is True
    assert cleared.entry.content["cleared"] is True
    assert cleared.entry.content["steps"] == []


def test_dispatch_entries_and_manual_linked_sessions_carry_forward(
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
) -> None:
    child_early = "e" * 32
    child_missing = "f" * 32
    # A dispatch entry may be written before a plan exists or while upstream steps are incomplete.
    pre_plan = journal.append(
        SESSION,
        "dispatch",
        {"session_id": child_early},
        idempotency_key="dispatch:early",
        step="build",
    )
    assert pre_plan.created is True
    assert pre_plan.entry.kind == "dispatch"
    assert pre_plan.entry.step == "build"
    assert pre_plan.entry.content == {"session_id": child_early}
    assert (
        journal.append(
            SESSION,
            "dispatch",
            {"session_id": child_early},
            idempotency_key="dispatch:early",
            step="build",
        ).created
        is False
    )
    with pytest.raises(InvalidJournalEntryError, match="dispatch requires a step"):
        journal.append(
            SESSION,
            "dispatch",
            {"session_id": child_missing},
            idempotency_key="dispatch:no-step",
        )

    plan = {
        "name": "Mother plan",
        "steps": [
            {"id": "explore", "name": "Explore", "depends_on": []},
            {"id": "build", "name": "Build", "depends_on": ["explore"]},
        ],
    }
    child_build = "a" * 32
    manual_1 = "b" * 32
    extra_2 = "c" * 32
    journal.append(SESSION, "plan", plan, idempotency_key="plan-1")
    # Dispatch on step "build" succeeds even though "explore" is not done yet.
    journal.append(
        SESSION,
        "dispatch",
        {"session_id": child_build},
        idempotency_key="dispatch:build",
        step="build",
    )

    # Pure dispatch-only steps do not inject linked_sessions into normal status writes.
    plain_status = journal.append(
        SESSION,
        "status",
        {"status": "started", "text": "Dispatched explore"},
        idempotency_key="s-explore",
        step="explore",
    ).entry
    assert "linked_sessions" not in plain_status.content

    # Manual linked_sessions carries forward across status writes and merges newer dispatches.
    relinked = journal.append(
        SESSION,
        "status",
        {"status": "needs_input", "text": "Confirm target", "linked_sessions": [manual_1]},
        idempotency_key="s-explore-relink",
        step="explore",
    ).entry
    assert relinked.content["linked_sessions"] == [manual_1]

    # Idempotent recheck_of replay ignores carried-forward fields when checking equivalence.
    recheck = journal.append(
        SESSION,
        "status",
        {"status": "started", "recheck_of": relinked.id},
        idempotency_key="recheck-1",
        step="explore",
    ).entry
    assert recheck.content["linked_sessions"] == [manual_1]
    replay = journal.append(
        SESSION,
        "status",
        {"status": "started", "recheck_of": relinked.id},
        idempotency_key="recheck-other-tool-id",
        step="explore",
    )
    assert replay.created is False
    assert replay.entry == recheck

    # A newer dispatch after manual relink appends on top during subsequent status carry-forward.
    journal.append(
        SESSION,
        "dispatch",
        {"session_id": extra_2},
        idempotency_key="dispatch:extra2",
        step="explore",
    )
    follow_up = journal.append(
        SESSION,
        "status",
        {"status": "queued", "text": "Waiting on worker"},
        idempotency_key="s-explore-follow",
        step="explore",
    ).entry
    assert follow_up.content["linked_sessions"] == [manual_1, extra_2]

    # Explicit empty linked_sessions clears carried links across later statuses.
    cleared = journal.append(
        SESSION,
        "status",
        {"status": "started", "text": "Reassigned", "linked_sessions": []},
        idempotency_key="s-explore-clear",
        step="explore",
    ).entry
    assert cleared.content["linked_sessions"] == []
    after_clear = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Done directly"},
        idempotency_key="s-explore-done",
        step="explore",
    ).entry
    assert after_clear.content["linked_sessions"] == []

    # Forking a session drops dispatch entries and strips linked_sessions from copied statuses.
    fork = conversations.fork_conversation(SESSION)
    assert journal.list_entries(fork.id, kind="dispatch").entries == []
    fork_statuses = journal.list_entries(fork.id, kind="status").entries
    assert fork_statuses
    assert all("linked_sessions" not in entry.content for entry in fork_statuses)
    assert any(entry.content.get("text") == "Confirm target" for entry in fork_statuses)


def test_replacing_plan_reports_dropped_unfinished_steps_and_ignores_done(
    journal: SessionJournalStore,
) -> None:
    initial = {
        "name": "Full plan",
        "steps": [
            {"id": "done-step", "name": "Done step"},
            {"id": "todo-step", "name": "Todo step"},
            {"id": "started-step", "name": "Started step"},
            {"id": "queued-step", "name": "Queued step"},
            {"id": "wait-step", "name": "Wait step"},
            {"id": "failed-step", "name": "Failed step"},
        ],
    }
    first = journal.append(SESSION, "plan", initial, idempotency_key="p1")
    assert first.dropped_unfinished_steps == ()

    for step_id, status_body in (
        ("done-step", {"status": "done", "text": "Finished"}),
        ("started-step", {"status": "started"}),
        ("queued-step", {"status": "queued", "text": "Waiting for slot"}),
        ("wait-step", {"status": "needs_input", "text": "Approve?"}),
        ("failed-step", {"status": "failed", "text": "Timed out"}),
    ):
        journal.append(
            SESSION,
            "status",
            status_body,
            idempotency_key=f"st-{step_id}",
            step=step_id,
        )

    expanded = {
        "name": "Full plan",
        "steps": [*initial["steps"], {"id": "extra-step", "name": "Extra step"}],
    }
    assert (
        journal.append(SESSION, "plan", expanded, idempotency_key="p2").dropped_unfinished_steps
        == ()
    )

    trimmed = {
        "name": "Trimmed plan",
        "steps": [
            {"id": "done-step", "name": "Done step"},
            {"id": "extra-step", "name": "Extra step"},
        ],
    }
    replaced = journal.append(SESSION, "plan", trimmed, idempotency_key="p3")
    assert replaced.dropped_unfinished_steps == (
        DroppedPlanStep(id="todo-step", name="Todo step", status="not_started"),
        DroppedPlanStep(id="started-step", name="Started step", status="started"),
        DroppedPlanStep(id="queued-step", name="Queued step", status="queued"),
        DroppedPlanStep(id="wait-step", name="Wait step", status="needs_input"),
        DroppedPlanStep(id="failed-step", name="Failed step", status="failed"),
    )

    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Extra finished"},
        idempotency_key="st-extra",
        step="extra-step",
    )
    only_extra = journal.append(
        SESSION,
        "plan",
        {"name": "Final step", "steps": [{"id": "extra-step", "name": "Extra step"}]},
        idempotency_key="p4",
    )
    assert only_extra.dropped_unfinished_steps == ()
    assert (
        journal.append(
            SESSION, "plan", {"clear": True}, idempotency_key="p5"
        ).dropped_unfinished_steps
        == ()
    )


def test_dropped_unfinished_steps_survive_idempotent_retry_and_run_boundaries(
    journal: SessionJournalStore,
    conversations: SqlAlchemyConversationStore,
) -> None:
    journal.append(
        SESSION,
        "plan",
        {
            "name": "Lead round",
            "steps": [
                {"id": "done-item", "name": "Done item"},
                {"id": "active-item", "name": "Active item"},
                {"id": "pending-item", "name": "Pending item"},
            ],
        },
        idempotency_key="lead-p1",
    )
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Merged"},
        idempotency_key="lead-s1",
        step="done-item",
    )
    journal.append(
        SESSION,
        "status",
        {"status": "started"},
        idempotency_key="lead-s2",
        step="active-item",
    )
    overwrite = journal.append(
        SESSION,
        "plan",
        {"name": "Report", "steps": [{"id": "report", "name": "Post report"}]},
        idempotency_key="auto-overwrite",
        scheduled_task_run_id=RUN,
    )
    expected = (
        DroppedPlanStep(id="active-item", name="Active item", status="started"),
        DroppedPlanStep(id="pending-item", name="Pending item", status="not_started"),
    )
    assert overwrite.dropped_unfinished_steps == expected

    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Posted"},
        idempotency_key="auto-done",
        step="report",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        SESSION,
        "plan",
        {
            "name": "Lead round restored",
            "steps": [
                {"id": "done-item", "name": "Done item"},
                {"id": "active-item", "name": "Active item"},
                {"id": "pending-item", "name": "Pending item"},
                {"id": "report", "name": "Post report"},
            ],
        },
        idempotency_key="lead-restore",
    )
    replay = journal.append(
        SESSION,
        "plan",
        {"name": "Report", "steps": [{"id": "report", "name": "Post report"}]},
        idempotency_key="auto-overwrite",
        scheduled_task_run_id=RUN,
    )
    assert replay.created is False
    assert replay.dropped_unfinished_steps == expected

    other_run = "9" * 32
    journal.append(
        OTHER,
        "plan",
        _plan("a", "b"),
        idempotency_key="run1-plan",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        OTHER,
        "status",
        {"status": "done", "text": "Finished a"},
        idempotency_key="run1-a-done",
        step="a",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        OTHER,
        "status",
        {"status": "started"},
        idempotency_key="run1-b-started",
        step="b",
        scheduled_task_run_id=RUN,
    )
    run2_replace = journal.append(
        OTHER,
        "plan",
        _plan("c"),
        idempotency_key="run2-plan",
        scheduled_task_run_id=other_run,
    )
    assert run2_replace.dropped_unfinished_steps == (
        DroppedPlanStep(id="b", name="B", status="started"),
    )
    run2_replay = journal.append(
        OTHER,
        "plan",
        _plan("c"),
        idempotency_key="run2-plan",
        scheduled_task_run_id=other_run,
    )
    assert run2_replay.created is False
    assert run2_replay.dropped_unfinished_steps == (
        DroppedPlanStep(id="b", name="B", status="started"),
    )

    run2_clear_key_retry = journal.append(
        OTHER,
        "plan",
        {"clear": True},
        idempotency_key="run2-plan",
        scheduled_task_run_id=other_run,
    )
    assert run2_clear_key_retry.created is False
    assert run2_clear_key_retry.dropped_unfinished_steps == (
        DroppedPlanStep(id="b", name="B", status="started"),
    )

    forked = conversations.fork_conversation(OTHER)
    forked_replay = journal.append(
        forked.id,
        "plan",
        _plan("c"),
        idempotency_key="run2-plan",
    )
    assert forked_replay.created is False
    assert forked_replay.dropped_unfinished_steps == (
        DroppedPlanStep(id="b", name="B", status="started"),
    )

    journal.append(OTHER, "plan", {"clear": True}, idempotency_key="other-clear")
    assert (
        journal.append(
            OTHER, "plan", _plan("a"), idempotency_key="other-clear"
        ).dropped_unfinished_steps
        == ()
    )
    journal.append(OTHER, "plan", _plan("a", "b"), idempotency_key="after-clear-p1")
    after_clear_replace = journal.append(
        OTHER, "plan", _plan("c"), idempotency_key="after-clear-p2"
    )
    assert after_clear_replace.dropped_unfinished_steps == (
        DroppedPlanStep(id="a", name="A", status="not_started"),
        DroppedPlanStep(id="b", name="B", status="not_started"),
    )


def test_current_run_waits_snapshot_and_active_plan_discovery(
    journal: SessionJournalStore, conversations: SqlAlchemyConversationStore
) -> None:
    empty = conversations.create_conversation(title="no-journal")
    cleared = conversations.create_conversation(title="cleared")
    active = conversations.create_conversation(title="active")
    peer_id = "e" * 32
    receiver_id = "f" * 32

    run_1 = "1" * 32
    journal.append(
        active.id,
        "plan",
        _plan("a", "b"),
        idempotency_key="act-plan",
        scheduled_task_run_id=run_1,
    )
    journal.append(
        active.id,
        "dispatch",
        {
            "wait_kind": "timer",
            "timer_id": "t_old",
            "fire_at": 10,
            "repeat": False,
            "durable": False,
        },
        idempotency_key="old-timer",
        step="a",
        scheduled_task_run_id=run_1,
    )
    # New scheduled run boundary isolates older waits from the current run projection.
    journal.append(
        active.id,
        "plan",
        _plan("a", "b"),
        idempotency_key="act-plan-run2",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        active.id,
        "dispatch",
        {"wait_kind": "peer_message", "peer_id": peer_id, "receiver_session_id": receiver_id},
        idempotency_key="peer-wait",
        step="a",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        active.id,
        "dispatch",
        {
            "wait_kind": "timer",
            "timer_id": "t_cur",
            "fire_at": 500,
            "repeat": False,
            "durable": False,
        },
        idempotency_key="cur-timer",
        step="b",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        active.id,
        "dispatch_result",
        {"wait_kind": "timer", "timer_id": "t_cur", "outcome": "fired"},
        idempotency_key="cur-timer-fired",
        step="b",
        scheduled_task_run_id=RUN,
    )
    with pytest.raises(InvalidJournalEntryError, match="dispatch_result requires a step"):
        journal.append(
            active.id,
            "dispatch_result",
            {"wait_kind": "timer", "timer_id": "t_bad", "outcome": "fired"},
            idempotency_key="bad-no-step",
        )
    # Strict idempotency rejects mismatched dispatch / dispatch_result payloads or steps.
    with pytest.raises(InvalidJournalEntryError, match="different dispatch entry"):
        journal.append(
            active.id,
            "dispatch",
            {"wait_kind": "peer_message", "peer_id": peer_id, "receiver_session_id": "a" * 32},
            idempotency_key="peer-wait",
            step="a",
            scheduled_task_run_id=RUN,
        )
    with pytest.raises(InvalidJournalEntryError, match="different dispatch entry"):
        journal.append(
            active.id,
            "dispatch",
            {"wait_kind": "peer_message", "peer_id": peer_id, "receiver_session_id": receiver_id},
            idempotency_key="peer-wait",
            step="b",
            scheduled_task_run_id=RUN,
        )
    with pytest.raises(InvalidJournalEntryError, match="different dispatch_result entry"):
        journal.append(
            active.id,
            "dispatch_result",
            {"wait_kind": "timer", "timer_id": "t_cur", "outcome": "cancelled"},
            idempotency_key="cur-timer-fired",
            step="b",
            scheduled_task_run_id=RUN,
        )
    # _dispatches_after ignores non-session wait dispatches when carrying manual links.
    journal.append(
        active.id,
        "status",
        {"status": "started", "linked_sessions": [receiver_id]},
        idempotency_key="manual-a",
        step="a",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        active.id,
        "dispatch",
        {"wait_kind": "user_card", "elicitation_id": "elicit_1", "qid": "q111111"},
        idempotency_key="card-a",
        step="a",
        scheduled_task_run_id=RUN,
    )
    carried = journal.append(
        active.id,
        "status",
        {"status": "queued", "text": "waiting"},
        idempotency_key="manual-a-2",
        step="a",
        scheduled_task_run_id=RUN,
    )
    assert carried.entry.content["linked_sessions"] == [receiver_id]

    journal.append(cleared.id, "plan", _plan("x"), idempotency_key="clr-plan")
    journal.append(cleared.id, "plan", {"clear": True}, idempotency_key="clr-clear")

    heads = journal.list_journal_head_conversation_ids()
    assert active.id in heads
    assert cleared.id in heads
    assert empty.id not in heads
    assert journal.list_active_plan_conversation_ids(
        candidate_ids=[active.id, cleared.id, empty.id, "not-a-uuid"]
    ) == [active.id]

    assert journal.current_run_plan_snapshot(cleared.id) is None
    snap = journal.current_run_plan_snapshot(active.id)
    assert snap is not None
    assert snap.plan.scheduled_task_run_id == RUN
    assert snap.latest_statuses["a"].content["status"] == "queued"
    assert [e.id for e in snap.wait_entries] == [
        e.id for e in journal.current_run_wait_entries(active.id)
    ]
    assert all(e.content.get("timer_id") != "t_old" for e in snap.wait_entries)
    assert any(
        e.kind == "dispatch_result" and e.content.get("timer_id") == "t_cur"
        for e in snap.wait_entries
    )
