import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from starlette.datastructures import Headers

from omnigent.server.host_registry import HostRegistry
from omnigent.server.quota_resume import (
    ACTIVE_LABEL,
    LABEL,
    Limit,
    QuotaCut,
    QuotaResumes,
    cancel_wait,
    classify_limit,
)
from omnigent.server.schemas import ErrorDetail
from omnigent.server.startup_inputs import ManagedStartupInputs, StartupInputContext
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def test_route_reset_must_name_the_blocked_route_and_window() -> None:
    now = 1_800_000_000
    refusal = {
        "engine": "codex",
        "pool": "work",
        "reason": "quota_exhausted",
        "quota_windows": ["5h"],
        "clears_at": now + 1800,
    }
    message = json.dumps({"error": {"refusal": refusal}})
    assert classify_limit("codex-native", "codex_turn_error", message, "codex:work", now) == Limit(
        now + 1800
    )
    assert classify_limit("codex-native", "codex_turn_error", message, "personal", now) == Limit(
        None
    )
    assert classify_limit("pi-native", "executor_error", message, "work", now) == Limit(None)
    del refusal["quota_windows"]
    assert classify_limit(
        "codex-native",
        "codex_turn_error",
        json.dumps({"error": {"refusal": refusal}}),
        "work",
        now,
    ) == Limit(None)


@pytest.mark.parametrize(
    ("has_mother", "report", "hours", "reset", "expected"),
    [
        (False, True, 12, 5, "waiting"),
        (False, True, 5, 5, "waiting"),
        (False, True, 4, 5, "attention"),
        (True, True, 12, 5, "parent"),
        (True, False, 12, 5, "waiting"),
        (True, False, 12, 13, "parent"),
        (True, False, 12, None, "parent"),
        (False, False, 12, None, "attention"),
    ],
)
async def test_assign_stop(
    db_uri: str, has_mother: bool, report: bool, hours: int, reset: int | None, expected: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(title="Parent") if has_mother else None
    conv = store.create_conversation(
        title="Work",
        agent_id="a" * 32,
        host_id="b" * 32,
        workspace="/opt/work/project",
        parent_conversation_id=parent.id if parent else None,
    )
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "quotaReportToMother": report,
            "quotaMaxWaitHours": hours,
        },
    )
    manager = QuotaResumes(store)
    app = SimpleNamespace(state=SimpleNamespace(user_preferences_store=prefs))
    text = (
        "HTTP 429 Too Many Requests"
        if reset is None
        else f"Individual quota reached. Resets in {reset}h"
    )
    try:
        cut = await manager.record(
            app,
            conv,
            harness="antigravity-native",
            proof=text,
            turn_id="turn-1",
            error=ErrorDetail(code="rate_limit_exceeded", message=text),
            observed_at=time.time(),
        )
        assert cut is not None and cut.phase == expected
        assert QuotaCut.read(store.get_conversation(conv.id).labels[LABEL]) == cut
    finally:
        await manager.shutdown()


async def test_saved_input_is_claimed_once_and_can_be_cancelled(db_uri: str, monkeypatch) -> None:
    from omnigent.server import quota_resume

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="Work", agent_id="a" * 32, host_id="b" * 32, workspace="/opt/work/project"
    )
    store.set_session_live_status(conv.id, "failed")
    manager = QuotaResumes(store)
    host_inputs = ManagedStartupInputs(store, HostRegistry())
    app = SimpleNamespace(state=SimpleNamespace(session_inputs=host_inputs))
    instant = int(time.time())
    cut = await manager.record(
        app,
        store.get_conversation(conv.id),
        harness="antigravity-native",
        proof="Individual quota reached. Resets in 30s",
        turn_id="turn-1",
        error=ErrorDetail(code="native_turn_error", message="Quota reached"),
        observed_at=instant,
    )
    assert cut is not None and cut.phase == "waiting"
    await manager.shutdown()
    assert not await manager.deliver_due(app, conv.id, cut)
    assert not store.list_pending_inputs(conv.id)
    other_replica = QuotaResumes(store)
    await other_replica.recover_waits(app)
    assert len(other_replica.timers) == 1
    await other_replica.shutdown()
    monkeypatch.setattr(quota_resume.time, "time", lambda: instant + 30)
    await asyncio.gather(
        manager.deliver_due(app, conv.id, cut), other_replica.deliver_due(app, conv.id, cut)
    )
    [saved] = store.list_pending_inputs(conv.id)
    assert saved.id == cut.id and "last confirmed step" in saved.data.content[0]["text"]
    context = StartupInputContext(app, Headers(), None, saved.id, quota_resume=True)
    competing = replace(context)
    assert sorted(
        await asyncio.gather(context.claim(store, conv.id), competing.claim(store, conv.id))
    ) == [False, True]
    assert QuotaCut.read(store.get_conversation(conv.id).labels[LABEL]).phase == "claimed"
    assert ACTIVE_LABEL not in store.get_conversation(conv.id).labels
    assert not await manager.deliver_due(app, conv.id, cut)
    assert await cancel_wait(store, store.get_conversation(conv.id), expected_id=cut.id) is None


@pytest.mark.parametrize("reserve_first", [False, True])
async def test_cancelling_wait_fences_saved_input(
    db_uri: str, monkeypatch, reserve_first: bool
) -> None:
    from omnigent.server import quota_resume

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="Work", agent_id="a" * 32, host_id="b" * 32, workspace="/opt/work/project"
    )
    store.set_session_live_status(conv.id, "failed")
    manager = QuotaResumes(store)
    app = SimpleNamespace(
        state=SimpleNamespace(session_inputs=ManagedStartupInputs(store, HostRegistry()))
    )
    instant = int(time.time())
    cut = await manager.record(
        app,
        store.get_conversation(conv.id),
        harness="antigravity-native",
        proof="Individual quota reached. Resets in 30s",
        turn_id="turn-1",
        error=ErrorDetail(code="native_turn_error", message="Quota reached"),
        observed_at=instant,
    )
    assert cut is not None
    await manager.shutdown()
    monkeypatch.setattr(quota_resume.time, "time", lambda: instant + 30)
    assert await manager.deliver_due(app, conv.id, cut)
    if reserve_first:
        live = store.get_conversation(conv.id)
        assert await quota_resume.reserve_input(app, store, live, cut.id, None)
        await quota_resume.cancel_for_input(store, conv.id)
    else:
        assert await cancel_wait(store, store.get_conversation(conv.id), expected_id=cut.id)
    assert not await StartupInputContext(app, Headers(), None, cut.id, quota_resume=True).claim(
        store, conv.id
    )
    assert not store.list_pending_inputs(conv.id)


@pytest.mark.parametrize("key", [LABEL, ACTIVE_LABEL])
def test_quota_wait_labels_are_server_owned(key: str) -> None:
    from omnigent.errors import OmnigentError
    from omnigent.server.routes._sessions.helpers import _reject_server_reserved_label_seed

    with pytest.raises(OmnigentError, match="server-internal"):
        _reject_server_reserved_label_seed({key: "example"})
