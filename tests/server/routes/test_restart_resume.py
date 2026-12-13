"""Durable restart-resume markers and the disconnect decision that writes them."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.server import restart_resume
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.common import _RelayStatusSnapshot
from omnigent.server.routes._sessions.helpers import _reject_server_reserved_label_seed
from omnigent.session_recovery import SessionRecovery
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_RUNNER = "runner-restart"
_OTHER_RUNNER = "runner-other"
_HOST = "a" * 32
_OTHER_HOST = "b" * 32


@pytest.fixture
def store(db_uri: str) -> Iterator[SqlAlchemyConversationStore]:
    sessions._intentional_stop_sessions.clear()
    sessions._session_status_cache.clear()
    yield SqlAlchemyConversationStore(db_uri)
    sessions._intentional_stop_sessions.clear()
    sessions._session_status_cache.clear()


def _session(store: SqlAlchemyConversationStore, status: str, **kwargs: object) -> Conversation:
    conv = store.create_conversation(  # type: ignore[arg-type]
        host_id=_HOST, workspace="/tmp/ws", **kwargs
    )
    store.set_runner_id(conv.id, _RUNNER)
    store.set_session_live_status(conv.id, status)
    sessions._session_status_cache[conv.id] = status
    fresh = store.get_conversation(conv.id)
    assert fresh is not None
    return fresh


def _reload(store: SqlAlchemyConversationStore, conv: Conversation) -> Conversation:
    fresh = store.get_conversation(conv.id)
    assert fresh is not None
    return fresh


def _stored(
    store: SqlAlchemyConversationStore, conv: Conversation
) -> restart_resume.RestartResume:
    stored = restart_resume.RestartResume.parse(
        (_reload(store, conv).labels or {}).get(restart_resume.RESTART_RESUME_LABEL)
    )
    assert stored is not None
    return stored


def test_mark_products_a_pending_resume_for_the_interrupted_host(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")

    marked = restart_resume.mark_restart_resume(store, conv)

    assert marked is not None and marked.host_id == _HOST
    pending = restart_resume.restart_resume_pending(_reload(store, conv))
    assert pending is not None
    assert pending.interrupted_at == marked.interrupted_at
    assert pending.attempts == 0


def test_mark_is_idempotent_within_one_episode(store: SqlAlchemyConversationStore) -> None:
    conv = _session(store, "running")
    first = restart_resume.mark_restart_resume(store, conv)
    assert first is not None
    second = restart_resume.mark_restart_resume(store, _reload(store, conv))
    assert second == first


def test_a_restart_replaces_the_runner_but_keeps_the_episode(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    assert restart_resume.mark_restart_resume(store, conv) is not None

    # A host restart launches replacement runners; the session rebinds.
    store.replace_runner_id(conv.id, _OTHER_RUNNER, expected_runner_id=_RUNNER)
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is not None

    assert restart_resume.restart_resume_pending(_reload(store, conv), host_id=_OTHER_HOST) is None


def test_pending_expires_and_never_exhausts_the_budget(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    resume = restart_resume.mark_restart_resume(store, conv)
    assert resume is not None
    fresh = _reload(store, conv)

    assert (
        restart_resume.restart_resume_pending(
            fresh, now=resume.interrupted_at + restart_resume.MAX_RESTART_RESUME_AGE_S + 1
        )
        is None
    )

    exhausted = restart_resume.RestartResume(
        host_id=_HOST,
        interrupted_at=resume.interrupted_at,
        attempts=restart_resume.MAX_RESTART_RESUME_ATTEMPTS,
    )
    store.set_labels(conv.id, {restart_resume.RESTART_RESUME_LABEL: exhausted.dump()})
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None


def test_pending_skips_a_closed_or_archived_session(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    assert restart_resume.mark_restart_resume(store, conv) is not None
    store.set_labels(conv.id, {"omnigent.closed": "true"})
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None

    store.set_labels(conv.id, {"omnigent.closed": ""})
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is not None


def test_a_root_the_host_recovery_ledger_owns_is_left_alone(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    store.replace_session_recovery(
        conv.id,
        None,
        SessionRecovery(host_id=_HOST, runner_id=_RUNNER, interrupted_at=now_epoch()),
    )

    assert restart_resume.mark_restart_resume(store, conv) is None
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None

    # A settled ledger episode no longer owns the session.
    from dataclasses import replace

    current = store.get_session_recovery(conv.id)
    assert current is not None
    store.replace_session_recovery(conv.id, current, replace(current, phase="stopped"))
    assert restart_resume.mark_restart_resume(store, _reload(store, conv)) is not None


def test_a_session_without_a_host_gets_no_marker(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    # A child inherits its host, so the caller resolves it before marking.
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=conv.id)
    store.set_runner_id(child.id, _RUNNER)
    store.set_session_live_status(child.id, "running")
    assert restart_resume.mark_restart_resume(store, _reload(store, child)) is None


async def test_disconnect_records_only_a_mid_turn_session(
    store: SqlAlchemyConversationStore,
) -> None:
    live = _session(store, "running")
    idle = _session(store, "idle")

    assert await orchestration._runner_disconnect_requires_failure(
        live.id,
        store,
        origin="runner_offline_sweep",
        snapshot=live,
    )
    assert not await orchestration._runner_disconnect_requires_failure(
        idle.id,
        store,
        origin="runner_offline_sweep",
        snapshot=idle,
    )

    assert restart_resume.restart_resume_pending(_reload(store, live)) is not None
    assert restart_resume.restart_resume_pending(_reload(store, idle)) is None


async def test_clear_consumes_the_marker(store: SqlAlchemyConversationStore) -> None:
    conv = _session(store, "running")
    resume = restart_resume.mark_restart_resume(store, conv)
    assert resume is not None
    restart_resume.clear_restart_resume(store, conv.id, expected=resume)
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None


def test_failure_keeps_the_marker_until_the_budget_runs_out(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    resume = restart_resume.mark_restart_resume(store, conv)
    assert resume is not None
    for attempt in range(1, restart_resume.MAX_RESTART_RESUME_ATTEMPTS):
        restart_resume.note_restart_resume_failure(store, conv.id, resume)
        resume = restart_resume.restart_resume_pending(_reload(store, conv))
        assert resume is not None, "a retryable failure must keep the marker"
        assert resume.attempts == attempt
    restart_resume.note_restart_resume_failure(store, conv.id, resume)
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None


def test_a_stale_failure_or_clear_cannot_clobber_a_newer_episode(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    first = restart_resume.mark_restart_resume(store, conv)
    assert first is not None

    # A replacement interruption owns the marker now.
    second = restart_resume.RestartResume(
        host_id=_HOST, interrupted_at=first.interrupted_at + 60, runner_id=_OTHER_RUNNER
    )
    store.set_labels(conv.id, {restart_resume.RESTART_RESUME_LABEL: second.dump()})

    restart_resume.note_restart_resume_failure(store, conv.id, first)
    restart_resume.clear_restart_resume(store, conv.id, expected=first)

    assert _stored(store, conv) == second


def test_clear_without_an_expectation_consumes_whatever_is_stored(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    assert restart_resume.mark_restart_resume(store, conv) is not None
    restart_resume.clear_restart_resume(store, conv.id)
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None


async def test_a_warm_relay_snapshot_still_records_the_interruption(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    snapshot = _RelayStatusSnapshot(
        live_status="running",
        kind="default",
        parent_conversation_id=None,
        runner_id=_RUNNER,
        host_id=_HOST,
        updated_at=now_epoch(),
    )

    assert await orchestration._runner_disconnect_requires_failure(
        conv.id,
        store,
        origin="runner_disconnected_mid_turn",
        snapshot=snapshot,
    )
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is not None


def test_a_client_cannot_write_the_restart_resume_marker() -> None:
    from omnigent.errors import OmnigentError

    with pytest.raises(OmnigentError):
        _reject_server_reserved_label_seed({restart_resume.RESTART_RESUME_LABEL: "{}"})


def test_the_marker_never_reaches_a_client_snapshot() -> None:
    labels = orchestration._labels_for_viewer(
        {restart_resume.RESTART_RESUME_LABEL: "{}", "omni_project": "x"}, None
    )
    assert restart_resume.RESTART_RESUME_LABEL not in labels
    assert labels["omni_project"] == "x"


async def test_a_session_that_moved_hosts_is_not_marked(
    store: SqlAlchemyConversationStore,
) -> None:
    moved = store.create_conversation(  # a row now on another host
        host_id=_OTHER_HOST, workspace="/tmp/ws"
    )
    store.set_runner_id(moved.id, _OTHER_RUNNER)
    store.set_session_live_status(moved.id, "running")
    sessions._session_status_cache[moved.id] = "running"
    snapshot = _RelayStatusSnapshot(
        live_status="running",
        kind="default",
        parent_conversation_id=None,
        runner_id=_RUNNER,
        host_id=_HOST,
        updated_at=now_epoch(),
    )

    await orchestration._runner_disconnect_requires_failure(
        moved.id,
        store,
        origin="runner_disconnected_mid_turn",
        snapshot=snapshot,
    )
    assert restart_resume.restart_resume_pending(_reload(store, moved)) is None
