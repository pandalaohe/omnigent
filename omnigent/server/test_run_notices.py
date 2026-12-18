"""Deliver finished test-run results as runtime notices under the user's policy."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.test_results import RunResult
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.routes.sessions.routes_peer import resolve_succeeded_by
from omnigent.server.schemas import SessionEventInput
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

TestNoticePolicy = Literal["failures", "all", "off"]
_MAX_ENVIRONMENTS = 32
_MAX_PENDING = 1000
_MAX_DELIVERED = 5000
_EXPIRY_CLAMP_S = 24 * 60 * 60
_CHAIN_MAX_HOPS = 8
_PRE_RELEASE_PHASES = frozenset({"moved", "rekeyed", "opened"})
_POST_TIMEOUT_S = 120

type _Key = tuple[int, str | None, str, str]


class TestNoticesSettings(BaseModel):
    """The user's per-environment test notice policy, stored outside ``settings.*``."""

    __test__ = False
    model_config = ConfigDict(extra="forbid")

    v: Literal[1] = 1
    environments: dict[str, TestNoticePolicy] = Field(default_factory=dict)

    @field_validator("environments")
    @classmethod
    def _bounded_environments(
        cls, value: dict[str, TestNoticePolicy]
    ) -> dict[str, TestNoticePolicy]:
        if len(value) > _MAX_ENVIRONMENTS:
            raise ValueError(f"at most {_MAX_ENVIRONMENTS} environment policies")
        for key in value:
            if not (1 <= len(key) <= 64) or not key.isprintable() or not key.strip():
                raise ValueError("environment ids must be 1-64 printable characters")
        return value


def should_notify(result: RunResult, policy: TestNoticePolicy) -> bool:
    """Whether *policy* asks for a notice for *result*."""
    if policy == "all":
        return True
    if policy == "off":
        return False
    return result.conclusion in ("failed", "incomplete")


def _plain(value: str) -> str:
    return "".join(character if character.isprintable() else " " for character in value).strip()


def notice_text(result: RunResult, *, include_preexisting_info: bool) -> str:
    """Render the one-line runtime notice for a finished run."""
    if result.conclusion == "failed":
        total = f" of {result.total}" if result.total is not None else ""
        phrase = f"failed — {result.failed_count}{total} failed"
        if result.failed_first:
            phrase += f": {', '.join(_plain(name) for name in result.failed_first)}"
    elif result.conclusion == "incomplete":
        phrase = "did not finish"
    elif result.conclusion == "passed":
        phrase = "passed"
    else:
        phrase = "only failures that also fail on base"
    headline = (
        f"[System: test run finished] {_plain(result.label)} on "
        f"{_plain(result.environment_label)}: {phrase}."
    )
    parts = [headline]
    if result.task:
        parts.append(f"Task {_plain(result.task)}.")
    if result.record:
        parts.append(f"Record: {_plain(result.record)}.")
    if (
        include_preexisting_info
        and result.conclusion != "preexisting"
        and result.preexisting_first
    ):
        preexisting = ", ".join(_plain(name) for name in result.preexisting_first)
        parts.append(f"Also failing on base: {preexisting}.")
    parts.append(f"Run {_plain(result.run)}.")
    return " ".join(parts)[:2000]


@dataclass(frozen=True)
class _Pending:
    result: RunResult
    expires_at: float


@dataclass(frozen=True)
class _Resolution:
    state: Literal["ready", "deferred", "terminal", "mismatch"]
    target: Conversation | None = None


class TestRunNotices:
    """Accept host-posted results, apply the per-environment policy and notify sessions."""

    __test__ = False

    def __init__(
        self,
        *,
        conversation_store: ConversationStore,
        owner_for: Callable[[Conversation], str | None],
        owns_parent: Callable[[Conversation], bool],
        true_state: Callable[..., Awaitable[tuple[str, bool | None]]],
        post_event: Callable[..., Awaitable[Any]],
        prefs_store: Any | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = conversation_store
        self._owner_for = owner_for
        self._owns_parent = owns_parent
        self._true_state = true_state
        self._post_event = post_event
        self._prefs_store = prefs_store
        self._clock = clock
        self._pending: dict[_Key, _Pending] = {}
        self._delivered: dict[_Key, float] = {}
        self._tasks: dict[_Key, asyncio.Task[None]] = {}
        self._slots = asyncio.Semaphore(4)

    def _policy(self, caller: str | None, environment_id: str) -> TestNoticePolicy:
        if self._prefs_store is None:
            return "failures"
        owner = caller or RESERVED_USER_LOCAL
        try:
            raw, unreadable = self._prefs_store.read_test_notices(owner)
        except Exception:
            _logger.warning("Could not read test notice policy for %s", owner, exc_info=True)
            return "failures"
        if unreadable or not isinstance(raw, dict):
            return "failures"
        try:
            settings = TestNoticesSettings.model_validate(raw)
        except ValueError:
            return "failures"
        return settings.environments.get(environment_id, "failures")

    def _pre_release_link(self, session_id: str) -> bool:
        current = session_id
        seen: set[str] = set()
        for _ in range(_CHAIN_MAX_HOPS):
            conv = self._store.get_conversation(current)
            link = (conv.labels or {}).get(SUCCEEDED_BY_LABEL_KEY) if conv is not None else None
            if not link or link in seen:
                return False
            seen.add(current)
            receipt = self._store.get_succession(current, link)
            if receipt is not None and receipt.phase in _PRE_RELEASE_PHASES:
                return True
            current = link
        return False

    def _inspect(self, workspace: int, session_id: str, caller: str | None) -> _Resolution:
        with workspace_scope(workspace):
            addressed = self._store.get_conversation(session_id)
            if addressed is None:
                return _Resolution("terminal")
            if self._pre_release_link(session_id):
                return _Resolution("deferred")
            target_id = resolve_succeeded_by(self._store, session_id)
            target = self._store.get_conversation(target_id)
            if target is None or target.archived or is_session_closed(target.labels, target.title):
                return _Resolution("terminal")
            if self._owner_for(addressed) != caller or self._owner_for(target) != caller:
                return _Resolution("mismatch")
            return _Resolution("ready", target)

    def _make_pending(self, key: _Key, result: RunResult, expires_at: float) -> bool:
        if key in self._pending:
            return True
        if key in self._delivered:
            return False
        if len(self._pending) >= _MAX_PENDING:
            _logger.warning(
                "Dropping test result %s: pending queue is full",
                result.run,
                extra={"environment_id": result.environment_id},
            )
            return False
        self._pending[key] = _Pending(result, expires_at)
        return True

    async def receive(
        self,
        *,
        workspace_id: int,
        caller: str | None,
        results: list[RunResult],
        received_at: float,
    ) -> list[str]:
        """Queue or consume each posted result; return the run ids the host may delete."""
        consumed: list[str] = []
        for result in results:
            key: _Key = (workspace_id, caller, result.environment_id, result.run)
            if key in self._delivered:
                consumed.append(result.run)
                continue
            if key in self._pending:
                continue
            expires_at = min(result.expires_at.timestamp(), received_at + _EXPIRY_CLAMP_S)
            if expires_at <= received_at:
                consumed.append(result.run)
                continue
            if result.session is None:
                consumed.append(result.run)
                continue
            policy = await asyncio.to_thread(self._policy, caller, result.environment_id)
            if not should_notify(result, policy):
                consumed.append(result.run)
                continue
            resolution = await asyncio.to_thread(
                self._inspect, workspace_id, result.session, caller
            )
            if resolution.state == "deferred":
                if not self._make_pending(key, result, expires_at):
                    consumed.append(result.run)
                continue
            if resolution.state == "mismatch":
                _logger.warning(
                    "Dropping test result %s for %s: caller does not own its session",
                    result.run,
                    result.environment_id,
                    extra={"session_id": result.session},
                )
                consumed.append(result.run)
                continue
            if resolution.state == "terminal":
                consumed.append(result.run)
                continue
            if not self._make_pending(key, result, expires_at):
                consumed.append(result.run)
        return consumed

    def _settle_delivered(self, key: _Key, item: _Pending) -> None:
        if self._pending.get(key) is item:
            self._pending.pop(key, None)
        if key in self._delivered:
            return
        self._delivered[key] = item.expires_at
        if len(self._delivered) <= _MAX_DELIVERED:
            return
        now = self._clock()
        for expired in [k for k, expires in self._delivered.items() if expires <= now]:
            self._delivered.pop(expired, None)
        while len(self._delivered) > _MAX_DELIVERED:
            self._delivered.pop(next(iter(self._delivered)))

    async def tick(self, app: Any) -> None:
        """Prune expired state and start delivery for each pending notice."""
        now = self._clock()
        for key, item in list(self._pending.items()):
            if item.expires_at <= now:
                self._pending.pop(key, None)
        for key, expires_at in list(self._delivered.items()):
            if expires_at <= now:
                self._delivered.pop(key, None)
        for key, item in list(self._pending.items()):
            if key in self._tasks:
                continue
            self._tasks[key] = asyncio.create_task(
                self._run_delivery(app, key, item), name="test-run-notice"
            )

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _run_delivery(self, app: Any, key: _Key, item: _Pending) -> None:
        workspace, _caller, environment_id, run = key
        try:
            async with self._slots:
                with workspace_scope(workspace):
                    await self._deliver(app, key, item)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.warning(
                "Test-run notice delivery failed for %s %s",
                environment_id,
                run,
                exc_info=True,
            )
        finally:
            self._tasks.pop(key, None)

    async def _deliver(self, app: Any, key: _Key, item: _Pending) -> None:
        workspace, caller, environment_id, run = key
        if self._pending.get(key) is not item:
            return
        if self._clock() >= item.expires_at:
            self._pending.pop(key, None)
            return
        session_id = item.result.session
        if session_id is None:
            self._settle_delivered(key, item)
            return
        resolution = await asyncio.to_thread(self._inspect, workspace, session_id, caller)
        if self._pending.get(key) is not item:
            return
        if resolution.state == "deferred":
            return
        if resolution.state == "mismatch":
            _logger.warning(
                "Dropping test result %s for %s: caller does not own its session",
                run,
                environment_id,
                extra={"session_id": session_id},
            )
            self._settle_delivered(key, item)
            return
        if resolution.state == "terminal" or resolution.target is None:
            self._settle_delivered(key, item)
            return
        target = resolution.target
        if not self._owns_parent(target):
            return
        state, _online = await self._true_state(target, receiver=True)
        if state not in {"idle", "steerable"}:
            return
        text = notice_text(item.result, include_preexisting_info=True)
        try:
            result = await asyncio.wait_for(
                self._post_event(
                    PeerSweeper._synthetic_request(target.id, app, runtime_notice=True),
                    target.id,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": text}],
                        },
                    ),
                    acting_user_id=caller,
                ),
                timeout=_POST_TIMEOUT_S,
            )
        except TimeoutError:
            _logger.warning(
                "Test-run notice delivery to %s timed out; treating it as delivered",
                target.id,
                extra={"session_id": target.id},
            )
            self._settle_delivered(key, item)
            return
        except OmnigentError as exc:
            if exc.code == ErrorCode.QUOTA_STOPPED or exc.code == ErrorCode.RUNNER_UNAVAILABLE:
                return
            _logger.warning(
                "Test-run notice delivery failed for %s",
                target.id,
                exc_info=True,
                extra={"session_id": target.id},
            )
            return
        except Exception:
            _logger.warning(
                "Test-run notice delivery failed for %s",
                target.id,
                exc_info=True,
                extra={"session_id": target.id},
            )
            return
        if isinstance(result, dict):
            if result.get("denied") is True:
                self._settle_delivered(key, item)
                return
            if result.get("forwarded") is False:
                return
            if result.get("queued") is False and "forwarded" not in result:
                return
        self._settle_delivered(key, item)
