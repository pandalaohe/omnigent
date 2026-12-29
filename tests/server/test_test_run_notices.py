"""Test-run notice policy, routing, dedupe and successor delivery."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.test_results import RunResult
from omnigent.server.test_run_notices import (
    TestNoticesSettings,
    TestRunNotices,
    notice_text,
    should_notify,
)
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
OWNER = "alice@example.com"


class _Prefs:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[Any, bool]] = {}
        self.fail = False

    def read_test_notices(self, user_id: str) -> tuple[Any, bool]:
        if self.fail:
            raise RuntimeError("preferences unavailable")
        return self.rows.get(user_id, (None, False))


def _result(**overrides: Any) -> RunResult:
    fields: dict[str, Any] = {
        "run": "run-1",
        "environment_id": "fn",
        "environment_label": "Test server",
        "label": "Related tests",
        "conclusion": "failed",
        "failed_count": 2,
        "failed_first": ["tests/test_a.py::test_one", "tests/test_a.py::test_two"],
        "preexisting_count": 0,
        "preexisting_first": [],
        "total": 40,
        "session": None,
        "task": None,
        "record": None,
        "finished_at": NOW - timedelta(minutes=1),
        "expires_at": NOW + timedelta(hours=1),
    }
    fields.update(overrides)
    return RunResult(**fields)


@pytest.fixture
def env(db_uri: str):
    store = SqlAlchemyConversationStore(db_uri)
    owners: dict[str, str] = {}
    prefs = _Prefs()
    clock = SimpleNamespace(now=NOW.timestamp(), state="idle", online=True, result={}, error=None)
    posts: list[tuple[str, str, str | None]] = []
    owns = {"value": True}
    state_calls: list[tuple[str, dict[str, Any]]] = []

    async def true_state(session: Any, **kwargs: Any) -> tuple[str, bool | None]:
        state_calls.append((session.id, dict(kwargs)))
        if session.parent_conversation_id and kwargs.get("receiver") is not True:
            return "steerable", clock.online
        return clock.state, clock.online

    async def post_event(request: Any, session_id: str, event: Any, **kwargs: Any) -> Any:
        posts.append((session_id, event.data["content"][0]["text"], kwargs.get("acting_user_id")))
        if clock.error is not None:
            raise clock.error
        return clock.result

    def make_notices() -> TestRunNotices:
        return TestRunNotices(
            conversation_store=store,
            owner_for=lambda conv: owners.get(conv.id, OWNER),
            owns_parent=lambda parent: owns["value"],
            true_state=true_state,
            post_event=post_event,
            prefs_store=prefs,
            clock=lambda: clock.now,
        )

    notices = make_notices()

    def create(
        *,
        title: str = "session",
        labels: dict[str, str] | None = None,
        owner: str = OWNER,
        parent_conversation_id: str | None = None,
    ):
        conv = store.create_conversation(
            title=title,
            labels=labels,
            parent_conversation_id=parent_conversation_id,
            kind="sub_agent" if parent_conversation_id else "default",
        )
        owners[conv.id] = owner
        return conv

    yield SimpleNamespace(
        store=store,
        owners=owners,
        prefs=prefs,
        clock=clock,
        posts=posts,
        owns=owns,
        state_calls=state_calls,
        notices=notices,
        make_notices=make_notices,
        create=create,
    )
    asyncio.run(notices.shutdown())


def _policy(env: Any, policy: str, environment_id: str = "fn") -> None:
    env.prefs.rows[OWNER] = ({"v": 1, "environments": {environment_id: policy}}, False)


async def _receive(env: Any, result: RunResult, *, caller: str | None = OWNER) -> list[str]:
    consumed = await env.notices.receive(
        workspace_id=0,
        caller=caller,
        results=[result],
        received_at=env.clock.now,
    )
    await _tick(env)
    return consumed


async def _tick(env: Any) -> None:
    await env.notices.tick(None)
    tasks = list(env.notices._tasks.values())
    if tasks:
        await asyncio.gather(*tasks)


def test_should_notify_policies_and_text():
    review = _result(
        task="T261212-ABC-001",
        record="/tmp/review.gate.json",
        preexisting_count=1,
        preexisting_first=["tests/test_base.py::test_old"],
    )
    assert should_notify(review, "failures") is True
    assert should_notify(review, "all") is True
    assert should_notify(review, "off") is False
    assert should_notify(_result(conclusion="incomplete"), "failures") is True
    assert should_notify(_result(conclusion="passed"), "failures") is False
    assert should_notify(_result(conclusion="preexisting"), "failures") is False

    text = notice_text(review, include_preexisting_info=True)
    assert text.startswith("[System: test run finished] Related tests on Test server: failed")
    assert "2 of 40 failed: tests/test_a.py::test_one, tests/test_a.py::test_two." in text
    assert "Task T261212-ABC-001." in text
    assert "Record: /tmp/review.gate.json." in text
    assert "Also failing on base: tests/test_base.py::test_old." in text
    assert text.endswith("Run run-1.")

    passed = notice_text(_result(conclusion="passed", task=None), include_preexisting_info=True)
    assert "passed." in passed
    assert "Also failing on base" not in passed
    only_base = notice_text(
        _result(conclusion="preexisting", failed_count=0, failed_first=[], preexisting_count=1),
        include_preexisting_info=True,
    )
    assert "only failures that also fail on base" in only_base


def test_notice_text_flattens_control_characters():
    text = notice_text(
        _result(
            label="line1\nline2",
            environment_label="Host\tA",
            task="T261212-ABC-001\ninjected",
            record="/tmp/re\nport.json",
            failed_first=["tests/test_a.py::test_one\x1b[31mfake"],
            run="run\n1",
        ),
        include_preexisting_info=True,
    )
    assert "\n" not in text
    assert "\t" not in text
    assert "\x1b" not in text
    assert "line1 line2" in text
    assert "Host A" in text
    assert "test_one [31mfake" in text


async def test_default_policy_notifies_failures_only(env):
    session = env.create()
    failed = _result(session=session.id, run="failed")
    passed = _result(
        session=session.id, run="passed", conclusion="passed", failed_count=0, failed_first=[]
    )
    assert await _receive(env, failed) == []
    assert await _receive(env, passed) == ["passed"]
    assert len(env.posts) == 1
    assert env.posts[0][0] == session.id
    assert env.posts[0][2] == OWNER
    assert "failed — 2 of 40 failed" in env.posts[0][1]


@pytest.mark.parametrize(
    "conclusion,policy,notified",
    [
        ("failed", "failures", True),
        ("incomplete", "failures", True),
        ("passed", "failures", False),
        ("preexisting", "failures", False),
        ("passed", "all", True),
        ("preexisting", "all", True),
        ("failed", "off", False),
    ],
)
async def test_policy_table(env, conclusion: str, policy: str, notified: bool):
    _policy(env, policy)
    session = env.create()
    result = _result(
        session=session.id,
        conclusion=conclusion,
        failed_count=1 if conclusion in {"failed", "preexisting"} else 0,
        failed_first=[],
        preexisting_count=1 if conclusion in {"preexisting", "failed"} else 0,
    )
    consumed = await _receive(env, result)
    assert consumed == ([] if notified else ["run-1"])
    assert (len(env.posts) == 1) is notified
    if notified:
        assert "[System: test run finished]" in env.posts[0][1]


async def test_policy_is_per_environment_and_bad_rows_fall_back(env):
    env.prefs.rows[OWNER] = (
        {"v": 1, "environments": {"fn": "all", "hds": "off"}},
        False,
    )
    session = env.create()
    passed = _result(
        session=session.id, run="p1", conclusion="passed", failed_count=0, failed_first=[]
    )
    await _receive(env, passed)
    assert len(env.posts) == 1

    hds = _result(
        session=session.id,
        run="p2",
        conclusion="passed",
        failed_count=0,
        failed_first=[],
        environment_id="hds",
        environment_label="Windows host",
    )
    assert await _receive(env, hds) == ["p2"]
    assert len(env.posts) == 1

    env.prefs.rows[OWNER] = ({"v": 99, "environments": {"fn": "off"}}, False)
    assert await _receive(env, _result(session=session.id, run="p3")) == []
    assert len(env.posts) == 2
    env.prefs.rows[OWNER] = ({"v": 1, "environments": {"fn": "off"}}, True)
    assert await _receive(env, _result(session=session.id, run="p4")) == []
    assert len(env.posts) == 3
    env.prefs.rows.clear()
    env.prefs.fail = True
    assert await _receive(env, _result(session=session.id, run="p5")) == []
    assert len(env.posts) == 4


async def test_duplicate_posts_and_republish_after_delivery(env):
    session = env.create()
    result = _result(session=session.id, run="same")
    for _ in range(2):
        assert (
            await env.notices.receive(
                workspace_id=0, caller=OWNER, results=[result], received_at=env.clock.now
            )
            == []
        )
    await _tick(env)
    assert len(env.posts) == 1
    assert await _receive(env, result) == ["same"]
    assert len(env.posts) == 1
    other_env = _result(
        session=session.id, run="same", environment_id="hds", environment_label="Windows host"
    )
    assert await _receive(env, other_env) == []
    assert len(env.posts) == 2


@pytest.mark.parametrize("archived", [False, True])
async def test_successor_receives_when_old_session_moved(env, archived: bool):
    old = env.create(title="old")
    new = env.create(title="new")
    env.store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
    if archived:
        env.store.update_conversation(old.id, archived=True)
    assert await _receive(env, _result(session=old.id, run="moved")) == []
    assert [post[0] for post in env.posts] == [new.id]


async def test_rotation_during_readiness_defers_to_successor(env, monkeypatch):
    old = env.create(title="old")
    new = env.create(title="new")
    result = _result(session=old.id)

    async def rotate(session, **kwargs):
        if session.id == old.id:
            env.store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
            env.store.update_conversation(old.id, archived=True)
        return "idle", True

    monkeypatch.setattr(env.notices, "_true_state", rotate)
    assert await _receive(env, result) == []
    assert env.posts == []
    await _tick(env)
    assert await _receive(env, result) == [result.run]
    assert [post[0] for post in env.posts] == [new.id]


async def test_cold_runner_is_not_relaunched_for_notice(env):
    session = env.create()
    env.clock.online = False
    assert await _receive(env, _result(session=session.id)) == []
    assert env.posts == []
    env.clock.online = True
    await _tick(env)
    assert [post[0] for post in env.posts] == [session.id]


@pytest.mark.parametrize("phase", ["interrupted", "queued", "started"])
async def test_repost_after_rotation_and_restart_keeps_one_attempt(env, phase, monkeypatch):
    from omnigent.server.owner_wake import (
        WAIT_TURN_VERIFY_TIMEOUT_S,
        confirm_wake_turn_started,
        decode_trn_verify_receipt,
        trn_notice_stable_id,
        trn_verify_key,
    )
    from omnigent.server.session_succession import commit_succession_move

    old, new = env.create(), env.create()
    result = _result(session=old.id)
    if phase == "interrupted":

        async def interrupt(*args, **kwargs):
            raise asyncio.CancelledError

        monkeypatch.setattr(env.notices, "_post_event", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await _receive(env, result)
    else:
        assert await _receive(env, result) == []
    if phase == "started":
        stable_id = trn_notice_stable_id(result.run, result.environment_id)
        assert confirm_wake_turn_started(env.store, old.id, stable_id)
    await commit_succession_move(
        env.store, old.id, new.id, "rotate", reverse_of=False, allow_empty=True
    )
    env.store.update_succession("rotate", expected_phase="moved", phase="done")
    env.store.update_conversation(old.id, archived=True)
    await env.notices.shutdown()
    env.notices = env.make_notices()
    try:
        await _receive(env, result)
        assert await _receive(env, result) == [result.run]
        env.clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await _tick(env)
        assert [post[0] for post in env.posts] == ([] if phase == "interrupted" else [old.id])
        labels = env.store.get_conversation(new.id).labels
        marker = trn_verify_key(result.run, result.environment_id)
        if phase == "started":
            assert marker not in labels
        else:
            receipt = decode_trn_verify_receipt(labels[marker])
            assert receipt is not None and receipt.st == "unverified"
    finally:
        await env.notices.shutdown()


async def test_cancelled_notice_does_not_retry_in_next_generation(env):
    session = env.create()
    env.clock.result = {"queued": False, "reason": "subtree_cancelled"}
    result = _result(session=session.id)
    assert await _receive(env, result) == []
    assert await _receive(env, result) == [result.run]
    assert len(env.posts) == 1


async def test_runner_refusal_after_cancel_is_not_retried(env, monkeypatch):
    session = env.create()
    result = _result(session=session.id)
    attempts = []

    async def cancel(request, session_id, event, **kwargs):
        attempts.append(event.data["_cancel_generation"])
        gen = env.store.install_subtree_cancel(session_id).op.root_generation
        env.store.update_subtree_cancel_target(session_id, gen, session_id, state="confirmed")
        env.store.settle_subtree_cancel_op(session_id, gen)
        return {"forwarded": False}

    monkeypatch.setattr(env.notices, "_post_event", cancel)
    await _receive(env, result)
    await _tick(env)
    assert await _receive(env, result) == [result.run]
    assert attempts == [0]


async def test_event_admission_does_not_redirect_notice_to_unchecked_successor(env, monkeypatch):
    from fastapi import FastAPI

    from omnigent.server.feature_flags import FeatureFlags
    from omnigent.server.routes.sessions import create_sessions_router

    old, new = env.create(), env.create()
    app = FastAPI()
    app.state.feature_flags = FeatureFlags()
    app.state.conversation_store = env.store
    app.state.permission_store = None
    create_sessions_router(env.store, SimpleNamespace(), app_state=app.state)
    replies = []
    post = env.notices._post_event

    async def move_before_admission(request, session_id, event, **kwargs):
        if session_id != old.id:
            return await post(request, session_id, event, **kwargs)
        # A different replica can commit a move without the local send lock.
        env.store.reassign_live_children(
            old.id, new.id, "remote", reverse_of=False, allow_empty=True
        )
        env.store.update_succession("remote", expected_phase="moved", phase="done")
        request.scope["app"] = app
        reply = await app.state.attention_post_event(request, session_id, event, **kwargs)
        replies.append(reply.get("reason"))
        return reply

    monkeypatch.setattr(env.notices, "_post_event", move_before_admission)
    result = _result(session=old.id)
    await _receive(env, result)
    await _tick(env)
    assert replies == ["notice_target_changed"]
    assert [post[0] for post in env.posts] == [new.id]
    assert [check[0] for check in env.state_calls] == [old.id, new.id]


@pytest.mark.parametrize("phase", ["moved", "rekeyed", "opened"])
async def test_pre_release_succession_defers_until_done(env, phase: str):
    old = env.create(title="old")
    new = env.create(title="new")
    env.store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
    env.store.reassign_live_children(old.id, new.id, "receipt-1", allow_empty=True)
    env.store.update_succession(
        "receipt-1",
        expected_phase="moved",
        phase=phase,
        questions=[{"id": "q1"}] if phase == "opened" else None,
    )
    result = _result(session=old.id, run="deferred")
    assert await _receive(env, result) == []
    assert env.posts == []

    env.store.update_succession("receipt-1", expected_phase=phase, phase="done")
    await _tick(env)
    assert [post[0] for post in env.posts] == [new.id]
    assert await _receive(env, result) == ["deferred"]
    assert len(env.posts) == 1


async def test_follows_multiple_successor_hops(env):
    first = env.create(title="first")
    second = env.create(title="second")
    third = env.create(title="third")
    env.store.set_labels(first.id, {SUCCEEDED_BY_LABEL_KEY: second.id})
    env.store.set_labels(second.id, {SUCCEEDED_BY_LABEL_KEY: third.id})
    await _receive(env, _result(session=first.id, run="chain"))
    assert [post[0] for post in env.posts] == [third.id]


@pytest.mark.parametrize("kind", ["archived", "closed", "missing"])
async def test_unavailable_target_is_terminal(env, kind: str):
    session = env.create()
    if kind == "archived":
        env.store.update_conversation(session.id, archived=True)
    elif kind == "closed":
        env.store.set_labels(session.id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    elif kind == "missing":
        env.store.set_labels(session.id, {SUCCEEDED_BY_LABEL_KEY: "0" * 32})
    result = _result(session=session.id, run="gone")
    assert await _receive(env, result) == ["gone"]
    assert env.posts == []
    assert await _receive(env, result) == ["gone"]


async def test_busy_child_defers_until_first_idle_tick(env):
    parent = env.create(title="parent")
    child = env.create(title="child", parent_conversation_id=parent.id)
    result = _result(session=child.id, run="busy")
    env.clock.state = "running"
    assert await _receive(env, result) == []
    assert env.posts == []
    assert env.state_calls
    assert all(call[1].get("receiver") is True for call in env.state_calls)
    await _tick(env)
    assert env.posts == []
    env.clock.state = "idle"
    await _tick(env)
    assert [post[0] for post in env.posts] == [child.id]
    assert await _receive(env, result) == ["busy"]


async def test_owner_mismatch_is_dropped(env):
    session = env.create(owner="bob@example.com")
    result = _result(session=session.id, run="foreign")
    assert await _receive(env, result) == ["foreign"]
    assert env.posts == []


async def test_successor_owner_mismatch_is_dropped(env):
    old = env.create(title="old")
    new = env.create(title="new", owner="bob@example.com")
    env.store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
    result = _result(session=old.id, run="foreign-successor")
    assert await _receive(env, result) == ["foreign-successor"]
    assert env.posts == []


async def test_single_user_caller_none_delivers(env):
    session = env.create(owner=None)
    result = _result(session=session.id, run="single-user")
    assert await _receive(env, result, caller=None) == []
    assert len(env.posts) == 1
    assert env.posts[0][0] == session.id
    assert env.posts[0][2] is None


async def test_unowned_parent_keeps_pending(env):
    session = env.create()
    env.owns["value"] = False
    result = _result(session=session.id, run="owned-elsewhere")
    assert await _receive(env, result) == []
    assert env.posts == []
    env.owns["value"] = True
    await _tick(env)
    assert len(env.posts) == 1


async def test_retryable_errors_and_denials(env):
    session = env.create()
    result = _result(session=session.id, run="flaky")
    env.clock.error = OmnigentError("quota", code=ErrorCode.QUOTA_STOPPED)
    assert await _receive(env, result) == []
    assert len(env.posts) == 1
    env.clock.error = OmnigentError("runner down", code=ErrorCode.RUNNER_UNAVAILABLE)
    await _tick(env)
    assert len(env.posts) == 2
    env.clock.error = RuntimeError("boot failed")
    await _tick(env)
    assert len(env.posts) == 3
    env.clock.error = None
    env.clock.result = {"forwarded": False}
    await _tick(env)
    assert len(env.posts) == 4
    env.clock.result = {"queued": False}
    await _tick(env)
    assert len(env.posts) == 5
    env.clock.result = {"denied": True}
    await _tick(env)
    assert len(env.posts) == 6
    assert await _receive(env, result) == ["flaky"]
    assert len(env.posts) == 6


async def test_timeout_settles_as_delivered(env):
    session = env.create()
    result = _result(session=session.id, run="slow")
    env.clock.error = TimeoutError("lost response")
    assert await _receive(env, result) == []
    assert len(env.posts) == 1
    assert await _receive(env, result) == ["slow"]
    assert len(env.posts) == 1


async def test_absent_session_expired_and_unaddressed_results_are_consumed(env):
    session = env.create()
    assert await _receive(env, _result(session=None, run="unaddressed")) == ["unaddressed"]
    expired = _result(session=session.id, run="expired", expires_at=NOW - timedelta(seconds=1))
    assert await _receive(env, expired) == ["expired"]
    assert await _receive(env, _result(session="f" * 32, run="missing")) == ["missing"]
    assert env.posts == []


async def test_unverified_timeout_then_succession_repost_keeps_single_fallback(env):
    from omnigent.server.owner_wake import (
        TRN_DISPOSITION_PREFIX,
        WAIT_TURN_VERIFY_TIMEOUT_S,
        trn_notice_stable_id,
        trn_verify_key,
    )
    from omnigent.server.session_succession import commit_succession_move

    old = env.create(title="old")
    new = env.create(title="new")
    fallbacks: list[tuple[str, str]] = []

    async def record_fallback(target: Any, text: str) -> str:
        fallbacks.append((target.id, text))
        return "accepted"

    def make_with_fallback() -> TestRunNotices:
        return TestRunNotices(
            conversation_store=env.store,
            owner_for=lambda conv: env.owners.get(conv.id, OWNER),
            owns_parent=lambda p: env.owns["value"],
            true_state=env.notices._true_state,
            post_event=env.notices._post_event,
            prefs_store=env.prefs,
            clock=lambda: env.clock.now,
            parent_fallback=record_fallback,
        )

    await env.notices.shutdown()
    env.notices = make_with_fallback()
    result = _result(session=old.id, run="unverified-succ")
    stable_id = trn_notice_stable_id(result.run, result.environment_id)
    seen_key = TRN_DISPOSITION_PREFIX + stable_id
    marker = trn_verify_key(result.run, result.environment_id)
    try:
        # Part A: top-level succession after unverified timeout settles disposition.
        assert await _receive(env, result) == []
        env.clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await _tick(env)
        old_seen = env.store.get_conversation(old.id).labels.get(seen_key, "")
        assert old_seen and not old_seen.startswith("?")

        await commit_succession_move(
            env.store, old.id, new.id, "rot-unverified", reverse_of=False, allow_empty=True
        )
        env.store.update_succession("rot-unverified", expected_phase="moved", phase="done")
        env.store.update_conversation(old.id, archived=True)
        await env.notices.shutdown()
        env.notices = make_with_fallback()

        await _receive(env, result)
        assert await _receive(env, result) == [result.run]
        env.clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await _tick(env)
        assert [post[0] for post in env.posts] == [old.id]
        assert marker not in env.store.get_conversation(new.id).labels
        new_seen = env.store.get_conversation(new.id).labels.get(seen_key, "")
        assert new_seen and not new_seen.startswith("?")

        # Part B: child single parent fallback after unverified timeout + pruned marker + restart.
        parent = env.create(title="parent")
        child = env.create(title="child", parent_conversation_id=parent.id)
        child_result = _result(session=child.id, run="unverified-child")
        child_seen_key = TRN_DISPOSITION_PREFIX + trn_notice_stable_id(
            child_result.run, child_result.environment_id
        )
        child_marker = trn_verify_key(child_result.run, child_result.environment_id)
        assert await _receive(env, child_result) == []
        env.clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await _tick(env)
        assert [fb[0] for fb in fallbacks] == [child.id]
        child_seen = env.store.get_conversation(child.id).labels.get(child_seen_key, "")
        assert child_seen and not child_seen.startswith("?")

        env.store.delete_label(child.id, child_marker)
        await env.notices.shutdown()
        env.notices = make_with_fallback()
        await _receive(env, child_result)
        assert await _receive(env, child_result) == [child_result.run]
        env.clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await _tick(env)
        assert [fb[0] for fb in fallbacks] == [child.id]
        assert [post[0] for post in env.posts] == [old.id, child.id]
        assert child_marker not in env.store.get_conversation(child.id).labels
    finally:
        await env.notices.shutdown()


async def test_cancel_while_awaiting_verify_settles_disposition_without_repost_fallback(env):
    from omnigent.server.owner_wake import (
        TRN_DISPOSITION_PREFIX,
        WAIT_TURN_VERIFY_TIMEOUT_S,
        trn_notice_stable_id,
        trn_verify_key,
    )
    from omnigent.server.subtree_cancel import SubtreeCancelCoordinator

    parent = env.create(title="parent")
    session = env.create(title="child", parent_conversation_id=parent.id)
    fallbacks: list[tuple[str, str]] = []

    async def record_fallback(target: Any, text: str) -> str:
        fallbacks.append((target.id, text))
        return "accepted"

    def make_with_fallback() -> TestRunNotices:
        return TestRunNotices(
            conversation_store=env.store,
            owner_for=lambda conv: env.owners.get(conv.id, OWNER),
            owns_parent=lambda p: env.owns["value"],
            true_state=env.notices._true_state,
            post_event=env.notices._post_event,
            prefs_store=env.prefs,
            clock=lambda: env.clock.now,
            parent_fallback=record_fallback,
        )

    await env.notices.shutdown()
    env.notices = make_with_fallback()
    result = _result(session=session.id, run="cancel-awaiting")
    stable_id = trn_notice_stable_id(result.run, result.environment_id)
    seen_key = TRN_DISPOSITION_PREFIX + stable_id
    marker = trn_verify_key(result.run, result.environment_id)
    try:
        assert await _receive(env, result) == []
        assert marker in env.store.get_conversation(session.id).labels

        coordinator = SubtreeCancelCoordinator(
            conversation_store=env.store,
            runner_router=SimpleNamespace(),
        )
        gen = env.store.install_subtree_cancel(session.id).op.root_generation
        await coordinator._delete_wait_labels(
            session.id, env.store.get_conversation(session.id).labels
        )
        env.store.update_subtree_cancel_target(session.id, gen, session.id, state="confirmed")
        env.store.settle_subtree_cancel_op(session.id, gen)

        settled = env.store.get_conversation(session.id).labels.get(seen_key, "")
        assert settled and not settled.startswith("?")
        assert marker not in env.store.get_conversation(session.id).labels

        await env.notices.shutdown()
        env.notices = make_with_fallback()
        await _receive(env, result)
        assert await _receive(env, result) == [result.run]
        env.clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await _tick(env)
        assert [post[0] for post in env.posts] == [session.id]
        assert marker not in env.store.get_conversation(session.id).labels
        assert fallbacks == []
    finally:
        await env.notices.shutdown()


async def test_clear_pre_send_marker_releases_disposition_across_concurrent_remote_move(
    env, monkeypatch
):
    from omnigent.server.owner_wake import TRN_DISPOSITION_PREFIX, trn_notice_stable_id

    old = env.create(title="old")
    new = env.create(title="new")
    result = _result(session=old.id, run="remote-clear-race")
    stable_id = trn_notice_stable_id(result.run, result.environment_id)
    seen_key = TRN_DISPOSITION_PREFIX + stable_id
    moved = {"done": False}
    orig_get = env.store.get_conversation
    orig_post = env.notices._post_event

    async def fail_unavailable(request: Any, session_id: str, event: Any, **kwargs: Any) -> Any:
        if session_id == old.id:
            env.clock.error = OmnigentError("runner down", code=ErrorCode.RUNNER_UNAVAILABLE)
            raise env.clock.error
        return await orig_post(request, session_id, event, **kwargs)

    def get_then_move(cid: str):
        conv = orig_get(cid)
        if (
            cid == old.id
            and not moved["done"]
            and conv is not None
            and seen_key in conv.labels
            and conv.labels[seen_key].startswith("?")
            and env.clock.error is not None
        ):
            # Trigger only inside _clear_pre_send_marker after _post_event raised.
            moved["done"] = True
            env.clock.error = None
            env.store.reassign_live_children(
                old.id, new.id, "remote-clear", reverse_of=False, allow_empty=True
            )
            env.store.update_succession("remote-clear", expected_phase="moved", phase="done")
            env.store.update_conversation(old.id, archived=True)
        return conv

    monkeypatch.setattr(env.notices, "_post_event", fail_unavailable)
    monkeypatch.setattr(env.store, "get_conversation", get_then_move)
    assert await _receive(env, result) == []
    assert moved["done"] is True
    assert seen_key not in env.store.get_conversation(new.id).labels
    await _tick(env)
    assert [post[0] for post in env.posts] == [new.id]
    assert env.store.get_conversation(new.id).labels.get(seen_key, "").startswith("?")


async def test_expiry_prunes_pending_and_clamps_to_24_hours(env):
    session = env.create()
    env.clock.state = "busy"
    long_result = _result(session=session.id, run="long", expires_at=NOW + timedelta(hours=72))
    assert await _receive(env, long_result) == []
    env.clock.now += 24 * 60 * 60 + 1
    env.clock.state = "idle"
    await _tick(env)
    assert env.posts == []
    assert await _receive(env, long_result) == []
    assert len(env.posts) == 1


async def test_workspace_is_part_of_dedupe_key(env):
    session = env.create()
    with workspace_scope(99):
        other = env.store.create_conversation(title="other")
    first = _result(session=session.id, run="ws")
    second = _result(session=other.id, run="ws")
    assert (
        await env.notices.receive(
            workspace_id=0, caller=OWNER, results=[first], received_at=env.clock.now
        )
        == []
    )
    assert (
        await env.notices.receive(
            workspace_id=99, caller=OWNER, results=[second], received_at=env.clock.now
        )
        == []
    )
    await _tick(env)
    assert {post[0] for post in env.posts} == {session.id, other.id}
    assert await env.notices.receive(
        workspace_id=99, caller=OWNER, results=[second], received_at=env.clock.now
    ) == ["ws"]


def test_settings_validation_bounds():
    with pytest.raises(ValueError):
        TestNoticesSettings(v=2)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        TestNoticesSettings(environments={f"e{i}": "off" for i in range(33)})
    with pytest.raises(ValueError):
        TestNoticesSettings(environments={"": "off"})
    parsed = TestNoticesSettings.model_validate({"v": 1, "environments": {"fn": "all"}})
    assert parsed.environments == {"fn": "all"}
