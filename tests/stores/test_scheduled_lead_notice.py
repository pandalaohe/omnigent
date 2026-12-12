"""Check that every terminal path durably enqueues a scheduled child's notice."""

from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.scheduled.lead_notice import queue_lead_notice
from omnigent.server.scheduled.run_reconciler import (
    STALE_RUN_MAX_AGE_SECONDS,
    force_fail_stale_runs,
)
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_PLACEMENT_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


@pytest.mark.usefixtures("frozen_recurrence_clock")
@pytest.mark.parametrize(
    "finish", ["legacy-launch", "claimed-launch", "recovery", "turn", "stale", "archived", "split"]
)
async def test_run_completion_writes_one_peer_for_its_lead(db_uri, finish, monkeypatch, tmp_path):
    conversation_uri = f"sqlite:///{tmp_path / 'conversations.db'}" if finish == "split" else None
    conversations = SqlAlchemyConversationStore(db_uri, conversation_uri)
    schedule = SqlAlchemyScheduledTaskStore(db_uri, conversation_uri)
    peers = SqlAlchemyPeerMessageStore(db_uri)
    if finish == "split" and peers._engine.dialect.name == "sqlite":
        # SQLite serializes writes at transaction start. Force the table
        # lookup locally while the other backends exercise the real row lock.
        monkeypatch.setattr(
            peers, "_engine", SimpleNamespace(dialect=SimpleNamespace(name="row-lock"))
        )
    schedule.run_completion_hook = partial(
        queue_lead_notice,
        conversations=conversations,
        permissions=None,
        preferences=None,
        peers=peers,
    )
    task = schedule.create(
        scheduled_task_id=uuid4().hex,
        name="Release notes",
        prompt="Summarize changes.",
        rrule="FREQ=HOURLY",
        user_id=None,
        agent_id=uuid4().hex,
        timezone="UTC",
    )

    if finish in ("claimed-launch", "recovery"):
        pending = schedule.request_manual_run(
            task, now=100, trigger_key=f"manual:{uuid4().hex}", host_id=None
        )
        assert pending is not None
        claimed = schedule.claim_pending_run(pending, now=100, lease_seconds=120)
        assert claimed is not None
        run_id = claimed[1].id
    else:
        run_id = uuid4().hex
    lead = conversations.create_conversation()
    child = conversations.create_conversation(
        parent_conversation_id=lead.id,
        kind="sub_agent",
        labels={
            SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: run_id,
            SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id,
            SCHEDULED_TASK_PLACEMENT_LABEL_KEY: "under_lead",
        },
    )
    if finish == "archived":
        conversations.update_conversation(lead.id, archived=True)

    if finish == "legacy-launch":
        run = schedule.create_run(
            run_id,
            task.id,
            "failed",
            100,
            conversation_id=child.id,
            finished_at=110,
            error_code="launch_failed",
        )
    elif finish in ("claimed-launch", "recovery"):
        expired = finish == "recovery"
        attached = schedule.transition_starting_run(
            claimed[1], now=lambda: 110, status="starting", conversation_id=child.id
        )
        assert attached is not None
        run = schedule.transition_starting_run(
            attached,
            now=lambda: 221 if expired else 120,
            status="failed",
            expired=expired,
            error_code="startup_expired" if expired else "launch_failed",
        )
        assert run is not None
    else:
        running = schedule.create_run(run_id, task.id, "running", 100, conversation_id=child.id)
        assert not peers.list_for_session(lead.id)
        if finish == "stale":
            [run] = force_fail_stale_runs(schedule, [running], now=100 + STALE_RUN_MAX_AGE_SECONDS)
        else:
            if finish == "turn":
                with monkeypatch.context() as failure:

                    def fail_enqueue(*_):
                        raise RuntimeError("injected peer write failure")

                    failure.setattr(peers, "enqueue_in_transaction", fail_enqueue)
                    with pytest.raises(RuntimeError, match="injected peer write failure"):
                        schedule.update_run(run_id, status="succeeded", finished_at=120)
                assert schedule.get_run(run_id).status == "running"
                assert not peers.list_for_session(lead.id)
            run = schedule.update_run(run_id, status="succeeded", finished_at=120)
            assert run is not None

    assert schedule.update_run(run_id, status="failed", finished_at=121) is None
    if finish == "archived":
        assert not peers.list_for_session(lead.id)
        return
    [notice] = peers.list_for_session(lead.id)
    assert notice.sender_session_id == child.id and notice.receiver_session_id == lead.id
    assert notice.state == "pending" and notice.not_before == notice.created_at + 60
    assert f'Automation "Release notes" {run.status}' in notice.text
    if run.error_code:
        assert run.error_code in notice.text
    if finish == "turn":
        deliver = AsyncMock(return_value=("delivered", None))
        sweeper = PeerSweeper(
            peer_store=peers,
            conversation_store=conversations,
            permission_store=None,
            true_state=AsyncMock(return_value=("idle", True)),
            deliver=deliver,
            post_event_impl=AsyncMock(),
            clock=lambda: notice.created_at,
        )
        sweeper._app = SimpleNamespace(state=SimpleNamespace())
        await sweeper._tick()
        deliver.assert_not_awaited()
        sweeper._clock = lambda: notice.created_at + 60
        await sweeper._tick()
        deliver.assert_awaited_once()
        assert deliver.await_args.args[2].id == lead.id
        assert peers.get(notice.id).state == "delivered"
