"""Native sub-agent terminal-status integrity tests.

Native sub-agent turns: a trailing ``idle`` must not launder a ``failed`` turn
into ``completed``, a late ``failed`` report must not be discarded by an
earlier delivered ``completed``, and a dispatch wedged in ``launching`` must
fail loudly to the parent instead of being silently lost.

The status tests drive the runner's real HTTP event route — the same
``external_session_status`` POSTs the claude-native forwarder and the
PTY-activity watcher emit — so they exercise the genuine edge-processing
path, not internal helpers.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest

from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.runner import create_runner_app, subagent_work
from tests.runner.conftest import (
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
)
from tests.runner.helpers import NullServerClient, accept_subagent_turn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        "running",
        "waiting",
        "idle",
        "completed",
        "failed",
        "cancelled",
        "stopped",
        "killed",
        None,
        "launching",
    ],
)
async def test_launch_reaper_checks_server_before_reporting_failure(status: str | None) -> None:
    parent_id, child_id = uuid.uuid4().hex, uuid.uuid4().hex
    reads: list[str] = []
    swept = asyncio.Event()

    class StatusServer(NullServerClient):
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            reads.append(url)
            return httpx.Response(200, json={"status": status})

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=StatusServer(),  # type: ignore[arg-type]
    )
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=child_id, agent="codex", title="impl"
    )
    entry.created_at -= 301

    async def reconciled() -> None:
        swept.set()

    task = None
    try:
        task = asyncio.create_task(
            subagent_work.run_subagent_launch_reaper(
                interval_s=0.001,
                child_status=app.state.subagent_child_status,
                reconcile_pending=reconciled,
            )
        )
        await asyncio.wait_for(swept.wait(), 5)
        assert reads == [f"/v1/sessions/{child_id}"]
        if status in {"running", "waiting"}:
            assert entry.status == "running"
            assert inbox.empty()
        elif status in {None, "launching", "idle"}:
            assert entry.status == "launch_unconfirmed"
            assert inbox.get_nowait()["status"] == "launch_unconfirmed"
        else:
            # Terminal delivery must keep the child's real result, not invent a timeout.
            assert entry.status == "launching"
            assert inbox.empty()
    finally:
        if task is not None:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["pool_full", "host_load"])
async def test_launch_reaper_keeps_startup_hold_children_launching(reason: str) -> None:
    """Queued children stay launching past 300s without waking the parent."""
    parent_id, child_id = uuid.uuid4().hex, uuid.uuid4().hex
    swept = asyncio.Event()
    payload: dict[str, Any] = {
        "status": "idle",
        "startup_hold": {
            "reason": reason,
            "host_id": "host_a",
            "state": "queued",
            "cancellable": True,
            "since": 1,
        },
    }

    class HoldServer(NullServerClient):
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json=payload)

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=HoldServer(),  # type: ignore[arg-type]
    )
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=child_id, agent="codex", title="queued"
    )
    entry.created_at -= 600

    async def reconciled() -> None:
        swept.set()

    task = None
    try:
        task = asyncio.create_task(
            subagent_work.run_subagent_launch_reaper(
                interval_s=0.001,
                child_status=app.state.subagent_child_status,
                reconcile_pending=reconciled,
            )
        )
        await asyncio.wait_for(swept.wait(), 5)
        assert entry.status == "launching"
        assert not entry.launch_timed_out
        assert entry.startup_hold_observed_at is not None
        assert inbox.empty()
        # A releasing transition observed once budget elapses grants one full budget.
        now = entry.startup_hold_observed_at + 305.0
        assert (
            subagent_work.reap_stalled_subagent_launches(
                now=now, timeout_s=300.0, child_statuses={child_id: "releasing"}
            )
            == []
        )
        assert entry.status == "launching"
        assert entry.releasing_observed_at == now
        # Falling back to queued resets releasing_observed_at for the next release budget.
        queued_again = now + 305.0
        assert (
            subagent_work.reap_stalled_subagent_launches(
                now=queued_again, timeout_s=300.0, child_statuses={child_id: "queued"}
            )
            == []
        )
        assert entry.releasing_observed_at is None
        second_release = queued_again + 305.0
        assert (
            subagent_work.reap_stalled_subagent_launches(
                now=second_release, timeout_s=300.0, child_statuses={child_id: "releasing"}
            )
            == []
        )
        assert entry.releasing_observed_at == second_release
        assert (
            subagent_work.reap_stalled_subagent_launches(
                now=second_release + 250.0,
                timeout_s=300.0,
                child_statuses={child_id: "releasing"},
            )
            == []
        )
        reaped = subagent_work.reap_stalled_subagent_launches(
            now=second_release + 301.0, timeout_s=300.0, child_statuses={child_id: "releasing"}
        )
        assert reaped == [entry]
        assert entry.status == "launch_unconfirmed"
        assert inbox.get_nowait()["status"] == "launch_unconfirmed"
        assert (
            subagent_work.reap_stalled_subagent_launches(
                now=now + 700.0, timeout_s=300.0, child_statuses={child_id: "releasing"}
            )
            == []
        )
    finally:
        if task is not None:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
async def test_launch_reaper_honors_release_retry_deadline_and_attempt_rollover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reaper polling loop respects retry_at and resets deadline on unseen attempt rollover."""
    parent_id, child_id = uuid.uuid4().hex, uuid.uuid4().hex
    clock = [1000.0]
    payload: dict[str, Any] = {
        "status": "idle",
        "startup_hold": {
            "reason": "releasing",
            "host_id": "host_a",
            "state": "releasing",
            "release_attempt": "releasing@host_a@1000.0",
            "retry_at": 1620.0,
            "since": 1,
        },
    }
    ticks = asyncio.Queue[float]()

    class HoldServer(NullServerClient):
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json=payload)

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=HoldServer(),  # type: ignore[arg-type]
    )
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=child_id, agent="codex", title="rel"
    )
    entry.created_at = 600.0
    monkeypatch.setattr(subagent_work.time, "time", lambda: clock[0])

    async def reconciled() -> None:
        ticks.put_nowait(clock[0])

    task = asyncio.create_task(
        subagent_work.run_subagent_launch_reaper(
            interval_s=0.001,
            child_status=app.state.subagent_child_status,
            reconcile_pending=reconciled,
        )
    )
    try:
        # Poll 1: observes attempt 1 with retry_at=1620.0.
        await asyncio.wait_for(ticks.get(), 5)
        assert entry.status == "launching"
        assert entry.releasing_attempt == "releasing@host_a@1000.0"
        assert entry.releasing_retry_at == 1620.0
        # Poll 2 at +301s: still inside the 600s+jitter retry window.
        clock[0] = 1301.0
        await asyncio.wait_for(ticks.get(), 5)
        assert entry.status == "launching" and inbox.empty()
        # Transient unreadable probe preserves the last known attempt and retry deadline.
        saved_payload = dict(payload)
        payload.clear()
        clock[0] = 1331.0
        await asyncio.wait_for(ticks.get(), 5)
        assert entry.status == "launching" and inbox.empty()
        assert entry.releasing_attempt == "releasing@host_a@1000.0"
        assert entry.releasing_retry_at == 1620.0
        payload.update(saved_payload)
        # Unseen rollback to queued + second release attempt happens between polls.
        payload["startup_hold"] = {
            "reason": "releasing",
            "host_id": "host_a",
            "state": "releasing",
            "release_attempt": "releasing@host_a@1500.0",
            "retry_at": 1800.0,
            "since": 1,
        }
        clock[0] = 1520.0
        await asyncio.wait_for(ticks.get(), 5)
        assert entry.releasing_attempt == "releasing@host_a@1500.0"
        assert entry.releasing_observed_at == 1520.0
        assert entry.status == "launching" and inbox.empty()
        # 240s into attempt 2 (past attempt 1's retry_at=1620.0): must not alert early.
        clock[0] = 1760.0
        await asyncio.wait_for(ticks.get(), 5)
        assert entry.status == "launching" and inbox.empty()
        # Past attempt 2's budget and retry_at without a newer attempt: alerts once.
        clock[0] = 1821.0
        await asyncio.wait_for(ticks.get(), 5)
        assert entry.status == "launch_unconfirmed"
        assert inbox.get_nowait()["status"] == "launch_unconfirmed"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
async def test_remote_member_check_treats_startup_hold_as_live() -> None:
    """Remote children waiting on a server startup hold are not marked failed."""
    from omnigent.runner import app as runner_app

    parent_id, child_id = uuid.uuid4().hex, uuid.uuid4().hex

    class HoldServer(NullServerClient):
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "status": "idle",
                    "startup_hold": {
                        "reason": "pool_full",
                        "host_id": "host_b",
                        "state": "queued",
                    },
                },
            )

    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="codex",
        title="remote-queued",
        remote=True,
        host_id="host_b",
    )
    entry.started_monotonic -= 600
    try:
        failed = await runner_app.check_remote_member_liveness(
            server_client=HoldServer(),  # type: ignore[arg-type]
            interval_s=1.0,
        )
        assert failed == []
        assert entry.status == "launching"
    finally:
        subagent_work.unregister_subagent_work(child_id)


@pytest.mark.asyncio
async def test_malformed_startup_hold_probe_does_not_abort_sibling_sweep(monkeypatch) -> None:
    """Malformed startup_hold fields and per-child probe errors never abort sibling checks."""
    from omnigent.runner import app as runner_app

    for payload in (
        {"status": "created", "startup_hold": {"state": ["queued"]}},
        {"status": "created", "startup_hold": {"reason": {"bad": 1}}},
    ):
        probe = runner_app._parse_session_launch_probe(payload)
        assert probe.status == "created"
    for bad_retry in (10**400, True, float("inf"), float("nan")):
        probe = runner_app._parse_session_launch_probe(
            {"status": "created", "startup_hold": {"state": "releasing", "retry_at": bad_retry}}
        )
        assert probe.status == "releasing"
        assert probe.retry_at is None

    parent_id, bad_id, good_id = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
    now = 2000.0
    bad_entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=bad_id, agent="codex", title="bad"
    )
    good_entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=good_id, agent="codex", title="good"
    )
    bad_entry.created_at = good_entry.created_at = now - 600.0
    bad_entry.startup_hold_observed_at = good_entry.startup_hold_observed_at = now - 600.0
    import time
    from types import SimpleNamespace

    monkeypatch.setattr(
        subagent_work, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
    )
    monkeypatch.setattr(subagent_work, "resolve_subagent_launch_timeout_s", lambda: 300.0)
    sleeps = 0

    class _Stop(BaseException):
        pass

    async def fake_sleep(_s: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 2:
            raise _Stop()

    async def probe_child(cid: str) -> subagent_work.SubagentLaunchProbe:
        if cid == bad_id:
            raise OverflowError("bad probe")
        return subagent_work.SubagentLaunchProbe(status="running")

    monkeypatch.setattr(
        subagent_work,
        "asyncio",
        SimpleNamespace(
            sleep=fake_sleep,
            CancelledError=asyncio.CancelledError,
            TimeoutError=asyncio.TimeoutError,
            Lock=asyncio.Lock,
        ),
    )
    try:
        with pytest.raises(_Stop):
            await subagent_work.run_subagent_launch_reaper(
                interval_s=0.001, child_status=probe_child
            )
        assert bad_entry.status == "launch_unconfirmed"
        assert bad_entry.launch_timed_out is True
        assert good_entry.status == "running"
    finally:
        subagent_work.unregister_subagent_work(bad_id)
        subagent_work.unregister_subagent_work(good_id)


@pytest.mark.asyncio
async def test_trailing_idle_must_not_launder_failed_child_status() -> None:
    """
    A trailing watcher ``idle`` must not flip a ``failed`` child to ``completed``.

    User journey: a parent agent dispatches a native sub-agent turn; the turn
    errors (``StopFailure`` → ``failed`` edge); the pane then goes quiet, so
    the PTY-activity watcher emits a trailing ``idle`` ~1s later — by design,
    on error exactly as on success. The operator watching the session tree
    must still see the child as failed.

    The server enforces exactly this sticky-``failed`` invariant
    (``omnigent/server/routes/_sessions/helpers.py`` — "``failed`` is sticky
    against a trailing ``idle``"), but the runner's child fan-out has no such
    guard: ``_session_status_to_task_status("idle")`` returns ``"completed"``
    unconditionally, so the trailing ``idle`` republishes the parent-visible
    child record as ``completed`` and the session tree shows a green child for
    a turn that died.
    """
    from omnigent.runner import app as runner_app

    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    runner_app._session_event_queues_ref.pop(parent_id, None)
    runner_app._session_event_queues_ref.pop(child_id, None)
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_child_session(
        child_id,
        parent_session_id=parent_id,
        title="claude:impl",
        tool="claude",
        session_name="impl",
    )
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="claude-native",
        title="impl",
    )

    try:
        async with _runner_client(app) as client:
            # The real edge sequence for a failed claude-native turn:
            # running (turn starts) → failed (StopFailure hook) → trailing
            # idle (PTY-activity watcher, ~1s after the pane goes quiet).
            for data in (
                {"status": "running"},
                {"status": "failed", "output": "Error: native sub-agent turn failed"},
                {"status": "idle"},
            ):
                resp = await client.post(
                    f"/v1/sessions/{child_id}/events",
                    json={"type": "external_session_status", "data": data},
                )
                assert resp.status_code == 204, resp.text

        events = _drain_session_event_queue(runner_app._session_event_queues_ref.get(parent_id))
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work.unregister_child_session(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)
        runner_app._session_event_queues_ref.pop(parent_id, None)
        runner_app._session_event_queues_ref.pop(child_id, None)

    task_statuses = [
        event["child"]["current_task_status"]
        for event in events
        if isinstance(event, dict) and event.get("type") == "session.child_session.updated"
    ]
    assert task_statuses and task_statuses[-1] == "failed", (
        f"parent-visible child task-status sequence was {task_statuses!r}: the "
        f"trailing watcher 'idle' after 'failed' must be dropped (sticky "
        f"failed, mirroring the server invariant), not republished as "
        f"'completed' — otherwise the session tree shows a green child for a "
        f"turn that died."
    )


@pytest.mark.asyncio
async def test_late_failed_report_must_not_be_discarded_by_delivered_completed() -> None:
    """
    A later ``failed`` edge must not be silently discarded by an earlier ``idle``.

    ``mark_subagent_work_terminal`` is first-delivered-wins: once an ``idle``
    edge has marked the work entry ``completed`` and delivered it, a later
    ``failed`` edge for the same turn returns "already delivered" without
    recording the new status or output — the failure, and its error text, are
    silently dropped. The parent (and any orchestrator reading child status)
    is left believing the turn succeeded.
    """

    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="claude-native",
        title="impl",
    )

    try:
        async with _runner_client(app) as client:
            # idle processed first (e.g. Stop journaled/observed before
            # StopFailure, or the watcher's quiescence edge racing the hook).
            idle_resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "partial output"},
                },
            )
            assert idle_resp.status_code == 204, idle_resp.text

            # The turn's real terminal state arrives next: failed.
            failed_resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "failed", "output": "Error: BOOM from provider"},
                },
            )
            assert failed_resp.status_code == 204, failed_resp.text

            entry = subagent_work.get_subagent_work(child_id)
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    assert entry is not None
    assert entry.status == "failed", (
        f"work entry status is {entry.status!r}: a delivered 'completed' must "
        f"not stand against a later 'failed' for the same turn — the failure "
        f"report (and its output) was silently discarded by the "
        f"first-delivered-wins early return in mark_subagent_work_terminal."
    )
    assert entry.output == "Error: BOOM from provider", (
        f"work entry output is {entry.output!r}: the failed edge's error text "
        f"was dropped along with the status."
    )


@pytest.mark.asyncio
async def test_unconfirmed_launch_remains_tracked_until_start() -> None:
    """Missing launch proof stays nonterminal and a later start uses the same child."""
    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="claude-native",
        title="impl",
    )

    try:
        # Absent on an unguarded runner: without the sweep, the wedged
        # dispatch simply stays "launching" and the behavioral asserts
        # below observe the silent loss directly.
        reap = getattr(subagent_work, "reap_stalled_subagent_launches", None)
        if reap is not None:
            # Within the budget: the dispatch is left alone (still launching).
            assert reap(now=entry.created_at + 10.0, timeout_s=180.0) == []
            assert entry.status == "launching"
            assert inbox.empty()
            # Past the budget with no edge ever seen: the sweep must act.
            reap(now=entry.created_at + 200.0, timeout_s=180.0)

        assert entry.status == "launch_unconfirmed"
        assert not entry.delivered and entry.completed_at is None
        assert inbox.get_nowait()["status"] == "launch_unconfirmed"
        assert reap(now=entry.created_at + 400.0, timeout_s=180.0) == []
        reap(now=entry.created_at + 500.0, timeout_s=180.0, child_statuses={child_id: "running"})
        assert entry.status == "running"
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start_reported_before_prompt_accepted",
    [False, True],
    ids=["running-edge", "codex-start-reported-before-prompt-accepted"],
)
async def test_started_dispatch_is_not_reaped_by_launch_liveness(
    start_reported_before_prompt_accepted: bool,
) -> None:
    """
    A dispatch that produced a real edge must never be launch-reaped.

    Once the child has reported ``running`` (the launch proof), the liveness
    budget no longer applies — a long-running healthy child is not a wedge.
    A codex child's start report can also beat the runner's own note that
    Codex accepted the prompt; the later note must not re-arm the bound.
    """

    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="claude-native",
        title="impl",
    )

    try:
        if start_reported_before_prompt_accepted:
            subagent_work.note_subagent_child_start_reported(child_id, response_id="codex_running")
        subagent_work.mark_subagent_work_started(child_id)
        if start_reported_before_prompt_accepted:
            accept_subagent_turn(child_id, thread_id="thread_running", response_id="codex_running")
        assert entry.status == "running"
        reaped = subagent_work.reap_stalled_subagent_launches(
            now=entry.created_at + 10_000.0, timeout_s=180.0
        )
        assert reaped == []
        assert entry.status == "running"
        assert inbox.empty()
    finally:
        subagent_work.unregister_subagent_work_for_session(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.parametrize("terminal_status", ["failed", "stopped", "killed", "cancelled"])
def test_unconfirmed_launch_accepts_real_terminal_immediately(terminal_status: str) -> None:
    parent_id, child_id = uuid.uuid4().hex, uuid.uuid4().hex
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=child_id, agent="worker", title="work"
    )
    try:
        subagent_work.reap_stalled_subagent_launches(now=entry.created_at + 301)
        assert entry.status == "launch_unconfirmed"
        assert inbox.get_nowait()["status"] == "launch_unconfirmed"
        ack = subagent_work.mark_subagent_work_terminal(
            child_id, status=terminal_status, output="done"
        )
        assert ack.delivered_now and inbox.get_nowait()["status"] == terminal_status
        assert not entry.launch_timed_out
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


def test_launch_timeout_resolver_rejects_non_finite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``nan``/``inf`` overrides must not silently disable the launch reaper.

    ``float("nan")`` makes every ``elapsed < budget`` comparison false and
    ``inf`` makes it always true-to-skip — either silently disables reaping
    without the explicit ``<= 0`` "disabled" intent. Non-finite values are
    rejected like non-numeric ones, falling back to the default.
    """

    default = subagent_work._DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S
    for bad in ("nan", "inf", "-inf", "+inf", "bogus"):
        monkeypatch.setenv("OMNIGENT_SUBAGENT_LAUNCH_TIMEOUT_S", bad)
        assert subagent_work.resolve_subagent_launch_timeout_s() == default, bad
    # Explicit disable and a valid override still work.
    monkeypatch.setenv("OMNIGENT_SUBAGENT_LAUNCH_TIMEOUT_S", "0")
    assert subagent_work.resolve_subagent_launch_timeout_s() == 0.0
    monkeypatch.setenv("OMNIGENT_SUBAGENT_LAUNCH_TIMEOUT_S", "45.5")
    assert subagent_work.resolve_subagent_launch_timeout_s() == 45.5
    monkeypatch.delenv("OMNIGENT_SUBAGENT_LAUNCH_TIMEOUT_S")
    assert subagent_work.resolve_subagent_launch_timeout_s() == default


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_before_result", [False, True], ids=["direct", "after-unconfirmed-cancel"]
)
async def test_real_completion_settles_unconfirmed_launch(cancel_before_result: bool) -> None:
    """A late real completion settles the original dispatch exactly once."""
    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="claude-native",
        title="critique-desktop",
    )
    try:
        subagent_work.reap_stalled_subagent_launches(now=entry.created_at + 200.0, timeout_s=180.0)
        assert entry.status == "launch_unconfirmed" and not entry.delivered
        assert inbox.get_nowait()["status"] == "launch_unconfirmed"
        if cancel_before_result:
            cancel = subagent_work.mark_subagent_work_terminal(
                child_id, status="cancelled", output=None, only_if_work_id=entry.work_id
            )
            assert not cancel.delivered_now and entry.launch_timed_out

        ack = subagent_work.mark_subagent_work_terminal(
            child_id, status="completed", output="Both assessments are in. Full report: ..."
        )
        assert ack.delivered_now, (
            "the child's genuine completion after a launch-timeout guess must be "
            f"delivered to the parent, got reason={ack.reason!r}"
        )
        assert entry.status == "completed"
        payload = inbox.get_nowait()
        assert payload["status"] == "completed"
        assert "Full report" in str(payload["output"])
        # The guess is spent: a later trailing idle is not re-delivered.
        again = subagent_work.mark_subagent_work_terminal(child_id, status="completed", output="")
        assert not again.delivered_now and inbox.empty()
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
async def test_real_failure_settles_unconfirmed_launch() -> None:
    """A genuine ``failed`` edge after the reaper's guess carries the real error text."""
    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=child_id, agent="claude-native", title="x"
    )
    try:
        subagent_work.reap_stalled_subagent_launches(now=entry.created_at + 200.0, timeout_s=180.0)
        assert inbox.get_nowait()["status"] == "launch_unconfirmed"
        ack = subagent_work.mark_subagent_work_terminal(
            child_id, status="failed", output="Error: 400 from the model API"
        )
        assert ack.delivered_now
        assert inbox.get_nowait()["output"] == "Error: 400 from the model API"
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.asyncio
async def test_native_prompt_delivery_acknowledges_the_launch() -> None:
    """
    The runner's own verified prompt delivery counts as the launch proof.

    A follow-up sent to a child that is already active yields no fresh
    ``running`` edge, so the only evidence the child took the message is the
    runner's verified paste. Once it is delivered the dispatch must leave
    ``launching`` so the reaper cannot fail a working child.
    """
    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=child_id, agent="claude-native", title="x"
    )
    try:
        assert subagent_work.mark_subagent_work_started(uuid.uuid4().hex) is None
        assert subagent_work.mark_subagent_work_started(child_id) is entry
        assert entry.status == "running"
        assert (
            subagent_work.reap_stalled_subagent_launches(
                now=entry.created_at + 900.0, timeout_s=180.0
            )
            == []
        )
    finally:
        subagent_work.unregister_subagent_work(child_id)


@pytest.mark.asyncio
async def test_unconfirmed_launch_wakes_parent_without_terminal_delivery() -> None:
    """The observation wakes the parent without declaring the child finished."""
    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    wake_bodies: list[dict[str, Any]] = []
    wake_seen = asyncio.Event()

    class _WakeRecordingServerClient(NullServerClient):
        """Records wake POSTs aimed at the parent session's events route."""

        async def post(self, url: str, **kwargs: Any) -> Any:
            if url.rstrip("/").endswith(f"/v1/sessions/{parent_id}/events"):
                wake_bodies.append(kwargs.get("json") or {})
                wake_seen.set()
            return self._Response()

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=_WakeRecordingServerClient(),  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = inbox
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="claude-native",
        title="impl",
    )

    try:
        reaped = subagent_work.reap_stalled_subagent_launches(
            now=entry.created_at + 200.0,
            timeout_s=180.0,
            mark_terminal=app.state.mark_subagent_terminal_and_wake,
        )
        assert reaped == [entry]
        assert entry.status == "launch_unconfirmed"
        assert not entry.delivered and entry.completed_at is None
        payload = inbox.get_nowait()
        assert payload["status"] == "launch_unconfirmed"

        await asyncio.wait_for(wake_seen.wait(), timeout=5.0)
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    notice = wake_bodies[0]["data"]["content"][0]["text"]
    assert "launch unconfirmed" in notice, (
        f"the reap's wake notice must tell the parent the dispatch failed, got {notice!r}"
    )


# Exercise previous/current-turn acceptance, start and settlement interleavings
# across dispatch replacement and draining.

_START_BUDGET_S = 180.0
_PREVIOUS_ACCEPTED_AT = 1000.0
_STEER_ACCEPTED_AT = 5000.0
_POST_TIMEOUT_STEER_ACCEPTED_AT = 1300.0


def _drive_steer_lifecycle(
    events: list[str],
    *,
    parent_id: str,
    child_id: str,
    previous_response_id: str,
    current_response_id: str,
) -> subagent_work._SubagentWorkEntry | None:
    """Apply the events in order to a drained previous dispatch and the steer that follows it.

    ``accept_prev`` / ``run_prev`` / ``settle_prev`` belong to the previous turn; ``accept_steer``
    / ``run_steer`` to the steered turn; ``register`` is the steer's fresh registration;
    ``drain_old`` drains the previous dispatch's result; ``forget_session`` deletes the child.
    ``reap_prev`` provisionally fails the accepted turn before a later same-session steer.
    """
    previous = subagent_work.register_subagent_work(
        parent_session_id=parent_id, child_session_id=child_id, agent="codex", title="review"
    )
    previous.status = "completed"
    previous.delivered = True
    previous_work_id = previous.work_id
    fresh: subagent_work._SubagentWorkEntry | None = None
    previous_request = subagent_work.begin_subagent_child_acceptance(child_id)
    steer_request = None
    previous_acceptance = NativeTurnAcceptance(child_id, "thread_lifecycle", previous_response_id)
    steer_acceptance = NativeTurnAcceptance(child_id, "thread_lifecycle", current_response_id)
    try:
        for event in events:
            if event == "accept_prev":
                subagent_work.arm_subagent_child_start_timeout(
                    child_id,
                    acceptance=previous_acceptance,
                    request=previous_request,
                    now=_PREVIOUS_ACCEPTED_AT,
                )
            elif event in ("run_prev", "run_steer", "run_unidentified"):
                subagent_work.note_subagent_child_start_reported(
                    child_id,
                    response_id=(
                        None
                        if event == "run_unidentified"
                        else (
                            previous_acceptance if event == "run_prev" else steer_acceptance
                        ).response_id
                    ),
                )
            elif event in ("settle_prev", "settle_unidentified"):
                accepted = subagent_work._children_accepted_turns.get(child_id)
                subagent_work.note_subagent_child_turn_settled(
                    child_id,
                    response_id=previous_acceptance.response_id
                    if event == "settle_prev"
                    else None,
                )
                assert child_id not in subagent_work._children_reporting_start
                if (
                    event == "settle_unidentified"
                    or accepted is None
                    or accepted.acceptance.response_id == previous_response_id
                ):
                    assert child_id not in subagent_work._children_accepted_turns
                else:
                    assert subagent_work._children_accepted_turns.get(child_id) is accepted
            elif event == "begin_steer":
                steer_request = subagent_work.begin_subagent_child_acceptance(child_id)
            elif event in ("accept_steer", "accept_steer_after_timeout"):
                if steer_request is None:
                    steer_request = subagent_work.begin_subagent_child_acceptance(child_id)
                subagent_work.arm_subagent_child_start_timeout(
                    child_id,
                    acceptance=steer_acceptance,
                    request=steer_request,
                    now=(
                        _POST_TIMEOUT_STEER_ACCEPTED_AT
                        if event == "accept_steer_after_timeout"
                        else _STEER_ACCEPTED_AT
                    ),
                )
            elif event == "reap_prev":
                assert fresh is not None
                assert (
                    subagent_work.reap_stalled_subagent_launches(
                        now=_PREVIOUS_ACCEPTED_AT + _START_BUDGET_S - 1.0,
                        timeout_s=_START_BUDGET_S,
                    )
                    == []
                )
                assert subagent_work.reap_stalled_subagent_launches(
                    now=_PREVIOUS_ACCEPTED_AT + _START_BUDGET_S + 1.0,
                    timeout_s=_START_BUDGET_S,
                ) == [fresh]
                assert fresh.status == "launch_unconfirmed"
                assert fresh.launch_timed_out
                inbox = subagent_work._session_inboxes_ref[parent_id]
                notice = inbox.get_nowait()
                assert notice["work_id"] == fresh.work_id
                assert notice["status"] == "launch_unconfirmed"
                assert "no turn start" in notice["output"]
                assert inbox.empty()
            elif event in ("accept_receiptless", "accept_malformed", "accept_other_session"):
                if steer_request is None:
                    steer_request = subagent_work.begin_subagent_child_acceptance(child_id)
                acceptance = {
                    "accept_receiptless": None,
                    "accept_malformed": NativeTurnAcceptance(child_id, "", current_response_id),
                    "accept_other_session": NativeTurnAcceptance(
                        "conv_other_child", "thread_lifecycle", current_response_id
                    ),
                }[event]
                subagent_work.arm_subagent_child_start_timeout(
                    child_id,
                    acceptance=acceptance,
                    request=steer_request,
                    now=_PREVIOUS_ACCEPTED_AT + 100.0,
                )
            elif event == "drain_old":
                accepted_at = subagent_work._children_accepted_turns.get(child_id)
                subagent_work.unregister_subagent_work(
                    child_id, work_id=previous_work_id, remember_drained_delivery=True
                )
                assert subagent_work._children_accepted_turns.get(child_id) == accepted_at
                assert subagent_work.get_subagent_work(child_id) is fresh
            elif event == "forget_session" or event == "forget_parent":
                subagent_work.unregister_subagent_work_for_session(
                    child_id if event == "forget_session" else parent_id
                )
            elif event == "register":
                fresh = subagent_work.register_subagent_work(
                    parent_session_id=parent_id,
                    child_session_id=child_id,
                    agent="codex",
                    title="review",
                )
                fresh.status = "running"
                subagent_work.apply_child_start_evidence(fresh)
            else:
                raise AssertionError(f"unknown event {event!r}")
    finally:
        subagent_work.finish_subagent_child_acceptance(previous_request)
        assert not previous_request.unidentified_settlement_work_ids
        if steer_request is not None:
            subagent_work.finish_subagent_child_acceptance(steer_request)
            assert not steer_request.unidentified_settlement_work_ids
        assert child_id not in subagent_work._pending_child_acceptances
    return fresh


@pytest.mark.parametrize(
    ("events", "previous_response_id", "current_response_id", "expected_start"),
    [
        # The steer's acceptance and registration, in each order, with a drain anywhere.
        pytest.param(
            ["accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events0-5000.0",
        ),
        pytest.param(
            ["accept_steer", "drain_old", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events1-5000.0",
        ),
        pytest.param(
            ["register", "accept_steer", "drain_old"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events2-5000.0",
        ),
        pytest.param(
            ["register", "drain_old", "accept_steer"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events3-5000.0",
        ),
        # A previous turn's acceptance that settled, with no report, must not bound the steer.
        pytest.param(
            ["accept_prev", "settle_prev", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events4-5000.0",
        ),
        pytest.param(
            ["accept_prev", "settle_prev", "register", "accept_steer"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events5-5000.0",
        ),
        pytest.param(
            ["settle_prev", "accept_prev", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="settled-before-delayed-acceptance",
        ),
        pytest.param(
            ["settle_prev", "accept_prev", "drain_old", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="settled-before-delayed-acceptance-and-drain",
        ),
        pytest.param(
            ["settle_prev", "accept_steer", "accept_prev", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="stale-acceptance-after-current-acceptance",
        ),
        pytest.param(
            ["begin_steer", "settle_prev", "accept_prev", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="current-request-spans-previous-settlement",
        ),
        # A previous turn's running report that settled must not exempt the steered turn.
        pytest.param(
            ["accept_prev", "run_prev", "settle_prev", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events10-5000.0",
        ),
        pytest.param(
            ["run_prev", "settle_prev", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events11-5000.0",
        ),
        # Deleting the session forgets evidence from the old child lifetime.
        pytest.param(
            ["accept_prev", "forget_session", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="events12-5000.0",
        ),
        pytest.param(
            ["accept_prev", "forget_session", "accept_prev", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="deleted-session-rejects-outstanding-finalizer",
        ),
        pytest.param(
            ["accept_prev", "forget_parent", "accept_prev", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="deleted-parent-rejects-outstanding-finalizer",
        ),
        # A previous turn that never settled still owns its silence; the steer joins it.
        pytest.param(
            ["accept_prev", "accept_steer", "register"],
            "codex_previous",
            "codex_previous",
            _PREVIOUS_ACCEPTED_AT,
            id="events15-1000.0",
        ),
        pytest.param(
            ["accept_prev", "register", "accept_steer"],
            "codex_previous",
            "codex_previous",
            _PREVIOUS_ACCEPTED_AT,
            id="events16-1000.0",
        ),
        pytest.param(
            ["register", "accept_prev", "reap_prev", "accept_steer_after_timeout", "register"],
            "codex_previous",
            "codex_previous",
            _PREVIOUS_ACCEPTED_AT,
            id="post-timeout-same-turn-accept-before-registration",
        ),
        pytest.param(
            ["register", "accept_prev", "reap_prev", "register", "accept_steer_after_timeout"],
            "codex_previous",
            "codex_previous",
            _PREVIOUS_ACCEPTED_AT,
            id="post-timeout-same-turn-accept-after-registration",
        ),
        pytest.param(
            ["register", "accept_prev", "reap_prev", "accept_steer_after_timeout", "register"],
            "codex_previous",
            "codex_steer",
            _POST_TIMEOUT_STEER_ACCEPTED_AT,
            id="post-timeout-distinct-turn-accept-before-registration",
        ),
        pytest.param(
            ["register", "accept_prev", "reap_prev", "register", "accept_steer_after_timeout"],
            "codex_previous",
            "codex_steer",
            _POST_TIMEOUT_STEER_ACCEPTED_AT,
            id="post-timeout-distinct-turn-accept-after-registration",
        ),
        pytest.param(
            ["accept_prev", "accept_receiptless", "register"],
            "codex_previous",
            "codex_steer",
            _PREVIOUS_ACCEPTED_AT,
            id="receiptless-followup-before-registration",
        ),
        pytest.param(
            ["register", "accept_prev", "accept_receiptless"],
            "codex_previous",
            "codex_steer",
            _PREVIOUS_ACCEPTED_AT,
            id="receiptless-followup-after-registration",
        ),
        pytest.param(
            ["accept_prev", "accept_malformed", "register"],
            "codex_previous",
            "codex_steer",
            _PREVIOUS_ACCEPTED_AT,
            id="malformed-followup-before-registration",
        ),
        pytest.param(
            ["register", "accept_prev", "accept_malformed"],
            "codex_previous",
            "codex_steer",
            _PREVIOUS_ACCEPTED_AT,
            id="malformed-followup-after-registration",
        ),
        pytest.param(
            ["accept_prev", "accept_other_session", "register"],
            "codex_previous",
            "codex_steer",
            _PREVIOUS_ACCEPTED_AT,
            id="wrong-session-followup-before-registration",
        ),
        pytest.param(
            ["register", "accept_prev", "accept_other_session"],
            "codex_previous",
            "codex_steer",
            _PREVIOUS_ACCEPTED_AT,
            id="wrong-session-followup-after-registration",
        ),
        pytest.param(
            ["begin_steer", "settle_unidentified", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            None,
            id="unidentified-settlement-during-request-stays-unbounded",
        ),
        pytest.param(
            ["register", "begin_steer", "settle_unidentified", "accept_steer"],
            "codex_previous",
            "codex_steer",
            None,
            id="unidentified-settlement-on-current-work-stays-unbounded",
        ),
        pytest.param(
            ["begin_steer", "drain_old", "settle_unidentified", "register", "accept_steer"],
            "codex_previous",
            "codex_steer",
            None,
            id="untracked-unidentified-settlement-stays-unbounded",
        ),
        pytest.param(
            ["settle_unidentified", "accept_steer", "register"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="new-request-after-unidentified-settlement-is-attributable",
        ),
        pytest.param(
            ["register", "accept_steer", "run_prev"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="stale-running-after-current-acceptance",
        ),
        pytest.param(
            ["register", "run_prev", "accept_steer"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="stale-running-before-current-acceptance",
        ),
        pytest.param(
            ["register", "accept_steer", "settle_prev"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="stale-settlement-after-current-acceptance",
        ),
        pytest.param(
            ["register", "run_prev", "settle_prev", "accept_steer"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="previous-start-settled-before-current-acceptance",
        ),
        pytest.param(
            ["run_prev", "register", "settle_prev", "accept_steer"],
            "codex_previous",
            "codex_steer",
            _STEER_ACCEPTED_AT,
            id="retained-previous-start-settled-before-current-acceptance",
        ),
    ],
)
@pytest.mark.asyncio
async def test_steered_turn_is_bounded_from_its_own_acceptance(
    events: list[str],
    previous_response_id: str,
    current_response_id: str,
    expected_start: float | None,
) -> None:
    """Only an attributable unresolved acceptance can bound a silent steered turn."""
    parent_id, child_id = "conv_parent_lifecycle", "conv_child_lifecycle"
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = inbox
    try:
        fresh = _drive_steer_lifecycle(
            events,
            parent_id=parent_id,
            child_id=child_id,
            previous_response_id=previous_response_id,
            current_response_id=current_response_id,
        )
        assert fresh is not None
        assert fresh.child_start_reported is False
        assert fresh.awaiting_child_start_since == expected_start
        if expected_start is None:
            assert (
                subagent_work.reap_stalled_subagent_launches(
                    now=_STEER_ACCEPTED_AT + 10 * _START_BUDGET_S, timeout_s=_START_BUDGET_S
                )
                == []
            )
            assert fresh.status == "running"
            assert inbox.empty()
            return
        if "reap_prev" in events and previous_response_id == current_response_id:
            assert subagent_work._children_accepted_turns[child_id].accepted_at == expected_start
            reaped = subagent_work.reap_stalled_subagent_launches(
                now=_POST_TIMEOUT_STEER_ACCEPTED_AT + 1.0, timeout_s=_START_BUDGET_S
            )
        else:
            # A distinct turn keeps its full budget from its own acceptance.
            assert (
                subagent_work.reap_stalled_subagent_launches(
                    now=expected_start + _START_BUDGET_S - 1.0, timeout_s=_START_BUDGET_S
                )
                == []
            )
            reaped = subagent_work.reap_stalled_subagent_launches(
                now=expected_start + _START_BUDGET_S + 1.0, timeout_s=_START_BUDGET_S
            )
        assert [entry.child_session_id for entry in reaped] == [child_id]
        assert fresh.status == "launch_unconfirmed"
        notice = inbox.get_nowait()
        assert notice["status"] == "launch_unconfirmed"
        assert "no turn start" in notice["output"]
        assert inbox.empty()
        assert (
            subagent_work.reap_stalled_subagent_launches(
                now=expected_start + 2 * _START_BUDGET_S, timeout_s=_START_BUDGET_S
            )
            == []
        )
        assert inbox.empty()
    finally:
        subagent_work.unregister_subagent_work_for_session(child_id)
        assert child_id not in subagent_work._children_accepted_turns
        subagent_work._session_inboxes_ref.pop(parent_id, None)


@pytest.mark.parametrize(
    ("events", "previous_response_id", "current_response_id"),
    [
        # The steered turn reports running before or after its registration: never bounded.
        pytest.param(
            ["accept_steer", "run_steer", "register"],
            "codex_previous",
            "codex_steer",
            id="events0",
        ),
        pytest.param(
            ["register", "accept_steer", "run_steer"],
            "codex_previous",
            "codex_steer",
            id="events1",
        ),
        pytest.param(
            ["accept_steer", "register", "run_steer"],
            "codex_previous",
            "codex_steer",
            id="events2",
        ),
        pytest.param(
            ["accept_steer", "drain_old", "run_steer", "register"],
            "codex_previous",
            "codex_steer",
            id="events3",
        ),
        pytest.param(
            ["run_steer", "register", "accept_steer"],
            "codex_previous",
            "codex_steer",
            id="running-before-registration-and-acceptance",
        ),
        pytest.param(
            ["register", "run_unidentified", "settle_unidentified", "accept_steer"],
            "codex_previous",
            "codex_steer",
            id="unidentified-start-remains-unbounded",
        ),
    ],
)
@pytest.mark.asyncio
async def test_steered_turn_that_reports_running_is_never_bounded(
    events: list[str], previous_response_id: str, current_response_id: str
) -> None:
    """A steer into a turn whose running report arrived is exempt from the launch bound."""
    parent_id, child_id = "conv_parent_running", "conv_child_running"
    subagent_work._session_inboxes_ref[parent_id] = asyncio.Queue()
    try:
        fresh = _drive_steer_lifecycle(
            events,
            parent_id=parent_id,
            child_id=child_id,
            previous_response_id=previous_response_id,
            current_response_id=current_response_id,
        )
        assert fresh is not None
        assert fresh.child_start_reported is True
        assert fresh.awaiting_child_start_since is None
        assert (
            subagent_work.reap_stalled_subagent_launches(
                now=_STEER_ACCEPTED_AT + 10 * _START_BUDGET_S, timeout_s=_START_BUDGET_S
            )
            == []
        )
    finally:
        subagent_work.unregister_subagent_work_for_session(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)
