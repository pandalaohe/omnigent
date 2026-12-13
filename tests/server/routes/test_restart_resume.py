"""Durable restart-resume markers and the disconnect decision that writes them."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.server import restart_resume
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import orchestration
from omnigent.session_recovery import SessionRecovery
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_RUNNER = "runner-restart"
_OTHER_RUNNER = "runner-other"


@pytest.fixture
def store(db_uri: str) -> Iterator[SqlAlchemyConversationStore]:
    sessions._intentional_stop_sessions.clear()
    sessions._session_status_cache.clear()
    yield SqlAlchemyConversationStore(db_uri)
    sessions._intentional_stop_sessions.clear()
    sessions._session_status_cache.clear()


def _session(store: SqlAlchemyConversationStore, status: str, **kwargs: object) -> Conversation:
    conv = store.create_conversation(**kwargs)  # type: ignore[arg-type]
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


def test_mark_products_a_pending_resume_for_the_interrupted_runner(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")

    marked = restart_resume.mark_restart_resume(store, conv)

    assert marked is not None and marked.runner_id == _RUNNER
    pending = restart_resume.restart_resume_pending(_reload(store, conv))
    assert pending is not None
    assert pending.runner_id == _RUNNER
    assert pending.attempts == 0


def test_mark_is_idempotent_within_one_episode(store: SqlAlchemyConversationStore) -> None:
    conv = _session(store, "running")
    first = restart_resume.mark_restart_resume(store, conv)
    assert first is not None
    second = restart_resume.mark_restart_resume(store, _reload(store, conv))
    assert second == first


def test_pending_requires_the_same_runner(store: SqlAlchemyConversationStore) -> None:
    conv = _session(store, "running")
    assert restart_resume.mark_restart_resume(store, conv) is not None

    assert restart_resume.restart_resume_pending(_reload(store, conv), now=now_epoch())
    store.replace_runner_id(conv.id, _OTHER_RUNNER, expected_runner_id=_RUNNER)
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None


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
        runner_id=_RUNNER,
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
        SessionRecovery(host_id="host-1", runner_id=_RUNNER, interrupted_at=now_epoch()),
    )

    assert restart_resume.mark_restart_resume(store, conv) is None
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None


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
    assert restart_resume.mark_restart_resume(store, conv) is not None
    restart_resume.clear_restart_resume(store, conv.id)
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None


async def test_failure_keeps_the_marker_until_the_budget_runs_out(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    resume = restart_resume.mark_restart_resume(store, conv)
    assert resume is not None
    for _ in range(restart_resume.MAX_RESTART_RESUME_ATTEMPTS):
        restart_resume.note_restart_resume_failure(store, conv.id, resume)
        updated = restart_resume.restart_resume_pending(_reload(store, conv))
        if updated is None:
            break
        resume = updated
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None


def test_a_stale_failure_or_clear_cannot_clobber_a_newer_episode(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    first = restart_resume.mark_restart_resume(store, conv)
    assert first is not None

    # The session moved to a replacement runner and was interrupted again.
    store.replace_runner_id(conv.id, _OTHER_RUNNER, expected_runner_id=_RUNNER)
    second = restart_resume.mark_restart_resume(
        store, _reload(store, conv), interrupted_at=first.interrupted_at + 60
    )
    assert second is not None and second.runner_id == _OTHER_RUNNER

    restart_resume.note_restart_resume_failure(store, conv.id, first)
    restart_resume.clear_restart_resume(store, conv.id, expected=first)

    stored = restart_resume.RestartResume.parse(
        (_reload(store, conv).labels or {}).get(restart_resume.RESTART_RESUME_LABEL)
    )
    assert stored == second


def test_clear_without_an_expectation_consumes_whatever_is_stored(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = _session(store, "running")
    assert restart_resume.mark_restart_resume(store, conv) is not None
    restart_resume.clear_restart_resume(store, conv.id)
    assert restart_resume.restart_resume_pending(_reload(store, conv)) is None
