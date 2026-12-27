"""Runner peer branch of ``sys_session_send``: route → tool result mapping.

Covers the T4 peer branch in ``_send_to_existing_session``: flag off
keeps the child-only error; flag on POSTs the peer route and maps every
route answer to the tool contract; the reply poll returns replied /
terminal-state / timed-out outcomes. The server client is a scripted
``httpx.MockTransport`` fake — no server involved.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.runner import tool_dispatch
from omnigent.runner.tool_dispatch import (
    _execute_subagent_tool,
    _send_to_existing_session,
)

pytestmark = pytest.mark.usefixtures("_clean_subagent_registry")

_CALLER = "conv_caller"
_TARGET = "conv_peer"


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://server")


def _snapshot(*, parent: str | None) -> dict[str, Any]:
    return {
        "id": _TARGET,
        "title": "peer-title",
        "parent_session_id": parent,
        "labels": {},
        "agent_name": "peer-agent",
    }


def _receiver(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": _TARGET,
        "title": "Peer Title",
        "agent_name": "peer-agent",
        "status": "idle",
        "runner_online": True,
    }
    base.update(overrides)
    return base


def _send_response(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "disposition": "delivered",
        "reason": None,
        "peer_id": "peer_abc123",
        "ref": "ref_1",
        "receiver": _receiver(),
    }
    base.update(overrides)
    return base


def _record(state: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "peer_id": "peer_abc123",
        "sender_session_id": _CALLER,
        "receiver_session_id": _TARGET,
        "correlation_id": None,
        "ref": "ref_1",
        "text": "hello peer",
        "state": state,
        "reason": None,
        "reply_peer_id": None,
        "replied_at": None,
        "created_at": 1,
        "updated_at": 1,
        "expires_at": 999,
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_flag_off_keeps_child_only_error() -> None:
    """Without the flag a non-child target still fails ``session_out_of_tree``."""

    def handler(request: httpx.Request) -> httpx.Response:
        # The descendant probe reads the caller and its chain; only the
        # target matters here, so everything else is not found.
        if request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        return httpx.Response(404, json={"error": "not found"})

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=False,
            )
        )
    assert out["error"] == "session_out_of_tree"
    assert out["conversation_id"] == _TARGET


@pytest.mark.asyncio
async def test_flag_off_child_path_still_delivers() -> None:
    """Flag off changes nothing for a direct child (no peer POST issued)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent=_CALLER))
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}/items":
            return httpx.Response(200, json={"data": [], "has_more": False})
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": _TARGET})
        if request.method == "POST":
            assert request.url.path != f"/v1/sessions/{_TARGET}/peer-messages"
            return httpx.Response(200, json={"status": "accepted"})
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=False,
            )
        )
    assert out["conversation_id"] == _TARGET
    assert out["status"] == "launching"


@pytest.mark.asyncio
async def test_snapshot_404_and_401_untouched_with_flag_on() -> None:
    """404/401 from the snapshot keep today's errors even with the flag on."""

    async def _run(status: int, expected: str) -> None:
        posted = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal posted
            if request.method == "POST":
                posted = True
            return httpx.Response(status, json={"error": "x"})

        async with _client(handler) as client:
            out = json.loads(
                await _send_to_existing_session(
                    _TARGET,
                    "hi",
                    server_client=client,
                    conversation_id=_CALLER,
                    peer_messaging_enabled=True,
                )
            )
        assert out == {"error": expected, "conversation_id": _TARGET}
        assert posted is False

    await _run(404, "session_not_found")
    await _run(401, "session_out_of_tree")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("disposition", "reason"),
    [
        pytest.param("delivered", None, id="delivered"),
        pytest.param("queued", None, id="queued"),
        pytest.param("pending", "offline", id="pending-offline"),
        pytest.param("held", None, id="held"),
        pytest.param("dropped", "duplicate", id="dropped-duplicate"),
        pytest.param("refused", "burst", id="refused-burst"),
        pytest.param("failed", "closed", id="failed-closed"),
    ],
)
async def test_disposition_mapping(disposition: str, reason: str | None) -> None:
    """Each route disposition maps to the peer tool result shape."""
    seen_body: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        assert request.url.path == f"/v1/sessions/{_TARGET}/peer-messages"
        seen_body.update(json.loads(request.content))
        return httpx.Response(200, json=_send_response(disposition=disposition, reason=reason))

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hello peer",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
                correlation_id="corr_1",
                wait_seconds=30,
            )
        )
    assert seen_body["sender_session_id"] == _CALLER
    assert seen_body["text"] == "hello peer"
    assert seen_body["correlation_id"] == "corr_1"
    assert seen_body["wait_seconds"] == 30
    assert out == {
        "peer": True,
        "peer_id": "peer_abc123",
        "conversation_id": _TARGET,
        "title": "Peer Title",
        "agent": "peer-agent",
        "disposition": disposition,
        **({"reason": reason} if reason is not None else {}),
        "ref": "ref_1",
        "receiver_state": {"status": "idle", "runner_online": True},
    }


@pytest.mark.asyncio
async def test_reply_to_passthrough() -> None:
    """A route ``reply_to`` (correlation-less reply link) rides the result."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        body = _send_response()
        body["reply_to"] = "peer_older"
        return httpx.Response(200, json=body)

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
            )
        )
    assert out["reply_to"] == "peer_older"


@pytest.mark.asyncio
async def test_redirected_send_rewrites_the_target() -> None:
    """A route ``redirected_to`` becomes the tool result's own target."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        return httpx.Response(200, json=_send_response(redirected_to="conv_successor"))

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
            )
        )
    assert out["conversation_id"] == "conv_successor"
    assert out["redirected_to"] == "conv_successor"


@pytest.mark.asyncio
async def test_feature_disabled_maps_to_peer_messaging_disabled() -> None:
    """``refused(feature_disabled)`` becomes the ``peer_messaging_disabled`` error."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        return httpx.Response(
            200,
            json={
                "disposition": "refused",
                "reason": "feature_disabled",
                "peer_id": None,
                "ref": "",
                "receiver": {"id": _TARGET},
            },
        )

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
            )
        )
    assert out["error"] == "peer_messaging_disabled"
    assert out["conversation_id"] == _TARGET


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 404, 500])
async def test_route_http_errors_map(status: int) -> None:
    """401 → ``peer_unauthorized``; 404 → ``session_not_found``; else failed."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        return httpx.Response(status, json={"detail": "boom"})

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
            )
        )
    if status == 401:
        assert out["error"] == "peer_unauthorized"
    elif status == 404:
        assert out["error"] == "session_not_found"
    else:
        assert out["error"] == "peer_send_failed"
        assert out["status"] == status


@pytest.mark.asyncio
async def test_reply_poll_replied() -> None:
    """A set ``replied_at`` fetches the reply record's text."""
    polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        if request.method == "POST":
            return httpx.Response(200, json=_send_response(disposition="queued"))
        if request.url.path == "/v1/peer-messages/peer_abc123":
            polls += 1
            if polls == 1:
                return httpx.Response(200, json=_record("queued"))
            return httpx.Response(
                200,
                json=_record("delivered", reply_peer_id="peer_reply1", replied_at=2),
            )
        if request.url.path == "/v1/peer-messages/peer_reply1":
            return httpx.Response(200, json=_record("delivered", text="got it"))
        if request.url.path in (
            f"/v1/sessions/{_CALLER}",
            f"/v1/sessions/{_CALLER}/collab-settings",
            "/v1/sessions/conv_other",
        ):
            return httpx.Response(404, json={"error": "not found"})
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
                wait_for_reply_seconds=30,
            )
        )
    assert out["reply"] == {"peer_id": "peer_reply1", "text": "got it"}
    assert polls >= 2


@pytest.mark.asyncio
async def test_reply_poll_marks_only_record_get_with_bounded_wait_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the blocking record GET carries the remaining budget as a bounded header."""
    from omnigent.runner.tool_dispatch import _poll_peer_reply
    from omnigent.server.child_reply_wait import REPLY_WAIT_SECONDS_HEADER

    monkeypatch.setattr(tool_dispatch, "_PEER_REPLY_POLL_S", 0.01)
    seen: list[tuple[str, str | None]] = []
    markers: list[str | None] = []
    polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        seen.append((request.url.path, request.headers.get(REPLY_WAIT_SECONDS_HEADER)))
        markers.append(request.headers.get("X-Omnigent-Reply-Wait-Start"))
        if request.method == "GET" and request.url.path == "/v1/peer-messages/peer_abc123":
            polls += 1
            if polls == 1:
                raise httpx.ReadTimeout("lost initial request")
            if polls == 2:
                return httpx.Response(200, json=_record("queued"))
            return httpx.Response(
                200,
                json=_record("delivered", reply_peer_id="peer_reply1", replied_at=2),
            )
        if request.method == "GET" and request.url.path == "/v1/peer-messages/peer_reply1":
            return httpx.Response(200, json=_record("delivered", text="got it"))
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    async with _client(handler) as client:
        out = await _poll_peer_reply(client, "peer_abc123", 30)
    assert out == {"peer_id": "peer_reply1", "text": "got it"}
    raw_poll_headers = [header for path, header in seen if path == "/v1/peer-messages/peer_abc123"]
    assert markers == ["1", "1", None, None]
    assert len(raw_poll_headers) == 3
    assert all(header is not None for header in raw_poll_headers)
    poll_headers = [float(header) for header in raw_poll_headers if header is not None]
    assert all(0 < seconds <= 30 for seconds in poll_headers)
    assert poll_headers[1] < poll_headers[0]
    reply_headers = [header for path, header in seen if path == "/v1/peer-messages/peer_reply1"]
    assert reply_headers and all(header is None for header in reply_headers)


@pytest.mark.asyncio
async def test_reply_poll_terminal_state() -> None:
    """A ``failed`` record ends the wait with that state (no timeout)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        if request.method == "POST":
            return httpx.Response(200, json=_send_response(disposition="pending"))
        return httpx.Response(200, json=_record("failed", reason="closed"))

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
                wait_for_reply_seconds=30,
            )
        )
    assert out["reply"] == {"state": "failed", "reason": "closed"}


@pytest.mark.asyncio
async def test_reply_poll_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreplied record returns the ``timed_out`` marker at the budget."""
    monkeypatch.setattr(tool_dispatch, "_PEER_REPLY_POLL_S", 0.01)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        if request.method == "POST":
            return httpx.Response(200, json=_send_response(disposition="held"))
        return httpx.Response(200, json=_record("held"))

    import time

    real_monotonic = time.monotonic
    calls = 0

    def _fast_clock() -> float:
        nonlocal calls
        calls += 1
        return real_monotonic() + (1000.0 if calls > 2 else 0.0)

    monkeypatch.setattr(time, "monotonic", _fast_clock)
    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
                wait_for_reply_seconds=30,
            )
        )
    assert out["reply"] == {"reply": None, "reply_wait": "timed_out"}


@pytest.mark.asyncio
async def test_reply_poll_bounds_request_timeout_and_sleep_by_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F9: the per-request timeout shrinks to what's left of the wait budget.

    Neither a 30 s request read-timeout nor a 2 s poll sleep may outlive the
    caller's own wait budget — otherwise a short ``wait_for_reply_seconds``
    could still block far longer than requested. A handler that eats real
    wall-clock time on each poll drains the budget for real (poll interval
    shrunk so the between-poll sleep itself stays cheap), so later requests'
    timeouts are observably smaller than the first's.
    """
    import time

    monkeypatch.setattr(tool_dispatch, "_PEER_REPLY_POLL_S", 0.1)
    from omnigent.runner.tool_dispatch import _poll_peer_reply

    seen_timeouts: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions.get("timeout", {}).get("read"))
        time.sleep(0.3)
        return httpx.Response(200, json=_record("pending"))

    async with _client(handler) as client:
        out = await _poll_peer_reply(client, "peer_abc123", 2)
    assert out == {"reply": None, "reply_wait": "timed_out"}
    assert len(seen_timeouts) >= 2
    first, second = seen_timeouts[0], seen_timeouts[1]
    assert first is not None and second is not None
    assert first == pytest.approx(2.0, abs=0.05)
    assert second < first
    assert all(t is not None and t <= 2.0 for t in seen_timeouts)


@pytest.mark.asyncio
async def test_reply_detected_near_budget_fetch_timeout_returns_without_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """X4: a reply detected at 0.9 s of a 1 s budget must not overshoot the
    deadline fetching its text. The remaining ~0.1 s budget threads into the
    fetch's own timeout; a fetch that times out inside it still reports the
    reply as detected (text unavailable) rather than block past the caller's
    deadline or lose the detected-reply signal entirely.
    """
    import time as _time

    from omnigent.runner.tool_dispatch import _poll_peer_reply

    real_monotonic = _time.monotonic
    start = real_monotonic()
    calls = 0

    def _fake_clock() -> float:
        nonlocal calls
        calls += 1
        # Calls 1-2 (the deadline calc, then the loop's remaining check
        # before the GET) read as "just started"; call 3+ (remaining for
        # the text fetch, after the reply is detected) reads as 0.9 s in —
        # simulating a reply detected near the end of the wait budget
        # without a real sleep.
        return start if calls <= 2 else start + 0.9

    monkeypatch.setattr(_time, "monotonic", _fake_clock)

    seen_fetch_timeout: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/peer-messages/peer_abc123":
            return httpx.Response(
                200,
                json=_record("delivered", reply_peer_id="peer_reply1", replied_at=2),
            )
        if request.url.path == "/v1/peer-messages/peer_reply1":
            seen_fetch_timeout.append(request.extensions.get("timeout", {}).get("read"))
            raise httpx.ReadTimeout("simulated slow fetch", request=request)
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    async with _client(handler) as client:
        out = await _poll_peer_reply(client, "peer_abc123", 1)
    assert out == {"peer_id": "peer_reply1", "text": None}
    assert seen_fetch_timeout, "the reply-text fetch was never attempted"
    fetch_timeout = seen_fetch_timeout[0]
    assert fetch_timeout is not None and fetch_timeout == pytest.approx(0.1, abs=0.02)


@pytest.mark.asyncio
async def test_exhausted_budget_fetch_returns_without_request() -> None:
    """``remaining <= 0`` reports the reply as detected without any request."""
    from omnigent.runner.tool_dispatch import _fetch_peer_reply_text

    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    async with _client(handler) as client:
        out = await _fetch_peer_reply_text(client, "peer_reply1", remaining=0)
    assert out == {"peer_id": "peer_reply1", "text": None}
    assert not called


@pytest.mark.asyncio
async def test_no_poll_when_wait_is_zero() -> None:
    """Default (no ``wait_for_reply_seconds``) returns at once with no ``reply``."""
    gets = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal gets
        if request.method == "GET":
            if request.url.path.startswith("/v1/peer-messages/"):
                gets += 1
            else:
                return httpx.Response(200, json=_snapshot(parent="conv_other"))
        return httpx.Response(200, json=_send_response())

    async with _client(handler) as client:
        out = json.loads(
            await _send_to_existing_session(
                _TARGET,
                "hi",
                server_client=client,
                conversation_id=_CALLER,
                peer_messaging_enabled=True,
            )
        )
    assert "reply" not in out
    assert gets == 0


@pytest.mark.asyncio
async def test_flag_read_from_session_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_execute_subagent_tool`` picks the flag from the runner session cache."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        if request.method == "POST" and request.url.path.endswith("/peer-messages"):
            return httpx.Response(200, json=_send_response())
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"labels": {}})
        if request.url.path in (
            f"/v1/sessions/{_CALLER}/collab-settings",
            "/v1/sessions/conv_other",
        ):
            return httpx.Response(404, json={"error": "not found"})
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    from omnigent.runner.app import _session_inboxes_ref as _inboxes_ref
    from omnigent.runner.app import _session_peer_messaging_enabled_ref as _flag_cache

    monkeypatch.setitem(_flag_cache, _CALLER, True)
    import asyncio as _asyncio

    monkeypatch.setitem(_inboxes_ref, _CALLER, _asyncio.Queue())
    async with _client(handler) as client:
        out = json.loads(
            await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "hello peer"},
                server_client=client,
                conversation_id=_CALLER,
            )
        )
    assert out["peer"] is True
    assert out["disposition"] == "delivered"


@pytest.mark.asyncio
async def test_peer_opts_reach_peer_route_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """``correlation_id`` on a by-id send to a non-child rides the peer route."""
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        if request.method == "POST" and request.url.path.endswith("/peer-messages"):
            posted.append(json.loads(request.content))
            return httpx.Response(200, json=_send_response())
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"labels": {}})
        if request.url.path in (
            f"/v1/sessions/{_CALLER}/collab-settings",
            "/v1/sessions/conv_other",
        ):
            return httpx.Response(404, json={"error": "not found"})
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    import asyncio as _asyncio

    from omnigent.runner.app import _session_inboxes_ref as _inboxes_ref
    from omnigent.runner.app import _session_peer_messaging_enabled_ref as _flag_cache

    monkeypatch.setitem(_flag_cache, _CALLER, True)
    monkeypatch.setitem(_inboxes_ref, _CALLER, _asyncio.Queue())
    async with _client(handler) as client:
        out = json.loads(
            await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "hello peer", "correlation_id": "corr_1"},
                server_client=client,
                conversation_id=_CALLER,
            )
        )
    assert out["peer"] is True
    assert posted and posted[0].get("correlation_id") == "corr_1"


@pytest.mark.asyncio
async def test_peer_opts_rejected_in_child_mode() -> None:
    """``correlation_id`` on a direct-child send fails with the peer-only error."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent=_CALLER))
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"labels": {}})
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    import asyncio as _asyncio

    from omnigent.runner.app import _session_inboxes_ref as _inboxes_ref

    monkeypatch_queue = _asyncio.Queue()
    _inboxes_ref[_CALLER] = monkeypatch_queue  # type: ignore[assignment]
    try:
        async with _client(handler) as client:
            out = await _execute_subagent_tool(
                {
                    "session_id": _TARGET,
                    "args": "hi",
                    "correlation_id": "corr_1",
                },
                server_client=client,
                conversation_id=_CALLER,
            )
    finally:
        _inboxes_ref.pop(_CALLER, None)
    assert "appl" in out and "peer" in out


@pytest.mark.asyncio
async def test_peer_opts_rejected_in_named_mode() -> None:
    """``wait_seconds`` on a named send fails with the peer-only error."""
    import asyncio as _asyncio

    from omnigent.runner.app import _session_inboxes_ref as _inboxes_ref

    _inboxes_ref[_CALLER] = _asyncio.Queue()  # type: ignore[assignment]
    try:

        async def _handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("no HTTP should be issued")

        async with _client(_handler) as client:
            from omnigent.spec.types import AgentSpec

            out = await _execute_subagent_tool(
                {
                    "agent": "researcher",
                    "title": "t",
                    "args": "hi",
                    "wait_seconds": 10,
                },
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=AgentSpec(
                    spec_version=1,
                    name="main",
                    sub_agents=[],
                ),
            )
    finally:
        _inboxes_ref.pop(_CALLER, None)
    assert "peer" in out


# Grant gate (_granted_tool_names/_ungranted_tool_reason) mirrors the flag-gated advertisement.
@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_grant_gate_mirrors_peer_messaging_flag(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """Peers: the grant gate admits ``sys_session_send`` only while the flag is on."""
    from omnigent.spec.types import AgentSpec

    reached: list[dict[str, Any]] = []

    async def _record(args: dict[str, Any], **_kwargs: Any) -> str:
        reached.append(args)
        return json.dumps({"ok": True})

    monkeypatch.setattr(tool_dispatch, "_execute_subagent_tool", _record)
    monkeypatch.setattr(tool_dispatch, "_peer_messaging_enabled_for", lambda _cid: enabled)

    out = await tool_dispatch.execute_tool(
        tool_name="sys_session_send",
        arguments=json.dumps({"session_id": _TARGET, "args": "hi"}),
        agent_spec=AgentSpec(spec_version=1),
        conversation_id=_CALLER,
    )

    if enabled:
        assert json.loads(out) == {"ok": True}
        assert reached
    else:
        assert "not enabled" in out
        assert not reached


# Grant gate (_ungranted_tool_reason on the sys_call_async path) follows the same flag.
@pytest.mark.asyncio
async def test_grant_gate_admits_async_peer_send_when_flag_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Peers: ``sys_call_async`` targeting ``sys_session_send`` is not refused with the flag on."""
    import asyncio as _asyncio

    from omnigent.spec.types import AgentSpec

    async def _record(_args: dict[str, Any], **_kwargs: Any) -> str:
        return json.dumps({"ok": True})

    monkeypatch.setattr(tool_dispatch, "_execute_subagent_tool", _record)
    monkeypatch.setattr(tool_dispatch, "_peer_messaging_enabled_for", lambda _cid: True)
    inbox: _asyncio.Queue[dict[str, Any]] = _asyncio.Queue()
    tasks: dict[str, tuple[_asyncio.Task[str], _asyncio.Event]] = {}

    out = await tool_dispatch.execute_tool(
        tool_name="sys_call_async",
        arguments=json.dumps({"tool": "sys_session_send", "args": "{}"}),
        agent_spec=AgentSpec(spec_version=1, async_enabled=True),
        conversation_id=_CALLER,
        session_inbox=inbox,
        session_async_tasks=tasks,
    )

    handle = json.loads(out)
    assert handle["status"] == "in_progress"
    bg_task, _evt = tasks[handle["handle_id"]]
    await bg_task
    assert inbox.get_nowait()["status"] == "completed"


def test_wait_seconds_accepts_an_unbounded_non_negative_integer() -> None:
    """The dispatcher no longer caps ``wait_seconds``; the server does."""
    opts = tool_dispatch._peer_send_opts_from_args({"wait_seconds": 10_000_000})
    assert opts.wait_seconds == 10_000_000


def test_wait_seconds_negative_rejected() -> None:
    """A negative wait fails fast with the non-negative message."""
    with pytest.raises(ValueError, match="non-negative integer"):
        tool_dispatch._peer_send_opts_from_args({"wait_seconds": -1})


@pytest.mark.asyncio
async def test_sys_session_send_rejects_invalid_delivery_mode() -> None:
    """Invalid ``delivery`` values fail loudly before touching the server."""
    import asyncio as _asyncio

    from omnigent.spec.types import AgentSpec

    inbox: _asyncio.Queue[dict[str, Any]] = _asyncio.Queue()

    async with _client(lambda _req: httpx.Response(500)) as client:
        out = await _execute_subagent_tool(
            {"session_id": _TARGET, "args": "hi", "delivery": "interrupt"},
            server_client=client,
            conversation_id=_CALLER,
            agent_spec=AgentSpec(spec_version=1),
            session_inbox=inbox,
        )
    assert "invalid 'delivery'" in out


@pytest.mark.asyncio
async def test_sys_session_send_steer_refuses_new_or_idle_child() -> None:
    """Strict steer refuses creating a new child or steering an idle child."""
    import asyncio as _asyncio

    from omnigent.spec.types import AgentSpec

    inbox: _asyncio.Queue[dict[str, Any]] = _asyncio.Queue()
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"id": _CALLER, "agent_id": "agent_1", "labels": {}})
        if request.method == "GET" and request.url.path in (
            "/v1/sessions",
            f"/v1/sessions/{_CALLER}/children",
            f"/v1/sessions/{_CALLER}/child_sessions",
        ):
            return httpx.Response(200, json={"data": [], "sessions": [], "children": []})
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(
                200,
                json={**_snapshot(parent=_CALLER), "status": "idle"},
            )
        return httpx.Response(404)

    spec = AgentSpec(
        spec_version=1,
        sub_agents=[AgentSpec(spec_version=1, name="worker")],
    )
    async with _client(handler) as client:
        out_new = json.loads(
            await _execute_subagent_tool(
                {"agent": "worker", "title": "fresh", "args": "stop", "delivery": "steer"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
        )
        out_idle = json.loads(
            await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "stop", "delivery": "steer"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
        )
    assert out_new["error"] == "steer_refused"
    assert out_new["reason"] == "no_active_turn"
    assert out_idle["error"] == "steer_refused"
    assert out_idle["reason"] == "no_active_turn"
    assert posts == []


@pytest.mark.asyncio
async def test_sys_session_send_steer_and_queue_to_running_child() -> None:
    """Explicit ``steer`` and ``queue`` forward ``delivery_mode`` and surface refusal reasons."""
    import asyncio as _asyncio

    from omnigent.spec.types import AgentSpec

    inbox: _asyncio.Queue[dict[str, Any]] = _asyncio.Queue()
    posted_bodies: list[dict[str, Any]] = []
    mode_response: dict[str, tuple[int, dict[str, Any]]] = {
        "steer_ok": (202, {"queued": True, "forwarded": True, "delivery_outcome": "steered"}),
        "steer_refused": (
            409,
            {
                "error": "steer_refused",
                "reason": "harness_unsupported",
                "detail": "Harness 'ag-acp' does not support mid-turn steering.",
            },
        ),
        "queue_ok": (202, {"queued": True, "forwarded": True, "delivery_outcome": "queued"}),
        "unconfirmed": (202, {"queued": True, "forwarded": True}),
    }
    current_case = "steer_ok"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(
                200,
                json={**_snapshot(parent=_CALLER), "status": "running", "runner_online": True},
            )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"id": _CALLER, "labels": {}})
        if request.method == "PATCH":
            return httpx.Response(200, json={"ok": True})
        if request.method == "POST" and request.url.path == f"/v1/sessions/{_TARGET}/events":
            posted_bodies.append(json.loads(request.content))
            code, payload = mode_response[current_case]
            return httpx.Response(code, json=payload)
        return httpx.Response(404)

    spec = AgentSpec(spec_version=1)
    async with _client(handler) as client:
        current_case = "steer_ok"
        steered = json.loads(
            await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "nudge", "delivery": "steer"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
        )
        current_case = "steer_refused"
        refused = json.loads(
            await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "nudge", "delivery": "steer"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
        )
        current_case = "queue_ok"
        queued = json.loads(
            await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "next step", "delivery": "queue"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
        )
        plain_queued = json.loads(
            await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "plain follow-up"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
        )
        current_case = "unconfirmed"
        plain_unconfirmed = json.loads(
            await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "legacy response"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
        )

    assert posted_bodies[0]["data"]["delivery_mode"] == "steer"
    assert steered["delivery"] == "steer"
    assert steered["delivery_outcome"] == "steered"
    assert steered["status"] == "running"

    assert posted_bodies[1]["data"]["delivery_mode"] == "steer"
    assert refused["error"] == "steer_refused"
    assert refused["reason"] == "harness_unsupported"
    assert "ag-acp" in refused["message"]

    assert posted_bodies[2]["data"]["delivery_mode"] == "queue"
    assert queued["delivery"] == "queue"
    assert queued["delivery_outcome"] == "queued"
    assert queued["status"] == "queued"
    assert "delivery_mode" not in posted_bodies[3]["data"]
    assert plain_queued["status"] == "queued"
    assert plain_queued["delivery_outcome"] == "queued"
    assert plain_unconfirmed["delivery_outcome"] == "unconfirmed"
    assert "injected" not in plain_unconfirmed["message"]


@pytest.mark.asyncio
async def test_sys_session_send_peer_forwards_delivery_mode() -> None:
    """Peer sends pass explicit ``delivery`` and omit it on default calls."""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(200, json=_snapshot(parent="conv_other"))
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"id": _CALLER, "labels": {}})
        if (
            request.method == "POST"
            and request.url.path == f"/v1/sessions/{_TARGET}/peer-messages"
        ):
            body = json.loads(request.content)
            seen.append(body)
            return httpx.Response(200, json=_send_response())
        return httpx.Response(404)

    async with _client(handler) as client:
        await _send_to_existing_session(
            _TARGET,
            "default msg",
            server_client=client,
            conversation_id=_CALLER,
            peer_messaging_enabled=True,
        )
        await _send_to_existing_session(
            _TARGET,
            "queued msg",
            server_client=client,
            conversation_id=_CALLER,
            peer_messaging_enabled=True,
            delivery="queue",
        )
        await _send_to_existing_session(
            _TARGET,
            "steered msg",
            server_client=client,
            conversation_id=_CALLER,
            peer_messaging_enabled=True,
            delivery="steer",
        )

    assert "delivery" not in seen[0]
    assert seen[1]["delivery"] == "queue"
    assert seen[2]["delivery"] == "steer"


@pytest.mark.asyncio
async def test_sys_session_send_idle_child_honors_queued_and_missing_outcomes() -> None:
    """Child sends honor queued/started outcomes and avoid launching text when unconfirmed."""
    import asyncio as _asyncio

    from omnigent.runner import subagent_work
    from omnigent.spec.types import AgentSpec

    inbox: _asyncio.Queue[dict[str, Any]] = _asyncio.Queue()
    mode_response: dict[str, tuple[int, dict[str, Any]]] = {
        "buffered_default": (
            202,
            {"queued": True, "forwarded": True, "delivery_outcome": "queued"},
        ),
        "started_default": (
            202,
            {"queued": True, "forwarded": True, "delivery_outcome": "started"},
        ),
        "missing_outcome": (202, {"queued": True, "forwarded": True}),
    }
    current_case = "buffered_default"
    target_status = "idle"
    target_parent = _CALLER

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            return httpx.Response(
                200,
                json={
                    **_snapshot(parent=target_parent),
                    "status": target_status,
                    "runner_online": True,
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}/items":
            return httpx.Response(200, json={"data": [], "has_more": False})
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"id": _CALLER, "labels": {}})
        if request.method == "GET" and request.url.path == f"/v1/sessions/{target_parent}":
            return httpx.Response(
                200,
                json={**_snapshot(parent=_CALLER), "status": "running"},
            )
        if request.method == "PATCH":
            return httpx.Response(200, json={"ok": True})
        if request.method == "POST" and request.url.path == f"/v1/sessions/{_TARGET}/events":
            code, payload = mode_response[current_case]
            return httpx.Response(code, json=payload)
        return httpx.Response(404)

    spec = AgentSpec(spec_version=1)
    try:
        async with _client(handler) as client:
            current_case = "buffered_default"
            buffered_default = json.loads(
                await _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "plain follow-up"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            subagent_work.unregister_subagent_work(_TARGET)

            current_case = "started_default"
            started_default = json.loads(
                await _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "started follow-up"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            subagent_work.unregister_subagent_work(_TARGET)

            current_case = "missing_outcome"
            default_missing = json.loads(
                await _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "plain unconfirmed"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            subagent_work.unregister_subagent_work(_TARGET)

            queue_missing = json.loads(
                await _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "explicit queue", "delivery": "queue"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            subagent_work.unregister_subagent_work(_TARGET)

            target_status = "running"
            inflight_queue_missing = json.loads(
                await _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "inflight queue", "delivery": "queue"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            subagent_work.unregister_subagent_work(_TARGET)

            target_parent = "conv_mid_child"
            descendant_missing = json.loads(
                await _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "descendant unconfirmed"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
    finally:
        subagent_work.unregister_subagent_work(_TARGET)
        subagent_work._session_inboxes_ref.pop(_CALLER, None)

    assert buffered_default["status"] == "queued"
    assert buffered_default["delivery_outcome"] == "queued"
    assert "queued" in buffered_default["message"].lower()
    assert "launching" not in buffered_default["message"].lower()

    assert started_default["status"] == "launching"
    assert started_default["delivery_outcome"] == "started"
    assert "accepted" in started_default["message"].lower()
    assert "start a turn" in started_default["message"].lower()

    assert default_missing["delivery_outcome"] == "unconfirmed"
    assert default_missing["status"] == "unconfirmed"
    assert "unconfirmed" in default_missing["message"].lower()
    assert "launching" not in default_missing["message"].lower()

    assert queue_missing["delivery"] == "queue"
    assert queue_missing["delivery_outcome"] == "unconfirmed"
    assert queue_missing["status"] == "unconfirmed"
    assert "unconfirmed" in queue_missing["message"].lower()
    assert "launching" not in queue_missing["message"].lower()

    assert inflight_queue_missing["delivery"] == "queue"
    assert inflight_queue_missing["delivery_outcome"] == "unconfirmed"
    assert inflight_queue_missing["status"] == "unconfirmed"
    assert "unconfirmed" in inflight_queue_missing["message"].lower()

    assert descendant_missing["delivery_outcome"] == "unconfirmed"
    assert descendant_missing["status"] == "unconfirmed"
    assert "unconfirmed" in descendant_missing["message"].lower()


@pytest.mark.parametrize("send_mode", ["by_id", "named"])
@pytest.mark.asyncio
async def test_send_clears_wedged_launch_when_server_idle_and_honors_live_bounds(
    send_mode: str,
) -> None:
    """Aged-out launching/launch_unconfirmed clears on idle target; fresh/busy still blocks."""
    import asyncio as _asyncio
    import time as _time

    from omnigent.runner import subagent_work
    from omnigent.spec.types import AgentSpec

    inbox: _asyncio.Queue[dict[str, Any]] = _asyncio.Queue()
    subagent_work._session_inboxes_ref[_CALLER] = inbox
    posted_events: list[dict[str, Any]] = []
    patched_labels: list[dict[str, Any]] = []
    server_status: str | None = "idle"
    server_busy: bool | None = False
    task_status: str | None = "completed"
    outcome_payload: dict[str, Any] = {
        "queued": True,
        "forwarded": True,
        "delivery_outcome": "queued",
    }
    patch_entered = _asyncio.Event()
    release_patch = _asyncio.Event()
    gate_patch = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"id": _CALLER, "agent_id": "ag_caller", "labels": {}})
        if (
            request.method == "GET"
            and request.url.path == f"/v1/sessions/{_CALLER}/child_sessions"
        ):
            child_row: dict[str, Any] = {
                "id": _TARGET,
                "title": "peer-agent:task",
                "tool": "peer-agent",
                "session_name": "task",
                "labels": {},
            }
            if server_busy is not None:
                child_row["busy"] = server_busy
            if task_status is not None:
                child_row["current_task_status"] = task_status
            return httpx.Response(200, json={"data": [child_row]})
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            payload: dict[str, Any] = {
                **_snapshot(parent=_CALLER),
                "title": "peer-agent:task",
                "runner_online": True,
            }
            if server_status is not None:
                payload["status"] = server_status
            if server_busy is not None:
                payload["busy"] = server_busy
            return httpx.Response(200, json=payload)
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}/items":
            return httpx.Response(200, json={"data": [], "has_more": False})
        if request.method == "PATCH":
            patched_labels.append(json.loads(request.content).get("labels", {}))
            return httpx.Response(200, json={"ok": True})
        if request.method == "POST" and request.url.path == f"/v1/sessions/{_TARGET}/events":
            posted_events.append(json.loads(request.content))
            return httpx.Response(202, json=outcome_payload)
        return httpx.Response(404)

    async def async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gate_patch
        if request.method == "PATCH" and gate_patch:
            gate_patch = False
            patched_labels.append(json.loads(request.content).get("labels", {}))
            patch_entered.set()
            await release_patch.wait()
            return httpx.Response(200, json={"ok": True})
        return handler(request)

    def _tool_args(extra: dict[str, Any]) -> dict[str, Any]:
        base = (
            {"session_id": _TARGET}
            if send_mode == "by_id"
            else {"agent": "peer-agent", "title": "task"}
        )
        return {**base, **extra}

    spec = AgentSpec(spec_version=1, sub_agents=[AgentSpec(spec_version=1, name="peer-agent")])
    timeout_s = subagent_work.resolve_subagent_launch_timeout_s()

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(async_handler), base_url="http://server"
        ) as client:
            # 1. Fresh launching within bound stays refused (both normal & steer).
            fresh = subagent_work.register_subagent_work(
                parent_session_id=_CALLER,
                child_session_id=_TARGET,
                agent="peer-agent",
                title="task",
            )
            fresh_default = await _execute_subagent_tool(
                _tool_args({"args": "wait while starting"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
            fresh_steer = json.loads(
                await _execute_subagent_tool(
                    _tool_args({"args": "steer while starting", "delivery": "steer"}),
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            assert "still starting its turn" in fresh_default
            assert fresh_steer["error"] == "steer_refused"
            assert fresh_steer["reason"] == "turn_starting"
            assert posted_events == []

            # 2a. launch_unconfirmed with Codex pending start receipt + running stays refused.
            fresh.awaiting_child_start_since = fresh.created_at
            reaped = subagent_work.reap_stalled_subagent_launches(
                now=fresh.created_at + timeout_s + 5.0
            )
            assert [e.child_session_id for e in reaped] == [_TARGET]
            assert inbox.get_nowait()["status"] == "launch_unconfirmed"
            server_status = "running"
            server_busy = True
            task_status = "completed"
            busy_default = await _execute_subagent_tool(
                _tool_args({"args": "busy unconfirmed"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
            busy_steer = json.loads(
                await _execute_subagent_tool(
                    _tool_args({"args": "steer busy unconfirmed", "delivery": "steer"}),
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            assert "still starting its turn" in busy_default
            assert busy_steer["reason"] == "turn_starting"
            assert posted_events == []

            # 2b. Missing server status or launching child_task stays blocked conservatively.
            fresh.awaiting_child_start_since = None
            server_status = None
            server_busy = None
            task_status = None
            unknown_default = await _execute_subagent_tool(
                _tool_args({"args": "unknown status"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
            assert "still starting its turn" in unknown_default
            if send_mode == "named":
                server_busy = False
                task_status = "launching"
                launching_task_default = await _execute_subagent_tool(
                    _tool_args({"args": "task launching"}),
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
                assert "still starting its turn" in launching_task_default
            assert posted_events == []

            # 2c. Confirmed running aged entry without awaiting_child_start_since promotes.
            server_status = "running"
            server_busy = send_mode == "named"
            task_status = "in_progress" if send_mode == "named" else "completed"
            promoted_res = json.loads(
                await _execute_subagent_tool(
                    _tool_args({"args": "steer promoted running", "delivery": "queue"}),
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            assert promoted_res["delivery_outcome"] == "queued"
            promoted_entry = subagent_work.get_subagent_work(_TARGET)
            assert promoted_entry is not None and promoted_entry.work_id == fresh.work_id
            assert len(posted_events) == 1
            posted_events.clear()
            subagent_work.unregister_subagent_work(_TARGET)

            # 3. Server idle + timed-out launch_unconfirmed clears, retires old ID, preserves
            # other turn acceptance evidence, and steer -> no_active_turn.
            wedged = subagent_work.register_subagent_work(
                parent_session_id=_CALLER,
                child_session_id=_TARGET,
                agent="peer-agent",
                title="task",
            )
            wedged.created_at = _time.time() - timeout_s - 5.0
            wedged_work_id = wedged.work_id
            wedged.native_acceptance = subagent_work.NativeTurnAcceptance(
                session_id=_TARGET, thread_id="th1", response_id="codex_old"
            )
            newer_acc = subagent_work._AcceptedChildTurn(
                acceptance=subagent_work.NativeTurnAcceptance(
                    session_id=_TARGET, thread_id="th1", response_id="codex_new"
                ),
                accepted_at=_time.time(),
            )
            subagent_work._children_accepted_turns[_TARGET] = newer_acc
            subagent_work.reap_stalled_subagent_launches()
            assert inbox.get_nowait()["status"] == "launch_unconfirmed"
            server_status = "idle"
            server_busy = False
            task_status = "completed"
            patched_labels.clear()
            stale_steer = json.loads(
                await _execute_subagent_tool(
                    _tool_args({"args": "steer wedged idle", "delivery": "steer"}),
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            assert stale_steer["error"] == "steer_refused"
            assert stale_steer["reason"] == "no_active_turn"
            assert subagent_work.get_subagent_work(_TARGET) is None
            assert any(
                lbl.get(subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY) == wedged_work_id
                for lbl in patched_labels
            )
            assert subagent_work._children_accepted_turns.get(_TARGET) is newer_acc
            subagent_work._children_accepted_turns.pop(_TARGET, None)

            # 4. Aged launching + concurrent second send serialize: only one POST / stamp runs.
            old_work = subagent_work.register_subagent_work(
                parent_session_id=_CALLER,
                child_session_id=_TARGET,
                agent="peer-agent",
                title="task",
            )
            old_work.created_at = _time.time() - timeout_s - 5.0
            old_work_id = old_work.work_id
            gate_patch = True
            first_task = _asyncio.create_task(
                _execute_subagent_tool(
                    _tool_args({"args": "recover queued", "delivery": "queue"}),
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            await _asyncio.wait_for(patch_entered.wait(), timeout=2.0)
            second_task = _asyncio.create_task(
                _execute_subagent_tool(
                    _tool_args({"args": "concurrent send", "delivery": "queue"}),
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            await _asyncio.sleep(0)
            release_patch.set()
            queued_ok = json.loads(await first_task)
            concurrent_res = await second_task
            assert queued_ok["status"] == "queued"
            assert queued_ok["delivery_outcome"] == "queued"
            assert "still starting its turn" in concurrent_res
            assert len(posted_events) == 1
            assert inbox.empty(), "clearing wedged launch must not emit duplicate failure wakes"

            new_entry = subagent_work.get_subagent_work(_TARGET)
            assert new_entry is not None
            assert new_entry.work_id != old_work_id

            # Late edge for old work_id is ignored; new completion delivers once.
            stale_ack = subagent_work.mark_subagent_work_terminal(
                _TARGET,
                status="failed",
                output="late stale failure",
                only_if_work_id=old_work_id,
            )
            assert stale_ack.delivered_now is False
            fresh_ack = subagent_work.mark_subagent_work_terminal(
                _TARGET,
                status="completed",
                output="resumed answer",
                result_key="item_new_1",
            )
            assert fresh_ack.delivered_now is True
            wake = inbox.get_nowait()
            assert wake["work_id"] == new_entry.work_id
            assert wake["output"] == "resumed answer"
            assert inbox.empty()

            # 5. launch_unconfirmed with unconfirmed vs forwarded=false server responses.
            unconfirmed_work = subagent_work.register_subagent_work(
                parent_session_id=_CALLER,
                child_session_id=_TARGET,
                agent="peer-agent",
                title="task",
            )
            unconfirmed_work.created_at = _time.time() - timeout_s - 5.0
            subagent_work.reap_stalled_subagent_launches()
            assert inbox.get_nowait()["status"] == "launch_unconfirmed"
            outcome_payload = {"queued": True, "forwarded": False}
            offline_err = await _execute_subagent_tool(
                _tool_args({"args": "offline runner"}),
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
            assert offline_err.startswith("Error: failed to send message to child:")
            assert subagent_work.get_subagent_work(_TARGET) is None

            outcome_payload = {"queued": True, "forwarded": True}
            unconfirmed_ok = json.loads(
                await _execute_subagent_tool(
                    _tool_args({"args": "recover unconfirmed"}),
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            assert unconfirmed_ok["status"] == "unconfirmed"
            assert unconfirmed_ok["delivery_outcome"] == "unconfirmed"
            # by_id retries once via _post_child_message_recovering when forwarded=False.
            assert len(posted_events) == (4 if send_mode == "by_id" else 3)
    finally:
        release_patch.set()
        subagent_work._children_accepted_turns.pop(_TARGET, None)
        subagent_work.unregister_subagent_work(_TARGET)
        subagent_work._session_inboxes_ref.pop(_CALLER, None)


@pytest.mark.asyncio
async def test_wedged_launch_retirement_recovery_and_post_teardown_safety() -> None:
    """Keep expired work invisible to recovery until durable update, protect active POST, and
    classify server pending-start/killed states uniformly."""
    import asyncio as _asyncio
    import time as _time

    from omnigent.runner import subagent_work
    from omnigent.spec.types import AgentSpec

    inbox: _asyncio.Queue[dict[str, Any]] = _asyncio.Queue()
    subagent_work._session_inboxes_ref[_CALLER] = inbox
    timeout_s = subagent_work.resolve_subagent_launch_timeout_s()
    spec = AgentSpec(spec_version=1, sub_agents=[AgentSpec(spec_version=1, name="peer-agent")])

    persisted_labels: dict[str, str] = {}
    target_status: str | None = "idle"
    patch_mode = "ok"
    patch_paused = _asyncio.Event()
    release_patch = _asyncio.Event()
    post_paused = _asyncio.Event()
    release_post = _asyncio.Event()
    gate_post_pause = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal patch_mode, gate_post_pause
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_CALLER}":
            return httpx.Response(200, json={"id": _CALLER, "agent_id": "ag_caller", "labels": {}})
        if (
            request.method == "GET"
            and request.url.path == f"/v1/sessions/{_CALLER}/child_sessions"
        ):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": _TARGET,
                            "current_task_status": "completed",
                            "labels": dict(persisted_labels),
                            "tool": "peer-agent",
                            "session_name": "task",
                        }
                    ],
                    "has_more": False,
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}":
            payload: dict[str, Any] = {
                **_snapshot(parent=_CALLER),
                "title": "peer-agent:task",
                "labels": dict(persisted_labels),
                "runner_online": True,
            }
            if target_status is not None:
                payload["status"] = target_status
            return httpx.Response(200, json=payload)
        if request.method == "GET" and request.url.path == f"/v1/sessions/{_TARGET}/items":
            return httpx.Response(
                200,
                json={"data": [{"id": "item_prev", "role": "assistant", "text": "prev"}]},
            )
        if request.method == "PATCH" and request.url.path == f"/v1/sessions/{_TARGET}":
            labels = json.loads(request.content).get("labels", {})
            if patch_mode == "pause_once":
                patch_mode = "ok"
                patch_paused.set()
                await release_patch.wait()
            elif patch_mode == "commit_then_fail":
                patch_mode = "ok"
                for k, v in labels.items():
                    if v is not None:
                        persisted_labels[k] = v
                return httpx.Response(500, json={"error": "committed_before_500"})
            for k, v in labels.items():
                if v is None:
                    persisted_labels.pop(k, None)
                else:
                    persisted_labels[k] = v
            return httpx.Response(200, json={"ok": True})
        if request.method == "POST" and request.url.path == f"/v1/sessions/{_TARGET}/events":
            if gate_post_pause:
                gate_post_pause = False
                post_paused.set()
                await release_post.wait()
                return httpx.Response(500, json={"error": "delayed_post_failure"})
            return httpx.Response(
                202,
                json={"queued": True, "forwarded": True, "delivery_outcome": "queued"},
            )
        return httpx.Response(404)

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://server"
        ) as client:
            # 1. Server queued/launching with no local record keeps steer refused & queues.
            target_status = "queued"
            queued_send = await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "wait pending server"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
            queued_steer = json.loads(
                await _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "steer pending server", "delivery": "steer"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            assert "still starting its turn" in queued_send
            assert queued_steer["reason"] == "turn_starting"

            # 2. Terminal 'killed' without 'busy' affirmatively clears expired launch.
            killed_entry = subagent_work.register_subagent_work(
                parent_session_id=_CALLER,
                child_session_id=_TARGET,
                agent="peer-agent",
                title="task",
            )
            killed_entry.created_at = _time.time() - timeout_s - 5.0
            target_status = "killed"
            killed_res = json.loads(
                await _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "after killed", "delivery": "queue"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            assert killed_res["delivery_outcome"] == "queued"
            subagent_work.unregister_subagent_work(_TARGET)
            persisted_labels.clear()
            target_status = "idle"

            # 3. While PATCH commits/pauses, recovery must not rebuild expired work_id.
            old_entry = subagent_work.register_subagent_work(
                parent_session_id=_CALLER,
                child_session_id=_TARGET,
                agent="peer-agent",
                title="task",
            )
            old_entry.created_at = _time.time() - timeout_s - 5.0
            persisted_labels[subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY] = old_entry.work_id
            patch_mode = "pause_once"
            send_task = _asyncio.create_task(
                _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "replace old", "delivery": "queue"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            await _asyncio.wait_for(patch_paused.wait(), timeout=2.0)
            recovered_wakes: list[Any] = []
            await subagent_work._recover_subagent_results_from_server(
                server_client=client,
                parent_id=_CALLER,
                schedule_wake=recovered_wakes.append,
            )
            assert recovered_wakes == []
            assert inbox.empty()
            release_patch.set()
            assert json.loads(await send_task)["delivery_outcome"] == "queued"
            subagent_work.unregister_subagent_work(_TARGET)
            persisted_labels.clear()

            # 4. Ambiguous PATCH failure that committed new work_id retires THAT committed work_id.
            amb_entry = subagent_work.register_subagent_work(
                parent_session_id=_CALLER,
                child_session_id=_TARGET,
                agent="peer-agent",
                title="task",
            )
            amb_entry.created_at = _time.time() - timeout_s - 5.0
            amb_old_id = amb_entry.work_id
            persisted_labels[subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY] = amb_old_id
            patch_mode = "commit_then_fail"
            prep_err = await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "ambiguous patch", "delivery": "queue"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
            assert "failed to record sub-agent dispatch" in prep_err
            committed_id = persisted_labels.get(subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY)
            assert committed_id is not None and committed_id != amb_old_id
            assert persisted_labels.get(subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY) == (
                committed_id
            )
            subagent_work.unregister_subagent_work(_TARGET)
            persisted_labels.clear()

            # 5. Outstanding POST protects entry from expiry; old failed teardown never tears down
            # a newer replacement entry.
            gate_post_pause = True
            slow_task = _asyncio.create_task(
                _execute_subagent_tool(
                    {"session_id": _TARGET, "args": "slow post", "delivery": "queue"},
                    server_client=client,
                    conversation_id=_CALLER,
                    agent_spec=spec,
                    session_inbox=inbox,
                )
            )
            await _asyncio.wait_for(post_paused.wait(), timeout=2.0)
            live_entry = subagent_work.get_subagent_work(_TARGET)
            assert live_entry is not None
            live_entry.created_at = _time.time() - timeout_s - 10.0
            blocked_retry = await _execute_subagent_tool(
                {"session_id": _TARGET, "args": "retry while post active", "delivery": "queue"},
                server_client=client,
                conversation_id=_CALLER,
                agent_spec=spec,
                session_inbox=inbox,
            )
            assert "still starting its turn" in blocked_retry

            # Even if replaced artificially, teardown for old work_id leaves replacement intact.
            replacement = subagent_work.register_subagent_work(
                parent_session_id=_CALLER,
                child_session_id=_TARGET,
                agent="peer-agent",
                title="task",
            )
            release_post.set()
            slow_err = await slow_task
            assert "failed to send message to child" in slow_err
            cur_after = subagent_work.get_subagent_work(_TARGET)
            assert cur_after is not None and cur_after.work_id == replacement.work_id
            assert persisted_labels.get(subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY) != (
                replacement.work_id
            )
    finally:
        release_patch.set()
        release_post.set()
        subagent_work._children_accepted_turns.pop(_TARGET, None)
        subagent_work.unregister_subagent_work(_TARGET)
        subagent_work._session_inboxes_ref.pop(_CALLER, None)
