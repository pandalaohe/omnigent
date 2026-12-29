"""Proof tests for ChildIdleSweeper _run(), receipt verification, digests, and spool dedup."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import Conversation, NewConversationItem
from omnigent.host.test_results import RunResult, read_result_spool
from omnigent.runner import create_runner_app
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime import pending_elicitations, pending_inputs
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.child_idle import (
    CHECKIN_LAST_LABEL,
    ChildIdleSweeper,
    NoticeOutcome,
)
from omnigent.server.feature_flags import FeatureFlags
from omnigent.server.owner_wake import (
    CHECKIN_DIGEST_DUE_KEY,
    CHECKIN_DIGEST_ITEM_PREFIX,
    CHECKIN_DIGEST_SEQ_KEY,
    TRN_PENDING_INDEX_KEY,
    TRN_VERIFY_PREFIX,
    WAIT_OWNER_CLAIM_LEASE_S,
    WAIT_OWNER_WAKE_KEY,
    WAIT_TURN_VERIFY_TIMEOUT_S,
    DigestItem,
    WaitOwnerWakeReceipt,
    build_digest_text,
    claim_digest_batch,
    compute_auth_scope_key,
    compute_digest_due_at,
    confirm_wake_turn_started,
    decode_digest_header,
    decode_digest_item,
    decode_owner_wake_receipt,
    decode_trn_verify_receipt,
    digest_stable_id,
    encode_digest_item,
    encode_owner_wake_receipt,
    enqueue_digest_item,
    owner_wake_stable_id,
    purge_cancelled_digest_items,
    reconcile_uncertain_digest_items,
    settle_digest_batch,
    trn_notice_stable_id,
    trn_verify_key,
    wait_matches_test_run,
)
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._host_wait_probe import HostWaitProbeOutcome
from omnigent.server.routes._sessions import orchestration
from omnigent.server.session_live_state import RUNNING_SINCE_LABEL_KEY
from omnigent.server.test_run_notices import TestRunNotices
from omnigent.server.user_preferences_store import (
    SqlAlchemyUserPreferencesStore,
    UserPreferencesValidationError,
    parse_child_idle_settings,
)
from omnigent.session_wait import (
    WAIT_META_KEY,
    WAIT_SPEC_KEY,
    WAIT_STATE_KEY,
    FileWaitSpec,
    ProcessWaitSpec,
    WaitState,
    encode_wait_meta,
    encode_wait_spec_labels,
    encode_wait_state,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient, _sse
from tests.runner.helpers import NullServerClient
from tests.server.routes.test_shell_permission_gate import _StubPermissionStore

NOW_DT = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
OWNER = "owner@example.com"


class _PrefsAdapter:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[Any, bool]] = {}

    def read_test_notices(self, user_id: str) -> tuple[Any, bool]:
        return self.rows.get(user_id, (None, False))


class _RoutePermissionStore(_StubPermissionStore):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[Any] = []

    def add_grant(self, user_id: str, conversation_id: str, level: int) -> None:
        super().add_grant(user_id, conversation_id, level)
        self._rows.append(
            SimpleNamespace(user_id=user_id, conversation_id=conversation_id, level=level)
        )

    def list_for_session(
        self, conversation_id: str, *, limit: int = 100
    ) -> tuple[list[Any], None]:
        rows = [r for r in self._rows if r.conversation_id == conversation_id]
        return rows[:limit], None


class _ModelMockHarness(_ScriptedHarnessClient):
    """Mock model behind real create_runner_app capturing sent prompts and SSE frames."""

    def __init__(self, frame_factory: Any) -> None:
        super().__init__([])
        self._frame_factory = frame_factory
        self.seen_texts: list[str] = []
        self.seen_stable_ids: list[str | None] = []

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        del method, url, timeout
        content = json.get("content") or []
        if content and isinstance(content[-1], dict):
            blocks = (
                content
                if content[-1].get("type") == "input_text"
                else content[-1].get("content") or []
            )
            if blocks and isinstance(blocks[0], dict) and "text" in blocks[0]:
                self.seen_texts.append(str(blocks[0]["text"]))
        self.seen_stable_ids.append(json.get("input_stable_id"))
        frames: list[str] = self._frame_factory(json)

        class _Ctx:
            status_code = 200

            async def __aenter__(self) -> _ScriptedHarnessClient._StreamHandle:
                return _ScriptedHarnessClient._StreamHandle(frames, None)

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _Ctx()


async def _flush_live_state_idle_edge() -> None:
    from omnigent.server import session_live_state

    if session_live_state.conversation_store() is not None:
        await asyncio.to_thread(
            session_live_state.submit("flush_idle_edge", lambda: None).result, 2.0
        )
    await asyncio.sleep(0)


class _ControlledSweeperHarness:
    def __init__(self, db_uri: str, *, interval: float = 60.0) -> None:
        self.store = SqlAlchemyConversationStore(db_uri)
        self.prefs = SqlAlchemyUserPreferencesStore(db_uri)
        self.now = 500_000
        self.mono = 1_000.0
        self.sleeps: list[tuple[float, float]] = []
        self.stop_at_mono: float | None = None
        self.owned: set[str] = set()
        self.parent_notices: list[tuple[float, str, str]] = []
        self.owner_wakes: list[tuple[float, str, str, str]] = []
        self.digests: list[tuple[float, str, str, str]] = []
        self.probe_times: list[float] = []
        self.owner_wake_outcome: NoticeOutcome = "accepted"
        self.digest_outcome: NoticeOutcome = "accepted"
        self.owner_ready_flag = True
        self.probe_status = "waiting"
        self.probe_detail = "still_waiting"
        self.on_sleep: Any = None
        self.children_scans = 0
        self.sweeper = self._make_sweeper(interval=interval)

    def _make_sweeper(self, *, interval: float) -> ChildIdleSweeper:
        async def _post_notice(parent_id: str, text: str, _claim: str) -> NoticeOutcome:
            self.parent_notices.append((self.mono, parent_id, text))
            return "accepted"

        async def _wake_owner(owner: Conversation, text: str, attempt_id: str) -> NoticeOutcome:
            self.owner_wakes.append((self.mono, owner.id, text, attempt_id))
            return self.owner_wake_outcome

        async def _post_digest(
            parent_id: str, text: str, _claim: str, delivery_id: str
        ) -> NoticeOutcome:
            self.digests.append((self.mono, parent_id, text, delivery_id))
            return self.digest_outcome

        async def _owner_ready(_owner: Conversation) -> bool:
            return self.owner_ready_flag

        async def _probe(
            requests: list[Any],
            **_kwargs: Any,
        ) -> list[HostWaitProbeOutcome]:
            self.probe_times.append(self.mono)
            return [
                HostWaitProbeOutcome(
                    wait_id=req.wait_id,
                    status=self.probe_status,  # type: ignore[arg-type]
                    detail=self.probe_detail,
                )
                for req in requests
            ]

        async def _sleep(seconds: float) -> None:
            self.sleeps.append((self.mono, seconds))
            self.mono += seconds
            self.now += int(seconds)
            if callable(self.on_sleep):
                self.on_sleep(self.mono, self.now)
            if self.stop_at_mono is not None and self.mono >= self.stop_at_mono:
                raise asyncio.CancelledError

        sweeper = ChildIdleSweeper(
            conversation_store=self.store,
            permission_store=None,
            owns_parent=lambda conv: conv.id in self.owned,
            post_notice=_post_notice,
            wake_wait_owner=_wake_owner,
            post_digest=_post_digest,
            owner_ready=_owner_ready,
            clock=lambda: self.now,
            mono_clock=lambda: self.mono,
            sleep_fn=_sleep,
            interval=interval,
            wait_probe_fn=_probe,
        )
        sweeper._app = SimpleNamespace(state=SimpleNamespace(user_preferences_store=self.prefs))
        orig_children = sweeper._children

        def _counted_children() -> list[Conversation]:
            self.children_scans += 1
            return orig_children()

        sweeper._children = _counted_children  # type: ignore[method-assign]
        return sweeper

    async def run_until(self, duration_s: float) -> None:
        self.stop_at_mono = self.mono + duration_s
        with pytest.raises(asyncio.CancelledError):
            await self.sweeper._run()

    def arm_wait(
        self,
        *,
        kind: str = "file",
        status: str = "waiting",
        age_s: int = 0,
        parent: Conversation | None = None,
        wait_id: str = "wait-1",
        summary: str = "Wait for output marker",
        path: str = "/tmp/demo/marker.done",
    ) -> Conversation:
        if parent is not None:
            self.owned.add(parent.id)
        child = self.store.create_conversation(
            title=f"worker-{wait_id}",
            kind="sub_agent" if parent is not None else "default",
            parent_conversation_id=parent.id if parent is not None else None,
            workspace="/opt/work/app/wt-a",
            labels={RUNNING_SINCE_LABEL_KEY: "499000"},
        )
        self.owned.add(child.id)
        self.store.set_session_live_status(child.id, "idle")
        fresh = self.store.get_conversation(child.id)
        assert fresh is not None
        spec: Any
        if kind == "file":
            spec = FileWaitSpec(
                id=wait_id,
                session_id=child.id,
                host_id=None,
                cwd="/opt/work/app/wt-a",
                summary=summary,
                path=path,
            )
        else:
            spec = ProcessWaitSpec(
                id=wait_id,
                session_id=child.id,
                host_id=None,
                cwd="/opt/work/app/wt-a",
                summary=summary,
                pid=4242,
                create_time=12.0,
                exit_file="/tmp/demo/exit.txt",
            )
        state = WaitState(
            id=wait_id,
            status=status,  # type: ignore[arg-type]
            checked_at=self.now - age_s,
            since=self.now - age_s,
            detail="file_present" if status == "ended" else "exit_file_failed",
            settled_pos=fresh.next_position,
        )
        labels = encode_wait_spec_labels(spec)
        labels[WAIT_META_KEY] = encode_wait_meta(spec)
        labels[WAIT_STATE_KEY] = encode_wait_state(state)
        self.store.set_labels(child.id, labels)
        return self.store.get_conversation(child.id) or fresh


@pytest.fixture
def ch(tmp_path: Path):
    pending_elicitations.reset_for_tests()
    pending_inputs.reset_for_tests()
    yield _ControlledSweeperHarness(f"sqlite:///{tmp_path}/run_loop.db")
    pending_elicitations.reset_for_tests()
    pending_inputs.reset_for_tests()


def _test_result(**overrides: Any) -> RunResult:
    data: dict[str, Any] = {
        "run": "run-789",
        "environment_id": "fn",
        "environment_label": "Test runner",
        "label": "Gate check",
        "conclusion": "failed",
        "failed_count": 1,
        "failed_first": ["tests/test_x.py::test_one"],
        "preexisting_count": 0,
        "preexisting_first": [],
        "total": 10,
        "session": None,
        "task": "task-1",
        "record": "/tmp/demo/marker.done",
        "finished_at": NOW_DT - timedelta(seconds=10),
        "expires_at": NOW_DT + timedelta(hours=1),
    }
    data.update(overrides)
    return RunResult(**data)


async def test_run_loop_empty_and_30s_probe_15s_grace_exact_deadlines(
    ch: _ControlledSweeperHarness,
) -> None:
    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 15,
        },
    )
    # Empty workspace over 35 simulated minutes: zero full scans, zero wakes.
    await ch.run_until(2100.0)
    assert ch.children_scans == 0
    assert ch.owner_wakes == []
    assert ch.parent_notices == []
    assert ch.digests == []
    assert all(delay == 300.0 for _, delay in ch.sleeps)

    # Real _run() with 30s probe then 15s grace -> exact owner wake timing, zero full scans.
    ch.sleeps.clear()
    ch.probe_times.clear()
    parent = ch.store.create_conversation(title="mother")
    ch.arm_wait(parent=parent, status="waiting", age_s=30, wait_id="w-probe")

    def _flip_ended(mono_now: float, _wall: int) -> None:
        if mono_now >= 3130.0:
            ch.probe_status = "ended"
            ch.probe_detail = "file_present"

    ch.on_sleep = _flip_ended
    await ch.run_until(90.0)
    assert ch.children_scans == 0
    assert len(ch.probe_times) >= 2
    assert ch.probe_times[1] - ch.probe_times[0] == 30.0
    assert len(ch.owner_wakes) == 1
    assert ch.owner_wakes[0][0] == ch.probe_times[1] + 15.0
    assert ch.parent_notices == []


async def test_top_level_wait_probes_on_declaring_turn_idle_and_wakes_once(
    ch: _ControlledSweeperHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch.prefs.patch_namespace(
        "local", "child_idle", {"enabled": False, "waitEndedGraceSeconds": 15}
    )
    owner = ch.arm_wait(age_s=120)
    ch.arm_wait(wait_id="unrelated")
    ch.store.set_session_live_status(owner.id, "running")
    ch.probe_status, ch.probe_detail = "ended", "file_absent"
    sleeps: asyncio.Queue[float] = asyncio.Queue()

    async def pause(seconds: float) -> None:
        sleeps.put_nowait(seconds)
        await asyncio.Event().wait()

    ch.sweeper._sleep_fn = pause
    task = asyncio.create_task(ch.sweeper._run())
    try:
        await asyncio.wait_for(sleeps.get(), timeout=5)
        assert not ch.probe_times
        with monkeypatch.context() as patch:
            scans = []
            lookup = ch.store.list_label_values

            def count(key: str) -> dict[str, str]:
                scans.append(key)
                return lookup(key)

            patch.setattr(ch.store, "list_label_values", count)
            ch.store.set_session_live_status(owner.id, "idle")
            ch.sweeper.notify_session_idle(owner.id)
            assert await asyncio.wait_for(sleeps.get(), timeout=5) == 15
            # Repeated edges must not slide another wait's absolute deadline.
            other = ch.store.create_conversation(title="other")
            for elapsed in (14.5, 14.75):
                ch.mono = 1000.0 + elapsed
                ch.sweeper.watch_session_idle(other.id, wait_workspace=0)
                ch.sweeper.notify_session_idle(other.id)
                assert await asyncio.wait_for(sleeps.get(), timeout=5) == 15 - elapsed
            assert not scans
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert not ch.owner_wakes
    ch.now += 15
    await ch.sweeper._tick()
    await ch.sweeper._fast_tick()
    assert [wake[1] for wake in ch.owner_wakes] == [owner.id]
    assert "file_absent" in ch.owner_wakes[0][2]
    assert not ch.parent_notices


async def test_run_loop_staggered_3m_digest_30m_audit_and_60s_freeze(
    ch: _ControlledSweeperHarness,
) -> None:
    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": True,
            "idleThresholdSeconds": 1800,
            "mergeWindowSeconds": 1800,
            "minGapSeconds": 1800,
            "coverage": "summary",
            "normalBatchWindowSeconds": 180,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 15,
        },
    )
    m1 = ch.store.create_conversation(title="mother-1")
    m2 = ch.store.create_conversation(title="mother-2")
    c1 = ch.store.create_conversation(
        title="child-1", kind="sub_agent", parent_conversation_id=m1.id
    )
    c2 = ch.store.create_conversation(
        title="child-2", kind="sub_agent", parent_conversation_id=m2.id
    )
    ch.owned.update({m1.id, m2.id})
    scope = compute_auth_scope_key("alice@example.com")
    due1, off1 = compute_digest_due_at(0, m1.id, ch.now, 180)
    due2, off2 = compute_digest_due_at(0, m2.id, ch.now, 180)
    enqueue_digest_item(
        ch.store,
        m1.id,
        child_id=c1.id,
        task_id="t1",
        attempt_id="a1",
        occurred_at=ch.now,
        outcome="completed",
        detail_ref="r1",
        cancel_gen=0,
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=ch.now,
    )
    enqueue_digest_item(
        ch.store,
        m2.id,
        child_id=c2.id,
        task_id="t2",
        attempt_id="a2",
        occurred_at=ch.now,
        outcome="completed",
        detail_ref="r2",
        cancel_gen=0,
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=ch.now,
    )

    start_mono = ch.mono
    start_now = ch.now
    await ch.run_until(2100.0)
    # 3-min digests fire strictly on their staggered boundaries without triggering extra scans;
    # 30-min audit scans only at t=0 and t=1800s (2 total scans across 35 minutes).
    assert ch.children_scans == 2
    by_parent = {pid: mono_t for mono_t, pid, _text, _did in ch.digests}
    assert len(ch.digests) == 2
    assert by_parent[m1.id] == start_mono + (due1 - start_now)
    assert by_parent[m2.id] == start_mono + (due2 - start_now)
    assert off1 != off2 or by_parent[m1.id] == by_parent[m2.id]
    m1_after = ch.store.get_conversation(m1.id)
    assert m1_after is not None and CHECKIN_DIGEST_DUE_KEY not in m1_after.labels
    assert CHECKIN_LAST_LABEL not in m1_after.labels

    # Separate 60s freeze safety check keeps 60s full-sweep cadence (never stretched to 1800s).
    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": False,
            "freezeDefault": {
                "enabled": True,
                "checkIntervalSeconds": 60,
                "freezeThresholdSeconds": 60,
                "resumeOnce": False,
            },
        },
    )
    ch.children_scans = 0
    ch.sleeps.clear()
    await ch.run_until(180.0)
    assert ch.children_scans == 3


async def _drive_real_runner_and_relay(
    *,
    runner_app: FastAPI,
    server_store: SqlAlchemyConversationStore,
    session_id: str,
    event_data: dict[str, Any],
) -> bytes:
    """Create session, stream real ASGI GET /stream, POST /events, and relay real SSE bytes."""
    sse_chunks: list[bytes] = []
    heartbeat_seen = asyncio.Event()
    terminal_seen = asyncio.Event()
    disconnect_ev = asyncio.Event()
    stream_buf = bytearray()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/v1/sessions/{session_id}/stream",
        "raw_path": f"/v1/sessions/{session_id}/stream".encode(),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("runner", 80),
    }

    async def _receive() -> dict[str, Any]:
        await disconnect_ev.wait()
        return {"type": "http.disconnect"}

    async def _send(message: dict[str, Any]) -> None:
        if message["type"] != "http.response.body":
            return
        chunk = message.get("body") or b""
        if chunk:
            stream_buf.extend(chunk)
            while b"\n\n" in stream_buf:
                idx = stream_buf.index(b"\n\n")
                frame = bytes(stream_buf[: idx + 2])
                del stream_buf[: idx + 2]
                if b"session.heartbeat" in frame:
                    heartbeat_seen.set()
                    continue
                sse_chunks.append(frame)
                if (
                    b"response.completed" in frame
                    or b"response.failed" in frame
                    or b"response.cancelled" in frame
                ):
                    terminal_seen.set()
                    disconnect_ev.set()

    stream_task = asyncio.create_task(runner_app(scope, _receive, _send))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
        ) as runner_http:
            create_resp = await runner_http.post(
                "/v1/sessions",
                json={"session_id": session_id, "agent_id": "ag-worker-test"},
            )
            assert create_resp.status_code == 201, create_resp.text
            await asyncio.wait_for(heartbeat_seen.wait(), timeout=5.0)
            msg = {
                "type": "message",
                "role": "user",
                "agent_id": "ag-worker-test",
                "harness": "openai-agents",
                **event_data,
            }
            post_resp = await runner_http.post(f"/v1/sessions/{session_id}/events", json=msg)
            assert post_resp.status_code == 202, post_resp.text
            await asyncio.wait_for(terminal_seen.wait(), timeout=5.0)
    finally:
        disconnect_ev.set()
        stream_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stream_task

    payload = b"".join(sse_chunks) + b"data: [DONE]\n\n"

    class _StreamResp(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield payload

        async def aclose(self) -> None:
            return None

    async def _serve_stream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_StreamResp(),
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(_serve_stream)
    ) as relay_http:
        ready = asyncio.Event()
        await asyncio.wait_for(
            orchestration._relay_runner_stream_once(
                session_id, relay_http, server_store, ready, runner_id="runner-1"
            ),
            timeout=5.0,
        )
    return payload


async def test_real_receiver_exact_receipt_confirmation_and_negative_cases(
    ch: _ControlledSweeperHarness,
) -> None:
    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 15,
        },
    )
    parent = ch.store.create_conversation(title="mother")
    child = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-real")

    spec = AgentSpec(
        spec_version=1,
        name="worker-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "openai-agents"}),
    )

    async def _resolve(_aid: str, _sid: str | None = None) -> AgentSpec:
        return spec

    skip_ids: set[str] = set()

    def _frames(body: dict[str, Any]) -> list[str]:
        sid = str(body.get("input_stable_id") or "")
        rid = f"resp_{sid[:8] or 'x'}"
        if sid in skip_ids:
            return [
                _sse({"type": "response.created", "response": {"id": rid}}),
                _sse(
                    {
                        "type": "response.completed",
                        "response": {"id": rid, "status": "completed"},
                        "input_execution_skipped": True,
                    }
                ),
            ]
        return [
            _sse({"type": "response.created", "response": {"id": rid}}),
            _sse({"type": "response.in_progress", "response": {"id": rid}}),
            _sse(
                {
                    "type": "response.completed",
                    "response": {"id": rid, "status": "completed"},
                }
            ),
        ]

    mock_model = _ModelMockHarness(_frames)
    runner_app = create_runner_app(
        process_manager=_FakeProcessManager(mock_model),  # type: ignore[arg-type]
        spec_resolver=_resolve,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    # 1. Happy path: real _run() dispatches exact 32-hex stable_id -> real runner -> real relay.
    await ch.run_until(10.0)
    assert len(ch.owner_wakes) == 1
    _, woken_id, wake_text, attempt_id = ch.owner_wakes[0]
    assert woken_id == child.id
    exact_sid = owner_wake_stable_id(attempt_id)
    assert len(exact_sid) == 32
    before = ch.store.get_conversation(child.id)
    assert before is not None
    rec = decode_owner_wake_receipt(before.labels)
    assert rec is not None and rec.st == "dispatched" and rec.sid == exact_sid

    await _drive_real_runner_and_relay(
        runner_app=runner_app,
        server_store=ch.store,
        session_id=child.id,
        event_data={
            "role": "user",
            "content": [{"type": "input_text", "text": wake_text}],
            "stable_id": exact_sid,
        },
    )
    assert exact_sid in mock_model.seen_stable_ids
    assert any("wait w-real" in t for t in mock_model.seen_texts)
    after = ch.store.get_conversation(child.id)
    assert after is not None and WAIT_OWNER_WAKE_KEY not in after.labels
    assert ch.parent_notices == []

    # 2. Unrelated activity (different stable_id + RUNNING_SINCE/live_status/next_position churn)
    # MUST NOT confirm the dispatched wake receipt; after 120s emits one bounded parent fallback.
    child_unrel = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-unrel")
    await ch.run_until(10.0)
    unrel_attempt = ch.owner_wakes[-1][3]
    unrel_sid = owner_wake_stable_id(unrel_attempt)
    other_sid = "f" * 32
    ch.store.set_labels(child_unrel.id, {RUNNING_SINCE_LABEL_KEY: "999999"})
    ch.store.set_session_live_status(child_unrel.id, "running")
    ch.store.append(
        child_unrel.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp-other-1",
                data={"role": "user", "content": [{"type": "input_text", "text": "other"}]},
            ),
            NewConversationItem(
                type="message",
                response_id="resp-other-2",
                data={
                    "role": "assistant",
                    "agent": "worker-agent",
                    "content": [{"type": "output_text", "text": "reply"}],
                },
            ),
        ],
    )
    assert confirm_wake_turn_started(ch.store, child_unrel.id, other_sid) is False
    still_dispatched = ch.store.get_conversation(child_unrel.id)
    assert still_dispatched is not None
    u_rec = decode_owner_wake_receipt(still_dispatched.labels)
    assert u_rec is not None and u_rec.st == "dispatched" and u_rec.sid == unrel_sid

    await ch.run_until(WAIT_TURN_VERIFY_TIMEOUT_S + 5)
    assert len(ch.parent_notices) == 1
    assert "turn_unverified" in ch.parent_notices[0][2]
    assert len(ch.owner_wakes) == 2  # zero blind replay

    # 3. input_execution_skipped=True on matching stable_id does NOT confirm wake.
    child_skip = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-skip")
    await ch.run_until(10.0)
    skip_sid = owner_wake_stable_id(ch.owner_wakes[-1][3])
    skip_ids.add(skip_sid)
    await _drive_real_runner_and_relay(
        runner_app=runner_app,
        server_store=ch.store,
        session_id=child_skip.id,
        event_data={
            "role": "user",
            "content": [{"type": "input_text", "text": "wake skip"}],
            "stable_id": skip_sid,
        },
    )
    after_skip = ch.store.get_conversation(child_skip.id)
    assert after_skip is not None and WAIT_OWNER_WAKE_KEY in after_skip.labels
    await ch.run_until(WAIT_TURN_VERIFY_TIMEOUT_S + 5)
    assert len(ch.parent_notices) == 2
    assert "turn_unverified" in ch.parent_notices[1][2]


async def test_handover_expiry_cancel_failed_diagnostic_and_race(
    ch: _ControlledSweeperHarness,
) -> None:
    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {"enabled": False, "waitEndedGraceSeconds": 15, "waitFailedGraceSeconds": 15},
    )
    parent = ch.store.create_conversation(title="mother")

    # Handover mid-verification triggers immediate owner_replaced fallback (no 120s wait).
    child_ho = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-ho")
    await ch.run_until(10.0)
    ch.store.set_labels(child_ho.id, {SUCCEEDED_BY_LABEL_KEY: "conv_successor"})
    await ch.run_until(10.0)
    assert len(ch.parent_notices) == 1
    assert "owner_replaced" in ch.parent_notices[0][2]

    # Single-claim CAS race + expired lease -> uncertain -> bounded fallback without replay.
    child_race = ch.arm_wait(
        parent=parent, kind="process", status="failed", age_s=20, wait_id="w-rc"
    )
    sid = owner_wake_stable_id("ow:1")
    r1 = WaitOwnerWakeReceipt(
        id="w-rc",
        a="ow:1",
        st="claimed",
        at=ch.now,
        cl=ch.now + WAIT_OWNER_CLAIM_LEASE_S,
        rs="499000",
        sp=child_race.next_position or 0,
        sid=sid,
    )
    r2 = WaitOwnerWakeReceipt(
        id="w-rc",
        a="ow:2",
        st="claimed",
        at=ch.now,
        cl=ch.now + WAIT_OWNER_CLAIM_LEASE_S,
        rs="499000",
        sp=child_race.next_position or 0,
        sid=owner_wake_stable_id("ow:2"),
    )
    c1 = ch.store.mutate_wait_owner_wake_fenced(
        child_race.id,
        expected_spec_id="w-rc",
        expected_cancel_gen=0,
        expected_archive_rev=0,
        expected_settled_pos=child_race.next_position,
        expected_owner_wake_raw=None,
        new_owner_wake_raw=encode_owner_wake_receipt(r1),
    )
    c2 = ch.store.mutate_wait_owner_wake_fenced(
        child_race.id,
        expected_spec_id="w-rc",
        expected_cancel_gen=0,
        expected_archive_rev=0,
        expected_settled_pos=child_race.next_position,
        expected_owner_wake_raw=None,
        new_owner_wake_raw=encode_owner_wake_receipt(r2),
    )
    assert sorted([c1, c2]) == ["conflict", "ok"]
    await ch.run_until(WAIT_OWNER_CLAIM_LEASE_S + 5)
    after_exp = ch.store.get_conversation(child_race.id)
    assert after_exp is not None
    exp_rec = decode_owner_wake_receipt(after_exp.labels)
    assert exp_rec is not None and exp_rec.st == "uncertain"
    await ch.run_until(WAIT_TURN_VERIFY_TIMEOUT_S + 5)
    assert len(ch.parent_notices) == 2
    assert "owner_wake_uncertain" in ch.parent_notices[1][2]

    # Failed wait delivers diagnostic-only wake text (never instructs auto-retry).
    child_fail = ch.arm_wait(
        parent=parent, kind="process", status="failed", age_s=20, wait_id="w-fl"
    )
    await ch.run_until(10.0)
    assert ch.owner_wakes[-1][1] == child_fail.id
    assert "Do not blindly retry the failed command." in ch.owner_wakes[-1][2]


@pytest.mark.parametrize(
    "outcome",
    [
        "confirmed",
        "moved",
        "moved_before_send",
        "expired",
        "released",
        "lost_ack",
        "ambiguous_reply",
        "legacy_pending",
        "moved_in_admission",
        "duplicate",
        "review_replaced",
    ],
)
async def test_wait_first_repost_after_claim(ch: _ControlledSweeperHarness, outcome: str) -> None:
    owner = ch.arm_wait(status="ended", age_s=30)
    wake_sid = owner_wake_stable_id("ow:claim")
    claim = WaitOwnerWakeReceipt(
        id="wait-1",
        a="ow:claim",
        st="claimed",
        at=ch.now,
        cl=ch.now + WAIT_OWNER_CLAIM_LEASE_S,
        rs="499000",
        sp=owner.next_position or 0,
        sid=wake_sid,
    )
    ch.store.set_labels(owner.id, {WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(claim)})
    result = _test_result(session=owner.id)
    posts: list[tuple[str, str]] = []

    async def ready(*_args: Any, **_kwargs: Any) -> tuple[str, bool]:
        return "idle", True

    async def post(_request: Any, _session: str, event: Any, **_kwargs: Any) -> dict[str, bool]:
        posts.append((_session, event.data["stable_id"]))
        return {"queued": True}

    def service() -> TestRunNotices:
        return TestRunNotices(
            conversation_store=ch.store,
            owner_for=lambda _: OWNER,
            owns_parent=lambda _: True,
            true_state=ready,
            post_event=post,
            clock=lambda: ch.now,
        )

    async def submit(notices: TestRunNotices) -> list[str]:
        return await notices.receive(
            workspace_id=0, caller=OWNER, results=[result], received_at=ch.now
        )

    async def drain(notices: TestRunNotices) -> None:
        await notices.tick(None)
        await asyncio.gather(*notices._tasks.values())

    first = service()
    try:
        assert await submit(first) == []
        await drain(first)
        assert await submit(first) == []
        assert not posts
        if outcome in ("lost_ack", "ambiguous_reply", "moved_in_admission", "duplicate"):
            from omnigent.server.routes.sessions.routes_peer import register_peer_routes

            successor = ch.store.create_conversation(title="successor")
            sender_calls: list[str] = []

            async def send(
                _req: Any, session_id: str, body: Any, **_kwargs: Any
            ) -> dict[str, Any]:
                sender_calls.append(body.data["stable_id"])
                if outcome == "duplicate":
                    return {"queued": True}
                # A second replica can move the session while admission is pending.
                ch.store.reassign_live_children(
                    session_id, successor.id, "rotate", reverse_of=False, allow_empty=True
                )
                ch.store.update_succession("rotate", expected_phase="moved", phase="done")
                if outcome == "lost_ack":
                    raise TimeoutError("lost send acknowledgement")
                if outcome == "ambiguous_reply":
                    return {"reason": "notice_target_changed"}
                return {"queued": False, "reason": "notice_target_changed"}

            def sender():
                app = FastAPI()
                register_peer_routes(
                    app.router,
                    conversation_store=ch.store,
                    app_state=app.state,
                    runner_router=SimpleNamespace(runner_is_online=lambda _: True),
                    post_event_impl=send,
                )
                app.state.child_idle._app = app
                return app.state.child_idle._wake_wait_owner

            snapshot = ch.store.replace_runner_id(owner.id, "runner")
            attempted = await sender()(snapshot, "wake", claim.a)
            if outcome == "duplicate":
                assert attempted == "accepted"
                await sender()(snapshot, "duplicate", claim.a)
                assert confirm_wake_turn_started(ch.store, owner.id, wake_sid)
            elif outcome in ("lost_ack", "ambiguous_reply"):
                assert attempted == "uncertain"
            else:
                assert attempted == "rejected"
            assert sender_calls == [wake_sid]
        elif outcome == "review_replaced":
            from omnigent.server.owner_wake import WAIT_REVIEWING_KEY

            assert confirm_wake_turn_started(ch.store, owner.id, wake_sid)
            ch.store.delete_label(owner.id, WAIT_REVIEWING_KEY)
        elif outcome in ("confirmed", "moved", "moved_before_send", "legacy_pending"):
            if outcome == "legacy_pending":
                from omnigent.server.owner_wake import TRN_DISPOSITION_PREFIX

                key = TRN_DISPOSITION_PREFIX + trn_notice_stable_id(
                    result.run, result.environment_id
                )
                ch.store.set_labels(owner.id, {key: f"?{ch.now + 86400}:{wake_sid}"})
            if outcome in ("confirmed", "moved"):
                assert confirm_wake_turn_started(ch.store, owner.id, wake_sid)
            if outcome != "confirmed":
                from omnigent.server.session_succession import commit_succession_move

                successor = ch.store.create_conversation(title="successor")
                await commit_succession_move(
                    ch.store, owner.id, successor.id, "rotate", reverse_of=False, allow_empty=True
                )
                ch.store.update_succession("rotate", expected_phase="moved", phase="done")
                ch.store.update_conversation(owner.id, archived=True)
        elif outcome == "expired":
            ch.now += WAIT_OWNER_CLAIM_LEASE_S + 1
            await ch.sweeper._fast_tick()
            uncertain = decode_owner_wake_receipt(ch.store.get_conversation(owner.id).labels)
            assert uncertain is not None and uncertain.why == "owner_claim_expired"
        else:
            ch.store.delete_label(owner.id, WAIT_OWNER_WAKE_KEY)
    finally:
        await first.shutdown()

    # Reconstruct before any notice tick has observed the claim's outcome.
    restarted = service()
    try:
        assert await submit(restarted) == []
        await drain(restarted)
        if outcome == "expired":
            assert not posts and await submit(restarted) == []
            assert confirm_wake_turn_started(ch.store, owner.id, wake_sid)
            await drain(restarted)
        expected = []
        if outcome in ("released", "moved_before_send", "moved_in_admission"):
            recipient = owner.id if outcome == "released" else successor.id
            expected.append((recipient, trn_notice_stable_id(result.run, result.environment_id)))
        assert posts == expected
        ambiguous = outcome in ("lost_ack", "ambiguous_reply", "legacy_pending")
        assert await submit(restarted) == ([] if ambiguous else [result.run])
    finally:
        await restarted.shutdown()
    if outcome in ("moved_before_send", "moved_in_admission") or ambiguous:
        repost = service()
        try:
            await submit(repost)
            await drain(repost)
            assert posts == expected
            if ambiguous:
                assert await submit(repost) == []
        finally:
            await repost.shutdown()


async def test_real_host_spool_test_run_notices_and_wait_dedup(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/spool_trn.db"
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(title="mother")
    child = store.create_conversation(
        title="worker-spool",
        kind="sub_agent",
        parent_conversation_id=parent.id,
        labels={RUNNING_SINCE_LABEL_KEY: "1000"},
    )
    store.set_session_live_status(child.id, "idle")
    fresh = store.get_conversation(child.id)
    assert fresh is not None
    spec = FileWaitSpec(
        id="wait-trn-1",
        session_id=child.id,
        host_id=None,
        cwd="/opt/work/app/wt-a",
        summary="Wait for gate run-789",
        path="/tmp/demo/marker.done",
    )
    state = WaitState(
        id="wait-trn-1", status="ended", checked_at=100, since=100, settled_pos=fresh.next_position
    )
    lbls = encode_wait_spec_labels(spec)
    lbls[WAIT_META_KEY] = encode_wait_meta(spec)
    lbls[WAIT_STATE_KEY] = encode_wait_state(state)
    store.set_labels(child.id, lbls)

    # Real host test-results spool file parsed by read_result_spool.
    spool_dir = tmp_path / "run" / "test-results.d"
    spool_dir.mkdir(parents=True)
    now_wall = NOW_DT.timestamp()
    (spool_dir / "gate--run-789.json").write_text(
        json.dumps(
            {
                "version": 1,
                "run": "run-789",
                "environment": {"id": "fn", "label": "Test runner"},
                "label": "Gate check",
                "conclusion": "failed",
                "failed": {"count": 1, "first": ["tests/test_x.py::test_one"]},
                "total": 10,
                "session": child.id,
                "task": "task-1",
                "record": "/tmp/demo/marker.done",
                "finished_at": (NOW_DT - timedelta(seconds=10)).isoformat(),
                "expires_at": (NOW_DT + timedelta(hours=1)).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    parsed_map, expired = read_result_spool(tmp_path, now=now_wall)
    assert expired == []
    assert len(parsed_map) == 1
    _entry, spooled = next(iter(parsed_map.values()))
    assert wait_matches_test_run(spec, None, spooled) is True
    # False-positive resistance: shared cwd, short run id, or unrelated file must fail open.
    assert (
        wait_matches_test_run(
            spec,
            None,
            _test_result(run="1", record="/opt/work/app/wt-a"),
        )
        is False
    )
    assert (
        wait_matches_test_run(
            spec,
            None,
            _test_result(run="unrelated-run-999", record="/tmp/demo/other.done"),
        )
        is False
    )

    clock = SimpleNamespace(now=now_wall, error=None, result={"queued": True})
    posts: list[tuple[str, dict[str, Any]]] = []
    fallbacks: list[tuple[str, str]] = []

    async def _true_state(_s: Any, **_kw: Any) -> tuple[str, bool]:
        return "idle", True

    async def _post_event(_req: Any, sid: str, event: Any, **_kw: Any) -> Any:
        posts.append((sid, dict(event.data)))
        if clock.error is not None:
            raise clock.error
        return clock.result

    async def _fallback(target: Conversation, text: str) -> str:
        fallbacks.append((target.parent_conversation_id or "", text))
        return "accepted"

    notices = TestRunNotices(
        conversation_store=store,
        owner_for=lambda _c: OWNER,
        owns_parent=lambda _c: True,
        true_state=_true_state,
        post_event=_post_event,
        prefs_store=_PrefsAdapter(),
        clock=lambda: clock.now,
        parent_fallback=_fallback,
    )
    try:
        # Order 1: timeout writes exact 32-hex sid awaiting verify, never blind-replays,
        # and ignores unrelated position churn before falling back at 120s.
        clock.error = TimeoutError("lost ack")
        await notices.receive(
            workspace_id=0, caller=OWNER, results=[spooled], received_at=clock.now
        )
        await notices.tick(None)
        if notices._tasks:
            await asyncio.gather(*notices._tasks.values())
        assert len(posts) == 1
        expected_sid = trn_notice_stable_id(spooled.run, spooled.environment_id)
        assert posts[0][1]["stable_id"] == expected_sid
        assert confirm_wake_turn_started(store, child.id, "e" * 32) is False
        c_after = store.get_conversation(child.id)
        assert c_after is not None
        mk = trn_verify_key(spooled.run, spooled.environment_id)
        trec = decode_trn_verify_receipt(c_after.labels[mk])
        assert trec is not None and trec.st == "awaiting_turn_verify" and trec.sid == expected_sid
        wrec = decode_owner_wake_receipt(c_after.labels)
        assert wrec is not None and wrec.src == "test_run" and wrec.st == "uncertain"

        # Repeated delivery consumes without replaying owner.
        assert await notices.receive(
            workspace_id=0, caller=OWNER, results=[spooled], received_at=clock.now
        ) == [spooled.run]
        assert len(posts) == 1

        clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await notices.tick(None)
        assert len(posts) == 1
        assert len(fallbacks) == 1 and fallbacks[0][0] == parent.id
        assert "turn_unverified" in fallbacks[0][1]

        # session=None refusal consumes without notifying any session.
        assert await notices.receive(
            workspace_id=0,
            caller=OWNER,
            results=[_test_result(run="run-none", session=None)],
            received_at=clock.now,
        ) == ["run-none"]
        await notices.tick(None)
        assert len(posts) == 1

        # Exact matching input_stable_id clears verification marker without fallback.
        child2 = store.create_conversation(
            title="worker-trn-ok", kind="sub_agent", parent_conversation_id=parent.id
        )
        clock.error = None
        ok_res = _test_result(session=child2.id, run="run-ok", record="/tmp/demo/ok.done")
        await notices.receive(
            workspace_id=0, caller=OWNER, results=[ok_res], received_at=clock.now
        )
        await notices.tick(None)
        if notices._tasks:
            await asyncio.gather(*notices._tasks.values())
        ok_sid = trn_notice_stable_id(ok_res.run, ok_res.environment_id)
        assert confirm_wake_turn_started(store, child2.id, ok_sid) is True
        c2 = store.get_conversation(child2.id)
        assert (
            c2 is not None and trn_verify_key(ok_res.run, ok_res.environment_id) not in c2.labels
        )
        clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await notices.tick(None)
        assert len(fallbacks) == 1

        # Order 2: wait already claimed suppresses duplicate TestRunNotices turn.
        child3 = store.create_conversation(
            title="worker-3", kind="sub_agent", parent_conversation_id=parent.id
        )
        spec3 = FileWaitSpec(
            id="wait-trn-3",
            session_id=child3.id,
            host_id=None,
            cwd="/opt/work/app/wt-a",
            summary="Wait for run-900",
            path="/tmp/demo/r900.done",
        )
        l3 = encode_wait_spec_labels(spec3)
        l3[WAIT_META_KEY] = encode_wait_meta(spec3)
        l3[WAIT_OWNER_WAKE_KEY] = encode_owner_wake_receipt(
            WaitOwnerWakeReceipt(
                id="wait-trn-3",
                a="ow:9",
                st="dispatched",
                at=int(clock.now),
                cl=int(clock.now) + 120,
                rs=None,
                sp=0,
                src="wait",
                sid=owner_wake_stable_id("ow:9"),
            )
        )
        store.set_labels(child3.id, l3)
        before_posts = len(posts)
        wait_result = _test_result(session=child3.id, run="run-900", record="/tmp/demo/r900.done")
        await notices.receive(
            workspace_id=0,
            caller=OWNER,
            results=[wait_result],
            received_at=clock.now,
        )
        await notices.tick(None)
        if notices._tasks:
            await asyncio.gather(*notices._tasks.values())
        assert len(posts) == before_posts
        assert confirm_wake_turn_started(store, child3.id, owner_wake_stable_id("ow:9"))

        # Restart recovery: fresh TestRunNotices reconciles durable trn_pending marker
        # after timeout -> unverified + parent fallback without replaying original notice.
        child_rs = store.create_conversation(
            title="worker-restart", kind="sub_agent", parent_conversation_id=parent.id
        )
        rs_res = _test_result(session=child_rs.id, run="run-restart-1", record="/tmp/demo/rs.done")
        await notices.receive(
            workspace_id=0, caller=OWNER, results=[rs_res], received_at=clock.now
        )
        await notices.tick(None)
        if notices._tasks:
            await asyncio.gather(*notices._tasks.values())
        rs_posts = len(posts)
        rs_fallbacks = len(fallbacks)
        c_rs = store.get_conversation(child_rs.id)
        assert c_rs is not None and TRN_PENDING_INDEX_KEY in c_rs.labels

        restarted = TestRunNotices(
            conversation_store=store,
            owner_for=lambda _c: OWNER,
            owns_parent=lambda _c: True,
            true_state=_true_state,
            post_event=_post_event,
            prefs_store=_PrefsAdapter(),
            clock=lambda: clock.now,
            parent_fallback=_fallback,
        )
        try:
            # The host can repost after a restart before getting its consumption ACK.
            await restarted.receive(
                workspace_id=0, caller=OWNER, results=[rs_res, wait_result], received_at=clock.now
            )
            await restarted.tick(None)
            await asyncio.gather(*restarted._tasks.values())
            assert len(posts) == rs_posts
            assert await restarted.receive(
                workspace_id=0, caller=OWNER, results=[wait_result], received_at=clock.now
            ) == [wait_result.run]
            clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
            await restarted.tick(None)
            assert len(posts) == rs_posts
            assert len(fallbacks) == rs_fallbacks + 1
            assert "run-restart-1" in fallbacks[-1][1]
            c_rs_after = store.get_conversation(child_rs.id)
            assert c_rs_after is not None and TRN_PENDING_INDEX_KEY not in c_rs_after.labels
            rs_mk = trn_verify_key(rs_res.run, rs_res.environment_id)
            rs_dec = decode_trn_verify_receipt(c_rs_after.labels[rs_mk])
            assert rs_dec is not None and rs_dec.st == "unverified"
        finally:
            await restarted.shutdown()

        # Conditional GET /v1/sessions/{id}/wait surfaces owner_wake and test_run_verifications.
        top = store.create_conversation(title="top-worker")
        top_spec = FileWaitSpec(
            id="wait-top-1",
            session_id=top.id,
            host_id=None,
            cwd="/opt/work/app/wt-a",
            summary="Top wait",
            path="/tmp/demo/top.done",
        )
        top_labels = encode_wait_spec_labels(top_spec)
        top_labels[WAIT_META_KEY] = encode_wait_meta(top_spec)
        top_labels[WAIT_OWNER_WAKE_KEY] = encode_owner_wake_receipt(
            WaitOwnerWakeReceipt(
                id="wait-top-1",
                a="ow:top1",
                st="fallback",
                at=int(clock.now),
                cl=int(clock.now),
                rs=None,
                sp=0,
                src="wait",
                why="turn_unverified",
                sid=owner_wake_stable_id("ow:top1"),
            )
        )
        store.set_labels(top.id, top_labels)

        permissions = _RoutePermissionStore()
        permissions.add_grant(OWNER, parent.id, LEVEL_OWNER)
        permissions.add_grant(OWNER, child_rs.id, LEVEL_OWNER)
        permissions.add_grant(OWNER, top.id, LEVEL_OWNER)
        wait_app = FastAPI()
        wait_app.state.feature_flags = FeatureFlags()
        wait_app.state.conversation_store = store
        wait_app.state.permission_store = permissions
        wait_app.include_router(
            sessions_facade.create_sessions_router(
                conversation_store=store,
                agent_store=SimpleNamespace(get_agent=lambda _aid: None),  # type: ignore[arg-type]
                permission_store=permissions,  # type: ignore[arg-type]
                auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            ),
            prefix="/v1",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wait_app), base_url="http://test"
        ) as client:
            wresp = await client.get(
                f"/v1/sessions/{child_rs.id}/wait",
                headers={"X-Forwarded-Email": OWNER},
            )
            assert wresp.status_code == 200
            wjson = wresp.json()
            assert "test_run_verifications" in wjson
            assert wjson["test_run_verifications"][0]["run"] == "run-restart-1"
            assert wjson["test_run_verifications"][0]["st"] == "unverified"

            tresp = await client.get(
                f"/v1/sessions/{top.id}/wait",
                headers={"X-Forwarded-Email": OWNER},
            )
            assert tresp.status_code == 200
            tjson = tresp.json()
            assert tjson["owner_wake"]["id"] == "wait-top-1"
            assert tjson["owner_wake"]["why"] == "turn_unverified"
    finally:
        await notices.shutdown()


async def test_digest_async_changes_cancel_purge_and_uncertain_reconcile(
    ch: _ControlledSweeperHarness,
) -> None:
    ch.prefs.patch_namespace("local", "child_idle", {"normalBatchWindowSeconds": 180})
    parent = ch.store.create_conversation(title="mother")
    child_archived = ch.store.create_conversation(
        title="archived-child", kind="sub_agent", parent_conversation_id=parent.id
    )
    child_live = ch.store.create_conversation(
        title="live-child", kind="sub_agent", parent_conversation_id=parent.id
    )
    ch.owned.add(parent.id)
    scope = compute_auth_scope_key("alice@example.com")
    due, _ = compute_digest_due_at(0, parent.id, ch.now, 180)
    enqueue_digest_item(
        ch.store,
        parent.id,
        child_id=child_archived.id,
        task_id="t-gone",
        attempt_id="a-gone",
        occurred_at=ch.now,
        outcome="completed",
        detail_ref="r-gone",
        cancel_gen=0,
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=ch.now,
    )
    # Archive the child asynchronously BEFORE the digest boundary fires -> dropped, zero wake.
    ch.store.update_conversation(child_archived.id, archived=True)
    await ch.run_until(float(due - ch.now + 5))
    assert ch.digests == []
    p_empty = ch.store.get_conversation(parent.id)
    assert p_empty is not None and CHECKIN_DIGEST_DUE_KEY not in p_empty.labels

    # Concurrent arrival survives; uncertain delivery reconciles via 32-hex digest_stable_id.
    base_now = ch.now
    s1, _ = enqueue_digest_item(
        ch.store,
        parent.id,
        child_id=child_live.id,
        task_id="t1",
        attempt_id="a1",
        occurred_at=base_now,
        outcome="completed",
        detail_ref="r1",
        cancel_gen=1,
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=base_now,
    )
    claim_digest_batch(
        ch.store,
        parent.id,
        auth_scope_key=scope,
        delivery_id="dg:win1",
        max_seq=s1,
        parent_cancel_gen=1,
    )
    s2, _ = enqueue_digest_item(
        ch.store,
        parent.id,
        child_id=child_live.id,
        task_id="t2",
        attempt_id="a2",
        occurred_at=base_now + 1,
        outcome="completed",
        detail_ref="r2",
        cancel_gen=1,
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=base_now + 1,
    )
    settle_digest_batch(
        ch.store,
        parent.id,
        "dg:win1",
        "accepted",
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=base_now + 2,
    )
    fresh = ch.store.get_conversation(parent.id)
    assert fresh is not None
    rem = [
        decode_digest_item(fresh.labels[k])
        for k in fresh.labels
        if k.startswith(CHECKIN_DIGEST_ITEM_PREFIX)
    ]
    assert len(rem) == 1 and rem[0] is not None and rem[0].q == s2

    claim_digest_batch(
        ch.store, parent.id, auth_scope_key=scope, delivery_id="dg:win2", parent_cancel_gen=1
    )
    settle_digest_batch(
        ch.store,
        parent.id,
        "dg:win2",
        "uncertain",
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=base_now + 5,
    )
    assert (
        reconcile_uncertain_digest_items(
            ch.store,
            parent.id,
            transcript_stable_ids=[digest_stable_id("dg:win2")],
        )
        == []
    )
    after_rec = ch.store.get_conversation(parent.id)
    assert after_rec is not None and CHECKIN_DIGEST_DUE_KEY not in after_rec.labels

    # Cancel purges stale generation rows while preserving monotonic dg.seq.
    enqueue_digest_item(
        ch.store,
        parent.id,
        child_id=child_live.id,
        task_id="t3",
        attempt_id="a3",
        occurred_at=base_now + 10,
        outcome="completed",
        detail_ref="r3",
        cancel_gen=1,
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=base_now + 10,
    )
    p_now = ch.store.get_conversation(parent.id)
    assert p_now is not None
    chg = purge_cancelled_digest_items(p_now.labels, min_cancel_gen=2)
    assert CHECKIN_DIGEST_DUE_KEY in chg.deletes
    assert CHECKIN_DIGEST_SEQ_KEY not in chg.deletes

    # Standalone uncertain reconciliation surfaces once after 120s with NO subsequent child event.
    ch.digests.clear()
    ch.store.mutate_label_group(
        parent.id,
        "omnigent.checkin.",
        lambda cur: purge_cancelled_digest_items(cur, min_cancel_gen=99),
    )
    unc_now = ch.now
    enqueue_digest_item(
        ch.store,
        parent.id,
        child_id=child_live.id,
        task_id="t-unc",
        attempt_id="a-unc",
        occurred_at=unc_now,
        outcome="completed",
        detail_ref="r-unc",
        cancel_gen=0,
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=unc_now,
    )
    claim_digest_batch(
        ch.store, parent.id, auth_scope_key=scope, delivery_id="dg:unc", parent_cancel_gen=0
    )
    settle_digest_batch(
        ch.store,
        parent.id,
        "dg:unc",
        "uncertain",
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=unc_now,
    )
    await ch.run_until(WAIT_TURN_VERIFY_TIMEOUT_S + 5)
    assert len(ch.digests) == 1
    assert "uncertain child completion digest reconciliation" in ch.digests[0][2]
    assert "t-unc" in ch.digests[0][2]
    p_rec = ch.store.get_conversation(parent.id)
    assert p_rec is not None and CHECKIN_DIGEST_DUE_KEY not in p_rec.labels

    # Disabling batching (window=0) drains already-buffered items immediately.
    ch.digests.clear()
    enqueue_digest_item(
        ch.store,
        parent.id,
        child_id=child_live.id,
        task_id="t-drain",
        attempt_id="a-drain",
        occurred_at=ch.now,
        outcome="completed",
        detail_ref="r-drain",
        cancel_gen=0,
        auth_scope_key=scope,
        workspace_id=0,
        window_s=180,
        now=ch.now,
    )
    ch.prefs.patch_namespace("local", "child_idle", {"normalBatchWindowSeconds": 0})
    await ch.run_until(5.0)
    assert len(ch.digests) == 1 and "t-drain" in ch.digests[0][2]
    p_dr = ch.store.get_conversation(parent.id)
    assert p_dr is not None and CHECKIN_DIGEST_DUE_KEY not in p_dr.labels

    # Worst-case encode_digest_item fits <= 256 chars and 49th item pulls due to now.
    worst = DigestItem(
        q=99999,
        c="c" * 40,
        k="k" * 36,
        a="a" * 36,
        t=1_700_000_000,
        o="completed",
        r="r" * 40,
        g=99,
        s="s" * 24,
        u=True,
        d="dg:12345678901234567890",
    )
    assert len(encode_digest_item(worst)) <= 256
    now_fill = ch.now
    last_due = now_fill + 180
    for idx in range(50):
        _seq, last_due = enqueue_digest_item(
            ch.store,
            parent.id,
            child_id=child_live.id,
            task_id=f"t-{idx}",
            attempt_id=f"a-{idx}",
            occurred_at=now_fill,
            outcome="completed",
            detail_ref=f"r-{idx}",
            cancel_gen=0,
            auth_scope_key=scope,
            workspace_id=0,
            window_s=180,
            now=now_fill,
        )
    assert last_due == now_fill

    # Succession drops dg.* and trn.* labels cleanly.
    from omnigent.stores.conversation_store.sqlalchemy_store import _transfer_checkin_labels

    succ = ch.store.create_conversation(title="mother-succ")
    with ch.store._session("test_transfer_checkin_labels") as session:
        _transfer_checkin_labels(session, parent.id, succ.id, now_fill)
        session.commit()
    succ_after = ch.store.get_conversation(succ.id)
    assert succ_after is not None
    assert not any(
        k.startswith(("omnigent.checkin.dg.", "omnigent.checkin.trn.")) for k in succ_after.labels
    )


async def test_routes_events_three_lane_isolation_and_preserve_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_uri = f"sqlite:///{tmp_path}/routes_three_lane.db"
    store = SqlAlchemyConversationStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    prefs.patch_namespace(OWNER, "child_idle", {"normalBatchWindowSeconds": 180})
    permissions = _RoutePermissionStore()
    parent = store.create_conversation(title="mother", runner_id="runner-test")
    child_ok = store.create_conversation(
        title="child-ok", kind="sub_agent", parent_conversation_id=parent.id
    )
    child_fail = store.create_conversation(
        title="child-fail", kind="sub_agent", parent_conversation_id=parent.id
    )
    child_later = store.create_conversation(
        title="child-later", kind="sub_agent", parent_conversation_id=parent.id
    )
    child_elicit = store.create_conversation(
        title="child-elicit", kind="sub_agent", parent_conversation_id=parent.id
    )
    permissions.add_grant(OWNER, parent.id, LEVEL_OWNER)

    token = "tok-runner-test"
    nudged = {"count": 0}
    app = FastAPI()
    app.state.feature_flags = FeatureFlags()
    app.state.user_preferences_store = prefs
    app.state.conversation_store = store
    app.state.permission_store = permissions
    app.state.child_idle = SimpleNamespace(
        nudge=lambda: nudged.__setitem__("count", nudged["count"] + 1)
    )
    app.state.standing_approval_service = SimpleNamespace(first_message=lambda _conv, body: body)
    app.include_router(
        sessions_facade.create_sessions_router(
            conversation_store=store,
            agent_store=SimpleNamespace(get_agent=lambda _aid: None),  # type: ignore[arg-type]
            permission_store=permissions,  # type: ignore[arg-type]
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            runner_tunnel_tokens=frozenset({token}),
        ),
        prefix="/v1",
    )

    dispatched: list[dict[str, Any]] = []
    dispatch_outcome: dict[str, Any] = {"forwarded": True, "on_dispatch": None}

    async def _fake_dispatch(_sid: str, _conv: Any, body: Any, *_args: Any, **_kwargs: Any) -> Any:
        dispatched.append(dict(body.data))
        cb = dispatch_outcome.get("on_dispatch")
        if callable(cb):
            dispatch_outcome["on_dispatch"] = None
            cb()
        return SimpleNamespace(
            forwarded=bool(dispatch_outcome["forwarded"]),
            item_id=f"item-{len(dispatched)}",
            delivery_outcome=None,
            native_receipt_pending=False,
            response_id=None,
            turn_id=None,
            pending_id=None,
            rejected=None,
        )

    async def _fake_runner_client(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace()

    async def _noop_relay(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(sessions_facade, "_get_runner_client", _fake_runner_client)
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", _noop_relay)
    monkeypatch.setattr(sessions_facade, "_dispatch_session_event_to_runner", _fake_dispatch)

    headers = {"X-Forwarded-Email": OWNER, RUNNER_TUNNEL_TOKEN_HEADER: token}
    pending_elicitations.reset_for_tests()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            url = f"/v1/sessions/{parent.id}/events"

            # Lane 3: ordinary completion buffered with zero immediate dispatch + sweeper nudge.
            r_ok = await client.post(
                url,
                headers=headers,
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "[System: sub-agent child-ok completed]",
                            }
                        ],
                        "subagent_wake_meta": {
                            "child_id": child_ok.id,
                            "work_id": "work-1",
                            "attempt_id": "att-1",
                            "occurred_at": 500_000,
                            "status": "completed",
                            "detail_ref": "det-1",
                            "has_deferred_approvals": False,
                        },
                    },
                },
            )
            assert r_ok.status_code == 202, r_ok.text
            body_ok = r_ok.json()
            assert body_ok["batched"] is True and body_ok["forwarded"] is False
            assert dispatched == []
            assert nudged["count"] == 1
            p1 = store.get_conversation(parent.id)
            assert p1 is not None
            hdr_initial = decode_digest_header(p1.labels.get(CHECKIN_DIGEST_DUE_KEY))
            assert hdr_initial is not None
            scheduled_due = hdr_initial.due

            # Lane 1a/1b: deferred approval and pending child elicitation bypass batching.
            r_def = await client.post(
                url,
                headers=headers,
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "[System: approval required]"}],
                        "subagent_wake_meta": {
                            "child_id": child_ok.id,
                            "work_id": "work-def",
                            "attempt_id": "att-def",
                            "occurred_at": 500_001,
                            "status": "completed",
                            "detail_ref": "det-def",
                            "has_deferred_approvals": True,
                        },
                    },
                },
            )
            assert r_def.status_code == 202 and "stable_id" not in dispatched[0]

            monkeypatch.setattr(
                pending_elicitations,
                "snapshot_for",
                lambda cid: [{"id": "el-1"}] if cid == child_elicit.id else [],
            )
            r_el = await client.post(
                url,
                headers=headers,
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "[System: sub-agent child-elicit failed]",
                            }
                        ],
                        "subagent_wake_meta": {
                            "child_id": child_elicit.id,
                            "work_id": "work-el",
                            "attempt_id": "att-el",
                            "occurred_at": 500_002,
                            "status": "failed",
                            "detail_ref": "det-el",
                            "has_deferred_approvals": False,
                        },
                    },
                },
            )
            assert r_el.status_code == 202 and "stable_id" not in dispatched[1]

            # Lane 2 (rejected via forwarded=False): restores item and keeps 3-min boundary.
            dispatch_outcome["forwarded"] = False
            r_rej = await client.post(
                url,
                headers=headers,
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "[System: sub-agent child-fail failed]"}
                        ],
                        "subagent_wake_meta": {
                            "child_id": child_fail.id,
                            "work_id": "work-f1",
                            "attempt_id": "att-f1",
                            "occurred_at": 500_003,
                            "status": "failed",
                            "detail_ref": "det-f1",
                            "has_deferred_approvals": False,
                        },
                    },
                },
            )
            assert r_rej.status_code == 202 and r_rej.json()["forwarded"] is False
            rej_sid = str(dispatched[2].get("stable_id", ""))
            assert len(rej_sid) == 32 and all(ch in "0123456789abcdef" for ch in rej_sid)
            p_after_rej = store.get_conversation(parent.id)
            assert p_after_rej is not None
            hdr_after_rej = decode_digest_header(p_after_rej.labels.get(CHECKIN_DIGEST_DUE_KEY))
            assert hdr_after_rej is not None and hdr_after_rej.due >= scheduled_due
            restored = [
                decode_digest_item(p_after_rej.labels[k])
                for k in p_after_rej.labels
                if k.startswith(CHECKIN_DIGEST_ITEM_PREFIX)
            ]
            assert len(restored) == 1 and restored[0] is not None and restored[0].d is None

            # Lane 2 (accepted): piggybacks seq <= W, leaves concurrent arrival seq > W pending.
            scope = compute_auth_scope_key(OWNER, "standard")
            late_seq: list[int] = []

            def _arrive_mid_dispatch() -> None:
                seq, _ = enqueue_digest_item(
                    store,
                    parent.id,
                    child_id=child_later.id,
                    task_id="work-late",
                    attempt_id="att-late",
                    occurred_at=500_005,
                    outcome="completed",
                    detail_ref="det-late",
                    cancel_gen=0,
                    auth_scope_key=scope,
                    workspace_id=0,
                    window_s=180,
                    now=int(hdr_after_rej.due) - 10,
                )
                late_seq.append(seq)

            dispatch_outcome["forwarded"] = True
            dispatch_outcome["on_dispatch"] = _arrive_mid_dispatch
            r_acc = await client.post(
                url,
                headers=headers,
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "[System: sub-agent child-fail blocked]",
                            }
                        ],
                        "subagent_wake_meta": {
                            "child_id": child_fail.id,
                            "work_id": "work-f2",
                            "attempt_id": "att-f2",
                            "occurred_at": 500_004,
                            "status": "failed",
                            "detail_ref": "det-f2",
                            "has_deferred_approvals": False,
                        },
                    },
                },
            )
            assert r_acc.status_code == 202 and r_acc.json()["forwarded"] is True
            piggy_text = dispatched[3]["content"][0]["text"]
            assert "work-1" in piggy_text and "work-late" not in piggy_text
            p_final = store.get_conversation(parent.id)
            assert p_final is not None
            remaining = [
                decode_digest_item(p_final.labels[k])
                for k in p_final.labels
                if k.startswith(CHECKIN_DIGEST_ITEM_PREFIX)
            ]
            assert len(remaining) == 1 and remaining[0] is not None
            assert remaining[0].q == late_seq[0] and remaining[0].d is None and not remaining[0].u
    finally:
        pending_elicitations.reset_for_tests()


def test_settings_defaults_validation_and_digest_text_fields() -> None:
    defaults = parse_child_idle_settings({})
    assert defaults.normal_batch_window_s == 0
    assert defaults.wait_owner_resume_enabled is True
    assert defaults.wait_probe_interval_s == 120
    assert defaults.wait_ended_grace_s == 180
    assert defaults.wait_failed_grace_s == 60
    assert defaults.min_gap_s == 3600

    custom = parse_child_idle_settings(
        {
            "normalBatchWindowSeconds": 180,
            "minGapSeconds": 1800,
            "waitOwnerResumeEnabled": False,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 15,
        }
    )
    assert custom.normal_batch_window_s == 180
    assert custom.min_gap_s == 1800
    assert custom.wait_owner_resume_enabled is False
    assert custom.wait_probe_interval_s == 30
    assert custom.wait_ended_grace_s == 15
    assert custom.wait_failed_grace_s == 15

    with pytest.raises(UserPreferencesValidationError):
        parse_child_idle_settings({"normalBatchWindowSeconds": 4000})
    with pytest.raises(UserPreferencesValidationError):
        parse_child_idle_settings({"waitProbeIntervalSeconds": 5})

    lines = build_digest_text([], delivery_id="dg:x", overflow_count=2).splitlines()
    assert lines[0].startswith("[System: child completion digest")
    assert "(batch dg:x)" in lines[0]
    assert "Overflow: 2 older ordinary completion(s) omitted" in lines[-1]
    assert TRN_VERIFY_PREFIX.startswith("omnigent.checkin.")


async def test_review_round1_regressions(
    ch: _ControlledSweeperHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.owner_wake import (
        TRN_VERIFY_MAX_PER_SESSION,
        TestRunVerifyReceipt,
        encode_trn_verify_receipt,
    )
    from omnigent.stores.conversation_store import DetachedCard
    from omnigent.stores.conversation_store.sqlalchemy_store import _transfer_checkin_labels

    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 15,
        },
    )
    parent = ch.store.create_conversation(title="mother-r1")

    # 1. Expired claimed receipt with drifted next_position still advances to uncertain.
    c_drift = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-drift")
    expired_claim = WaitOwnerWakeReceipt(
        id="w-drift",
        a="ow:dr1",
        st="claimed",
        at=ch.now - 100,
        cl=ch.now - 10,
        rs="499000",
        sp=c_drift.next_position or 0,
        sid=owner_wake_stable_id("ow:dr1"),
    )
    ch.store.set_labels(
        c_drift.id, {WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(expired_claim)}
    )
    ch.store.append(
        c_drift.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp-drift",
                data={"role": "user", "content": [{"type": "input_text", "text": "drift"}]},
            )
        ],
    )
    await ch.run_until(5.0)
    dr_after = ch.store.get_conversation(c_drift.id)
    assert dr_after is not None
    dr_rec = decode_owner_wake_receipt(dr_after.labels)
    assert dr_rec is not None and dr_rec.st == "uncertain"

    # 2. Transient "deferred" wake outcome releases the claim instead of finalizing fallback.
    c_def = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-def")
    ch.owner_wake_outcome = "deferred"
    ch.parent_notices.clear()
    await ch.run_until(5.0)
    def_after = ch.store.get_conversation(c_def.id)
    assert def_after is not None and WAIT_OWNER_WAKE_KEY not in def_after.labels
    assert not any(c_def.id in text for _, _, text in ch.parent_notices)
    ch.owner_wake_outcome = "accepted"
    ch.sweeper._clear_wait_labels(c_drift.id)
    ch.sweeper._clear_wait_labels(c_def.id)

    # 3. Deferred fallback retry: parent busy/deferred retains retry: and delivers once next tick.
    c_fb = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-fb-retry")
    ch.store.set_labels(c_fb.id, {SUCCEEDED_BY_LABEL_KEY: "conv_succ_r1"})
    post_calls: list[str] = []
    outcomes: list[NoticeOutcome] = ["deferred", "accepted"]

    async def _flaky_post_notice(pid: str, text: str, _claim: str) -> NoticeOutcome:
        post_calls.append(f"{pid}:{text[:20]}")
        return outcomes.pop(0) if outcomes else "accepted"

    orig_post = ch.sweeper._post_notice
    ch.sweeper._post_notice = _flaky_post_notice  # type: ignore[method-assign]
    await ch.run_until(5.0)
    fb_mid = ch.store.get_conversation(c_fb.id)
    assert fb_mid is not None
    fb_rec = decode_owner_wake_receipt(fb_mid.labels)
    assert fb_rec is not None and fb_rec.st == "fallback" and fb_rec.why.startswith("retry:")
    assert len(post_calls) == 1
    await ch.run_until(35.0)
    fb_done = ch.store.get_conversation(c_fb.id)
    assert fb_done is not None
    fb_rec2 = decode_owner_wake_receipt(fb_done.labels)
    assert fb_rec2 is not None and fb_rec2.st == "fallback"
    assert not fb_rec2.why.startswith("retry:")
    assert len(post_calls) == 2
    ch.sweeper._post_notice = orig_post  # type: ignore[method-assign]

    # 4. Viewer strip and succession transfer drop omnigent.checkin.trn_pending.
    ch.store.set_labels(
        parent.id,
        {
            TRN_PENDING_INDEX_KEY: str(ch.now),
            f"{TRN_VERIFY_PREFIX}ab12cd34": encode_trn_verify_receipt(
                TestRunVerifyReceipt(
                    run="run-strip",
                    env="fn",
                    st="awaiting_turn_verify",
                    at=ch.now,
                    rs=None,
                    sp=0,
                    sid=trn_notice_stable_id("run-strip", "fn"),
                )
            ),
        },
    )
    p_strip = ch.store.get_conversation(parent.id)
    assert p_strip is not None
    cleaned = orchestration._labels_for_viewer(dict(p_strip.labels), "alice@example.com")
    assert TRN_PENDING_INDEX_KEY not in cleaned
    assert not any(k.startswith(TRN_VERIFY_PREFIX) for k in cleaned)
    succ = ch.store.create_conversation(title="mother-succ-r1")
    with ch.store._session("test_transfer_trn_pending") as session:
        _transfer_checkin_labels(session, parent.id, succ.id, ch.now)
        session.commit()
    succ_after = ch.store.get_conversation(succ.id)
    assert succ_after is not None and TRN_PENDING_INDEX_KEY not in succ_after.labels

    # 5. TestRunNotices denied=True releases wait claim, marker-cap skips dispatch,
    # deferred parent_fallback retries before unverified, and matched timeout falls back once.
    db_trn = f"sqlite:///{tmp_path}/r1_trn.db"
    tstore = SqlAlchemyConversationStore(db_trn)
    tp = tstore.create_conversation(title="trn-mother")
    tc = tstore.create_conversation(
        title="trn-child", kind="sub_agent", parent_conversation_id=tp.id
    )
    spec_t = FileWaitSpec(
        id="wait-denied-1",
        session_id=tc.id,
        host_id=None,
        cwd="/opt/work/app/wt-a",
        summary="Wait run-den-1",
        path="/tmp/demo/den1.done",
    )
    lbls_t = encode_wait_spec_labels(spec_t)
    lbls_t[WAIT_META_KEY] = encode_wait_meta(spec_t)
    lbls_t[WAIT_STATE_KEY] = encode_wait_state(
        WaitState(id="wait-denied-1", status="ended", checked_at=100, since=100, settled_pos=0)
    )
    tstore.set_labels(tc.id, lbls_t)
    clock = SimpleNamespace(now=NOW_DT.timestamp(), post_ret={"denied": True}, fb_ret="deferred")
    tposts: list[str] = []
    tfbs: list[str] = []

    async def _t_true_state(_s: Any, **_kw: Any) -> tuple[str, bool]:
        return "idle", True

    async def _t_post(_req: Any, sid: str, _ev: Any, **_kw: Any) -> Any:
        tposts.append(sid)
        if isinstance(clock.post_ret, Exception):
            raise clock.post_ret
        return clock.post_ret

    async def _t_fb(_target: Conversation, text: str) -> str:
        tfbs.append(text)
        return clock.fb_ret

    notices = TestRunNotices(
        conversation_store=tstore,
        owner_for=lambda _c: OWNER,
        owns_parent=lambda _c: True,
        true_state=_t_true_state,
        post_event=_t_post,
        prefs_store=_PrefsAdapter(),
        clock=lambda: clock.now,
        parent_fallback=_t_fb,
    )
    try:
        # 5a. denied=True releases claimed wait receipt.
        await notices.receive(
            workspace_id=0,
            caller=OWNER,
            results=[_test_result(session=tc.id, run="run-den-1", record="/tmp/demo/den1.done")],
            received_at=clock.now,
        )
        await notices.tick(None)
        if notices._tasks:
            await asyncio.gather(*notices._tasks.values())
        tc_after = tstore.get_conversation(tc.id)
        assert tc_after is not None and WAIT_OWNER_WAKE_KEY not in tc_after.labels

        # 5b. Marker cap hit skips dispatching & registering _awaiting_verify.
        c_cap = tstore.create_conversation(
            title="trn-cap", kind="sub_agent", parent_conversation_id=tp.id
        )
        cap_labels = {
            f"{TRN_VERIFY_PREFIX}0000000{i:x}": encode_trn_verify_receipt(
                TestRunVerifyReceipt(
                    run=f"cap-{i}",
                    env="fn",
                    st="awaiting_turn_verify",
                    at=int(clock.now),
                    rs=None,
                    sp=0,
                    sid=trn_notice_stable_id(f"cap-{i}", "fn"),
                )
            )
            for i in range(TRN_VERIFY_MAX_PER_SESSION)
        }
        tstore.set_labels(c_cap.id, cap_labels)
        clock.post_ret = {"queued": True}
        before_cap_posts = len(tposts)
        await notices.receive(
            workspace_id=0,
            caller=OWNER,
            results=[_test_result(session=c_cap.id, run="run-cap-11", record="/tmp/demo/c11")],
            received_at=clock.now,
        )
        await notices.tick(None)
        if notices._tasks:
            await asyncio.gather(*notices._tasks.values())
        assert len(tposts) == before_cap_posts

        # 5c. Deferred fallback keeps awaiting_turn_verify until next accepted retry.
        c_d = tstore.create_conversation(
            title="trn-def-fb", kind="sub_agent", parent_conversation_id=tp.id
        )
        clock.post_ret = TimeoutError("lost")
        clock.fb_ret = "deferred"
        await notices.receive(
            workspace_id=0,
            caller=OWNER,
            results=[_test_result(session=c_d.id, run="run-fb-1", record="/tmp/demo/fb1")],
            received_at=clock.now,
        )
        await notices.tick(None)
        if notices._tasks:
            await asyncio.gather(*notices._tasks.values())
        clock.now += WAIT_TURN_VERIFY_TIMEOUT_S + 1
        await notices.tick(None)
        mk_d = trn_verify_key("run-fb-1", "fn")
        cd_mid = tstore.get_conversation(c_d.id)
        assert cd_mid is not None
        dec_mid = decode_trn_verify_receipt(cd_mid.labels[mk_d])
        assert dec_mid is not None and dec_mid.st == "awaiting_turn_verify"
        clock.fb_ret = "accepted"
        await notices.tick(None)
        cd_done = tstore.get_conversation(c_d.id)
        assert cd_done is not None
        dec_done = decode_trn_verify_receipt(cd_done.labels[mk_d])
        assert dec_done is not None and dec_done.st == "unverified"
    finally:
        await notices.shutdown()

    # 6. Detached approval card blocks Lane 3 batching and admin != standard scope keys.
    assert compute_auth_scope_key(OWNER, "admin", workspace_id=0) != compute_auth_scope_key(
        OWNER, "standard", workspace_id=0
    )
    db_lane = f"sqlite:///{tmp_path}/r1_lane.db"
    lstore = SqlAlchemyConversationStore(db_lane)
    lprefs = SqlAlchemyUserPreferencesStore(db_lane)
    lprefs.patch_namespace(OWNER, "child_idle", {"normalBatchWindowSeconds": 180})
    lperms = _RoutePermissionStore()
    lp = lstore.create_conversation(title="lane-mother", runner_id="runner-r1")
    lc = lstore.create_conversation(
        title="lane-child", kind="sub_agent", parent_conversation_id=lp.id
    )
    lperms.add_grant(OWNER, lp.id, LEVEL_OWNER)
    lstore.add_detached_card(
        DetachedCard(
            elicitation_id="el-det-1",
            session_id=lc.id,
            kind="approval",
            state="pending",
            mirror=False,
            params={},
            payload={"action": "Approve tool"},
            grant_key=None,
            verdict=None,
            delivery_text=None,
            expires_at=int(datetime.now(UTC).timestamp()) + 3600,
            created_at=int(datetime.now(UTC).timestamp()),
        )
    )
    monkeypatch.setattr(lstore, "list_detached_cards", lambda: pytest.fail("workspace-wide read"))
    lapp = FastAPI()
    lapp.state.feature_flags = FeatureFlags()
    lapp.state.user_preferences_store = lprefs
    lapp.state.conversation_store = lstore
    lapp.state.permission_store = lperms
    lapp.state.standing_approval_service = SimpleNamespace(first_message=lambda _c, b: b)
    lapp.include_router(
        sessions_facade.create_sessions_router(
            conversation_store=lstore,
            agent_store=SimpleNamespace(get_agent=lambda _aid: None),  # type: ignore[arg-type]
            permission_store=lperms,  # type: ignore[arg-type]
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            runner_tunnel_tokens=frozenset({"tok-r1"}),
        ),
        prefix="/v1",
    )
    ldispatched: list[dict[str, Any]] = []

    async def _fake_disp(_sid: str, _conv: Any, body: Any, *_a: Any, **_kw: Any) -> Any:
        ldispatched.append(dict(body.data))
        return SimpleNamespace(
            forwarded=True,
            item_id="it-1",
            delivery_outcome=None,
            native_receipt_pending=False,
            response_id=None,
            turn_id=None,
            pending_id=None,
            rejected=None,
        )

    async def _fake_rc(*_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace()

    async def _noop(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(sessions_facade, "_get_runner_client", _fake_rc)
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", _noop)
    monkeypatch.setattr(sessions_facade, "_dispatch_session_event_to_runner", _fake_disp)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=lapp), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/v1/sessions/{lp.id}/events",
            headers={"X-Forwarded-Email": OWNER, RUNNER_TUNNEL_TOKEN_HEADER: "tok-r1"},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "[System: child done]"}],
                    "subagent_wake_meta": {
                        "child_id": lc.id,
                        "work_id": "w-det",
                        "attempt_id": "a-det",
                        "occurred_at": 500_000,
                        "status": "completed",
                        "detail_ref": "d-det",
                        "has_deferred_approvals": False,
                    },
                },
            },
        )
        assert resp.status_code == 202 and resp.json()["forwarded"] is True
        assert len(ldispatched) == 1


async def test_review_round2_offline_and_matched_trn_key(
    ch: _ControlledSweeperHarness, tmp_path: Path
) -> None:
    from omnigent.server.owner_wake import TestRunVerifyReceipt, encode_trn_verify_receipt

    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 15,
        },
    )
    parent = ch.store.create_conversation(title="mother-r2")

    # 1. Pre-send transient owner_offline flips between claim and dispatch -> release claim
    # (never finalize premature fallback before the durable 120s unclaimed deadline).
    c_off = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-r2-off")
    orig_owns = ch.sweeper._owns_parent
    calls = {"n": 0}

    def _drop_on_presend(conv: Conversation) -> bool:
        if conv.id == c_off.id:
            calls["n"] += 1
            # Owned during both pre-claim checks; disconnected right before send.
            return calls["n"] <= 2
        return orig_owns(conv)

    ch.sweeper._owns_parent = _drop_on_presend  # type: ignore[method-assign]
    await ch.run_until(5.0)
    assert calls["n"] >= 3
    off_after = ch.store.get_conversation(c_off.id)
    assert off_after is not None and WAIT_OWNER_WAKE_KEY not in off_after.labels
    assert not any(c_off.id in text for _, _, text in ch.parent_notices)
    ch.sweeper._owns_parent = orig_owns  # type: ignore[method-assign]
    ch.sweeper._clear_wait_labels(c_off.id)

    # 2. Unrelated awaiting TRN marker must NOT suppress fallback for matched src="test_run" wait.
    c_unrel = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-r2-trn")
    matched_wake = WaitOwnerWakeReceipt(
        id="w-r2-trn",
        a="trn:11112222",
        st="uncertain",
        at=ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 5,
        cl=ch.now - 5,
        rs="499000",
        sp=c_unrel.next_position or 0,
        src="test_run",
        sid=trn_notice_stable_id("matched", "fn"),
    )
    ch.store.set_labels(
        c_unrel.id,
        {
            WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(matched_wake),
            f"{TRN_VERIFY_PREFIX}9999aaaa": encode_trn_verify_receipt(
                TestRunVerifyReceipt(
                    run="unrelated-run",
                    env="fn",
                    st="awaiting_turn_verify",
                    at=ch.now,
                    rs=None,
                    sp=0,
                    sid=trn_notice_stable_id("unrelated-run", "fn"),
                )
            ),
        },
    )
    ch.parent_notices.clear()
    await ch.run_until(5.0)
    assert any(c_unrel.id in text for _, _, text in ch.parent_notices)

    # 3. TestRunNotices._reconcile_durable_trn_target only transitions WAIT_OWNER_WAKE_KEY
    # when the matched trn:<hash> marker finishes, and updates it before _mark_unverified.
    c_rec = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-r2-rec")
    expired_at = ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 5
    ch.store.set_labels(
        c_rec.id,
        {
            WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(
                WaitOwnerWakeReceipt(
                    id="w-r2-rec",
                    a="trn:11112222",
                    st="uncertain",
                    at=expired_at,
                    cl=ch.now - 5,
                    rs="499000",
                    sp=c_rec.next_position or 0,
                    src="test_run",
                    sid=trn_notice_stable_id("matched-rec", "fn"),
                )
            ),
            f"{TRN_VERIFY_PREFIX}9999aaaa": encode_trn_verify_receipt(
                TestRunVerifyReceipt(
                    run="unrelated-exp",
                    env="fn",
                    st="awaiting_turn_verify",
                    at=expired_at,
                    rs=None,
                    sp=0,
                    sid=trn_notice_stable_id("unrelated-exp", "fn"),
                )
            ),
            f"{TRN_VERIFY_PREFIX}11112222": encode_trn_verify_receipt(
                TestRunVerifyReceipt(
                    run="matched-rec",
                    env="fn",
                    st="awaiting_turn_verify",
                    at=expired_at,
                    rs=None,
                    sp=0,
                    sid=trn_notice_stable_id("matched-rec", "fn"),
                )
            ),
        },
    )

    class _NoopPrefs:
        def get_namespace(self, _owner: str, _ns: str) -> dict[str, Any]:
            return {}

    async def _noop_true_state(_s: Any, **_kw: Any) -> tuple[str, bool]:
        return "idle", True

    async def _noop_post(_req: Any, _sid: str, _ev: Any, **_kw: Any) -> Any:
        return {"ok": True}

    async def _ok_fb(_target: Conversation, _text: str) -> str:
        return "accepted"

    notices = TestRunNotices(
        conversation_store=ch.store,
        owner_for=lambda _c: OWNER,
        owns_parent=lambda _c: True,
        true_state=_noop_true_state,
        post_event=_noop_post,
        prefs_store=_NoopPrefs(),
        clock=lambda: float(ch.now),
        parent_fallback=_ok_fb,
    )
    order: list[str] = []
    orig_wake_mut = ch.store.mutate_wait_owner_wake_fenced
    orig_lbl_mut = ch.store.mutate_label_group

    def _spy_wake(*args: Any, **kwargs: Any) -> Any:
        order.append("wake")
        return orig_wake_mut(*args, **kwargs)

    def _spy_lbl(*args: Any, **kwargs: Any) -> Any:
        order.append("trn")
        return orig_lbl_mut(*args, **kwargs)

    ch.store.mutate_wait_owner_wake_fenced = _spy_wake  # type: ignore[method-assign]
    ch.store.mutate_label_group = _spy_lbl  # type: ignore[method-assign]
    try:
        await notices._reconcile_durable_trn_target(
            0, c_rec.id, ch.now, marker_key=f"{TRN_VERIFY_PREFIX}9999aaaa"
        )
        after_unrel = ch.store.get_conversation(c_rec.id)
        assert after_unrel is not None
        wake_after_unrel = decode_owner_wake_receipt(after_unrel.labels)
        assert wake_after_unrel is not None and wake_after_unrel.st == "uncertain"
        assert "wake" not in order

        order.clear()
        await notices._reconcile_durable_trn_target(
            0, c_rec.id, ch.now, marker_key=f"{TRN_VERIFY_PREFIX}11112222"
        )
        after_match = ch.store.get_conversation(c_rec.id)
        assert after_match is not None
        wake_after_match = decode_owner_wake_receipt(after_match.labels)
        assert wake_after_match is not None and wake_after_match.st == "fallback"
        mk_after = decode_trn_verify_receipt(after_match.labels[f"{TRN_VERIFY_PREFIX}11112222"])
        assert mk_after is not None and mk_after.st == "unverified"
        assert order[:2] == ["wake", "trn"]
    finally:
        ch.store.mutate_wait_owner_wake_fenced = orig_wake_mut  # type: ignore[method-assign]
        ch.store.mutate_label_group = orig_lbl_mut  # type: ignore[method-assign]
    assert tmp_path.exists()


async def test_followup_a_passed_result_nudges_verified_matching_wait_under_failures_and_off(
    ch: _ControlledSweeperHarness,
) -> None:
    from omnigent.server.test_run_notices import TestNoticesSettings

    class _PolicyPrefs:
        def __init__(self, policy: str = "failures") -> None:
            self.policy = policy

        def read_test_notices(self, _user_id: str) -> tuple[dict[str, Any], bool]:
            return TestNoticesSettings(environments={"fn": self.policy}).model_dump(  # type: ignore[arg-type]
                mode="json"
            ), False

    policy_prefs = _PolicyPrefs("failures")
    posts: list[tuple[str, dict[str, Any]]] = []
    nudges: list[tuple[str, str]] = []

    async def _true_state(_s: Any, **_kw: Any) -> tuple[str, bool]:
        return "idle", True

    async def _post_event(_req: Any, sid: str, event: Any, **_kw: Any) -> Any:
        posts.append((sid, dict(event.data)))
        return {"queued": True}

    def _on_match(session_id: str, spec_id: str) -> None:
        nudges.append((session_id, spec_id))
        ch.sweeper.nudge_wait(session_id, spec_id)

    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 120,
            "waitEndedGraceSeconds": 0,
            "waitFailedGraceSeconds": 0,
        },
    )
    ch.prefs.patch_namespace(
        OWNER,
        "child_idle",
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 120,
            "waitEndedGraceSeconds": 0,
            "waitFailedGraceSeconds": 0,
        },
    )

    notices = TestRunNotices(
        conversation_store=ch.store,
        owner_for=lambda _c: OWNER,
        owns_parent=lambda c: c.id in ch.owned,
        true_state=_true_state,
        post_event=_post_event,
        prefs_store=policy_prefs,
        clock=lambda: float(ch.now),
        on_matching_wait=_on_match,
    )
    # Give _PolicyPrefs read_child_idle_settings compatibility via get().
    policy_prefs.get = ch.prefs.get  # type: ignore[attr-defined]

    parent = ch.store.create_conversation(title="mother-a")
    child = ch.arm_wait(
        parent=parent,
        kind="file",
        status="waiting",
        age_s=5,
        wait_id="w-a-pass",
        path="/tmp/demo/gate-pass.json",
    )
    passed = _test_result(
        session=child.id,
        run="run-pass-01",
        conclusion="passed",
        failed_count=0,
        failed_first=[],
        record="/tmp/demo/gate-pass.json",
        finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
        expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
    )

    # Under default failures policy: consumed with 0 TestRunNotices messages, nudges matching wait.
    consumed = await notices.receive(
        workspace_id=0, caller=OWNER, results=[passed], received_at=float(ch.now)
    )
    assert consumed == ["run-pass-01"]
    await notices.tick(None)
    assert posts == []
    assert nudges == [(child.id, "w-a-pass")]

    # Real _run() probes immediately (bypasses 120s interval) with 0 full scans and 1 wake.
    ch.probe_status = "ended"
    ch.probe_detail = "file_present"
    await ch.run_until(1.0)
    assert ch.children_scans == 0
    assert len(ch.owner_wakes) == 1
    assert ch.owner_wakes[0][1] == child.id
    assert posts == []

    # Duplicate passed result for an already-claimed wait does not double-nudge or double-wake.
    assert await notices.receive(
        workspace_id=0, caller=OWNER, results=[passed], received_at=float(ch.now)
    ) == ["run-pass-01"]
    assert nudges == [(child.id, "w-a-pass")]
    assert len(ch.owner_wakes) == 1

    # Policy="off" also keeps 0 optional notices while still nudging a valid matching wait.
    policy_prefs.policy = "off"
    nudges.clear()
    child_off = ch.arm_wait(
        parent=parent,
        kind="file",
        status="waiting",
        age_s=5,
        wait_id="w-a-off",
        path="/tmp/demo/gate-off.json",
    )
    off_res = _test_result(
        session=child_off.id,
        run="run-off-01",
        conclusion="passed",
        failed_count=0,
        failed_first=[],
        record="/tmp/demo/gate-off.json",
        finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
        expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
    )
    assert await notices.receive(
        workspace_id=0, caller=OWNER, results=[off_res], received_at=float(ch.now)
    ) == ["run-off-01"]
    assert posts == []
    assert nudges == [(child_off.id, "w-a-off")]

    # Negative controls: disabled owner resume, mismatch caller, broken binding, non-match,
    # already-claimed wake, expired, missing session, and already-delivered must NOT nudge.
    policy_prefs.policy = "failures"
    nudges.clear()

    ch.prefs.patch_namespace(OWNER, "child_idle", {"waitOwnerResumeEnabled": False})
    child_dis = ch.arm_wait(
        parent=parent,
        status="waiting",
        age_s=5,
        wait_id="w-a-dis",
        path="/tmp/demo/gate-dis.json",
    )
    res_dis = _test_result(
        session=child_dis.id,
        run="run-dis-01",
        conclusion="passed",
        failed_count=0,
        failed_first=[],
        record="/tmp/demo/gate-dis.json",
        finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
        expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
    )
    assert await notices.receive(
        workspace_id=0, caller=OWNER, results=[res_dis], received_at=float(ch.now)
    ) == ["run-dis-01"]
    assert nudges == []
    ch.prefs.patch_namespace(OWNER, "child_idle", {"waitOwnerResumeEnabled": True})

    # Unauthorized caller mismatch
    assert await notices.receive(
        workspace_id=0,
        caller="other@example.com",
        results=[
            _test_result(
                session=child_off.id,
                run="run-mismatch-01",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/gate-off.json",
                finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
                expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
            )
        ],
        received_at=float(ch.now),
    ) == ["run-mismatch-01"]
    assert nudges == []

    # Broken binding (declared_running_since mismatch)
    child_brk = ch.arm_wait(
        parent=parent,
        status="waiting",
        age_s=5,
        wait_id="w-a-brk",
        path="/tmp/demo/gate-brk.json",
    )
    ch.store.set_labels(child_brk.id, {RUNNING_SINCE_LABEL_KEY: "999999"})
    brk_spec = FileWaitSpec(
        id="w-a-brk",
        session_id=child_brk.id,
        host_id=None,
        cwd="/opt/work/app/wt-a",
        summary="Wait broken",
        path="/tmp/demo/gate-brk.json",
        declared_running_since="499000",
    )
    ch.store.set_labels(child_brk.id, encode_wait_spec_labels(brk_spec))
    assert await notices.receive(
        workspace_id=0,
        caller=OWNER,
        results=[
            _test_result(
                session=child_brk.id,
                run="run-brk-01",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/gate-brk.json",
                finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
                expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
            )
        ],
        received_at=float(ch.now),
    ) == ["run-brk-01"]
    assert nudges == []

    # Non-matching record
    assert await notices.receive(
        workspace_id=0,
        caller=OWNER,
        results=[
            _test_result(
                session=child_off.id,
                run="run-nonmatch-01",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/other.json",
                finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
                expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
            )
        ],
        received_at=float(ch.now),
    ) == ["run-nonmatch-01"]
    assert nudges == []

    # Already claimed wake
    child_clm = ch.arm_wait(
        parent=parent,
        status="waiting",
        age_s=5,
        wait_id="w-a-clm",
        path="/tmp/demo/gate-clm.json",
    )
    ch.store.set_labels(
        child_clm.id,
        {
            WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(
                WaitOwnerWakeReceipt(
                    id="w-a-clm",
                    a="ow:1",
                    st="claimed",
                    at=ch.now,
                    cl=ch.now + 60,
                    rs="499000",
                    sp=0,
                    sid=owner_wake_stable_id("ow:1"),
                )
            )
        },
    )
    assert await notices.receive(
        workspace_id=0,
        caller=OWNER,
        results=[
            _test_result(
                session=child_clm.id,
                run="run-clm-01",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/gate-clm.json",
                finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
                expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
            )
        ],
        received_at=float(ch.now),
    ) == ["run-clm-01"]
    assert nudges == []

    # Expired & missing session
    assert await notices.receive(
        workspace_id=0,
        caller=OWNER,
        results=[
            _test_result(
                session=child_off.id,
                run="run-exp-01",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/gate-off.json",
                finished_at=datetime.fromtimestamp(ch.now - 100, UTC),
                expires_at=datetime.fromtimestamp(ch.now - 1, UTC),
            ),
            _test_result(
                session=None,
                run="run-nosess-01",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/gate-off.json",
                finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
                expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
            ),
        ],
        received_at=float(ch.now),
    ) == ["run-exp-01", "run-nosess-01"]
    assert nudges == []

    # Manual wait and already-delivered cache entry must NOT nudge.
    from omnigent.session_wait import ManualWaitSpec

    child_man = ch.store.create_conversation(
        title="worker-manual",
        kind="sub_agent",
        parent_conversation_id=parent.id,
        workspace="/opt/work/app/wt-a",
        labels={RUNNING_SINCE_LABEL_KEY: "499000"},
    )
    ch.owned.add(child_man.id)
    ch.store.set_session_live_status(child_man.id, "idle")
    man_spec = ManualWaitSpec(
        id="w-a-manual",
        session_id=child_man.id,
        host_id=None,
        cwd="/opt/work/app/wt-a",
        summary="Wait for run-man-01",
        deadline_at=ch.now + 3600,
    )
    man_labels = encode_wait_spec_labels(man_spec)
    man_labels[WAIT_META_KEY] = encode_wait_meta(man_spec)
    ch.store.set_labels(child_man.id, man_labels)
    assert await notices.receive(
        workspace_id=0,
        caller=OWNER,
        results=[
            _test_result(
                session=child_man.id,
                run="run-man-01",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/gate-man.json",
                finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
                expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
            )
        ],
        received_at=float(ch.now),
    ) == ["run-man-01"]
    assert nudges == []

    notices._delivered[(0, OWNER, "fn", "run-deliv-01")] = float(ch.now + 3600)
    assert await notices.receive(
        workspace_id=0,
        caller=OWNER,
        results=[
            _test_result(
                session=child_off.id,
                run="run-deliv-01",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/gate-off.json",
                finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
                expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
            )
        ],
        received_at=float(ch.now),
    ) == ["run-deliv-01"]
    assert nudges == []


async def test_followup_b_wait_registration_and_relevant_settings_nudge_sleeping_sweeper(
    ch: _ControlledSweeperHarness,
) -> None:
    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 15,
        },
    )
    entered_sleep = asyncio.Event()
    recorded_sleeps: list[float] = []

    async def _interruptible_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)
        entered_sleep.set()
        await asyncio.sleep(10.0)

    ch.sweeper._sleep_fn = _interruptible_sleep
    task = asyncio.create_task(ch.sweeper._run())
    try:
        await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)
        assert recorded_sleeps[0] >= 300.0
        scans_after_first = ch.children_scans

        # Registering a new wait and calling nudge() wakes the sleeping loop without waiting 300s.
        entered_sleep.clear()
        parent = ch.store.create_conversation(title="mother-b")
        ch.arm_wait(parent=parent, status="waiting", age_s=0, wait_id="w-b-1")
        ch.sweeper.nudge()
        await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)
        assert ch.children_scans == scans_after_first
        assert recorded_sleeps[-1] == pytest.approx(30.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # Relevant vs irrelevant settings changes.
    base = parse_child_idle_settings(
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 120,
            "waitEndedGraceSeconds": 180,
            "waitFailedGraceSeconds": 60,
            "normalBatchWindowSeconds": 180,
        }
    )
    unchanged = parse_child_idle_settings(
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 120,
            "waitEndedGraceSeconds": 180,
            "waitFailedGraceSeconds": 60,
            "normalBatchWindowSeconds": 180,
        }
    )
    instr_only = parse_child_idle_settings(
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 120,
            "waitEndedGraceSeconds": 180,
            "waitFailedGraceSeconds": 60,
            "normalBatchWindowSeconds": 180,
            "checkinInstructions": "Updated note",
        }
    )
    shorter_probe = parse_child_idle_settings(
        {
            "enabled": False,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 180,
            "waitFailedGraceSeconds": 60,
            "normalBatchWindowSeconds": 180,
        }
    )
    disabled_probe = parse_child_idle_settings(
        {
            "enabled": False,
            "waitOwnerResumeEnabled": False,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 60,
            "normalBatchWindowSeconds": 180,
        }
    )
    assert ch.sweeper.on_child_idle_settings_changed(base, unchanged) is False
    assert ch.sweeper.on_child_idle_settings_changed(base, instr_only) is False
    assert ch.sweeper.on_child_idle_settings_changed(base, disabled_probe) is False
    # A wait exists in ch.store, so shortening probe while enabled nudges.
    assert ch.sweeper.on_child_idle_settings_changed(base, shorter_probe) is True

    # 0 -> positive repeatSeconds / mergeWindowSeconds shorten full-sweep cadence.
    idle_base = parse_child_idle_settings(
        {"enabled": True, "idleThresholdSeconds": 1800, "minGapSeconds": 0, "repeatSeconds": 0}
    )
    repeat_short = parse_child_idle_settings(
        {"enabled": True, "idleThresholdSeconds": 1800, "minGapSeconds": 0, "repeatSeconds": 60}
    )
    merge_short = parse_child_idle_settings(
        {
            "enabled": True,
            "idleThresholdSeconds": 1800,
            "mergeWindowSeconds": 60,
            "repeatSeconds": 0,
        }
    )
    assert ch.sweeper.on_child_idle_settings_changed(idle_base, merge_short) is True
    assert ch.sweeper._recompute_full_delay is True
    ch.sweeper._recompute_full_delay = False

    # Worker-thread nudge + notify_child_idle_settings_changed clamp real _run() sleep.
    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {"enabled": True, "idleThresholdSeconds": 1800, "minGapSeconds": 0, "repeatSeconds": 0},
    )
    for wid in list(ch.store.list_label_values(WAIT_SPEC_KEY)):
        ch.sweeper._clear_wait_labels(wid)
    entered_sleep.clear()
    recorded_sleeps.clear()
    task2 = asyncio.create_task(ch.sweeper._run())
    try:
        await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)
        assert recorded_sleeps[0] >= 1800.0
        # Thread-safe off-loop nudge wakes the sleeping event loop promptly.
        entered_sleep.clear()
        await asyncio.to_thread(ch.sweeper.nudge)
        await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)

        ch.prefs.patch_namespace(
            "local",
            "child_idle",
            {
                "enabled": True,
                "idleThresholdSeconds": 1800,
                "minGapSeconds": 0,
                "repeatSeconds": 60,
            },
        )
        entered_sleep.clear()
        assert await ch.sweeper.notify_child_idle_settings_changed(idle_base, repeat_short) is True
        await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)
        assert recorded_sleeps[-1] <= 60.0
    finally:
        task2.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task2


async def test_followup_c_busy_parent_retains_pending_and_retries_on_genuine_idle_event(
    ch: _ControlledSweeperHarness,
) -> None:
    from omnigent.server.child_idle import install_idle_sweeper, notify_session_idle

    ch.prefs.patch_namespace(
        "local",
        "child_idle",
        {
            "enabled": True,
            "idleThresholdSeconds": 1800,
            "minGapSeconds": 1800,
            "normalBatchWindowSeconds": 180,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 30,
            "waitEndedGraceSeconds": 15,
            "waitFailedGraceSeconds": 15,
        },
    )
    parent = ch.store.create_conversation(title="mother-c")
    ch.owned.add(parent.id)
    ch.store.set_session_live_status(parent.id, "running")
    child = ch.store.create_conversation(
        title="worker-c", kind="sub_agent", parent_conversation_id=parent.id
    )
    enqueue_digest_item(
        ch.store,
        parent.id,
        child_id=child.id,
        task_id="task-c",
        attempt_id="a-c",
        occurred_at=ch.now,
        outcome="completed",
        detail_ref="ref-c",
        cancel_gen=0,
        auth_scope_key=compute_auth_scope_key("local", "standard", workspace_id=0),
        workspace_id=0,
        window_s=180,
        now=ch.now,
    )
    header = decode_digest_header(
        (ch.store.get_conversation(parent.id) or parent).labels[CHECKIN_DIGEST_DUE_KEY]
    )
    assert header is not None
    # Advance past digest due while parent stays genuinely running.
    ch.now = header.due + 5
    ch.digest_outcome = "deferred"

    sleep_hint = await ch.sweeper._flush_one_mother_digest(
        0,
        parent.id,
        (ch.store.get_conversation(parent.id) or parent).labels[CHECKIN_DIGEST_DUE_KEY],
    )
    # Calm retry backoff (not 1s hot spin), pending digest retained, 0 forced override.
    assert sleep_hint is not None and sleep_hint >= 5
    p_still = ch.store.get_conversation(parent.id)
    assert p_still is not None and CHECKIN_DIGEST_DUE_KEY in p_still.labels
    assert parent.id in ch.sweeper._awaiting_idle_sessions

    # Genuine running -> idle transition wakes the sweeper and delivers once.
    install_idle_sweeper(ch.sweeper)
    try:
        ch.sweeper._wake_event.clear()
        ch.store.set_session_live_status(parent.id, "idle")
        ch.digest_outcome = "accepted"
        notify_session_idle(parent.id)
        assert ch.sweeper._wake_event.is_set() is True
        await ch.sweeper._flush_one_mother_digest(
            0,
            parent.id,
            (ch.store.get_conversation(parent.id) or parent).labels[CHECKIN_DIGEST_DUE_KEY],
        )
        assert len(ch.digests) == 2
        p_done = ch.store.get_conversation(parent.id)
        assert p_done is not None and CHECKIN_DIGEST_DUE_KEY not in p_done.labels

        # Wired _test_run_parent_fallback defers on busy parent and _publish_status wakes it.
        from fastapi import APIRouter

        from omnigent.server.routes._sessions import helpers as session_helpers
        from omnigent.server.routes.sessions.routes_peer import register_peer_routes

        parent_fb = ch.store.create_conversation(title="mother-fb", runner_id="r-fb")
        child_fb = ch.store.create_conversation(
            title="worker-fb", kind="sub_agent", parent_conversation_id=parent_fb.id
        )
        ch.store.set_session_live_status(parent_fb.id, "running")
        fb_posts: list[str] = []

        async def _fb_post(_req: Any, sid: str, _ev: Any, **_kw: Any) -> Any:
            fb_posts.append(sid)
            return {"forwarded": True}

        state = SimpleNamespace(user_preferences_store=ch.prefs)
        register_peer_routes(
            APIRouter(),
            post_event_impl=_fb_post,
            conversation_store=ch.store,
            runner_router=SimpleNamespace(runner_is_online=lambda _r: True),  # type: ignore[arg-type]
            app_state=state,
        )
        assert await state.test_run_notices._parent_fallback(child_fb, "fb-text") == "deferred"
        assert fb_posts == []
        assert parent_fb.id in state.child_idle._idle_callbacks
        assert parent_fb.id not in state.child_idle._awaiting_idle_sessions
        fb_after_def = ch.store.get_conversation(parent_fb.id)
        assert fb_after_def is not None and "omnigent.child_idle_batch" not in fb_after_def.labels

        install_idle_sweeper(state.child_idle)
        session_helpers._publish_status(parent_fb.id, "running", persist_live_status=False)
        state.child_idle._wake_event.clear()
        try:
            ch.store.set_session_live_status(parent_fb.id, "idle")
            session_helpers._publish_status(parent_fb.id, "idle", persist_live_status=True)
            await _flush_live_state_idle_edge()
            assert state.child_idle._wake_event.is_set() is False
            assert parent_fb.id not in state.child_idle._idle_callbacks
            assert await state.test_run_notices._parent_fallback(child_fb, "fb-text") == "accepted"
            assert fb_posts == [parent_fb.id]
            fb_after_acc = ch.store.get_conversation(parent_fb.id)
            assert (
                fb_after_acc is not None and "omnigent.child_idle_batch" not in fb_after_acc.labels
            )
        finally:
            await state.test_run_notices.shutdown()
            await state.child_idle.shutdown()
            session_helpers._session_status_cache.pop(parent_fb.id, None)
    finally:
        install_idle_sweeper(None)


def test_followup_d_relative_file_wait_cwd_binding_and_false_match_guards(
    ch: _ControlledSweeperHarness,
) -> None:
    from omnigent.server.owner_wake import wait_binding_intact

    rel_file = FileWaitSpec(
        id="w-rel-1",
        session_id="s1",
        host_id="host-1",
        cwd="/wt-a",
        summary="Wait for gate output",
        path="docs/test-runs/gate.json",
    )
    assert (
        wait_matches_test_run(
            rel_file, None, _test_result(run="r1", record="/wt-a/docs/test-runs/gate.json")
        )
        is True
    )
    assert (
        wait_matches_test_run(
            rel_file, None, _test_result(run="r1", record="/wt-b/docs/test-runs/gate.json")
        )
        is False
    )
    assert (
        wait_matches_test_run(
            rel_file, None, _test_result(run="r1", record="docs/test-runs/gate.json")
        )
        is False
    )

    rel_proc = ProcessWaitSpec(
        id="w-proc-1",
        session_id="s1",
        host_id="host-1",
        cwd="/wt-a",
        summary="Wait for process exit",
        pid=12,
        create_time=1.0,
        exit_file="tmp/done.exit",
    )
    assert (
        wait_matches_test_run(rel_proc, None, _test_result(run="r1", record="/wt-a/tmp/done.exit"))
        is True
    )

    # Windows paths
    win_file = FileWaitSpec(
        id="w-win-1",
        session_id="s1",
        host_id="host-1",
        cwd=r"C:\wt-a",
        summary="Wait for win gate",
        path=r"docs\gate.json",
    )
    assert (
        wait_matches_test_run(
            win_file, None, _test_result(run="r1", record=r"C:\wt-a\docs\gate.json")
        )
        is True
    )

    # Escape via .., missing/relative cwd, and prefix/suffix substring collisions
    escaped = FileWaitSpec(
        id="w-esc-1",
        session_id="s1",
        host_id="host-1",
        cwd="/wt-a",
        summary="Wait escape",
        path="../wt-b/docs/test-runs/gate.json",
    )
    assert (
        wait_matches_test_run(
            escaped, None, _test_result(run="r1", record="/wt-b/docs/test-runs/gate.json")
        )
        is False
    )
    rel_cwd = FileWaitSpec(
        id="w-relcwd-1",
        session_id="s1",
        host_id="host-1",
        cwd="wt-a",
        summary="Wait relcwd",
        path="docs/gate.json",
    )
    assert (
        wait_matches_test_run(rel_cwd, None, _test_result(run="r1", record="/wt-a/docs/gate.json"))
        is False
    )
    substr_hint = FileWaitSpec(
        id="w-sub-1",
        session_id="s1",
        host_id="host-1",
        cwd="/tmp/demo",
        summary="Check /tmp/demo/gate.json.bak later",
        path="/tmp/demo/unrelated.txt",
        result_hint="/other/tmp/demo/gate.json",
    )
    assert (
        wait_matches_test_run(
            substr_hint, None, _test_result(run="r1", record="/tmp/demo/gate.json")
        )
        is False
    )

    # Relative result_hint must NOT falsely match result.record when path/exit_file differs.
    hint_only = FileWaitSpec(
        id="w-hint-only",
        session_id="s1",
        host_id="host-1",
        cwd="/wt-a",
        summary="Wait for expected file",
        path="/wt-a/expected.done",
        result_hint="gate.json",
    )
    assert (
        wait_matches_test_run(hint_only, None, _test_result(run="r1", record="/wt-a/gate.json"))
        is False
    )
    # Windows drive-relative path rejected consistently.
    win_drive_rel = FileWaitSpec(
        id="w-win-drv-rel",
        session_id="s1",
        host_id="host-1",
        cwd=r"C:\wt-a",
        summary="Wait drive relative",
        path=r"C:docs\gate.json",
    )
    assert (
        wait_matches_test_run(
            win_drive_rel, None, _test_result(run="r1", record=r"C:\wt-a\docs\gate.json")
        )
        is False
    )

    # wait_binding_intact checks host_id, cancel_gen, archive_rev, declared_running_since,
    # settled_pos — and keeps active claimed/dispatched/uncertain verification windows intact.
    conv = ch.store.create_conversation(title="bind-test", labels={RUNNING_SINCE_LABEL_KEY: "100"})
    spec = FileWaitSpec(
        id="w-bind",
        session_id=conv.id,
        host_id="h1",
        cwd="/wt-a",
        summary="Wait bind",
        path="/tmp/demo/b.done",
        cancel_gen=conv.cancel_generation,
        archive_rev=conv.archive_revision,
        declared_running_since="100",
    )
    st_bind = WaitState(
        id="w-bind",
        status="ended",
        checked_at=100,
        since=100,
        settled_pos=conv.next_position,
    )
    assert wait_binding_intact(conv, spec, eff_host_id="h1", state=st_bind) is True
    assert wait_binding_intact(conv, spec, eff_host_id="h2", state=st_bind) is False
    assert (
        wait_binding_intact(
            conv,
            spec.model_copy(update={"cancel_gen": conv.cancel_generation + 1}),
            eff_host_id="h1",
            state=st_bind,
        )
        is False
    )
    assert (
        wait_binding_intact(
            conv,
            spec.model_copy(update={"archive_rev": conv.archive_revision + 1}),
            eff_host_id="h1",
            state=st_bind,
        )
        is False
    )
    assert (
        wait_binding_intact(
            conv,
            spec,
            eff_host_id="h1",
            state=WaitState(
                id="w-bind",
                status="ended",
                checked_at=100,
                since=100,
                settled_pos=(conv.next_position or 0) + 1,
            ),
        )
        is False
    )

    ch.store.set_labels(conv.id, {RUNNING_SINCE_LABEL_KEY: "200"})
    ch.store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp-bind-move",
                data={"role": "user", "content": [{"type": "input_text", "text": "move"}]},
            )
        ],
    )
    changed_rs = ch.store.get_conversation(conv.id)
    assert changed_rs is not None
    assert wait_binding_intact(changed_rs, spec, eff_host_id="h1", state=st_bind) is False

    for active_st in ("claimed", "dispatched", "uncertain"):
        ch.store.set_labels(
            conv.id,
            {
                WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(
                    WaitOwnerWakeReceipt(
                        id="w-bind",
                        a="ow:bind",
                        st=active_st,  # type: ignore[arg-type]
                        at=ch.now,
                        cl=ch.now + 60,
                        rs="100",
                        sp=0,
                        sid=owner_wake_stable_id("ow:bind"),
                    )
                )
            },
        )
        with_receipt = ch.store.get_conversation(conv.id)
        assert with_receipt is not None
        assert wait_binding_intact(with_receipt, spec, eff_host_id="h1", state=st_bind) is True
        assert wait_binding_intact(with_receipt, spec, eff_host_id="h2", state=st_bind) is False
        assert (
            wait_binding_intact(
                with_receipt,
                spec.model_copy(update={"cancel_gen": with_receipt.cancel_generation + 1}),
                eff_host_id="h1",
                state=st_bind,
            )
            is False
        )
        assert (
            wait_binding_intact(
                with_receipt,
                spec.model_copy(update={"archive_rev": with_receipt.archive_revision + 1}),
                eff_host_id="h1",
                state=st_bind,
            )
            is False
        )


async def test_followup_e_stable_receipt_vs_actual_launch_sse_and_native_drain(
    ch: _ControlledSweeperHarness,
) -> None:
    from omnigent.server.schemas import SessionEventInput

    parent = ch.store.create_conversation(title="mother-e")
    child = ch.arm_wait(parent=parent, status="ended", age_s=20, wait_id="w-e-drain")
    sid = owner_wake_stable_id("ow:drain-1")
    text = "[System: declared wait w-e-drain (file) ended]"
    ch.store.set_labels(
        child.id,
        {
            WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(
                WaitOwnerWakeReceipt(
                    id="w-e-drain",
                    a="ow:drain-1",
                    st="dispatched",
                    at=ch.now,
                    cl=ch.now + 120,
                    rs="499000",
                    sp=child.next_position or 0,
                    sid=sid,
                )
            )
        },
    )

    # Consumed-only ACK from TestRunNotices.receive() does NOT confirm/clear a receipt.
    class _PassOnlyPrefs:
        def read_test_notices(self, _user_id: str) -> tuple[Any, bool]:
            return {"v": 1, "environments": {"fn": "failures"}}, False

        def get(self, _owner: str) -> dict[str, Any]:
            return {"settings": {"child_idle": {"waitOwnerResumeEnabled": False}}}

    async def _noop_true_state(_s: Any, **_kw: Any) -> tuple[str, bool]:
        return "idle", True

    async def _noop_post(_req: Any, _sid: str, _ev: Any, **_kw: Any) -> Any:
        return {"queued": True}

    pass_notices = TestRunNotices(
        conversation_store=ch.store,
        owner_for=lambda _c: OWNER,
        owns_parent=lambda _c: True,
        true_state=_noop_true_state,
        post_event=_noop_post,
        prefs_store=_PassOnlyPrefs(),
        clock=lambda: float(ch.now),
    )
    consumed_only = await pass_notices.receive(
        workspace_id=0,
        caller=OWNER,
        results=[
            _test_result(
                session=child.id,
                run="run-consumed-only",
                conclusion="passed",
                failed_count=0,
                failed_first=[],
                record="/tmp/demo/marker.done",
                finished_at=datetime.fromtimestamp(ch.now - 2, UTC),
                expires_at=datetime.fromtimestamp(ch.now + 3600, UTC),
            )
        ],
        received_at=float(ch.now),
    )
    assert consumed_only == ["run-consumed-only"]
    c_consumed = ch.store.get_conversation(child.id)
    assert c_consumed is not None and WAIT_OWNER_WAKE_KEY in c_consumed.labels

    # Queue-only pending entry does NOT confirm launch.
    pending_inputs.record(
        child.id,
        [{"type": "input_text", "text": text}],
        stable_id=sid,
        runtime_notice=True,
        notice_item=True,
    )
    c_queued = ch.store.get_conversation(child.id)
    assert c_queued is not None and WAIT_OWNER_WAKE_KEY in c_queued.labels

    # Unconfirmed FIFO mirror does NOT clear receipt; wrong stable_id does NOT clear receipt.
    assert confirm_wake_turn_started(ch.store, child.id, "0" * 32) is False
    c_wrong = ch.store.get_conversation(child.id)
    assert c_wrong is not None and WAIT_OWNER_WAKE_KEY in c_wrong.labels

    # Exact native external item drain with delivery_confirmed=True clears receipt.
    mirror = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            },
            "response_id": "resp_native_drain",
            "source_id": f"native:{sid}:0",
        },
    )
    c_now = ch.store.get_conversation(child.id)
    assert c_now is not None
    await orchestration._persist_external_conversation_item(child.id, c_now, mirror, ch.store)
    c_after = ch.store.get_conversation(child.id)
    assert c_after is not None and WAIT_OWNER_WAKE_KEY not in c_after.labels


async def test_base_wake_multi_app_sweeper_ownership(
    ch: _ControlledSweeperHarness,
    runtime_init: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two live sweepers share idle edges without overwriting or clearing each other."""
    from omnigent.server.child_idle import (
        install_idle_sweeper,
        notify_session_idle,
        register_idle_sweeper,
        unregister_idle_sweeper,
    )
    from tests.server.test_user_preferences import _preferences_app

    async def _noop_post(_pid: str, _text: str, _claim: str) -> Any:
        return "accepted"

    s_a = ChildIdleSweeper(
        conversation_store=ch.store,
        permission_store=None,
        owns_parent=lambda _c: True,
        post_notice=_noop_post,
        clock=lambda: ch.now,
    )
    s_b = ChildIdleSweeper(
        conversation_store=ch.store,
        permission_store=None,
        owns_parent=lambda _c: True,
        post_notice=_noop_post,
        clock=lambda: ch.now,
    )
    install_idle_sweeper(None)
    try:
        register_idle_sweeper(s_a)
        register_idle_sweeper(s_b)
        s_a.watch_session_idle("sess-a")
        s_b.watch_session_idle("sess-b")
        s_a._wake_event.clear()
        s_b._wake_event.clear()

        notify_session_idle("sess-a")
        assert s_a._wake_event.is_set() is True
        assert s_b._wake_event.is_set() is False

        s_a._wake_event.clear()
        unregister_idle_sweeper(s_b)
        await s_b.shutdown()
        s_a.watch_session_idle("sess-a2")
        notify_session_idle("sess-a2")
        assert s_a._wake_event.is_set() is True

        # Back-compat install_idle_sweeper must not clobber existing registered sweepers.
        register_idle_sweeper(s_b)
        install_idle_sweeper(s_a)
        s_b.watch_session_idle("sess-b2")
        s_b._wake_event.clear()
        notify_session_idle("sess-b2")
        assert s_b._wake_event.is_set() is True
    finally:
        await s_a.shutdown()
        await s_b.shutdown()
        install_idle_sweeper(None)

    # Overlapping real app lifespans keep app_a registered after app_b shuts down.
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNIGENT_DISABLE_TELEMETRY", "1")
    app_a = _preferences_app(f"sqlite:///{tmp_path / 'life_a.db'}", tmp_path / "a")
    app_b = _preferences_app(f"sqlite:///{tmp_path / 'life_b.db'}", tmp_path / "b")
    async with app_a.router.lifespan_context(app_a):
        async with app_b.router.lifespan_context(app_b):
            app_a.state.child_idle.watch_session_idle("life-a-sess")
            app_a.state.child_idle._wake_event.clear()
        notify_session_idle("life-a-sess")
        assert app_a.state.child_idle._wake_event.is_set() is True


async def test_base_wake_busy_parent_idle_retries_test_run_notices(
    ch: _ControlledSweeperHarness,
) -> None:
    """Genuine parent idle edge retries deferred TestRunNotices without manual fallback/scan."""
    from fastapi import APIRouter

    from omnigent.server.child_idle import install_idle_sweeper
    from omnigent.server.owner_wake import (
        TRN_PENDING_INDEX_KEY,
        TestRunVerifyReceipt,
        encode_trn_verify_receipt,
        trn_notice_stable_id,
    )
    from omnigent.server.routes._sessions import helpers as session_helpers
    from omnigent.server.routes.sessions.routes_peer import register_peer_routes

    parent = ch.store.create_conversation(title="mother-retry", runner_id="r-retry")
    child = ch.store.create_conversation(
        title="worker-retry",
        kind="sub_agent",
        parent_conversation_id=parent.id,
        labels={RUNNING_SINCE_LABEL_KEY: str(ch.now - 300)},
    )
    ch.store.set_session_live_status(parent.id, "running")
    ch.store.set_session_live_status(child.id, "idle")

    run_id = "run-idle-retry-01"
    suffix = "1234abcd"
    mk = f"{TRN_VERIFY_PREFIX}{suffix}"
    sid = trn_notice_stable_id(run_id, "fn")
    spec = FileWaitSpec(
        id="w-trn-retry",
        session_id=child.id,
        host_id=None,
        cwd="/opt/work/app/wt-a",
        summary="Wait retry",
        path="/tmp/demo/retry.json",
    )
    ch.store.set_labels(
        child.id,
        encode_wait_spec_labels(spec)
        | {
            WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(
                WaitOwnerWakeReceipt(
                    id=spec.id,
                    a=f"trn:{suffix}",
                    st="dispatched",
                    at=ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10,
                    cl=ch.now - 10,
                    rs=str(ch.now - 300),
                    sp=child.next_position,
                    src="test_run",
                    sid=sid,
                )
            ),
            mk: encode_trn_verify_receipt(
                TestRunVerifyReceipt(
                    run=run_id,
                    env="fn",
                    st="awaiting_turn_verify",
                    at=ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10,
                    rs=str(ch.now - 300),
                    sp=child.next_position,
                    rec="/tmp/demo/retry.json",
                    con="failed",
                    why="dispatching",
                    sid=sid,
                )
            ),
            TRN_PENDING_INDEX_KEY: str(ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10),
        },
    )

    fb_posts: list[str] = []

    async def _post(_req: Any, target_id: str, _ev: Any, **_kw: Any) -> Any:
        fb_posts.append(target_id)
        return {"forwarded": True}

    state = SimpleNamespace(user_preferences_store=ch.prefs)
    register_peer_routes(
        APIRouter(),
        post_event_impl=_post,
        conversation_store=ch.store,
        runner_router=SimpleNamespace(runner_is_online=lambda _r: True),  # type: ignore[arg-type]
        app_state=state,
    )
    # Keep clock deterministic.
    state.test_run_notices._clock = lambda: float(ch.now)
    install_idle_sweeper(None)
    install_idle_sweeper(state.child_idle)
    session_helpers._session_status_cache[parent.id] = "running"
    try:
        # Initial tick defers on busy parent without posting.
        await state.test_run_notices.tick(SimpleNamespace(state=state))
        assert fb_posts == []

        # Count global TRN_PENDING_INDEX_KEY scans during idle-edge retry.
        global_scans = 0
        orig_list = ch.store.list_label_values

        def _counting_list(key: str) -> dict[str, str]:
            nonlocal global_scans
            if key == TRN_PENDING_INDEX_KEY:
                global_scans += 1
            return orig_list(key)

        state.child_idle._wake_event.clear()
        ch.store.list_label_values = _counting_list  # type: ignore[method-assign]
        try:
            ch.store.set_session_live_status(parent.id, "idle")
            session_helpers._publish_status(parent.id, "idle", persist_live_status=True)
            await _flush_live_state_idle_edge()
            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                not fb_posts
                or state.test_run_notices._retry_tasks
                or state.test_run_notices._reconciling_targets
            ) and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
        finally:
            ch.store.list_label_values = orig_list  # type: ignore[method-assign]

        assert fb_posts == [parent.id]
        assert global_scans == 0
        assert state.child_idle._wake_event.is_set() is False
        c_after = ch.store.get_conversation(child.id)
        assert c_after is not None
        trec = decode_trn_verify_receipt(c_after.labels[mk])
        wrec = decode_owner_wake_receipt(c_after.labels)
        assert trec is not None and trec.st == "unverified"
        assert wrec is not None and wrec.st == "fallback"

        # Duplicate idle notice and subsequent tick do not double-post.
        session_helpers._session_status_cache[parent.id] = "running"
        session_helpers._publish_status(parent.id, "idle", persist_live_status=True)
        await _flush_live_state_idle_edge()
        await state.test_run_notices.tick(SimpleNamespace(state=state))
        await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- negative control
        assert fb_posts == [parent.id]

        # Cancelled/cleared marker before parent idle suppresses fallback post.
        child_cancel = ch.store.create_conversation(
            title="worker-cancel",
            kind="sub_agent",
            parent_conversation_id=parent.id,
        )
        mk_cancel = f"{TRN_VERIFY_PREFIX}5678ef01"
        ch.store.set_labels(
            child_cancel.id,
            encode_wait_spec_labels(
                FileWaitSpec(
                    id="w-trn-cancel",
                    session_id=child_cancel.id,
                    host_id=None,
                    cwd="/opt/work/app/wt-a",
                    summary="Wait cancel",
                    path="/tmp/demo/cancel.json",
                )
            )
            | {
                WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(
                    WaitOwnerWakeReceipt(
                        id="w-trn-cancel",
                        a="trn:5678ef01",
                        st="dispatched",
                        at=ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10,
                        cl=ch.now - 10,
                        rs=None,
                        sp=child_cancel.next_position,
                        src="test_run",
                        sid=trn_notice_stable_id("run-cancel-01", "fn"),
                    )
                ),
                mk_cancel: encode_trn_verify_receipt(
                    TestRunVerifyReceipt(
                        run="run-cancel-01",
                        env="fn",
                        st="awaiting_turn_verify",
                        at=ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10,
                        rs=None,
                        sp=child_cancel.next_position,
                        rec="/tmp/demo/cancel.json",
                        con="failed",
                        why="dispatching",
                        sid=trn_notice_stable_id("run-cancel-01", "fn"),
                    )
                ),
                TRN_PENDING_INDEX_KEY: str(ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10),
            },
        )
        ch.store.set_session_live_status(parent.id, "running")
        session_helpers._session_status_cache[parent.id] = "running"
        await state.test_run_notices.tick(SimpleNamespace(state=state))
        assert fb_posts == [parent.id]
        ch.store.delete_label(child_cancel.id, WAIT_OWNER_WAKE_KEY)
        ch.store.delete_label(child_cancel.id, mk_cancel)
        ch.store.set_session_live_status(parent.id, "idle")
        session_helpers._publish_status(parent.id, "idle", persist_live_status=True)
        await _flush_live_state_idle_edge()
        deadline = asyncio.get_running_loop().time() + 2.0
        while (
            state.test_run_notices._retry_tasks or state.test_run_notices._reconciling_targets
        ) and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- negative control
        assert fb_posts == [parent.id]

        # Mid-await idle edge while _parent_fallback is still running triggers recheck once.
        child_race = ch.store.create_conversation(
            title="worker-race",
            kind="sub_agent",
            parent_conversation_id=parent.id,
        )
        mk_race = f"{TRN_VERIFY_PREFIX}9988aabb"
        ch.store.set_labels(
            child_race.id,
            {
                mk_race: encode_trn_verify_receipt(
                    TestRunVerifyReceipt(
                        run="run-race-01",
                        env="fn",
                        st="awaiting_turn_verify",
                        at=ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10,
                        rs=None,
                        sp=child_race.next_position,
                        rec="/tmp/demo/race.json",
                        con="failed",
                        why="dispatching",
                        sid=trn_notice_stable_id("run-race-01", "fn"),
                    )
                ),
                TRN_PENDING_INDEX_KEY: str(ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10),
            },
        )
        orig_fb = state.test_run_notices._parent_fallback
        race_calls = 0

        async def _racing_fb(target: Conversation, text: str) -> str:
            nonlocal race_calls
            race_calls += 1
            if race_calls == 1:
                state.test_run_notices.schedule_idle_retry(parent.id)
                return "deferred"
            return await orig_fb(target, text)

        state.test_run_notices._parent_fallback = _racing_fb
        try:
            await state.test_run_notices._reconcile_durable_trn_target(0, child_race.id, ch.now)
        finally:
            state.test_run_notices._parent_fallback = orig_fb
        assert race_calls == 2
        assert fb_posts == [parent.id, parent.id]

        # Delayed persist_live_status mirror commits idle row BEFORE off-thread idle wake fires.
        import threading

        from omnigent.server import session_live_state

        child_mirror = ch.store.create_conversation(
            title="worker-mirror-race",
            kind="sub_agent",
            parent_conversation_id=parent.id,
        )
        mk_mirror = f"{TRN_VERIFY_PREFIX}ddeeff00"
        ch.store.set_labels(
            child_mirror.id,
            {
                mk_mirror: encode_trn_verify_receipt(
                    TestRunVerifyReceipt(
                        run="run-mirror-01",
                        env="fn",
                        st="awaiting_turn_verify",
                        at=ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10,
                        rs=None,
                        sp=child_mirror.next_position,
                        rec="/tmp/demo/mirror.json",
                        con="failed",
                        why="dispatching",
                        sid=trn_notice_stable_id("run-mirror-01", "fn"),
                    )
                ),
                TRN_PENDING_INDEX_KEY: str(ch.now - WAIT_TURN_VERIFY_TIMEOUT_S - 10),
            },
        )
        ch.store.set_session_live_status(parent.id, "running")
        session_helpers._session_status_cache[parent.id] = "running"
        await state.test_run_notices.tick(SimpleNamespace(state=state))
        assert fb_posts == [parent.id, parent.id]

        orig_sls_store = session_live_state._store
        orig_sls_last = dict(session_live_state._last_status)
        orig_set_status = ch.store.set_session_live_status
        write_started = threading.Event()
        release_write = threading.Event()

        def _delayed_set_status(cid: str, status: str) -> None:
            if cid == parent.id and status == "idle":
                write_started.set()
                release_write.wait(timeout=2.0)
            orig_set_status(cid, status)

        session_live_state._store = ch.store
        session_live_state._last_status[parent.id] = "running"
        ch.store.set_session_live_status = _delayed_set_status  # type: ignore[method-assign]
        try:
            session_helpers._publish_status(parent.id, "idle", persist_live_status=True)
            assert await asyncio.to_thread(write_started.wait, 2.0) is True
            # Still running in DB: idle wake has NOT fired prematurely.
            await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- negative control
            assert fb_posts == [parent.id, parent.id]
            release_write.set()
            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                len(fb_posts) < 3
                or state.test_run_notices._retry_tasks
                or state.test_run_notices._reconciling_targets
            ) and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
            assert fb_posts == [parent.id, parent.id, parent.id]
        finally:
            release_write.set()
            await asyncio.to_thread(
                session_live_state.submit("flush_idle_edge", lambda: None).result, 2.0
            )
            ch.store.set_session_live_status = orig_set_status  # type: ignore[method-assign]
            session_live_state._store = orig_sls_store
            session_live_state._last_status.clear()
            session_live_state._last_status.update(orig_sls_last)

        # Transient error during idle retry restores target tracking for recovery.
        child_err = ch.store.create_conversation(
            title="worker-retry-err",
            kind="sub_agent",
            parent_conversation_id=parent.id,
        )
        state.test_run_notices._track_deferred_fallback(parent.id, (0, child_err.id))
        orig_once = state.test_run_notices._reconcile_durable_trn_target_once
        err_calls = 0

        async def _flaky_once(*args: Any, **kwargs: Any) -> None:
            nonlocal err_calls
            err_calls += 1
            if err_calls == 1:
                raise RuntimeError("transient read error")
            await orig_once(*args, **kwargs)

        state.test_run_notices._reconcile_durable_trn_target_once = _flaky_once  # type: ignore[method-assign]
        try:
            state.test_run_notices.schedule_idle_retry(parent.id)
            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                state.test_run_notices._retry_tasks
                and asyncio.get_running_loop().time() < deadline
            ):
                await asyncio.sleep(0.01)
            assert err_calls == 1
            assert (0, child_err.id) in state.test_run_notices._deferred_fallback_parents.get(
                parent.id, set()
            )
        finally:
            state.test_run_notices._reconcile_durable_trn_target_once = orig_once  # type: ignore[method-assign]
    finally:
        await state.test_run_notices.shutdown()
        await state.child_idle.shutdown()
        install_idle_sweeper(None)
        session_helpers._session_status_cache.pop(parent.id, None)


async def test_base_wake_persist_false_stop_and_orphan_idle_edges(
    ch: _ControlledSweeperHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop/orphan idle edges with persist_live_status=False still wake idle watchers."""
    from omnigent.server.child_idle import install_idle_sweeper
    from omnigent.server.routes._sessions import helpers as session_helpers

    pr_calls: list[str] = []
    title_calls: list[str] = []
    monkeypatch.setattr(
        session_helpers.session_pull_requests, "notify_turn_end", lambda sid: pr_calls.append(sid)
    )
    monkeypatch.setattr(
        session_helpers.background_session_titles,
        "notify_turn_end",
        lambda sid: title_calls.append(sid),
    )

    async def _noop_post(_pid: str, _text: str, _claim: str) -> Any:
        return "accepted"

    sweeper = ChildIdleSweeper(
        conversation_store=ch.store,
        permission_store=None,
        owns_parent=lambda _c: True,
        post_notice=_noop_post,
        clock=lambda: ch.now,
    )
    install_idle_sweeper(None)
    install_idle_sweeper(sweeper)

    orphan = ch.store.create_conversation(title="orphan-sess", runner_id="r-orphan")
    ch.store.set_session_live_status(orphan.id, "running")
    ch.store.touch_runner_liveness(["r-orphan"], ch.now - 3600)

    cold_stop_id = uuid4().hex
    already_idle_id = uuid4().hex
    was_failed_id = uuid4().hex
    try:
        # 1. persist_live_status=False from cached running wakes watcher without PR/title hooks.
        session_helpers._session_status_cache[orphan.id] = "running"
        sweeper.watch_session_idle(orphan.id)
        sweeper._wake_event.clear()
        session_helpers._publish_status(orphan.id, "idle", persist_live_status=False)
        assert sweeper._wake_event.is_set() is True
        assert pr_calls == []
        assert title_calls == []

        # 2. persist_live_status=False from cold None cache also wakes watcher.
        session_helpers._session_status_cache.pop(cold_stop_id, None)
        sweeper.watch_session_idle(cold_stop_id)
        sweeper._wake_event.clear()
        session_helpers._publish_status(cold_stop_id, "idle", persist_live_status=False)
        assert sweeper._wake_event.is_set() is True

        # 3. Real reconcile_orphaned_running_status wakes watcher.
        ch.store.set_session_live_status(orphan.id, "running")
        session_helpers._session_status_cache[orphan.id] = "running"
        sweeper.watch_session_idle(orphan.id)
        sweeper._wake_event.clear()
        assert (
            session_helpers.reconcile_orphaned_running_status(
                orphan.id, ch.store, stale_before=ch.now
            )
            is True
        )
        assert sweeper._wake_event.is_set() is True

        # 4. idle -> idle and failed -> idle must NOT wake watcher.
        session_helpers._session_status_cache[already_idle_id] = "idle"
        sweeper.watch_session_idle(already_idle_id)
        sweeper._wake_event.clear()
        session_helpers._publish_status(already_idle_id, "idle", persist_live_status=False)
        assert sweeper._wake_event.is_set() is False

        session_helpers._session_status_cache[was_failed_id] = "failed"
        sweeper.watch_session_idle(was_failed_id)
        sweeper._wake_event.clear()
        session_helpers._publish_status(was_failed_id, "idle", persist_live_status=False)
        assert sweeper._wake_event.is_set() is False
    finally:
        await sweeper.shutdown()
        install_idle_sweeper(None)
        for key in (orphan.id, cold_stop_id, already_idle_id, was_failed_id):
            session_helpers._session_status_cache.pop(key, None)


async def test_base_wake_child_idle_pref_patch_survives_post_write_scan_error(
    tmp_path: Path,
) -> None:
    """A post-commit sweeper notification failure never turns preference PATCH into HTTP 500."""
    import logging

    import httpx

    from tests.server.test_user_preferences import _preferences_app

    class _RecordingHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__(level=logging.WARNING)
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)

    db_uri = f"sqlite:///{tmp_path / 'prefs_scan_err.db'}"
    app = _preferences_app(db_uri, tmp_path)

    async def _boom(_before: Any, _after: Any) -> bool:
        raise RuntimeError("post-write scan boom")

    app.state.child_idle = SimpleNamespace(notify_child_idle_settings_changed=_boom)
    transport = httpx.ASGITransport(app=app)
    app_logger = logging.getLogger("omnigent.server.app")
    prev_level = app_logger.level
    if not app_logger.isEnabledFor(logging.WARNING):
        app_logger.setLevel(logging.WARNING)
    handler = _RecordingHandler()
    app_logger.addHandler(handler)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.patch(
                "/v1/me/preferences/child_idle",
                headers={"x-test-user": OWNER},
                json={"value": {"normalBatchWindowSeconds": 180}},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["settings"]["child_idle"]["normalBatchWindowSeconds"] == 180
        assert any(
            "Could not notify child-idle sweeper" in rec.getMessage()
            and rec.exc_info is not None
            and "post-write scan boom" in str(rec.exc_info[1])
            for rec in handler.records
        )

        # Real ChildIdleSweeper failing inside _any_workspace_has_label still commits HTTP 200.
        class _FailingScanStore:
            def list_label_values(self, _key: str) -> dict[str, str]:
                raise RuntimeError("real label scan boom")

        async def _noop_post(_pid: str, _text: str, _claim: str) -> Any:
            return "accepted"

        real_sweeper = ChildIdleSweeper(
            conversation_store=_FailingScanStore(),  # type: ignore[arg-type]
            permission_store=None,
            owns_parent=lambda _c: True,
            post_notice=_noop_post,
        )
        app.state.child_idle = real_sweeper
        handler.records.clear()
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp2 = await client.patch(
                "/v1/me/preferences/child_idle",
                headers={"x-test-user": OWNER},
                json={"value": {"normalBatchWindowSeconds": 120}},
            )
            rget = await client.get("/v1/me", headers={"x-test-user": OWNER})
        assert resp2.status_code == 200, resp2.text
        assert resp2.json()["settings"]["child_idle"]["normalBatchWindowSeconds"] == 120
        assert rget.status_code == 200, rget.text
        assert rget.json()["preferences"] == resp2.json()
        assert (
            rget.json()["preferences"]["settings"]["child_idle"]["normalBatchWindowSeconds"] == 120
        )
        assert any(
            "Could not notify child-idle sweeper" in rec.getMessage()
            and rec.exc_info is not None
            and "real label scan boom" in str(rec.exc_info[1])
            for rec in handler.records
        )
    finally:
        app_logger.removeHandler(handler)
        app_logger.setLevel(prev_level)


async def test_wake_wait_owner_route_fences_succession_cancel_and_transient_missing_runner(
    ch: _ControlledSweeperHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real ``_wake_wait_owner`` rejects succession/cancel races and defers missing runner."""
    from fastapi import FastAPI

    from omnigent.server.feature_flags import FeatureFlags
    from omnigent.server.routes import sessions as sessions_mod
    from omnigent.server.routes.sessions import create_sessions_router

    online_runners = {
        "r-old",
        "r-new",
        "r-cancel",
        "r-missing",
        "r-race-succ",
        "r-race-cancel",
        "r-rebind-1",
        "r-rebind-2",
    }

    class _FakeRouter:
        def runner_is_online(self, runner_id: str) -> bool:
            return runner_id in online_runners

        def client_for_session_resources(self, _session_id: str, **_kw: Any) -> Any:
            raise LookupError("runner disconnected")

        def client_for_session_control(self, _session_id: str, **_kw: Any) -> Any:
            raise LookupError("runner disconnected")

    app = FastAPI()
    app.state.feature_flags = FeatureFlags()
    app.state.conversation_store = ch.store
    app.state.permission_store = None
    create_sessions_router(
        conversation_store=ch.store,
        agent_store=SimpleNamespace(get_agent=lambda *_a, **_kw: None),
        runner_router=_FakeRouter(),
        app_state=app.state,
    )
    sweeper = app.state.child_idle
    wake = sweeper._wake_wait_owner
    sweeper._app = app
    runner_client_calls: list[str] = []

    async def _return_none(session_id: str, *_a: Any, **_kw: Any) -> None:
        runner_client_calls.append(session_id)

    monkeypatch.setattr(sessions_mod, "_get_runner_client", _return_none)

    def arm_send(session_id: str, attempt: str) -> None:
        spec = FileWaitSpec(
            id="armed", session_id=session_id, summary="Output", path="/opt/work/done"
        )
        receipt = WaitOwnerWakeReceipt(
            id=spec.id,
            a=attempt,
            st="claimed",
            at=ch.now,
            cl=ch.now + WAIT_OWNER_CLAIM_LEASE_S,
            rs=None,
            sp=0,
            sid=owner_wake_stable_id(attempt),
        )
        ch.store.set_labels(
            session_id,
            {
                **encode_wait_spec_labels(spec),
                WAIT_OWNER_WAKE_KEY: encode_owner_wake_receipt(receipt),
            },
        )

    try:
        # 4a: succession already present before lock -> rejected, no redirect.
        old = ch.store.create_conversation(title="old-owner", runner_id="r-old")
        new = ch.store.create_conversation(title="new-owner", runner_id="r-new")
        ch.store.touch_runner_liveness(["r-old", "r-new"], ch.now)
        ch.store.set_session_live_status(old.id, "idle")
        ch.store.set_session_live_status(new.id, "idle")
        ch.store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
        outcome_succ = await wake(old, "wake old", "ow:succ0001")
        assert outcome_succ == "rejected"
        assert (ch.store.get_conversation(new.id).next_position or 0) == 0

        # 4b: cancellation already settled before lock -> rejected, no new-gen wake.
        cancelled = ch.store.create_conversation(title="cancel-owner", runner_id="r-cancel")
        ch.store.touch_runner_liveness(["r-cancel"], ch.now)
        ch.store.set_session_live_status(cancelled.id, "idle")
        snap_before = ch.store.get_conversation(cancelled.id)
        assert snap_before is not None
        gen = ch.store.install_subtree_cancel(cancelled.id).op.root_generation
        ch.store.update_subtree_cancel_target(cancelled.id, gen, cancelled.id, state="confirmed")
        ch.store.settle_subtree_cancel_op(cancelled.id, gen)
        outcome_cancel = await wake(snap_before, "wake stale gen", "ow:cncl0001")
        assert outcome_cancel == "rejected"
        assert (ch.store.get_conversation(cancelled.id).next_position or 0) == 0

        # 4c: transient runner_client is None on unchanged live session -> deferred.
        live = ch.store.create_conversation(title="live-owner", runner_id="r-missing")
        ch.store.touch_runner_liveness(["r-missing"], ch.now)
        ch.store.set_session_live_status(live.id, "idle")
        arm_send(live.id, "ow:trns0001")
        live_snap = ch.store.get_conversation(live.id)
        assert live_snap is not None
        outcome_missing = await wake(live_snap, "wake transient", "ow:trns0001")
        assert outcome_missing == "deferred"
        assert runner_client_calls == [live.id]

        # 4d: remote succession and cancel races firing inside post_event_impl admission.
        race_old = ch.store.create_conversation(title="race-old", runner_id="r-race-succ")
        race_new = ch.store.create_conversation(title="race-new", runner_id="r-new")
        race_cancel = ch.store.create_conversation(title="race-cancel", runner_id="r-race-cancel")
        rebind = ch.store.create_conversation(title="race-rebind", runner_id="r-rebind-1")
        ch.store.touch_runner_liveness(
            ["r-race-succ", "r-race-cancel", "r-rebind-1", "r-rebind-2"], ch.now
        )
        ch.store.set_session_live_status(race_old.id, "idle")
        ch.store.set_session_live_status(race_new.id, "idle")
        ch.store.set_session_live_status(race_cancel.id, "idle")
        ch.store.set_session_live_status(rebind.id, "idle")
        arm_send(race_old.id, "ow:rsucc01")
        arm_send(race_cancel.id, "ow:rcncl01")
        arm_send(rebind.id, "ow:rrbnd01")
        race_old_snap = ch.store.get_conversation(race_old.id)
        race_cancel_snap = ch.store.get_conversation(race_cancel.id)
        rebind_snap = ch.store.get_conversation(rebind.id)
        assert (
            race_old_snap is not None and race_cancel_snap is not None and rebind_snap is not None
        )

        orig_get = ch.store.get_conversation
        armed_race: set[str] = set()
        seen_calls: dict[str, int] = {}

        def _get_on_third_read(cid: str) -> Any:
            if cid in armed_race:
                count = seen_calls.get(cid, 0) + 1
                seen_calls[cid] = count
                # Read 1: _wake_wait_owner fresh; Read 2: _true_state busy check;
                # Read 3: post_event_impl admission (after entering real handler).
                if count == 3:
                    armed_race.discard(cid)
                    if cid == race_old.id:
                        ch.store.reassign_live_children(
                            race_old.id,
                            race_new.id,
                            "race-succ",
                            reverse_of=False,
                            allow_empty=True,
                        )
                        ch.store.update_succession(
                            "race-succ", expected_phase="moved", phase="done"
                        )
                    elif cid == race_cancel.id:
                        rgen = ch.store.install_subtree_cancel(race_cancel.id).op.root_generation
                        ch.store.update_subtree_cancel_target(
                            race_cancel.id, rgen, race_cancel.id, state="confirmed"
                        )
                        ch.store.settle_subtree_cancel_op(race_cancel.id, rgen)
                    elif cid == rebind.id:
                        ch.store.replace_runner_id(rebind.id, "r-rebind-2")
            return orig_get(cid)

        monkeypatch.setattr(ch.store, "get_conversation", _get_on_third_read)
        armed_race.add(race_old.id)
        assert await wake(race_old_snap, "wake race succ", "ow:rsucc01") == "rejected"
        assert seen_calls.get(race_old.id, 0) == 3
        assert (orig_get(race_new.id).next_position or 0) == 0

        armed_race.add(race_cancel.id)
        assert await wake(race_cancel_snap, "wake race cancel", "ow:rcncl01") == "rejected"
        assert seen_calls.get(race_cancel.id, 0) == 3
        assert (orig_get(race_cancel.id).next_position or 0) == 0
        assert runner_client_calls == [live.id]

        # 4e: healthy live session rebound to another runner mid-admission -> deferred.
        armed_race.add(rebind.id)
        assert await wake(rebind_snap, "wake race rebind", "ow:rrbnd01") == "deferred"
        assert seen_calls.get(rebind.id, 0) == 3
        assert (orig_get(rebind.id).next_position or 0) == 0
        assert runner_client_calls == [live.id]
    finally:
        await sweeper.shutdown()


async def test_busy_to_idle_recheck_refreshes_wait_spec_and_parent(
    ch: _ControlledSweeperHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rechecking after running->idle must not probe a replaced spec or stale parent."""
    from omnigent.session_wait import (
        ManualWaitSpec,
        decode_wait_spec,
        encode_wait_meta,
        encode_wait_spec_labels,
    )

    parent1 = ch.store.create_conversation(title="p1")
    parent2 = ch.store.create_conversation(title="p2")
    child = ch.store.create_conversation(
        title="c1", parent_conversation_id=parent1.id, kind="sub_agent"
    )
    old_spec = ManualWaitSpec(
        id="w-old",
        session_id=child.id,
        host_id=None,
        kind="manual",
        summary="old wait",
        created_at=ch.now,
        deadline_at=ch.now + 300,
        cancel_gen=child.cancel_generation,
        archive_rev=child.archive_revision,
        declared_pos=child.next_position,
    )
    new_spec = ManualWaitSpec(
        id="w-new",
        session_id=child.id,
        host_id=None,
        kind="manual",
        summary="new wait",
        created_at=ch.now,
        deadline_at=ch.now + 300,
        cancel_gen=child.cancel_generation,
        archive_rev=child.archive_revision,
        declared_pos=child.next_position,
    )
    ch.store.set_labels(
        child.id, {**encode_wait_spec_labels(old_spec), WAIT_META_KEY: encode_wait_meta(old_spec)}
    )
    ch.store.set_session_live_status(child.id, "running")
    stale_conv = ch.store.get_conversation(child.id)
    assert stale_conv is not None

    seen: list[tuple[str, str | None]] = []
    orig_reconcile = ch.sweeper._reconcile_waits

    def recording_reconcile(
        convs: list[Conversation], parent_id: str | None, *args: Any, **kw: Any
    ):
        for item in convs:
            decoded = decode_wait_spec(item.labels)
            seen.append((decoded.id if decoded else "", parent_id))
        return orig_reconcile(convs, parent_id, *args, **kw)

    monkeypatch.setattr(ch.sweeper, "_reconcile_waits", recording_reconcile)

    async def _noop_wake(_owner: Conversation, _text: str, _attempt_id: str) -> NoticeOutcome:
        return "accepted"

    ch.sweeper._wake_wait_owner = _noop_wake

    # Case 1: spec replaced before recheck -> old_spec must not be reconciled/probed.
    ch.store.set_session_live_status(child.id, "idle")
    ch.store.set_labels(
        child.id, {**encode_wait_spec_labels(new_spec), WAIT_META_KEY: encode_wait_meta(new_spec)}
    )
    await ch.sweeper._process_one_owner_wait(stale_conv, ch.mono + 30.0, {})
    assert seen == []
    refreshed = ch.store.get_conversation(child.id)
    assert refreshed is not None
    await ch.sweeper._process_one_owner_wait(refreshed, ch.mono + 30.0, {})
    assert seen == [("w-new", parent1.id)]
    seen.clear()

    # Case 2: same spec, parent changed before recheck -> reconcile sees updated parent_id.
    from dataclasses import replace

    child_now = ch.store.get_conversation(child.id)
    assert child_now is not None
    ch.store.set_session_live_status(child.id, "running")
    stale_new = ch.store.get_conversation(child.id)
    assert stale_new is not None
    ch.store.set_session_live_status(child.id, "idle")
    orig_get = ch.store.get_conversation

    def _get_with_moved_parent(cid: str) -> Conversation | None:
        conv = orig_get(cid)
        if cid == child.id and conv is not None:
            return replace(conv, parent_conversation_id=parent2.id)
        return conv

    monkeypatch.setattr(ch.store, "get_conversation", _get_with_moved_parent)
    await ch.sweeper._process_one_owner_wait(stale_new, ch.mono + 30.0, {})
    assert seen == [("w-new", parent2.id)]


def test_labels_for_viewer_hides_trn_disposition_prefix() -> None:
    """Opaque internal checkin and notice labels never leak to API viewers."""
    from omnigent.server.owner_wake import (
        CHILD_IDLE_REVIEW_LABEL,
        TRN_DISPOSITION_PREFIX,
        WAIT_REVIEWING_KEY,
    )
    from omnigent.server.routes._sessions.orchestration import _labels_for_viewer

    hidden = {
        TRN_DISPOSITION_PREFIX + "a" * 32: "12345",
        TRN_VERIFY_PREFIX + "b" * 16: "{}",
        TRN_PENDING_INDEX_KEY: "12345",
        CHECKIN_DIGEST_ITEM_PREFIX + "1": "{}",
        WAIT_REVIEWING_KEY: "{}",
        CHILD_IDLE_REVIEW_LABEL: "{}",
    }
    cleaned = _labels_for_viewer(
        {**hidden, WAIT_META_KEY: '{"v":1}', "omnigent.custom": "keep"}, user_id=None
    )
    for key in hidden:
        assert key not in cleaned
    assert cleaned[WAIT_META_KEY] == '{"v":1}'
    assert cleaned["omnigent.custom"] == "keep"


async def test_child_session_summary_and_route_hide_internal_checkin_labels(db_uri: str) -> None:
    """Child summaries and ``GET /v1/sessions/{id}/child_sessions`` strip checkin internals."""
    from omnigent.server.owner_wake import (
        CHILD_IDLE_REVIEW_LABEL,
        TRN_DISPOSITION_PREFIX,
        WAIT_REVIEWING_KEY,
    )
    from omnigent.server.routes._sessions.helpers import _child_session_summary_from_conversation
    from omnigent.server.routes.sessions import create_sessions_router
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore

    hidden = {
        TRN_DISPOSITION_PREFIX + "a" * 32: "12345",
        TRN_VERIFY_PREFIX + "b" * 16: "{}",
        TRN_PENDING_INDEX_KEY: "12345",
        CHECKIN_DIGEST_ITEM_PREFIX + "1": "{}",
        WAIT_REVIEWING_KEY: "{}",
        CHILD_IDLE_REVIEW_LABEL: "{}",
    }
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(title="parent")
    child = store.create_conversation(
        title="worker:one",
        parent_conversation_id=parent.id,
        kind="sub_agent",
        labels={**hidden, WAIT_META_KEY: '{"v":1}', "omnigent.custom": "keep"},
    )
    summary = _child_session_summary_from_conversation(child, parent.id, None)
    for key in hidden:
        assert key not in summary.labels
    assert summary.labels[WAIT_META_KEY] == '{"v":1}'
    assert summary.labels["omnigent.custom"] == "keep"

    app = FastAPI()
    app.state.feature_flags = FeatureFlags()
    app.state.conversation_store = store
    app.state.permission_store = None
    app.include_router(
        create_sessions_router(
            conversation_store=store,
            agent_store=SqlAlchemyAgentStore(db_uri),
            app_state=app.state,
        ),
        prefix="/v1",
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(f"/v1/sessions/{parent.id}/child_sessions")
        assert resp.status_code == 200
        rows = resp.json()["data"]
        row = next(item for item in rows if item["id"] == child.id)
        for key in hidden:
            assert key not in row["labels"]
        assert row["labels"][WAIT_META_KEY] == '{"v":1}'
        assert row["labels"]["omnigent.custom"] == "keep"
    finally:
        await app.state.child_idle.shutdown()


async def test_b81_child_idle_settings_coexist_with_drift_stale_hours_and_scan_schedule(
    db_uri: str,
) -> None:
    """Batch 81 wait/batch settings coexist with Batch 80 ``driftStaleHours``."""
    from omnigent.server.user_preferences_store import (
        CHILD_IDLE_NAMESPACE,
        SqlAlchemyUserPreferencesStore,
        child_idle_scan_schedule,
        parse_child_idle_settings,
    )

    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    assert child_idle_scan_schedule(prefs) == (False, None)
    parsed = parse_child_idle_settings(
        {
            "enabled": True,
            "driftStaleHours": 9,
            "normalBatchWindowSeconds": 180,
            "waitOwnerResumeEnabled": True,
            "waitProbeIntervalSeconds": 45,
            "waitEndedGraceSeconds": 90,
            "waitFailedGraceSeconds": 30,
        }
    )
    assert parsed.drift_stale_hours == 9
    assert parsed.normal_batch_window_s == 180
    assert parsed.wait_owner_resume_enabled is True
    assert parsed.wait_probe_interval_s == 45
    assert parsed.wait_ended_grace_s == 90
    assert parsed.wait_failed_grace_s == 30

    prefs.patch_namespace(
        "alice@example.com",
        CHILD_IDLE_NAMESPACE,
        {"enabled": False, "driftStaleHours": 6, "normalBatchWindowSeconds": 120},
    )
    assert child_idle_scan_schedule(prefs) == (False, None)
    prefs.patch_namespace(
        "alice@example.com",
        CHILD_IDLE_NAMESPACE,
        {
            "enabled": True,
            "idleThresholdSeconds": 300,
            "driftStaleHours": 6,
            "normalBatchWindowSeconds": 120,
        },
    )
    needed, shortest = child_idle_scan_schedule(prefs)
    assert needed is True
    assert shortest == 300


async def test_b81_collect_groups_preserves_journal_head_ids_and_plan_drift_with_scan_schedule(
    db_uri: str,
) -> None:
    """``_collect_groups`` returns the 3-tuple, skips disabled scans, and emits stale drift."""
    from omnigent.server.child_idle import CHECKIN_DRIFT_KEY
    from omnigent.server.user_preferences_store import (
        CHILD_IDLE_NAMESPACE,
        SqlAlchemyUserPreferencesStore,
    )
    from omnigent.stores.session_journal_store import SessionJournalStore

    store = SqlAlchemyConversationStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    journal_store = SessionJournalStore(db_uri)
    parent = store.create_conversation(title="parent")
    store.create_conversation(
        title="worker:idle",
        parent_conversation_id=parent.id,
        kind="sub_agent",
    )
    childless_plan_owner = store.create_conversation(title="plan-only-parent")
    plan_append = journal_store.append(
        childless_plan_owner.id,
        "plan",
        {"name": "plan-b81", "steps": [{"id": "s1", "name": "Check drift"}]},
        idempotency_key="idem-plan-b81",
    )
    plan_created_at = plan_append.entry.created_at
    clock_now = {"t": plan_created_at + 5 * 3600}
    delivered: list[tuple[str, str]] = []

    async def _capture_notice(pid: str, txt: str, _claim: str) -> NoticeOutcome:
        delivered.append((pid, txt))
        return "accepted"

    app = FastAPI()
    app.state.user_preferences_store = prefs
    calls: list[str] = []
    original_list_children = store.list_conversations

    def _spy_list(*args: Any, **kwargs: Any) -> Any:
        calls.append("full_scan")
        return original_list_children(*args, **kwargs)

    store.list_conversations = _spy_list  # type: ignore[method-assign]
    sweeper = ChildIdleSweeper(
        conversation_store=store,
        permission_store=None,
        owns_parent=lambda _conv: True,
        post_notice=_capture_notice,
        post_checkin=None,
        liveness_lookup=None,
        host_registry=None,
        clock=lambda: clock_now["t"],
        resume_child=lambda _child, _claim: asyncio.sleep(0, result="accepted"),
    )
    sweeper._app = app
    groups, settings_by_parent, journal_head_ids = sweeper._collect_groups()
    assert groups == {}
    assert settings_by_parent == {}
    assert journal_head_ids == set()
    assert calls == []
    await sweeper._tick()
    assert delivered == []
    assert calls == []

    prefs.patch_namespace(
        "local",
        CHILD_IDLE_NAMESPACE,
        {
            "enabled": True,
            "minGapSeconds": 0,
            "driftStaleHours": 5,
            "normalBatchWindowSeconds": 120,
        },
    )
    clock_now["t"] = plan_created_at + 5 * 3600 - 1
    groups_on, settings_on, heads_on = sweeper._collect_groups()
    assert childless_plan_owner.id in heads_on
    assert childless_plan_owner.id in groups_on
    assert settings_on[childless_plan_owner.id].drift_stale_hours == 5
    assert settings_on[childless_plan_owner.id].normal_batch_window_s == 120
    await sweeper._tick()
    assert [txt for pid, txt in delivered if pid == childless_plan_owner.id] == []
    pre_owner = store.get_conversation(childless_plan_owner.id)
    assert pre_owner is not None and CHECKIN_DRIFT_KEY not in pre_owner.labels

    clock_now["t"] = plan_created_at + 5 * 3600
    await sweeper._tick()
    owner_notices = [txt for pid, txt in delivered if pid == childless_plan_owner.id]
    assert len(owner_notices) == 1
    assert "[System: child status check-in]" in owner_notices[0]
    assert "Plan drift:\n" in owner_notices[0]
    drift_line = owner_notices[0].split("Plan drift:\n", 1)[1].splitlines()[0]
    drift_payload = json.loads(drift_line)
    assert drift_payload["step_id"] == "s1"
    assert drift_payload["step_name"] == "Check drift"
    assert drift_payload["kind"] == "unlinked_stale"
    assert drift_payload["stale_hours"] == 5
    after_owner = store.get_conversation(childless_plan_owner.id)
    assert after_owner is not None and CHECKIN_DRIFT_KEY in after_owner.labels
    assert all("Plan drift:" not in txt for pid, txt in delivered if pid == parent.id)

    clock_now["t"] = plan_created_at + 5 * 3600 + 600
    await sweeper._tick()
    assert [txt for pid, txt in delivered if pid == childless_plan_owner.id] == owner_notices


async def test_b81_digest_approvals_and_notice_target_preserves_normal_notices(
    db_uri: str,
) -> None:
    """``notice_target`` refuses moved/cold targets and pending approvals bypass batching."""
    from starlette.requests import Request as StarletteRequest

    from omnigent.runtime import pending_elicitations
    from omnigent.server.feature_flags import FeatureFlags
    from omnigent.server.owner_wake import CHECKIN_DIGEST_ITEM_PREFIX
    from omnigent.server.routes.sessions import routes_events as routes_events_mod
    from omnigent.server.schemas import SessionEventInput
    from omnigent.server.user_preferences_store import (
        CHILD_IDLE_NAMESPACE,
        SqlAlchemyUserPreferencesStore,
    )
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore

    store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    prefs.patch_namespace(
        "local",
        CHILD_IDLE_NAMESPACE,
        {"enabled": False, "normalBatchWindowSeconds": 180},
    )
    old = store.create_conversation(title="origin", runner_id="runner-old")
    new = store.create_conversation(title="successor", runner_id="runner-new")
    child = store.create_conversation(
        title="worker:done",
        parent_conversation_id=new.id,
        kind="sub_agent",
        runner_id="runner-new",
    )
    store.set_labels(old.id, {SUCCEEDED_BY_LABEL_KEY: new.id})
    app = FastAPI()
    app.state.feature_flags = FeatureFlags()
    app.state.conversation_store = store
    app.state.permission_store = None
    app.state.user_preferences_store = prefs
    app.state.standing_approval_service = SimpleNamespace(first_message=lambda _conv, b: b)
    import omnigent.server.routes.sessions as sessions_pkg

    orig_relay_ready = sessions_pkg._ensure_runner_relay_ready

    async def _noop_relay(*_a: Any, **_kw: Any) -> None:
        return None

    sessions_pkg._ensure_runner_relay_ready = _noop_relay  # type: ignore[assignment]
    forwarded_requests: list[httpx.Request] = []
    runner_online = {"flag": False}

    def _runner_handler(request: httpx.Request) -> httpx.Response:
        forwarded_requests.append(request)
        return httpx.Response(202, json={"queued": True, "forwarded": True})

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler), base_url="http://runner"
    )

    def _route_runner(*_a: Any, **_kw: Any) -> Any:
        if not runner_online["flag"]:
            raise LookupError("offline")
        return SimpleNamespace(client=fake_runner)

    routes_events_mod.register_events_routes(
        app.router,
        conversation_store=store,
        agent_store=agent_store,
        runner_router=SimpleNamespace(
            runner_is_online=lambda _rid: runner_online["flag"],
            get_client=lambda _rid: fake_runner if runner_online["flag"] else None,
            client_for_session_resources=_route_runner,
            client_for_session_control=_route_runner,
            require_runtime_support=lambda *_a, **_kw: None,
        ),
        runner_tunnel_tokens=frozenset({"tok-b81"}),
        app_state=app.state,
    )

    def _make_request(
        session_id: str,
        target: tuple[str, str | None] | None,
        *,
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> StarletteRequest:
        scope = {
            "type": "http",
            "method": "POST",
            "path": f"/sessions/{session_id}/events",
            "headers": headers or [],
            "app": app,
        }
        req = StarletteRequest(scope)
        req.state._internal_runtime_notice = True
        if target is not None:
            req.state.notice_target = target
        return req

    try:
        moved_res = await app.state.attention_post_event(
            _make_request(old.id, (old.id, "runner-old")),
            old.id,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "notice"}]},
            ),
        )
        assert moved_res == {"queued": False, "reason": "notice_target_changed"}

        cold_res = await app.state.attention_post_event(
            _make_request(new.id, (new.id, "runner-new")),
            new.id,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "notice"}]},
            ),
        )
        assert cold_res == {"queued": False, "reason": "notice_target_changed"}

        wake_body = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": "[System: child finished]"}],
                "created_by": "local",
                "subagent_wake_meta": {
                    "child_id": child.id,
                    "work_id": "work-b81",
                    "attempt_id": "att-b81",
                    "occurred_at": 1700000000,
                    "status": "completed",
                    "detail_ref": "ref-b81",
                    "has_deferred_approvals": False,
                },
            },
        )
        runner_online["flag"] = True
        runner_headers = [(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode("ascii"), b"tok-b81")]
        batched_res = await app.state.attention_post_event(
            _make_request(new.id, None, headers=runner_headers),
            new.id,
            wake_body,
        )
        assert isinstance(batched_res, dict) and batched_res.get("batched") is True
        assert len(forwarded_requests) == 0
        after_batch = store.get_conversation(new.id)
        assert after_batch is not None
        batch_items = [k for k in after_batch.labels if k.startswith(CHECKIN_DIGEST_ITEM_PREFIX)]
        assert len(batch_items) == 1

        pending_elicitations.record_publish(
            child.id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "req-b81",
                "params": {"kind": "approval"},
            },
        )
        assert bool(pending_elicitations.snapshot_for(child.id)) is True
        try:
            bypass_res = await app.state.attention_post_event(
                _make_request(new.id, None, headers=runner_headers),
                new.id,
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "[System: child finished]"}],
                        "created_by": "local",
                        "subagent_wake_meta": {
                            "child_id": child.id,
                            "work_id": "work-b81-2",
                            "attempt_id": "att-b81-2",
                            "occurred_at": 1700000001,
                            "status": "completed",
                            "detail_ref": "ref-b81-2",
                            "has_deferred_approvals": False,
                        },
                    },
                ),
            )
            assert isinstance(bypass_res, dict) and bypass_res.get("batched") is not True
            assert len(forwarded_requests) == 1
            after_bypass = store.get_conversation(new.id)
            assert after_bypass is not None
            assert [
                k for k in after_bypass.labels if k.startswith(CHECKIN_DIGEST_ITEM_PREFIX)
            ] == batch_items
        finally:
            pending_elicitations.resolve(child.id, "req-b81")
    finally:
        sessions_pkg._ensure_runner_relay_ready = orig_relay_ready  # type: ignore[assignment]
        await fake_runner.aclose()
        await app.state.test_run_notices.shutdown()
        await app.state.child_idle.shutdown()


async def test_b81_approval_echo_publishes_when_wake_confirm_raises(db_uri: str) -> None:
    """A failing wake-confirmation lookup never blocks a native approval echo's restore/publish."""
    import omnigent.server.owner_wake as owner_wake_mod
    from omnigent.server.routes._sessions import orchestration as orch_mod
    from omnigent.server.schemas import SessionEventInput
    from tests.server.helpers import start_session_stream_collector

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="approval-echo", runner_id="r-1")
    pending_inputs.reset_for_tests()
    older_sid = "1" * 32
    offer_sid = "2" * 32
    older_pending_id = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": "older user msg"}],
        stable_id=older_sid,
    )
    offer_pending_id = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": "[System: approval offer]"}],
        stable_id=offer_sid,
        runtime_notice=True,
    )
    assert older_pending_id == pending_inputs.make_pending_id(conv.id, older_sid)
    assert pending_inputs.pending_ids(conv.id) == [older_pending_id, offer_pending_id]
    confirm_calls: list[tuple[str, str]] = []
    orig_confirm = owner_wake_mod.confirm_wake_turn_started

    def _boom(*args: Any, **_kw: Any) -> bool:
        confirm_calls.append((args[1], args[2]))
        raise RuntimeError("transient store read failure")

    echo_event = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "stable_id": offer_sid,
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "[System: approval offer]"}],
            },
        },
    )
    collector = await start_session_stream_collector(conv.id)
    owner_wake_mod.confirm_wake_turn_started = _boom  # type: ignore[assignment]
    try:
        persisted_id, deduplicated = await orch_mod._persist_external_conversation_item_unlocked(
            conv.id,
            conv,
            echo_event,
            store,
        )
        assert persisted_id == offer_sid
        assert deduplicated is False
        assert confirm_calls == [(conv.id, offer_sid)]
        assert pending_inputs.pending_ids(conv.id) == [older_pending_id]
        published_event = await collector.next_event()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        extra_after_first: list[dict[str, Any]] = []
        while not collector.queue.empty():
            extra_after_first.append(collector.queue.get_nowait())
        assert extra_after_first == []
        assert published_event["type"] == "session.input.consumed"
        assert published_event["data"]["item_id"] == offer_sid
        assert published_event["data"]["cleared_pending_id"] == offer_pending_id
        assert published_event["data"]["data"]["role"] == "user"
        assert published_event["data"]["data"]["content"] == [
            {"type": "input_text", "text": "[System: approval offer]"}
        ]
        assert published_event["data"]["data"].get("delivery_confirmed", True) is not False
        assert [item.id for item in store.list_items(conv.id).data] == [offer_sid]

        retry_pending_id = pending_inputs.record(
            conv.id,
            [{"type": "input_text", "text": "[System: approval offer]"}],
            stable_id=offer_sid,
            runtime_notice=True,
        )
        assert retry_pending_id == offer_pending_id
        retry_id, retry_dedup = await orch_mod._persist_external_conversation_item_unlocked(
            conv.id,
            conv,
            echo_event,
            store,
        )
        assert retry_id == offer_sid
        assert retry_dedup is True
        assert confirm_calls == [(conv.id, offer_sid)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        extra_after_retry: list[dict[str, Any]] = []
        while not collector.queue.empty():
            extra_after_retry.append(collector.queue.get_nowait())
        assert extra_after_retry == []
        assert [item.id for item in store.list_items(conv.id).data] == [offer_sid]
        assert older_pending_id in pending_inputs.pending_ids(conv.id)
    finally:
        owner_wake_mod.confirm_wake_turn_started = orig_confirm  # type: ignore[assignment]
        await collector.stop()
        pending_inputs.reset_for_tests()


async def test_b81_succession_transfers_notice_disposition_and_preserves_peer_routes_contract(
    db_uri: str,
) -> None:
    """Succession transfers dispositions, drops waits/digests, and preserves peer API."""
    import inspect

    from omnigent.entities.peer_message import SessionPeerMessage
    from omnigent.server.owner_wake import (
        CHECKIN_DIGEST_ITEM_PREFIX,
        TRN_DISPOSITION_PREFIX,
        TRN_PENDING_INDEX_KEY,
        TRN_VERIFY_PREFIX,
        WAIT_REVIEWING_KEY,
    )
    from omnigent.server.routes.sessions.routes_peer import (
        peer_thread_origin_is_receiver,
        register_peer_routes,
    )
    from omnigent.server.session_succession import commit_succession_move
    from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore

    store = SqlAlchemyConversationStore(db_uri)
    old = store.create_conversation(title="origin", runner_id="r-1")
    new = store.create_conversation(title="successor", runner_id="r-1")
    disp_key = TRN_DISPOSITION_PREFIX + "c" * 32
    store.set_labels(
        old.id,
        {
            disp_key: "?9999999999",
            TRN_VERIFY_PREFIX + "abc12345": "{}",
            TRN_PENDING_INDEX_KEY: "9999999999",
            CHECKIN_DIGEST_ITEM_PREFIX + "1": "{}",
            WAIT_REVIEWING_KEY: '{"cid":"old"}',
            WAIT_META_KEY: '{"v":1}',
        },
    )
    await commit_succession_move(
        store, old.id, new.id, "rot-b81", reverse_of=False, allow_empty=True
    )
    moved_old = store.get_conversation(old.id)
    moved_new = store.get_conversation(new.id)
    assert moved_old is not None and moved_new is not None
    assert moved_new.labels.get(disp_key) == "?9999999999"
    assert moved_new.labels.get(WAIT_REVIEWING_KEY) == '{"cid":"old"}'
    assert not any(k.startswith(TRN_VERIFY_PREFIX) for k in moved_new.labels)
    assert TRN_PENDING_INDEX_KEY not in moved_new.labels
    assert not any(k.startswith(CHECKIN_DIGEST_ITEM_PREFIX) for k in moved_new.labels)
    assert WAIT_META_KEY not in moved_new.labels
    peer_store = SqlAlchemyPeerMessageStore(db_uri)
    orig = peer_store.create(
        SessionPeerMessage(
            id="a" * 32,
            sender_session_id=new.id,
            receiver_session_id=old.id,
            text="question",
            ref="ref-b81",
            state="delivered",
            created_at=100,
        )
    )
    reply = peer_store.create(
        SessionPeerMessage(
            id="b" * 32,
            sender_session_id=old.id,
            receiver_session_id=new.id,
            text="answer",
            ref="ref-b81-reply",
            correlation_id="ref-b81",
            in_reply_to=orig.id,
            state="delivered",
            created_at=101,
        )
    )
    assert peer_store.mark_replied(orig.id, reply.id, 101) is True
    assert peer_thread_origin_is_receiver(peer_store, reply) is True
    assert callable(peer_thread_origin_is_receiver)
    app = FastAPI()
    routes = register_peer_routes(
        app.router,
        conversation_store=store,
        app_state=app.state,
        runner_router=SimpleNamespace(runner_is_online=lambda _rid: True),
        post_event_impl=lambda *_a, **_kw: asyncio.sleep(0, result={"queued": True}),
    )
    try:
        assert "in_reply_to" in inspect.signature(routes.send).parameters
    finally:
        await app.state.child_idle.shutdown()


async def test_b81_notice_target_refuses_startup_hold_and_piggyback_settles_on_hold(
    db_uri: str,
) -> None:
    """Checked notices refuse startup holds; piggybacked notices park and settle accepted."""
    import time
    from unittest.mock import AsyncMock, patch

    from fastapi import Request
    from fastapi.responses import JSONResponse

    from omnigent.db.db_models import current_workspace_id
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server import host_load_queue as hlq
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.host_load_queue import HostLoadQueue
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes.sessions import create_sessions_router
    from omnigent.server.routes.sessions import routes_events as re_mod
    from omnigent.server.startup_inputs import STARTUP_LABEL, ManagedStartupInputs
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    store = SqlAlchemyConversationStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    host_store = HostStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    hosts = HostRegistry()
    host_id = "a" * 32
    owner = "owner@example.com"
    perms.ensure_user(owner, is_admin=False)
    host_store.upsert_on_connect(host_id, "Synthetic Host", owner)
    prefs.patch_namespace(
        owner,
        "child_idle",
        {"enabled": True, "normalBatchWindowSeconds": 120},
    )

    req_state: dict[str, Any] = {"target": None, "runtime_notice": False}
    app = FastAPI()

    @app.middleware("http")
    async def _inject_notice_target(request: Request, call_next: Any) -> Any:
        if req_state["target"] is not None:
            request.state.notice_target = req_state["target"]
        if req_state["runtime_notice"]:
            request.state.runtime_notice = True
        return await call_next(request)

    @app.exception_handler(OmnigentError)
    async def _on_err(_req: Any, exc: OmnigentError) -> JSONResponse:
        status = 409 if exc.code == ErrorCode.CONFLICT else 404
        return JSONResponse(status_code=status, content={"code": str(exc.code)})

    runner_posts: list[httpx.Request] = []

    def _runner_handler(request: httpx.Request) -> httpx.Response:
        runner_posts.append(request)
        return httpx.Response(202, json={"queued": True, "forwarded": True})

    fake_http = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler), base_url="http://runner"
    )
    fake_client = fake_http

    inputs = ManagedStartupInputs(store, hosts, app=app)
    app.state.conversation_store = store
    app.state.permission_store = perms
    app.state.project_store = projects
    app.state.host_store = host_store
    app.state.host_registry = hosts
    app.state.host_load_inputs = inputs
    app.state.startup_inputs = inputs
    app.state.tunnel_registry = SimpleNamespace(
        get=lambda rid: fake_client if rid in {"runner-2", "runner-p"} else None
    )
    app.state.host_load_queue = HostLoadQueue(store, app=app)
    app.state.child_cap_locks = ChildCapLocks()
    app.state.user_preferences_store = prefs
    app.state.system_status = None
    app.state.agent_store = None
    app.state.agent_cache = None
    app.state.file_store = None
    app.state.artifact_store = None
    app.state.feature_flags = FeatureFlags(frozenset())
    app.state.standing_approval_service = SimpleNamespace(first_message=lambda _c, b: b)
    app.state.auth_provider = SimpleNamespace(
        get_user_id=lambda _r: owner,
        is_admin=lambda _u: False,
        is_enabled=lambda: True,
    )
    app.include_router(
        create_sessions_router(
            conversation_store=store,
            agent_store=SimpleNamespace(get=lambda _id: None),
            permission_store=perms,
            auth_provider=app.state.auth_provider,
            host_registry=hosts,
            project_store=projects,
            runner_tunnel_tokens=frozenset({"tok-b81-hold"}),
            register_startup_dispatch=lambda handler: setattr(inputs, "dispatch", handler),
            app_state=app.state,
        ),
        prefix="/v1",
    )
    assert inputs.dispatch is not None

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1) releasing@ hold appearing during lookup refuses notice_target without enqueue.
            conv = store.create_conversation(
                host_id=host_id,
                agent_id="b" * 32,
                runner_id="runner-1",
                workspace="/opt/work/nt-hold",
            )
            perms.grant(owner, conv.id, LEVEL_OWNER)
            req_state["target"] = (conv.id, "runner-1")
            req_state["runtime_notice"] = True

            async def _hold_during_lookup(*_a: Any, **_kw: Any) -> Any:
                store.set_labels(conv.id, {hlq.LABEL: f"releasing@{host_id}"})
                return fake_client

            with patch.object(re_mod, "_get_runner_client", side_effect=_hold_during_lookup):
                resp = await client.post(
                    f"/v1/sessions/{conv.id}/events",
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "[System: checked notice]"}
                            ],
                        },
                    },
                )
            assert resp.status_code == 202
            assert resp.json() == {"queued": False, "reason": "notice_target_changed"}
            assert store.list_pending_inputs(conv.id) == []
            assert runner_posts == []
            store.replace_runner_id(conv.id, "runner-2")
            store.delete_label(conv.id, hlq.LABEL)
            rebound = store.get_conversation(conv.id)
            assert rebound is not None and inputs.drains_here(app, rebound) is True
            with patch.object(re_mod, "_get_runner_client", AsyncMock(return_value=fake_client)):
                started = await inputs.deliver_pending(app, conv.id)
                assert started is True
                drain = inputs._drains.get((current_workspace_id(), conv.id))
                assert drain is not None
                await drain[0]
            assert runner_posts == []

            # 2) wait_for_startup refuses notice_target without enqueue.
            conv_start = store.create_conversation(
                host_id=host_id, runner_id="runner-1", workspace="/opt/work/nt-start"
            )
            perms.grant(owner, conv_start.id, LEVEL_OWNER)
            store.set_labels(conv_start.id, {STARTUP_LABEL: "pending"})
            req_state["target"] = (conv_start.id, "runner-1")
            req_state["runtime_notice"] = True
            with (
                patch.object(inputs, "accepts", AsyncMock(return_value=True)),
                patch.object(inputs, "deliver_pending", AsyncMock(return_value=True)),
                patch.object(re_mod, "_get_runner_client", AsyncMock(return_value=fake_client)),
            ):
                resp_start = await client.post(
                    f"/v1/sessions/{conv_start.id}/events",
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "[System: startup notice]"}
                            ],
                        },
                    },
                )
            assert resp_start.status_code == 202
            assert resp_start.json() == {"queued": False, "reason": "notice_target_changed"}
            assert store.list_pending_inputs(conv_start.id) == []
            assert runner_posts == []

            # 3) Piggybacked runner_runtime_notice parks under releasing@ and settles accepted.
            parent = store.create_conversation(
                host_id=host_id,
                agent_id="b" * 32,
                runner_id="runner-p",
                workspace="/opt/work/nt-parent",
            )
            child = store.create_conversation(
                host_id=host_id,
                runner_id="runner-c",
                parent_conversation_id=parent.id,
                kind="sub_agent",
                workspace="/opt/work/nt-child",
            )
            perms.grant(owner, parent.id, LEVEL_OWNER)
            now_s = int(time.time())
            ws_id = current_workspace_id()
            enqueue_digest_item(
                store,
                parent.id,
                child_id=child.id,
                task_id="task-queued-hold",
                attempt_id="att-queued-hold",
                occurred_at=now_s,
                outcome="completed",
                detail_ref="ref-queued-hold",
                cancel_gen=parent.cancel_generation,
                auth_scope_key=compute_auth_scope_key(owner, "standard", workspace_id=ws_id),
                workspace_id=ws_id,
                window_s=120,
                now=now_s,
            )
            req_state["target"] = None
            req_state["runtime_notice"] = False

            async def _hold_parent_during_lookup(*_a: Any, **_kw: Any) -> Any:
                store.set_labels(parent.id, {hlq.LABEL: f"releasing@{host_id}"})
                return fake_client

            with patch.object(
                re_mod, "_get_runner_client", side_effect=_hold_parent_during_lookup
            ):
                resp_pb = await client.post(
                    f"/v1/sessions/{parent.id}/events",
                    headers={RUNNER_TUNNEL_TOKEN_HEADER: "tok-b81-hold"},
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "[System: child failed]"}],
                            "created_by": owner,
                            "subagent_wake_meta": {
                                "child_id": child.id,
                                "work_id": "task-failed-hold",
                                "attempt_id": "att-failed-hold",
                                "occurred_at": now_s,
                                "status": "failed",
                                "detail_ref": "ref-failed-hold",
                                "has_deferred_approvals": False,
                            },
                        },
                    },
                )
            assert resp_pb.status_code == 202
            pb_json = resp_pb.json()
            assert pb_json.get("queued") is True and pb_json.get("startup_held") is True
            pending_rows = store.list_pending_inputs(parent.id)
            assert len(pending_rows) == 1
            dumped = json.dumps(pending_rows[0].model_dump(), default=str)
            assert "task-queued-hold" in dumped and "child failed" in dumped
            assert runner_posts == []
            parent_after = store.get_conversation(parent.id)
            assert parent_after is not None
            assert CHECKIN_DIGEST_DUE_KEY not in parent_after.labels
            assert not [k for k in parent_after.labels if k.startswith(CHECKIN_DIGEST_ITEM_PREFIX)]

            # Positive control: releasing the hold genuinely drains the parked combined notice.
            store.delete_label(parent.id, hlq.LABEL)
            parent_ready = store.get_conversation(parent.id)
            assert parent_ready is not None and inputs.drains_here(app, parent_ready) is True
            with (
                patch.object(re_mod, "_ensure_runner_relay_ready", AsyncMock(return_value=None)),
                patch.object(re_mod, "_get_runner_client", AsyncMock(return_value=fake_client)),
            ):
                pb_started = await inputs.deliver_pending(app, parent.id)
                assert pb_started is True
                pb_drain = inputs._drains.get((ws_id, parent.id))
                assert pb_drain is not None
                await pb_drain[0]
            assert len(runner_posts) == 1
            delivered_body = runner_posts[0].content.decode("utf-8", "replace")
            assert "task-queued-hold" in delivered_body and "child failed" in delivered_body
    finally:
        await fake_http.aclose()
        await app.state.test_run_notices.shutdown()
        await app.state.child_idle.shutdown()
