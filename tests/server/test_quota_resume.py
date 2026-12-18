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


def test_classify_limit_distinguishes_busy_cooldown_ag_and_non_resumable_refusals() -> None:
    from datetime import UTC, datetime

    from omnigent.router_refusal import (
        ROUTER_REFUSED_CODE,
        ROUTER_UPSTREAM_BUSY_CODE,
    )

    now = 1_800_000_000
    clears_iso = datetime.fromtimestamp(now + 300, tz=UTC).isoformat().replace("+00:00", "Z")
    busy_payload = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "relay_code": "busy",
                "clears_at": clears_iso,
                "refusal": {
                    "engine": "cx",
                    "pool": "work",
                    "reason": "health",
                    "clears_at": clears_iso,
                    "earliest_candidate": "route-a",
                },
            }
        }
    )
    assert classify_limit(
        "codex-native", ROUTER_UPSTREAM_BUSY_CODE, busy_payload, "codex:work", now
    ) == Limit(now + 300, reason="busy")

    cooldown_payload = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "relay_code": "cooldown",
                "refusal": {
                    "engine": "cx",
                    "pool": "work",
                    "reason": "cooldown",
                    "clears_at": now + 180,
                },
            }
        }
    )
    assert classify_limit(
        "codex-native", ROUTER_UPSTREAM_BUSY_CODE, cooldown_payload, "codex:work", now
    ) == Limit(now + 180, reason="busy")

    for reason in ("auth", "login", "route_missing", "version"):
        refusal = json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "relay_code": reason,
                    "refusal": {
                        "engine": "cx",
                        "pool": "work",
                        "reason": reason,
                        "clears_at": now + 300,
                    },
                }
            }
        )
        assert (
            classify_limit("codex-native", ROUTER_REFUSED_CODE, refusal, "codex:work", now) is None
        )

    for mixed_blockers in (
        [{"candidate": "acc-a", "reason": "auth"}, {"candidate": "acc-b", "reason": "health"}],
        [{"candidate": "acc-a", "reason": "version"}, {"candidate": "acc-b", "reason": "health"}],
    ):
        mixed_refusal = json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "relay_code": "busy",
                    "refusal": {
                        "engine": "cx",
                        "pool": "work",
                        "reason": "mixed",
                        "clears_at": now + 300,
                        "blockers": mixed_blockers,
                    },
                }
            }
        )
        assert (
            classify_limit("codex-native", ROUTER_REFUSED_CODE, mixed_refusal, "codex:work", now)
            is None
        )

    ag_text = "⚠ Third-party quota reached. Please try again later. Resets in 2h15m"
    assert classify_limit("ag-acp", "router_quota_exhausted", ag_text, "ag:acc-alpha", now) == (
        Limit(now + 8100, reason="quota")
    )
    assert classify_limit(
        "antigravity-native", "native_turn_error", ag_text, "ag:acc-alpha", now
    ) == Limit(now + 8100, reason="quota")
    assert classify_limit("codex-native", "codex_turn_error", ag_text, "codex:work", now) is None

    from datetime import UTC, datetime

    future_ts = now + 300
    future_iso = datetime.fromtimestamp(future_ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    msg_only_busy_json = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "message": (
                    f"[codex-relay-refused:busy clears_at={future_iso}] "
                    "cxrouter: cx/work: upstream unhealthy or busy (route-a). "
                    f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
                ),
            }
        }
    )
    assert classify_limit(
        "codex-native", ROUTER_UPSTREAM_BUSY_CODE, msg_only_busy_json, "codex:work", now
    ) == Limit(future_ts, reason="busy")

    msg_only_auth_health_json = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "message": (
                    f"[codex-relay-refused:busy clears_at={future_iso}] "
                    "cxrouter: cx/work: authentication failed, upstream unhealthy or busy. "
                    f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
                ),
            }
        }
    )
    assert (
        classify_limit(
            "codex-native", ROUTER_REFUSED_CODE, msg_only_auth_health_json, "codex:work", now
        )
        is None
    )
    prose_router_line = (
        f"Docs follow:\ncxrouter: cx/work: upstream unhealthy or busy. "
        f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
    )
    assert (
        classify_limit("codex-native", "codex_turn_error", prose_router_line, "codex:work", now)
        is None
    )


async def test_busy_refusal_records_and_resumes_with_busy_wording(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.router_refusal import ROUTER_UPSTREAM_BUSY_CODE
    from omnigent.server import quota_resume

    legacy = QuotaCut("a" * 32, "b" * 24, "waiting", 1_800_000_030, 1_800_000_300, 1, "c" * 24, 1)
    assert len(json.loads(legacy.encode())) == 8
    assert QuotaCut.read(legacy.encode()) == legacy

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="Busy work", agent_id="a" * 32, host_id="b" * 32, workspace="/opt/work/project"
    )
    store.set_labels(
        conv.id,
        {"omnigent.session_choice": json.dumps({"pool": "codex:work"})},
    )
    conv = store.get_conversation(conv.id)
    store.set_session_live_status(conv.id, "failed")
    manager = QuotaResumes(store)
    app = SimpleNamespace(
        state=SimpleNamespace(session_inputs=ManagedStartupInputs(store, HostRegistry()))
    )
    instant = int(time.time())
    busy_proof = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "relay_code": "busy",
                "refusal": {
                    "engine": "cx",
                    "pool": "work",
                    "reason": "health",
                    "clears_at": instant + 45,
                },
            }
        }
    )
    cut = await manager.record(
        app,
        conv,
        harness="codex-native",
        proof=busy_proof,
        turn_id="turn-busy-1",
        error=ErrorDetail(code=ROUTER_UPSTREAM_BUSY_CODE, message="Upstream work busy"),
        observed_at=instant,
    )
    assert cut is not None and cut.phase == "waiting" and cut.reason == "busy"
    assert QuotaCut.read(store.get_conversation(conv.id).labels[LABEL]) == cut
    _code, notice_text = cut.notice()
    assert "upstream route to clear" in notice_text.lower()
    assert "quota" not in notice_text.lower()
    await manager.shutdown()

    monkeypatch.setattr(quota_resume.time, "time", lambda: instant + 45)
    assert await manager.deliver_due(app, conv.id, cut)
    [saved] = store.list_pending_inputs(conv.id)
    assert "upstream retry window open" in saved.data.content[0]["text"]

    auth_proof = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "relay_code": "auth",
                "refusal": {
                    "engine": "cx",
                    "pool": "work",
                    "reason": "auth",
                    "clears_at": instant + 45,
                },
            }
        }
    )
    assert (
        await manager.record(
            app,
            store.get_conversation(conv.id),
            harness="codex-native",
            proof=auth_proof,
            turn_id="turn-auth-1",
            error=ErrorDetail(code="router_refused", message="Pool work: authentication failed."),
            observed_at=instant + 1,
        )
        is None
    )
