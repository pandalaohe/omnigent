"""Report each session's background-work observations, newest value last.

The runner reports the legacy flag and harness observations as separate events.
One request runs per session at a time and always sends the newest value. Each
report carries when it was decided, strictly increasing, so the server keeps the
newest even if an abandoned request lands late. Transient failures, including a
request with no answer by its deadline, retry with backoff. A server that predates
the event rejects it as an unknown type, and the reporter stops sending until the
runner reconnects, possibly to an upgraded server.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from functools import partial
from urllib.parse import quote

import httpx

from omnigent.runner.identity import token_bound_runner_id, with_runner_binding_token

_logger = logging.getLogger(__name__)

EVENT_TYPE = "external_background_work"
_RETRY_INITIAL_S = 1.0
_RETRY_MAX_S = 30.0
# The runner's client has no read timeout, so an unanswered request would hold
# back every later value for its session.
_REQUEST_TIMEOUT_S = 10.0

Post = Callable[..., Awaitable[httpx.Response]]


class _BackgroundWorkReports[Value]:
    """Send each session's newest observation, one request per session at a time."""

    def __init__(self, post: Post, event_type: str) -> None:
        """
        :param post: The runner's authenticated server client's ``post``.
        """
        self._post = post
        self._event_type = event_type
        # Newest value per session, with when it was decided in epoch nanoseconds.
        self._wanted: dict[str, tuple[Value, int]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._disabled = False
        # Bumped on reconnect: an answer to a request sent before it is stale.
        self._generation = 0
        self._last_reported_at = 0

    def resume(self) -> None:
        """Send again after a reconnect, which may reach an upgraded server."""
        self._generation += 1
        self._disabled = False

    def report(self, session_id: str, value: Value) -> None:
        """Queue a new observation on the runner's event loop."""
        if self._disabled:
            return
        self._last_reported_at = max(time.time_ns(), self._last_reported_at + 1)
        self._wanted[session_id] = (value, self._last_reported_at)
        if session_id not in self._tasks:
            self._tasks[session_id] = asyncio.get_running_loop().create_task(
                self._send_newest(session_id)
            )

    async def _send_newest(self, session_id: str) -> None:
        # The acknowledged value, with the connection generation it was sent on.
        sent: tuple[Value, int] | None = None
        delay = _RETRY_INITIAL_S
        try:
            while not self._disabled:
                wanted = self._wanted.get(session_id)
                if wanted is None:
                    return
                value, reported_at = wanted
                # A reconnect's resync must reach the new connection's server.
                if sent == (value, self._generation):
                    return
                generation = self._generation
                outcome = await self._send(session_id, value, reported_at)
                if outcome == "rejected":
                    if self._retry_rejected_without_optional_fields(session_id, value):
                        sent = None
                        delay = _RETRY_INITIAL_S
                        continue
                    if generation == self._generation and self._wanted.get(session_id) == wanted:
                        return
                    delay = _RETRY_INITIAL_S
                    continue
                if outcome == "acknowledged":
                    sent = (value, generation)
                    delay = _RETRY_INITIAL_S
                    continue
                # A failed request may still have reached the server, so its value is unknown.
                sent = None
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RETRY_MAX_S)
        finally:
            self._tasks.pop(session_id, None)
            self._wanted.pop(session_id, None)

    def _retry_rejected_without_optional_fields(self, session_id: str, value: Value) -> bool:
        del session_id, value
        return False

    def _event_data(self, session_id: str, value: Value, /) -> dict[str, object]:
        raise NotImplementedError

    def _received(self, session_id: str, response: httpx.Response) -> None:
        pass

    async def _send(self, session_id: str, value: Value, reported_at: int) -> str:
        """Send one event; ``"acknowledged"``, ``"retry"`` or ``"rejected"``."""
        generation = self._generation
        try:
            response = await asyncio.wait_for(
                self._post(
                    f"/v1/sessions/{quote(session_id, safe='')}/events",
                    json={
                        "type": self._event_type,
                        "data": {
                            **self._event_data(session_id, value),
                            "reported_at": reported_at,
                        },
                    },
                ),
                timeout=_REQUEST_TIMEOUT_S,
            )
        except (httpx.HTTPError, OSError):  # OSError includes the deadline's TimeoutError.
            return "retry"
        if generation == self._generation:
            self._received(session_id, response)
        if response.is_success:
            return "acknowledged"
        if response.status_code in (408, 429) or response.status_code >= 500:
            return "retry"
        if "Unknown event type" in response.text:
            if generation != self._generation:
                # The server that refused it was replaced by a reconnect; try the new one.
                return "retry"
            # The server predates the flag, so nothing sent to it can succeed.
            _logger.info("The server does not accept %s reports", self._event_type)
            self._disabled = True
        else:
            _logger.warning(
                "The server rejected a background-work report (HTTP %s)",
                response.status_code,
                extra={"session_id": session_id},
            )
        return "rejected"


class BackgroundWorkReporter(_BackgroundWorkReports[bool]):
    """Mirror the external background-work flag for a session."""

    def __init__(self, post: Post) -> None:
        super().__init__(post, EVENT_TYPE)

    def _event_data(self, _session_id: str, value: bool, /) -> dict[str, object]:
        return {"running": value}


class PendingWorkReporter(_BackgroundWorkReports[tuple[int, int]]):
    """Mirror observed harness work and open user PTYs over ``pending_work`` events."""

    def __init__(self, post: Post, binding_token: str) -> None:
        super().__init__(
            partial(post, headers=with_runner_binding_token({}, binding_token)), "pending_work"
        )
        self._runner_id = token_bound_runner_id(binding_token)
        self._observed: dict[str, int] = {}
        self._user_terminals: dict[str, int] = {}
        self._sent_user_terminals: set[str] = set()
        self._last_sent_included_user_terminals: dict[str, bool] = {}
        self._last_rejected_status: dict[str, int] = {}
        self._user_terminals_unsupported = False
        self._handoffs: dict[str, int] = {}

    def _queue_current(self, session_id: str) -> None:
        async_calls = self._observed.get(session_id, 0)
        user_terminals = self._user_terminals.get(session_id, 0)
        self.report(session_id, (async_calls, user_terminals))

    def observe(self, session_id: str, async_calls: int) -> None:
        if self._observed.get(session_id) != async_calls:
            self._observed[session_id] = async_calls
            self._queue_current(session_id)

    def observe_user_terminals(self, session_id: str, user_terminals: int) -> None:
        count = max(0, int(user_terminals))
        if self._user_terminals.get(session_id, 0) == count and (
            count > 0 or session_id not in self._user_terminals
        ):
            return
        if count == 0:
            self._user_terminals.pop(session_id, None)
        else:
            self._user_terminals[session_id] = count
        self._queue_current(session_id)

    def forget(self, session_id: str) -> None:
        had_async = self._observed.pop(session_id, 0) > 0
        had_terms = self._user_terminals.pop(session_id, 0) > 0 or (
            session_id in self._sent_user_terminals
        )
        if had_async or had_terms:
            self.report(session_id, (0, 0))
        self._handoffs.pop(session_id, None)
        self._last_sent_included_user_terminals.pop(session_id, None)
        self._last_rejected_status.pop(session_id, None)

    def resume(self) -> None:
        super().resume()
        self._handoffs.clear()
        self._user_terminals_unsupported = False
        self._sent_user_terminals.clear()
        self._last_sent_included_user_terminals.clear()
        self._last_rejected_status.clear()
        for session_id in sorted({*self._observed, *self._user_terminals}):
            self._queue_current(session_id)

    def _retry_rejected_without_optional_fields(
        self, session_id: str, value: tuple[int, int]
    ) -> bool:
        del value
        if (
            self._last_sent_included_user_terminals.get(session_id)
            and self._last_rejected_status.get(session_id) in (400, 422)
            and not self._user_terminals_unsupported
        ):
            self._user_terminals_unsupported = True
            _logger.info("Server does not accept user_terminals in pending_work; omitting field")
            self._queue_current(session_id)
            return True
        return False

    def _event_data(self, session_id: str, value: tuple[int, int], /) -> dict[str, object]:
        async_calls, user_terminals = value
        data: dict[str, object] = {
            "session_id": session_id,
            "runner_id": self._runner_id,
            "handoffs": self._handoffs.get(session_id, 0),
            "async_calls": async_calls,
            "sub_agents": 0,
            "queued_inputs": 0,
            "next_timer_at": None,
        }
        include_terminals = not self._user_terminals_unsupported and (
            user_terminals > 0 or session_id in self._sent_user_terminals
        )
        self._last_sent_included_user_terminals[session_id] = include_terminals
        if include_terminals:
            data["user_terminals"] = user_terminals
        return data

    def _received(self, session_id: str, response: httpx.Response) -> None:
        handoffs = response.headers.get("X-Omnigent-Session-Handoffs", "")
        if response.is_success:
            self._last_rejected_status.pop(session_id, None)
            if self._last_sent_included_user_terminals.get(session_id):
                if self._user_terminals.get(session_id, 0) > 0:
                    self._sent_user_terminals.add(session_id)
                else:
                    self._sent_user_terminals.discard(session_id)
            return
        self._last_rejected_status[session_id] = response.status_code
        if response.status_code == 503 and handoffs.isascii() and handoffs.isdecimal():
            self._handoffs[session_id] = int(handoffs)
        elif session_id not in self._observed and session_id not in self._user_terminals:
            self._handoffs.pop(session_id, None)
