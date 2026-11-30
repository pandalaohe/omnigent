"""Tests for suppress_recovery_turn in the session-init protocol.

Regression coverage for the race where a server-persisted message appears in
the runner's history load during create_session, causes a recovery turn to
start, and the subsequent message-forward is then buffered (and optionally
double-processed).

The race is exercised via two paths:
1. SDK harness: the server calls session-init *after* persisting the message
   (the managed-sandbox-wake / relaunch path) and then forwards the message.
   Without suppress_recovery_turn the runner would start a recovery turn from
   history, see _active_turns occupied when the forward arrives, buffer it,
   and process it a second time once the recovery turn finishes.
2. The fix: suppress_recovery_turn=True in the session-init envelope causes
   the runner to skip the recovery-turn check, leaving _active_turns empty so
   the forward triggers the turn exactly once.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner import create_runner_app
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_history import CANCELLATION_MARKER_TEXT
from omnigent.runner.session_init_protocol import (
    build_runner_session_init_payload,
)
from omnigent.session_recovery import RECOVERY_NOTICE, RECOVERY_PROMPT
from omnigent.spec.types import AgentSpec
from omnigent.tools.builtins.browser import BROWSER_TOOL_NAMES
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import make_test_terminal_instance

# ── helpers ────────────────────────────────────────────────────────────


AGENT_ID = "ag_recover_test"
SESSION_ID = "conv_recover_test"

_PENDING_USER_MESSAGE = {
    "id": "msg_001",
    "type": "message",
    "role": "user",
    "content": [{"type": "input_text", "text": "hello from history"}],
}
_ITEMS_PAGE = {
    "object": "list",
    "data": [_PENDING_USER_MESSAGE],
    "has_more": False,
}


class _HistoryServerClient:
    """Returns one pre-persisted user message from GET /items.

    Simulates the server state after the message has been persisted to DB
    but before the forward reaches the runner — exactly the window that
    causes the recovery-turn race.
    """

    class _Resp:
        status_code = 200

        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

        def raise_for_status(self) -> None:
            pass

    async def get(self, url: str, **kwargs: Any) -> _Resp:
        del kwargs
        if url.rstrip("/").endswith("/items"):
            return self._Resp(_ITEMS_PAGE)
        return self._Resp({})

    async def post(self, url: str, **kwargs: Any) -> _Resp:
        del url, kwargs
        return self._Resp({})

    async def patch(self, url: str, **kwargs: Any) -> _Resp:
        del url, kwargs
        return self._Resp({})


class _CatchUpServerClient(_HistoryServerClient):
    """Return no history until the test exposes a missed user item."""

    def __init__(self, *, items_page: dict[str, Any] | None = None) -> None:
        self.expose_item = False
        self.items_page = _ITEMS_PAGE if items_page is None else items_page

    async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
        del kwargs
        if url.rstrip("/").endswith(f"/sessions/{SESSION_ID}/items"):
            page = self.items_page if self.expose_item else {"data": [], "has_more": False}
            return self._Resp(page)
        if url.rstrip("/").endswith("/items"):
            return self._Resp({"data": [], "has_more": False})
        return self._Resp({})


_TRAILING_ROUTING_DECISION = {
    "id": "rd_001",
    "type": "routing_decision",
    "decision": "continue",
}
_ITEMS_PAGE_WITH_TRAILING_ROUTING = {
    "object": "list",
    "data": [_PENDING_USER_MESSAGE, _TRAILING_ROUTING_DECISION],
    "has_more": False,
}


class _TrailingNonInputServerClient(_HistoryServerClient):
    """History whose last raw item converts to no input item.

    The user message before the routing decision is still the trailing
    converted item, so the recovery turn starts — but the raw cursor points
    at the routing decision instead of at the message the turn ran.
    """

    async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
        if url.rstrip("/").endswith("/items"):
            return self._Resp(_ITEMS_PAGE_WITH_TRAILING_ROUTING)
        return await super().get(url, **kwargs)


class _GatedHistoryServerClient(_HistoryServerClient):
    """Gates the two history fetches of the init-replay race.

    The first GET (create_session's fetch) blocks until ``release_init``; the
    second (the forward's cold-branch load) blocks until ``release_forward``.
    Holding both open lets the init replay start while the forward is parked
    after its first dedup check.
    """

    def __init__(self) -> None:
        self.init_entered = asyncio.Event()
        self.forward_entered = asyncio.Event()
        self.release_init = asyncio.Event()
        self.release_forward = asyncio.Event()
        self._calls = 0

    async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
        if url.rstrip("/").endswith(f"/sessions/{SESSION_ID}/items"):
            call = self._calls
            self._calls += 1
            if call == 0:
                self.init_entered.set()
                await self.release_init.wait()
            elif call == 1:
                self.forward_entered.set()
                await self.release_forward.wait()
            return self._Resp(_ITEMS_PAGE)
        return await super().get(url, **kwargs)


def _build_sdk_app(
    server_client: Any,
    resource_registry: SessionResourceRegistry | None = None,
) -> tuple[FastAPI, _FakeProcessManager, _ScriptedHarnessClient]:
    spec = AgentSpec(spec_version=1, name="t")
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "hi"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        resource_registry=resource_registry,
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )
    return app, pm, harness_client


def _session_init_payload(
    *,
    suppress_recovery_turn: bool,
    server_version: str = "0.0.0-test",
) -> dict[str, Any]:
    from omnigent.entities import Conversation

    conv = Conversation(
        id=SESSION_ID,
        agent_id=AGENT_ID,
        runner_id="runner_test",
        created_at=0,
        updated_at=0,
        root_conversation_id=SESSION_ID,
    )
    return build_runner_session_init_payload(
        conv,
        server_version=server_version,
        suppress_recovery_turn=suppress_recovery_turn,
    )


def _assert_browser_tools_hidden(body: dict[str, Any]) -> None:
    tool_names = {
        function["name"]
        for tool in body.get("tools", [])
        if isinstance(tool, dict)
        and isinstance((function := tool.get("function")), dict)
        and isinstance(function.get("name"), str)
    }
    assert tool_names, "expected non-browser framework tools to remain advertised"
    assert tool_names.isdisjoint(BROWSER_TOOL_NAMES), (
        "headless internal turn advertised browser tools: "
        f"{sorted(tool_names & BROWSER_TOOL_NAMES)}"
    )


def _init_rows(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """Return the ``runner_session_initialized`` attributes in emission order."""
    return [
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "runner_session_initialized"
    ]


# ── tests ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_suppress_recovery_turn_prevents_recovery_turn_from_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """suppress_recovery_turn=True: create_session must not start a recovery turn.

    When the runner loads history and finds a pending user message, it would
    normally start a crash-recovery turn.  With suppress_recovery_turn set the
    turn must be suppressed so the server's subsequent message-forward can
    trigger it cleanly.

    Asserts:
    - No turn is running after the session-init POST returns.
    - A subsequent message-forward triggers exactly one turn.
    """
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=True),
        )
        assert init_resp.status_code == 201, init_resp.text

        # Give the event loop a turn — a recovery turn (if started) would now
        # be scheduled and could have updated _active_turns.
        await asyncio.sleep(0)

        # Session must be idle: suppress_recovery_turn suppressed the turn.
        get_resp = await client.get(f"/v1/sessions/{SESSION_ID}")
        assert get_resp.status_code == 200, get_resp.text
        assert get_resp.json().get("status") == "idle", (
            "Session must be idle after session-init with suppress_recovery_turn=True; "
            "a recovery turn was started from history instead."
        )
        (init_row,) = _init_rows(caplog)
        assert init_row["recovery_turn"] == "none"
        assert init_row["suppress_recovery_turn"] is True
        assert init_row["history_len"] == 1

        # Now forward the message — this should trigger exactly one turn.
        forward_resp = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            params={"stream": "true"},
            json={
                "type": "message",
                "role": "user",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "hello"}],
                "persisted_item_id": "msg_001",
            },
        )
        assert forward_resp.status_code == 200, (
            f"Message forward returned {forward_resp.status_code}: {forward_resp.text}"
        )
        _ = forward_resp.text  # drain the streaming response

        assert len(harness.posted_bodies) == 1, (
            f"Expected exactly one harness call (one turn); got {len(harness.posted_bodies)}"
        )


@pytest.mark.asyncio
async def test_recovery_turn_drops_forward_of_its_starting_item(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A replay turn from history consumes the item the server then forwards.

    Without suppress_recovery_turn the runner sees the persisted user message
    in history and starts a recovery turn from it.  The server's forward of
    that same item (persisted_item_id) must be dropped as already started:
    otherwise the message runs twice — either as a second turn, or buffered
    and replayed after the recovery turn.
    """
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=False),
        )
        assert init_resp.status_code == 201, init_resp.text

        # Wait for actual completion instead of assuming a scheduler delay.
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)

        # The recovery turn consumed the history message — harness was called once.
        assert len(harness.posted_bodies) == 1, (
            "Expected recovery turn to call the harness once after create_session "
            f"without suppress_recovery_turn; got {len(harness.posted_bodies)}"
        )
        _assert_browser_tools_hidden(harness.posted_bodies[0])
        assert _init_rows(caplog)[0]["recovery_turn"] == "history_resume"

        # The server now forwards the very item the recovery turn started
        # from; it must be dropped, not run again.
        forward_resp = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "hello"}],
                "persisted_item_id": "msg_001",
            },
        )
        assert forward_resp.status_code == 202, (
            f"Message forward returned {forward_resp.status_code}: {forward_resp.text}"
        )
        assert forward_resp.json().get("status") == "already_started"

        assert len(harness.posted_bodies) == 1, (
            "Forward of the recovery turn's own item ran a second harness turn; "
            f"got {len(harness.posted_bodies)}"
        )

        get_resp = await client.get(f"/v1/sessions/{SESSION_ID}")
        assert get_resp.status_code == 200, get_resp.text
        assert get_resp.json().get("status") == "idle", (
            f"the dropped forward must leave the session idle, not failed: {get_resp.json()}"
        )


@pytest.mark.asyncio
async def test_recovery_turn_drops_forward_when_a_non_input_item_trails() -> None:
    """The replayed id comes from the converted history, not the raw cursor.

    A routing decision trails the user message: it is the last raw item, while
    the user message is the last converted input item.  Recording the raw
    cursor would drop no forward and run the message twice.
    """
    app, _pm, harness = _build_sdk_app(_TrailingNonInputServerClient())

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=False),
        )
        assert init_resp.status_code == 201, init_resp.text
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == 1, (
            "the trailing converted user message must still start a recovery turn; "
            f"got {len(harness.posted_bodies)} harness call(s)"
        )

        forward_resp = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "hello from history"}],
                "persisted_item_id": "msg_001",
            },
        )
        assert forward_resp.status_code == 202, forward_resp.text
        assert forward_resp.json().get("status") == "already_started", (
            "the forward of the message the recovery turn replayed must be "
            f"dropped; got {forward_resp.json()}"
        )
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
    assert len(harness.posted_bodies) == 1, (
        f"the replayed message ran the harness {len(harness.posted_bodies)} times"
    )


@pytest.mark.asyncio
async def test_forward_during_recovery_turn_is_dropped_not_buffered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forward arriving while the replay turn runs must not be buffered.

    The buffered path is the other half of the double-run: the item would be
    processed again by _check_and_start_next_turn once the recovery turn ends.
    """
    started, release = asyncio.Event(), asyncio.Event()
    original = _ScriptedHarnessClient._StreamHandle.aiter_text

    async def gated_stream(handle: Any) -> Any:
        started.set()
        await release.wait()
        async for frame in original(handle):
            yield frame

    monkeypatch.setattr(_ScriptedHarnessClient._StreamHandle, "aiter_text", gated_stream)
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=False),
        )
        assert init_resp.status_code == 201, init_resp.text
        await asyncio.wait_for(started.wait(), timeout=5)
        turn = app.state.active_turns.get(SESSION_ID)
        assert isinstance(turn, asyncio.Task) and not turn.done()

        try:
            forward_resp = await client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "hello"}],
                    "persisted_item_id": "msg_001",
                },
            )
            assert forward_resp.status_code == 202, forward_resp.text
            assert forward_resp.json().get("status") == "already_started"
            assert not app.state.session_message_buffers.get(SESSION_ID), (
                "the recovery turn's own forward was buffered and will replay"
            )
        finally:
            release.set()
            await asyncio.wait_for(turn, timeout=5)
        assert not app.state.session_message_buffers.get(SESSION_ID)
    assert len(harness.posted_bodies) == 1, (
        f"replayed item ran the harness {len(harness.posted_bodies)} times"
    )


@pytest.mark.asyncio
async def test_new_item_forward_after_recovery_turn_starts_a_turn() -> None:
    """A forward carrying a different item still runs after the replay turn."""
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=False),
        )
        assert init_resp.status_code == 201, init_resp.text
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == 1

        forward_resp = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "next"}],
                "persisted_item_id": "msg_002",
            },
        )
        assert forward_resp.status_code == 202, forward_resp.text
        assert forward_resp.json().get("status") == "accepted", forward_resp.text
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
    assert len(harness.posted_bodies) == 2, (
        "a forward of a newer item must still start its turn; "
        f"got {len(harness.posted_bodies)} harness call(s)"
    )


class _StoppedTurnServerClient(_HistoryServerClient):
    """History of a turn the user stopped: the request, then Stop's cancellation marker."""

    async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
        del kwargs
        if url.rstrip("/").endswith("/items"):
            marker = {
                "id": "msg_002",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": CANCELLATION_MARKER_TEXT}],
            }
            return self._Resp({**_ITEMS_PAGE, "data": [_PENDING_USER_MESSAGE, marker]})
        return self._Resp({})


@pytest.mark.asyncio
async def test_a_stopped_turn_starts_no_recovery_turn(caplog: pytest.LogCaptureFixture) -> None:
    """A history ending on Stop's cancellation marker has nothing to resume on reconnect.

    Reconnect host (``retry_session``) relaunches the runner without
    ``suppress_recovery_turn``; it must not call the model for a turn the user stopped.
    """
    app, _pm, harness = _build_sdk_app(_StoppedTurnServerClient())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=False),
        )
        assert init_resp.status_code == 201, init_resp.text
        await asyncio.sleep(0.1)

    assert harness.posted_bodies == []
    (init_row,) = _init_rows(caplog)
    assert init_row["recovery_turn"] == "none"
    assert init_row["history_len"] == 2


@pytest.mark.asyncio
async def test_catch_up_turn_hides_browser_tools_without_renderer_evidence() -> None:
    """Reconnect catch-up fails closed when no renderer hint accompanies the item."""
    from omnigent.runner.app import _session_histories_ref

    server_client = _CatchUpServerClient()
    app, _pm, harness = _build_sdk_app(server_client)

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=True),
        )
        assert init_resp.status_code == 201, init_resp.text

        _session_histories_ref[SESSION_ID] = []
        server_client.expose_item = True
        try:
            await app.state.catch_up_scan()
            for _ in range(100):
                if harness.posted_bodies:
                    break
                await asyncio.sleep(0.01)
        finally:
            _session_histories_ref.pop(SESSION_ID, None)

    assert len(harness.posted_bodies) == 1, "catch-up scan did not start one harness turn"
    _assert_browser_tools_hidden(harness.posted_bodies[0])


@pytest.mark.asyncio
async def test_catch_up_resolves_a_by_path_file_block(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A missed user item with a raw by-path file_id appends a path line.

    The reconnect catch-up must run new items through the same
    message-content resolution as a history load; a raw ``file_id`` appended
    unresolved would reach the harness as an unusable block.
    """
    from omnigent.inner.native_attachments import session_attachment_dir
    from omnigent.runner.app import _session_histories_ref

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    file_bytes = b"hello"
    state = {"expose": False, "content_gets": 0}
    missed_item = {
        "id": "msg_file",
        "type": "message",
        "role": "user",
        "content": [
            {"type": "input_file", "file_id": "file_1", "filename": "clip.mp4"},
            {"type": "input_text", "text": "inspect this"},
        ],
    }
    file_row = {
        "id": "file_1",
        "name": "clip.mp4",
        "metadata": {"bytes": len(file_bytes), "source_metadata": {"delivery": "filesystem"}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/sessions/{SESSION_ID}/items"):
            data = [missed_item] if state["expose"] else []
            return httpx.Response(200, json={"data": data, "has_more": False})
        if path.endswith(f"/sessions/{SESSION_ID}/resources/files"):
            return httpx.Response(200, json={"data": [file_row], "has_more": False})
        if path.endswith("/resources/files/file_1/content"):
            state["content_gets"] += 1
            return httpx.Response(200, content=file_bytes)
        if path.endswith("/resources/files/file_1"):
            return httpx.Response(200, json=file_row)
        return httpx.Response(200, json={})

    server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    app, _pm, _harness = _build_sdk_app(server_client)
    async with server_client:
        async with _runner_client(app) as client:
            init_resp = await client.post(
                "/v1/sessions",
                json=_session_init_payload(suppress_recovery_turn=True),
            )
            assert init_resp.status_code == 201, init_resp.text

            _session_histories_ref[SESSION_ID] = []
            state["expose"] = True
            try:
                await app.state.catch_up_scan()
                history = list(_session_histories_ref.get(SESSION_ID, []))
            finally:
                _session_histories_ref.pop(SESSION_ID, None)

    expected = session_attachment_dir(SESSION_ID) / "file_1" / "clip.mp4"
    texts = [
        block["text"]
        for item in history
        if item.get("role") == "user"
        for block in item.get("content", [])
        if isinstance(block, dict) and block.get("type") == "input_text"
    ]
    assert f"[Attached: {expected}]" in texts, texts
    assert expected.read_bytes() == file_bytes
    assert state["content_gets"] == 1


@pytest.mark.asyncio
async def test_cleanup_restores_cached_history_attachments_on_the_next_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Resource cleanup must not leave cached history pointing at dead files.

    Cleanup preserves attachment copies for a resumable session. If a copy
    later disappears, the next message must re-materialize it before the
    harness receives the cached history path.
    """
    from omnigent.inner.native_attachments import session_attachment_dir
    from omnigent.runner.app import _session_histories_ref

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    file_bytes = b"hello"
    host_copy = session_attachment_dir(SESSION_ID) / "file_1" / "clip.mp4"
    host_copy.parent.mkdir(parents=True)
    host_copy.write_bytes(file_bytes)
    state = {"content_gets": 0}
    file_row = {
        "id": "file_1",
        "name": "clip.mp4",
        "metadata": {"bytes": len(file_bytes), "source_metadata": {"delivery": "filesystem"}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/sessions/{SESSION_ID}/items"):
            return httpx.Response(200, json={"data": [], "has_more": False})
        if path.endswith(f"/sessions/{SESSION_ID}/resources/files"):
            return httpx.Response(200, json={"data": [file_row], "has_more": False})
        if path.endswith("/resources/files/file_1/content"):
            state["content_gets"] += 1
            return httpx.Response(200, content=file_bytes)
        if path.endswith("/resources/files/file_1"):
            return httpx.Response(200, json=file_row)
        return httpx.Response(200, json={})

    server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    app, _pm, harness = _build_sdk_app(server_client)
    async with server_client:
        async with _runner_client(app) as client:
            init_resp = await client.post(
                "/v1/sessions",
                json=_session_init_payload(suppress_recovery_turn=True),
            )
            assert init_resp.status_code == 201, init_resp.text

            _session_histories_ref[SESSION_ID] = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"[Attached: {host_copy}]"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                },
            ]
            try:
                cleanup_resp = await client.delete(f"/v1/sessions/{SESSION_ID}/resources")
                assert cleanup_resp.status_code == 200, cleanup_resp.text
                assert host_copy.exists(), "cleanup must preserve the resumable copy"
                host_copy.unlink()  # Simulate a later missing local cache file.

                forward_resp = await client.post(
                    f"/v1/sessions/{SESSION_ID}/events",
                    json={
                        "type": "message",
                        "agent_id": AGENT_ID,
                        "content": [{"type": "input_text", "text": "another look"}],
                    },
                )
                assert forward_resp.status_code == 202, forward_resp.text
                assert host_copy.read_bytes() == file_bytes, (
                    "the next message must restore the file before the harness turn"
                )
                turn = app.state.active_turns.get(SESSION_ID)
                assert turn is not None
                await asyncio.wait_for(turn, timeout=5)
            finally:
                _session_histories_ref.pop(SESSION_ID, None)

    assert state["content_gets"] == 1
    assert host_copy.read_bytes() == file_bytes
    harness_content = str(harness.posted_bodies[0]["content"])
    assert f"[Attached: {host_copy}]" in harness_content


@pytest.mark.asyncio
async def test_cleanup_marks_purged_cached_history_attachment_for_the_next_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A purged cached-history line must read as lost before the next harness call.

    After cleanup, a missing host copy and purged stored bytes leave the
    cached ``[Attached: ...]`` line needing to be rewritten in
    place to the could-not-load marker so the next turn's harness never sees
    a dead path, and no content GET may be attempted for the purged row.
    """
    from omnigent.inner.native_attachments import session_attachment_dir
    from omnigent.runner.app import _session_histories_ref

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    host_copy = session_attachment_dir(SESSION_ID) / "file_1" / "clip.mp4"
    host_copy.parent.mkdir(parents=True)
    host_copy.write_bytes(b"hello")
    state = {"content_gets": 0}
    file_row = {
        "id": "file_1",
        "name": "clip.mp4",
        "metadata": {
            "bytes": 5,
            "source_metadata": {
                "delivery": "filesystem",
                "purge": {"state": "done", "revision": 1, "at": 1_700_000_000},
            },
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/sessions/{SESSION_ID}/items"):
            return httpx.Response(200, json={"data": [], "has_more": False})
        if path.endswith(f"/sessions/{SESSION_ID}/resources/files"):
            return httpx.Response(200, json={"data": [file_row], "has_more": False})
        if path.endswith("/resources/files/file_1/content"):
            state["content_gets"] += 1
            return httpx.Response(200, content=b"hello")
        if path.endswith("/resources/files/file_1"):
            return httpx.Response(200, json=file_row)
        return httpx.Response(200, json={})

    server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    app, _pm, harness = _build_sdk_app(server_client)
    async with server_client:
        async with _runner_client(app) as client:
            init_resp = await client.post(
                "/v1/sessions",
                json=_session_init_payload(suppress_recovery_turn=True),
            )
            assert init_resp.status_code == 201, init_resp.text

            _session_histories_ref[SESSION_ID] = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"[Attached: {host_copy}]"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                },
            ]
            pending = app.state.attachment_restore_pending
            try:
                cleanup_resp = await client.delete(f"/v1/sessions/{SESSION_ID}/resources")
                assert cleanup_resp.status_code == 200, cleanup_resp.text
                assert host_copy.exists(), "cleanup must preserve the resumable copy"
                host_copy.unlink()  # Simulate a later missing local cache file.

                forward_resp = await client.post(
                    f"/v1/sessions/{SESSION_ID}/events",
                    json={
                        "type": "message",
                        "agent_id": AGENT_ID,
                        "content": [{"type": "input_text", "text": "another look"}],
                    },
                )
                assert forward_resp.status_code == 202, forward_resp.text
                turn = app.state.active_turns.get(SESSION_ID)
                assert turn is not None
                await asyncio.wait_for(turn, timeout=5)
                assert SESSION_ID not in pending
            finally:
                _session_histories_ref.pop(SESSION_ID, None)
                pending.discard(SESSION_ID)

    assert state["content_gets"] == 0
    harness_content = str(harness.posted_bodies[0]["content"])
    assert "[Attachment clip.mp4 could not be loaded]" in harness_content
    assert "[Attached:" not in harness_content


@pytest.mark.asyncio
async def test_failed_restore_keeps_the_flag_for_the_next_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failed attachment restore must be retried on the next message.

    Cleanup preserves the cached history's host copies. If a copy later
    disappears and the next turn cannot list the session files, the pending
    flag must survive so the following turn retries and restores the file.
    """
    from omnigent.inner.native_attachments import session_attachment_dir
    from omnigent.runner.app import _session_histories_ref

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    file_bytes = b"hello"
    host_copy = session_attachment_dir(SESSION_ID) / "file_1" / "clip.mp4"
    host_copy.parent.mkdir(parents=True)
    host_copy.write_bytes(file_bytes)
    state = {"listing_ok": False, "content_gets": 0}
    file_row = {
        "id": "file_1",
        "name": "clip.mp4",
        "metadata": {"bytes": len(file_bytes), "source_metadata": {"delivery": "filesystem"}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/sessions/{SESSION_ID}/items"):
            return httpx.Response(200, json={"data": [], "has_more": False})
        if path.endswith(f"/sessions/{SESSION_ID}/resources/files"):
            if not state["listing_ok"]:
                return httpx.Response(500)
            return httpx.Response(200, json={"data": [file_row], "has_more": False})
        if path.endswith("/resources/files/file_1/content"):
            state["content_gets"] += 1
            return httpx.Response(200, content=file_bytes)
        if path.endswith("/resources/files/file_1"):
            return httpx.Response(200, json=file_row)
        return httpx.Response(200, json={})

    server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    app, _pm, _harness = _build_sdk_app(server_client)
    async with server_client:
        async with _runner_client(app) as client:
            init_resp = await client.post(
                "/v1/sessions",
                json=_session_init_payload(suppress_recovery_turn=True),
            )
            assert init_resp.status_code == 201, init_resp.text

            pending = app.state.attachment_restore_pending
            _session_histories_ref[SESSION_ID] = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"[Attached: {host_copy}]"}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                },
            ]
            try:
                cleanup_resp = await client.delete(f"/v1/sessions/{SESSION_ID}/resources")
                assert cleanup_resp.status_code == 200, cleanup_resp.text
                assert host_copy.exists(), "cleanup must preserve the resumable copy"
                host_copy.unlink()  # Simulate a later missing local cache file.
                assert SESSION_ID in pending

                first_resp = await client.post(
                    f"/v1/sessions/{SESSION_ID}/events",
                    json={
                        "type": "message",
                        "agent_id": AGENT_ID,
                        "content": [{"type": "input_text", "text": "first look"}],
                    },
                )
                assert first_resp.status_code == 202, first_resp.text
                first_turn = app.state.active_turns.get(SESSION_ID)
                assert first_turn is not None
                await asyncio.wait_for(first_turn, timeout=5)
                assert not host_copy.exists(), "a failed listing must not restore the file"
                assert SESSION_ID in pending, "the flag must survive a failed restore"

                state["listing_ok"] = True
                second_resp = await client.post(
                    f"/v1/sessions/{SESSION_ID}/events",
                    json={
                        "type": "message",
                        "agent_id": AGENT_ID,
                        "content": [{"type": "input_text", "text": "second look"}],
                    },
                )
                assert second_resp.status_code == 202, second_resp.text
                second_turn = app.state.active_turns.get(SESSION_ID)
                assert second_turn is not None
                await asyncio.wait_for(second_turn, timeout=5)
                assert host_copy.read_bytes() == file_bytes
                assert SESSION_ID not in pending
            finally:
                _session_histories_ref.pop(SESSION_ID, None)
                pending.discard(SESSION_ID)

    assert state["content_gets"] == 1


@pytest.mark.asyncio
async def test_catch_up_replay_drops_forward_of_its_item() -> None:
    """A forward of the item a catch-up turn replayed must be dropped."""
    from omnigent.runner.app import _session_histories_ref

    server_client = _CatchUpServerClient()
    app, _pm, harness = _build_sdk_app(server_client)

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=True),
        )
        assert init_resp.status_code == 201, init_resp.text

        _session_histories_ref[SESSION_ID] = []
        server_client.expose_item = True
        try:
            await app.state.catch_up_scan()
            for _ in range(100):
                if harness.posted_bodies:
                    break
                await asyncio.sleep(0.01)
            assert len(harness.posted_bodies) == 1, "catch-up scan did not start a turn"

            forward_resp = await client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "hello from history"}],
                    "persisted_item_id": "msg_001",
                },
            )
            assert forward_resp.status_code == 202, forward_resp.text
            assert forward_resp.json().get("status") == "already_started"
            assert not app.state.session_message_buffers.get(SESSION_ID), (
                "the catch-up turn's own forward was buffered and will replay"
            )
            turn = app.state.active_turns.get(SESSION_ID)
            if turn is not None:
                await asyncio.wait_for(turn, timeout=5)
        finally:
            _session_histories_ref.pop(SESSION_ID, None)
    assert len(harness.posted_bodies) == 1, (
        f"catch-up replay ran the harness {len(harness.posted_bodies)} times"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "older_items",
    [
        pytest.param([], id="single-item"),
        pytest.param(
            [
                {
                    **_PENDING_USER_MESSAGE,
                    "id": "msg_older",
                    "content": [{"type": "input_text", "text": "older input"}],
                }
            ],
            id="older-user-item",
        ),
    ],
)
async def test_catch_up_leaves_buffered_forward_for_fifo_drain(
    monkeypatch: pytest.MonkeyPatch,
    older_items: list[dict[str, Any]],
) -> None:
    from omnigent.runner import session_history
    from omnigent.runner.app import _session_histories_ref
    from tests._helpers.polling import poll_until_async

    server = _CatchUpServerClient(
        items_page={**_ITEMS_PAGE, "data": [*older_items, _PENDING_USER_MESSAGE]}
    )
    app, _pm, harness = _build_sdk_app(server)
    resolving_history = asyncio.Event()
    release_history = asyncio.Event()
    resolve = session_history._resolve_forwarded_message_content

    async def hold_history(content: list[dict[str, Any]], **kwargs: Any) -> list[dict[str, Any]]:
        resolving_history.set()
        await release_history.wait()
        return await resolve(content, **kwargs)

    earlier = {
        "type": "message",
        "role": "user",
        "agent_id": AGENT_ID,
        "content": [{"type": "input_text", "text": "queued first"}],
        "persisted_item_id": "msg_first",
    }
    later = {
        **earlier,
        "content": _PENDING_USER_MESSAGE["content"],
        "persisted_item_id": _PENDING_USER_MESSAGE["id"],
        "input_id": "d" * 32,
        "input_admission_required": True,
        "input_admission_deadline": time.time() + 30,
    }

    async with _runner_client(app) as client:
        init = await client.post(
            "/v1/sessions", json=_session_init_payload(suppress_recovery_turn=True)
        )
        assert init.status_code == 201, init.text
        _session_histories_ref[SESSION_ID] = []
        # The old turn freed its slot, with C waiting for the drain to take it.
        app.state.session_message_buffers[SESSION_ID] = [earlier]
        server.expose_item = True
        monkeypatch.setattr(session_history, "_resolve_forwarded_message_content", hold_history)
        try:
            scan = asyncio.create_task(app.state.catch_up_scan())
            try:
                await asyncio.wait_for(resolving_history.wait(), timeout=5)
                forward = await client.post(f"/v1/sessions/{SESSION_ID}/events", json=later)
                assert forward.status_code == 202, forward.text
                assert forward.json()["status"] == "buffered"
            finally:
                release_history.set()
                await asyncio.wait_for(scan, timeout=5)

            assert SESSION_ID not in app.state.active_turns, "catch-up replayed while D was queued"
            assert [item["id"] for item in _session_histories_ref[SESSION_ID]] == [
                item["id"] for item in older_items
            ]
            await app.state.check_and_start_next_turn(SESSION_ID)
            await poll_until_async(
                lambda: (
                    not app.state.session_message_buffers.get(SESSION_ID)
                    and SESSION_ID not in app.state.active_turns
                ),
                timeout_s=5,
            )
            assert [body["persisted_item_id"] for body in harness.posted_bodies] == [
                earlier["persisted_item_id"],
                later["persisted_item_id"],
            ]
            assert harness.posted_bodies[-1]["input_id"] == later["input_id"]
            assert harness.posted_bodies[-1]["input_admission_required"] is True
        finally:
            _session_histories_ref.pop(SESSION_ID, None)


@pytest.mark.asyncio
async def test_forward_resolution_race_with_catch_up_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replay that starts during content resolution must still win the item.

    The dedup check runs after the resolution await, so a forward that passed
    the check cannot have been overtaken by a replay that recorded the item
    while it was parked.
    """
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _session_histories_ref

    entered, release = asyncio.Event(), asyncio.Event()
    original = runner_app._resolve_forwarded_message_content

    async def gated_resolve(content: list[Any], **kwargs: Any) -> list[Any]:
        entered.set()
        await release.wait()
        return await original(content, **kwargs)

    monkeypatch.setattr(runner_app, "_resolve_forwarded_message_content", gated_resolve)

    server_client = _CatchUpServerClient()
    app, _pm, harness = _build_sdk_app(server_client)

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=True),
        )
        assert init_resp.status_code == 201, init_resp.text

        _session_histories_ref[SESSION_ID] = []
        server_client.expose_item = True
        try:
            forward = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{SESSION_ID}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "agent_id": AGENT_ID,
                        "content": [{"type": "input_text", "text": "hello from history"}],
                        "persisted_item_id": "msg_001",
                    },
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=5)

            # The replay starts and records msg_001 while the forward is
            # parked inside resolution.
            await app.state.catch_up_scan()
            for _ in range(100):
                if harness.posted_bodies:
                    break
                await asyncio.sleep(0.01)
            assert len(harness.posted_bodies) == 1, "catch-up scan did not start a turn"

            release.set()
            forward_resp = await asyncio.wait_for(forward, timeout=5)
            assert forward_resp.status_code == 202, forward_resp.text
            assert forward_resp.json().get("status") == "already_started", (
                "the forward passed the dedup check before resolution and was "
                f"not re-checked; got {forward_resp.json()}"
            )
            assert not app.state.session_message_buffers.get(SESSION_ID), (
                "the forward was buffered behind the replay turn and will replay"
            )
            turn = app.state.active_turns.get(SESSION_ID)
            if turn is not None:
                await asyncio.wait_for(turn, timeout=5)
        finally:
            release.set()
            _session_histories_ref.pop(SESSION_ID, None)
    assert len(harness.posted_bodies) == 1, (
        f"the item ran the harness {len(harness.posted_bodies)} times"
    )


@pytest.mark.asyncio
async def test_cold_forward_rechecks_item_after_catch_up_replay() -> None:
    """Catch-up can finish the same item while a cold forward awaits history."""
    from omnigent.runner.app import _session_histories_ref

    entered, release = asyncio.Event(), asyncio.Event()

    class GatedCatchUpClient(_CatchUpServerClient):
        hold_next = False

        async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
            if self.hold_next and url.rstrip("/").endswith(f"/sessions/{SESSION_ID}/items"):
                self.hold_next = False
                entered.set()
                await release.wait()
            return await super().get(url, **kwargs)

    server_client = GatedCatchUpClient()
    app, _pm, harness = _build_sdk_app(server_client)
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions", json=_session_init_payload(suppress_recovery_turn=True)
        )
        assert response.status_code == 201, response.text
        _session_histories_ref.pop(SESSION_ID, None)
        server_client.hold_next = True
        forward = asyncio.create_task(
            client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "hello from history"}],
                    "persisted_item_id": "msg_001",
                },
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            _session_histories_ref[SESSION_ID] = []
            server_client.expose_item = True
            await app.state.catch_up_scan()
            turn = app.state.active_turns.get(SESSION_ID)
            if turn is not None:
                await asyncio.wait_for(turn, timeout=5)
            assert len(harness.posted_bodies) == 1
            release.set()
            response = await asyncio.wait_for(forward, timeout=5)
            assert response.status_code == 202, response.text
            assert response.json()["status"] == "already_started"
            assert not app.state.session_message_buffers.get(SESSION_ID)
        finally:
            release.set()
            await asyncio.wait_for(forward, timeout=5)
            _session_histories_ref.pop(SESSION_ID, None)
    assert len(harness.posted_bodies) == 1


@pytest.mark.asyncio
async def test_cold_forward_prevents_concurrent_init_replay() -> None:
    """An in-flight forward owns the turn while its cold history load waits."""
    server_client = _GatedHistoryServerClient()
    app, _pm, harness = _build_sdk_app(server_client)

    async with _runner_client(app) as client:
        init = asyncio.create_task(
            client.post(
                "/v1/sessions",
                json=_session_init_payload(suppress_recovery_turn=False),
            )
        )
        try:
            await asyncio.wait_for(server_client.init_entered.wait(), timeout=5)
            forward = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{SESSION_ID}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "agent_id": AGENT_ID,
                        "content": [{"type": "input_text", "text": "hello"}],
                        "persisted_item_id": "msg_001",
                    },
                )
            )
            await asyncio.wait_for(server_client.forward_entered.wait(), timeout=5)

            # Init observes the in-flight forward and leaves turn ownership to it.
            server_client.release_init.set()
            init_resp = await asyncio.wait_for(init, timeout=5)
            assert init_resp.status_code == 201, init_resp.text
            assert not harness.posted_bodies

            server_client.release_forward.set()
            forward_resp = await asyncio.wait_for(forward, timeout=5)
            assert forward_resp.status_code == 202, forward_resp.text
            assert forward_resp.json().get("status") == "accepted"
            assert not app.state.session_message_buffers.get(SESSION_ID)
        finally:
            server_client.release_init.set()
            server_client.release_forward.set()

        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
    assert len(harness.posted_bodies) == 1, (
        f"the item ran the harness {len(harness.posted_bodies)} times"
    )


@pytest.mark.asyncio
async def test_suppressed_reinitialization_preserves_active_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connected parent's Retry handshake must preserve its in-flight context."""
    from omnigent.runner.app import _session_histories_ref

    started, release = asyncio.Event(), asyncio.Event()
    original = _ScriptedHarnessClient._StreamHandle.aiter_text

    async def gated_stream(handle: Any) -> Any:
        started.set()
        await release.wait()
        async for frame in original(handle):
            yield frame

    monkeypatch.setattr(_ScriptedHarnessClient._StreamHandle, "aiter_text", gated_stream)
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    async with _runner_client(app) as client:
        payload = _session_init_payload(suppress_recovery_turn=True)
        assert (await client.post("/v1/sessions", json=payload)).status_code == 201
        forwarded = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={
                "type": "message",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "new in-flight message"}],
            },
        )
        assert forwarded.status_code == 202, forwarded.text
        await asyncio.wait_for(started.wait(), timeout=5)
        turn = app.state.active_turns[SESSION_ID]
        history = _session_histories_ref[SESSION_ID]
        assert "new in-flight message" in str(history)
        try:
            result = await client.post("/v1/sessions", json=payload)
            assert result.status_code == 201
            assert result.json()["status"] == "running"
            assert app.state.active_turns[SESSION_ID] is turn
            assert not turn.done()
            assert _session_histories_ref[SESSION_ID] is history
        finally:
            release.set()
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == 1
        assert (await client.get(f"/v1/sessions/{SESSION_ID}")).json()["status"] == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "custom_prompt", [None, RECOVERY_PROMPT, "Check the task checkpoint before continuing."]
)
async def test_explicit_recovery_deduplicates_history_heuristic(
    caplog: pytest.LogCaptureFixture,
    custom_prompt: str | None,
) -> None:
    """Retrying a continuation must not also replay a trailing user item."""
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(resume_interrupted_turn=True, recovery_id="same-interruption")
    if custom_prompt is not None:
        payload["session_init"]["recovery_prompt"] = (
            custom_prompt
            if custom_prompt == RECOVERY_PROMPT
            else f"{RECOVERY_NOTICE}\n{custom_prompt}"
        )
    async with _runner_client(app) as client:
        for _ in range(2):
            response = await client.post("/v1/sessions", json=payload)
            assert response.status_code == 201
            turn = app.state.active_turns.get(SESSION_ID)
            if turn is not None:
                await asyncio.wait_for(turn, timeout=5)
    assert len(harness.posted_bodies) == 1
    content = str(harness.posted_bodies[0]["content"])
    assert "hello from history" in content
    assert (RECOVERY_NOTICE in content) is (custom_prompt is not None)
    instruction = (
        custom_prompt
        if custom_prompt is not None and custom_prompt != RECOVERY_PROMPT
        else "Continue the existing task"
    )
    assert instruction in content
    if custom_prompt is not None and custom_prompt != RECOVERY_PROMPT:
        assert "Continue the existing task" not in content
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages

    messages = _translate_input_to_messages(harness.posted_bodies[0]["content"])
    recovery = next(message for message in messages if instruction in str(message["content"]))
    assert "input_item_id" not in recovery
    raw_recovery = next(
        item for item in harness.posted_bodies[0]["content"] if instruction in str(item)
    )
    assert raw_recovery.get("is_meta", False) is (custom_prompt is not None)
    # The first init started the continuation; the retry saw the consumed
    # recovery id and started nothing.
    rows = _init_rows(caplog)
    assert [row["recovery_turn"] for row in rows] == ["recovery_prompt", "none"]
    assert [row["recovery_id"] for row in rows] == ["same-interruption"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_recovery", [False, True], ids=["history", "prompt"])
@pytest.mark.parametrize(
    "forward_mode,cleanup_status", [("background", 200), ("stream", 200), ("stream", 503)]
)
async def test_forward_during_recovery_admission_runs_only_once(
    explicit_recovery: bool,
    forward_mode: str,
    cleanup_status: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.usage_export import runtime as usage_runtime
    from omnigent.usage_export.outbox import UsageOutbox

    entered, release = asyncio.Event(), asyncio.Event()
    ended_admissions: list[str] = []
    spool = UsageOutbox(tmp_path / "usage")
    newer_admission = {"admission_id": "newer-admission"}

    class PausedAdmissionServer(_HistoryServerClient):
        async def post(self, url: str, **kwargs: Any) -> Any:
            if url == "/v1/usage-cutover/admissions":
                if kwargs["json"].get("ended") is True:
                    ended_admissions.append(kwargs["json"]["admission_id"])
                    return httpx.Response(
                        cleanup_status,
                        json={},
                        request=httpx.Request("POST", "http://server" + url),
                    )
                entered.set()
                await release.wait()
                return self._Resp({"admission_id": "recovery-admission"})
            return await super().post(url, **kwargs)

    app, _pm, harness = _build_sdk_app(PausedAdmissionServer())
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"]["snapshot"]["host_id"] = "recovery-host"
    payload["session_init"]["snapshot"]["harness_override"] = "claude-sdk"
    if explicit_recovery:
        payload["session_init"].update(
            resume_interrupted_turn=True, recovery_id="interrupted-task"
        )
    async with _runner_client(app) as client:
        recovery = asyncio.create_task(client.post("/v1/sessions", json=payload))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            response = await client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                params={"stream": "true"} if forward_mode == "stream" else {},
                json={
                    "type": "message",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "newer instruction"}],
                },
            )
            assert response.status_code == (200 if forward_mode == "stream" else 202), (
                response.text
            )
            forwarded = app.state.active_turns.get(SESSION_ID)
            if forward_mode == "stream":
                spool.begin_admission(SESSION_ID, "claude-sdk", newer_admission)
                monkeypatch.setattr(usage_runtime, "outbox", lambda: spool)
                monkeypatch.setenv("OMNIGENT_USAGE_EXPORT_CAPTURE", "1")
        finally:
            release.set()
        if cleanup_status == 503:
            with pytest.raises(httpx.HTTPStatusError):
                await asyncio.wait_for(recovery, timeout=5)
        else:
            initialized = await asyncio.wait_for(recovery, timeout=5)
            assert initialized.status_code == 201, initialized.text
        turns = {forwarded, app.state.active_turns.get(SESSION_ID)} - {None}
        await asyncio.wait_for(asyncio.gather(*turns), timeout=5)
    assert len(harness.posted_bodies) == 1, "recovery duplicated the forwarded message"
    assert ended_admissions == ["recovery-admission"], "abandoned recovery admission stayed open"
    if forward_mode == "stream":
        assert spool.pending_admission(SESSION_ID, "claude-sdk") == newer_admission


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
@pytest.mark.parametrize(
    "native,before_initialization,pause",
    [
        *(
            (native, first, pause)
            for native in (False, True)
            for first, pause in ((True, "history"), (False, "history"), (False, "admission"))
        ),
        (False, False, "usage"),
    ],
)
async def test_stop_fences_delayed_recovery_initialization(
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    before_initialization: bool,
    native: bool,
    pause: str,
) -> None:
    from unittest.mock import AsyncMock

    from starlette.responses import Response

    from omnigent.runner import app as runner_app
    from omnigent.runner.native.interrupt import NativeInterruptRunner

    entered, release = asyncio.Event(), asyncio.Event()
    ended_admissions: list[str] = []

    class PausedHistoryServer(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            response = await super().get(url, **kwargs)
            if (
                pause == "history"
                and url.endswith(f"/{SESSION_ID}/items")
                and not release.is_set()
            ):
                entered.set()
                await release.wait()
            return response

        async def post(self, url: str, **kwargs: Any) -> Any:
            if url == "/v1/usage-cutover/admissions":
                payload = kwargs["json"]
                if payload.get("ended") is True:
                    ended_admissions.append(payload["admission_id"])
                    return self._Resp({})
                if pause == "usage":
                    entered.set()
                    await release.wait()
                    return self._Resp({"admission_id": "stopped-admission"})
            if url.endswith("/recovery/admit"):
                if pause == "admission" and not release.is_set():
                    entered.set()
                    await release.wait()
                return self._Resp({"admitted": True})
            return await super().post(url, **kwargs)

    app, _pm, harness = _build_sdk_app(PausedHistoryServer())
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(
        resume_interrupted_turn=True, recovery_id="stopped-task", require_recovery_admission=True
    )
    if pause == "usage":
        payload["session_init"]["snapshot"].update(
            harness_override="claude-sdk", host_id="recovery-host"
        )
    if native:
        payload["session_init"]["snapshot"]["harness_override"] = "cursor-native"
        monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
        monkeypatch.setattr(runner_app, "_resolve_native_spawn_env", AsyncMock(return_value={}))
        monkeypatch.setattr(
            NativeInterruptRunner, "interrupt", AsyncMock(return_value=Response(status_code=204))
        )
        monkeypatch.setattr(
            NativeInterruptRunner, "stop", AsyncMock(return_value=Response(status_code=204))
        )
    async with _runner_client(app) as client:

        async def stop() -> None:
            result = await client.post(
                f"/v1/sessions/{SESSION_ID}/events", json={"type": event_type}
            )
            if event_type == "interrupt" and not native:
                assert result.status_code == 200, result.text
                assert result.json() == {"interrupted": False, "reason": "idle"}
            else:
                assert result.status_code == 204, result.text

        if before_initialization:
            await stop()
        recovery = asyncio.create_task(client.post("/v1/sessions", json=payload))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            if not before_initialization:
                await stop()
        finally:
            release.set()
        result = await asyncio.wait_for(recovery, timeout=5)
        assert result.status_code == 201, result.text
        assert result.json()["recovery_turn"] == "none"
        assert SESSION_ID not in app.state.active_turns
        assert not harness.posted_bodies
        assert ended_admissions == (["stopped-admission"] if pause == "usage" else [])
        # An explicit message still works; neither retries nor new recovery ids
        # may revive the stopped work on this runner session.
        result = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            params={"stream": "true"},
            json={
                "type": "message",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "New work"}],
            },
        )
        assert result.status_code == 200, result.text
        assert len(harness.posted_bodies) == 1
        for recovery_id in ("stopped-task", "delayed-retry"):
            payload["session_init"]["recovery_id"] = recovery_id
            result = await client.post("/v1/sessions", json=payload)
            assert result.status_code == 201
            assert result.json()["recovery_turn"] == "none"
        assert len(harness.posted_bodies) == 1

        # Parent-owned child restoration keeps its existing recovery behavior.
        if native:
            result = await client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "turn_completed": True},
                },
            )
            assert result.status_code == 204
        payload["session_init"].update(
            recovery_id="new-child-episode", require_recovery_admission=False
        )
        result = await client.post("/v1/sessions", json=payload)
        assert result.status_code == 201, result.text
        assert result.json()["recovery_turn"] == "recovery_prompt"
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", ["history", "admission"])
async def test_newer_turn_finishing_during_initialization_supersedes_recovery(pause: str) -> None:
    """A completed newer turn must not be followed by a stale recovery prompt."""
    from omnigent.runner.app import _session_histories_ref

    entered, release = asyncio.Event(), asyncio.Event()

    class PausedHistoryServer(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            response = await super().get(url, **kwargs)
            if (
                pause == "history"
                and url.endswith(f"/{SESSION_ID}/items")
                and not entered.is_set()
            ):
                entered.set()
                await release.wait()
            return response

        async def post(self, url: str, **kwargs: Any) -> Any:
            if url.endswith("/recovery/admit"):
                if pause == "admission" and not entered.is_set():
                    entered.set()
                    await release.wait()
                return self._Resp({"admitted": True})
            return await super().post(url, **kwargs)

    app, _pm, harness = _build_sdk_app(PausedHistoryServer())
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(
        resume_interrupted_turn=True,
        recovery_id="interrupted-task",
        require_recovery_admission=True,
    )
    async with _runner_client(app) as client:
        recovery = asyncio.create_task(client.post("/v1/sessions", json=payload))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            response = await client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                params={"stream": "true"},
                json={
                    "type": "message",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "newer instruction"}],
                },
            )
            assert response.status_code == 200, response.text
            assert len(harness.posted_bodies) == 1
            assert SESSION_ID not in app.state.active_turns
            history = _session_histories_ref[SESSION_ID]
        finally:
            release.set()
        assert (await recovery).status_code == 201
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == 1, "recovery repeated a completed newer turn"
        assert _session_histories_ref[SESSION_ID] is history
        await client.post("/v1/sessions", json=payload)
        assert len(harness.posted_bodies) == 1


@pytest.mark.asyncio
async def test_forward_in_flight_during_initialization_skips_history_recovery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A runner-connect init must not start a second turn for an in-flight forward.

    The server's runner-connect init sends no suppress flag, while the first
    message for an already-connected runner is forwarded without waiting for
    it. If init's history load sees that persisted message while the forward
    is past its active-turn check, a history_resume turn and the forward's turn
    both reach the harness; a real harness answers the second with 204, which
    the runner reports as ``turn failed (status 204)``.
    """
    from omnigent.runner.app import _session_histories_ref

    # The history cache is module-global; a leftover entry would let the
    # forward skip the history read this test parks on.
    _session_histories_ref.pop(SESSION_ID, None)
    parked = 0
    init_parked, both_parked, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class PausedHistoryServer(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            nonlocal parked
            response = await super().get(url, **kwargs)
            if url.endswith(f"/{SESSION_ID}/items") and not release.is_set():
                parked += 1
                (init_parked if parked == 1 else both_parked).set()
                await release.wait()
            return response

    app, _pm, harness = _build_sdk_app(PausedHistoryServer())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")
    async with _runner_client(app) as client:
        init = asyncio.create_task(
            client.post("/v1/sessions", json=_session_init_payload(suppress_recovery_turn=False))
        )
        # Init must hold the first history read so it decides after the forward
        # has passed its active-turn check but before that turn starts.
        await asyncio.wait_for(init_parked.wait(), timeout=5)
        forward = asyncio.create_task(
            client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                params={"stream": "true"},
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "hello from history"}],
                    "persisted_item_id": "msg_001",
                },
            )
        )
        await asyncio.wait_for(both_parked.wait(), timeout=5)
        release.set()
        assert (await init).status_code == 201
        assert (await forward).status_code == 200
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)

    assert len(harness.posted_bodies) == 1, (
        f"expected only the forward's turn; got {len(harness.posted_bodies)} turn-starts"
    )
    (init_row,) = _init_rows(caplog)
    assert init_row["recovery_turn"] == "none"
    assert init_row["forward_in_flight"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "statuses, startup_repaint, custom_prompt",
    [
        (("running", "idle"), None, None),
        (("waiting", "idle"), None, None),
        (("running", "idle"), "settled", "Check the task checkpoint before continuing."),
        (("running", "idle"), "busy", None),
    ],
)
async def test_native_activity_during_initialization_distinguishes_turns_from_repaints(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    statuses: tuple[str, str],
    startup_repaint: str | None,
    custom_prompt: str | None,
) -> None:
    """Explicit turns suppress recovery after returning to idle; startup repaints do not."""
    from unittest.mock import AsyncMock

    from omnigent.runner import app as runner_app

    launched = AsyncMock(return_value=True)
    monkeypatch.setattr(runner_app, "_launch_native_terminal", launched)
    monkeypatch.setattr(runner_app, "_resolve_native_spawn_env", AsyncMock(return_value={}))
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedSeedServer(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            response = await super().get(url, **kwargs)
            if url.endswith(f"/{SESSION_ID}/items") and not entered.is_set():
                launched.assert_awaited_once()
                entered.set()
                await release.wait()
            return response

    resources = None
    callbacks = {}
    if startup_repaint:
        from tests.runner.test_resource_registry import _observe_native_with_fake_poller

        # 5-tuple in this fork: the helper also yields the background-task
        # counts its status publisher records.
        callbacks, _, _, _, resources = await _observe_native_with_fake_poller(
            tmp_path, SESSION_ID
        )
        # The recovery turn this case expects runs through the fork's pre-turn
        # pane self-heal, which re-creates a missing native pane for real
        # instead of going through `_launch_native_terminal`. The helper
        # registers a "claude" pane; this session is cursor-native, so without
        # a live "cursor" pane the turn tries to spawn the cursor-agent CLI.
        pane_registry = resources.terminal_registry
        assert pane_registry is not None
        pane_registry._by_conversation.setdefault(SESSION_ID, {})[("cursor", "main")] = (
            make_test_terminal_instance("cursor", "main", tmp_path)
        )
    app, _pm, harness = _build_sdk_app(PausedSeedServer(), resources)
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(resume_interrupted_turn=True, recovery_id="native-interrupted")
    if custom_prompt is not None:
        payload["session_init"]["recovery_prompt"] = f"{RECOVERY_NOTICE}\n{custom_prompt}"
    payload["session_init"]["snapshot"]["harness_override"] = "cursor-native"
    async with _runner_client(app) as client:
        recovery = asyncio.create_task(client.post("/v1/sessions", json=payload))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            if startup_repaint:
                on_activity, on_idle = callbacks["on_activity"], callbacks["on_idle"]
                assert callable(on_activity) and callable(on_idle)
                on_activity()
                if startup_repaint == "settled":
                    on_idle()
            else:
                for status in statuses:
                    response = await client.post(
                        f"/v1/sessions/{SESSION_ID}/events",
                        json={"type": "external_session_status", "data": {"status": status}},
                    )
                    assert response.status_code == 204, response.text
            assert SESSION_ID not in app.state.active_turns
        finally:
            release.set()
        assert (await recovery).status_code == 201
        if startup_repaint == "busy":
            on_idle = callbacks["on_idle"]
            assert callable(on_idle)
            on_idle()
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == int(startup_repaint is not None)
        if custom_prompt is not None:
            content = str(harness.posted_bodies[0]["content"])
            assert RECOVERY_NOTICE in content
            assert custom_prompt in content
            assert "Continue the existing task" not in content
        assert (await client.post("/v1/sessions", json=payload)).status_code == 201
        assert len(harness.posted_bodies) == int(startup_repaint is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "with_spec_resolver", [True, False], ids=["with-spec", "no-spec-resolver"]
)
async def test_history_resume_forwards_session_model_override(
    caplog: pytest.LogCaptureFixture,
    with_spec_resolver: bool,
) -> None:
    """A history_resume first turn carries the session's model_override and logs it."""
    from omnigent.runner.app import _session_histories_ref

    _session_histories_ref.pop(SESSION_ID, None)
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "hi"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness = _ScriptedHarnessClient(sse_frames)
    pm = _FakeProcessManager(harness)
    if with_spec_resolver:
        app, pm, harness = _build_sdk_app(_HistoryServerClient())
    else:
        app = create_runner_app(
            process_manager=pm,  # type: ignore[arg-type]
            spec_resolver=None,
            server_client=_HistoryServerClient(),  # type: ignore[arg-type]
        )

    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"]["snapshot"]["model_override"] = "model-requested"
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")
    async with _runner_client(app) as client:
        init_resp = await client.post("/v1/sessions", json=payload)
        assert init_resp.status_code == 201, init_resp.text
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)

    assert len(harness.posted_bodies) == 1
    assert harness.posted_bodies[0].get("model_override") == "model-requested"
    assert "input_stable_id" not in harness.posted_bodies[0]
    assert any(
        "received model_override=model-requested" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("override", ["model-requested", None], ids=["with-override", "unset"])
async def test_recovery_prompt_forwards_session_model_override(override: str | None) -> None:
    """An explicit recovery_prompt turn carries the session's model_override when set."""
    from omnigent.runner.app import _session_histories_ref

    _session_histories_ref.pop(SESSION_ID, None)
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(resume_interrupted_turn=True, recovery_id="rec-model-1")
    payload["session_init"]["snapshot"]["model_override"] = override

    async with _runner_client(app) as client:
        init_resp = await client.post("/v1/sessions", json=payload)
        assert init_resp.status_code == 201, init_resp.text
        assert init_resp.json()["recovery_turn"] == "recovery_prompt"
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)

    assert len(harness.posted_bodies) == 1
    if override is None:
        assert "model_override" not in harness.posted_bodies[0]
    else:
        assert harness.posted_bodies[0].get("model_override") == override


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh_override", ["model-updated", None], ids=["updated", "cleared"])
async def test_catch_up_scan_fetches_fresh_model_override(fresh_override: str | None) -> None:
    """Catch-up scan reads the current server model_override rather than a stale init value."""
    from omnigent.runner.app import _session_histories_ref

    class _OverrideCatchUpServer(_CatchUpServerClient):
        def __init__(self) -> None:
            super().__init__()
            self.current_model_override: str | None = "model-initial"

        async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
            if url.rstrip("/").endswith(f"/sessions/{SESSION_ID}"):
                return self._Resp({"model_override": self.current_model_override})
            return await super().get(url, **kwargs)

    server = _OverrideCatchUpServer()
    app, _pm, harness = _build_sdk_app(server)
    payload = _session_init_payload(suppress_recovery_turn=True)
    payload["session_init"]["snapshot"]["model_override"] = "model-initial"

    async with _runner_client(app) as client:
        init_resp = await client.post("/v1/sessions", json=payload)
        assert init_resp.status_code == 201, init_resp.text
        _session_histories_ref[SESSION_ID] = []
        server.current_model_override = fresh_override
        server.expose_item = True
        try:
            await app.state.catch_up_scan()
            turn = app.state.active_turns.get(SESSION_ID)
            if turn is not None:
                await asyncio.wait_for(turn, timeout=5)
        finally:
            _session_histories_ref.pop(SESSION_ID, None)

    assert len(harness.posted_bodies) == 1
    if fresh_override is None:
        assert "model_override" not in harness.posted_bodies[0]
    else:
        assert harness.posted_bodies[0].get("model_override") == fresh_override


@pytest.mark.asyncio
async def test_catch_up_scan_skips_turn_if_forward_starts_during_model_override_fetch() -> None:
    """A live forward arriving during catch-up's model_override GET must not double-start."""
    from omnigent.runner.app import _session_histories_ref

    fetch_entered = asyncio.Event()
    release_fetch = asyncio.Event()

    class _GatedOverrideCatchUpServer(_CatchUpServerClient):
        async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
            if url.rstrip("/").endswith(f"/sessions/{SESSION_ID}"):
                fetch_entered.set()
                await release_fetch.wait()
                return self._Resp({"model_override": "model-updated"})
            return await super().get(url, **kwargs)

    server = _GatedOverrideCatchUpServer()
    app, _pm, harness = _build_sdk_app(server)

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions", json=_session_init_payload(suppress_recovery_turn=True)
        )
        assert init_resp.status_code == 201, init_resp.text
        _session_histories_ref[SESSION_ID] = []
        server.expose_item = True
        scan_task = asyncio.create_task(app.state.catch_up_scan())
        try:
            await asyncio.wait_for(fetch_entered.wait(), timeout=5)
            forward_resp = await client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                params={"stream": "true"},
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "hello from history"}],
                    "persisted_item_id": "msg_001",
                    "model_override": "model-updated",
                },
            )
            assert forward_resp.status_code == 200, forward_resp.text
            release_fetch.set()
            await asyncio.wait_for(scan_task, timeout=5)
            turn = app.state.active_turns.get(SESSION_ID)
            if turn is not None:
                await asyncio.wait_for(turn, timeout=5)
            history_ids = [
                item.get("id")
                for item in _session_histories_ref.get(SESSION_ID, [])
                if item.get("role") == "user"
            ]
            assert history_ids == ["msg_001"]
        finally:
            release_fetch.set()
            if not scan_task.done():
                await asyncio.wait_for(scan_task, timeout=5)
            _session_histories_ref.pop(SESSION_ID, None)

    assert len(harness.posted_bodies) == 1
    assert harness.posted_bodies[0].get("model_override") == "model-updated"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["transient-503", "exhausted-503", "cancelled"])
async def test_catch_up_scan_keeps_cursor_when_model_override_lookup_fails_or_cancels(
    failure_mode: str,
) -> None:
    """Catch-up retries transient model_override errors and preserves cursor on cancel/exhaust."""
    from omnigent.runner.app import _session_histories_ref

    fetch_entered = asyncio.Event()
    release_fetch = asyncio.Event()

    class _FlakyOverrideCatchUpServer(_CatchUpServerClient):
        def __init__(self) -> None:
            super().__init__()
            self.remaining_failures = 1 if failure_mode == "transient-503" else 3
            self.items_after_params: list[str | None] = []
            self.override_timeouts: list[float | None] = []

        async def get(self, url: str, **kwargs: Any) -> Any:
            if url.rstrip("/").endswith(f"/sessions/{SESSION_ID}/items"):
                params = kwargs.get("params") or {}
                self.items_after_params.append(params.get("after"))
                if params.get("after") == "msg_001":
                    return self._Resp({"data": [], "has_more": False})
                return await super().get(url, **kwargs)
            if url.rstrip("/").endswith(f"/sessions/{SESSION_ID}"):
                self.override_timeouts.append(kwargs.get("timeout"))
                if self.remaining_failures > 0:
                    self.remaining_failures -= 1
                    if failure_mode == "cancelled":
                        fetch_entered.set()
                        await release_fetch.wait()
                    resp = self._Resp({"detail": "unavailable"})
                    resp.status_code = 503
                    return resp
                return self._Resp({"model_override": "model-updated"})
            return await super().get(url, **kwargs)

    server = _FlakyOverrideCatchUpServer()
    app, _pm, harness = _build_sdk_app(server)

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions", json=_session_init_payload(suppress_recovery_turn=True)
        )
        assert init_resp.status_code == 201, init_resp.text
        _session_histories_ref[SESSION_ID] = []
        server.items_after_params.clear()
        server.expose_item = True
        try:
            if failure_mode == "transient-503":
                await app.state.catch_up_scan()
                turn = app.state.active_turns.get(SESSION_ID)
                assert turn is not None
                await asyncio.wait_for(turn, timeout=5)
            else:
                if failure_mode == "exhausted-503":
                    await app.state.catch_up_scan()
                else:
                    scan_task = asyncio.create_task(app.state.catch_up_scan())
                    await asyncio.wait_for(fetch_entered.wait(), timeout=5)
                    scan_task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await scan_task
                    server.remaining_failures = 0

                assert not harness.posted_bodies
                assert _session_histories_ref[SESSION_ID] == []

                await app.state.catch_up_scan()
                turn = app.state.active_turns.get(SESSION_ID)
                assert turn is not None
                await asyncio.wait_for(turn, timeout=5)
        finally:
            release_fetch.set()
            _session_histories_ref.pop(SESSION_ID, None)

    assert all(timeout == 10.0 for timeout in server.override_timeouts)
    expected_item_calls = [None] if failure_mode == "transient-503" else [None, None]
    assert server.items_after_params == expected_item_calls
    assert len(harness.posted_bodies) == 1
    assert harness.posted_bodies[0].get("model_override") == "model-updated"
