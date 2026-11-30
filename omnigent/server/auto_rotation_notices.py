"""Context notices and bounded recovery of durable turn-end rotation requests."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import generate_task_id
from omnigent.entities import Conversation, ErrorData, NewConversationItem
from omnigent.runner.routing import RunnerRouter
from omnigent.server.auto_rotation import (
    ATTEMPT_COMPACTIONS_LABEL_KEY,
    ATTEMPT_LABEL_KEY,
    DRAFT_LABEL_KEY,
    FAILED_ATTEMPT_LABEL_KEY,
    FRESH_ROUND_LABEL_KEY,
    INJECTED_ATTEMPT_LABEL_KEY,
    NOTICED_COUNT_LABEL_KEY,
    attempt_failed,
    auto_rotation_for,
    rotation_attempt,
    rotation_injected,
)
from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.routes._sessions.helpers import _publish_external_conversation_item
from omnigent.server.schemas import AutoRotationStatus, SessionEventInput
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.conversation_store import (
    ROTATE_REQUESTED_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    ConversationStore,
    LabelGroupChange,
)
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)


def context_notice(status: AutoRotationStatus) -> str:
    """Render the audited notice from a fresh context reading."""
    approx = " (approximate for this session type)" if status.approximate else ""
    return (
        f"[System: context] This session has compacted its context {status.compactions} times "
        f"and has {status.remaining_pct}% left before its next automatic compaction{approx}. "
        f"Auto-rotation is on for it (after {status.compactions_setting} compactions, at "
        f"{status.remaining_pct_setting}% left). Hand over to yourself now: do not wait for "
        "the current step to finish. Write a handover note that covers the work in progress, "
        "call sys_session_handover with rotate=true and auto=true, then end your turn. "
        "For this rotation, this notice supersedes earlier instructions to hand over "
        "with rotate=false only or never to clear. "
        "If the result says the rotation was deferred, keep working; another notice follows."
    )


#: Posted once to a session that stays busy while its rotation request waits.
ROTATION_PENDING_NOTICE = (
    "[System: rotation pending] A rotation to a new session is pending, but this session has "
    "stayed busy. Update the handover note now with sys_session_handover (rotate=false keeps "
    "the rotation pending), finish the current step, and end your turn. Start no new work "
    "until the rotation happens; it runs once the session is idle."
)


@dataclass
class _Retry:
    revision: str
    attempt: str
    idle_ticks: int = 0
    busy_ticks: int = 0
    attempts: int = 0
    unconfirmed: bool = False
    draft_may_remain: bool = False
    prompted: bool = False


class AutoRotationNotices:
    def __init__(
        self,
        *,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None,
        prefs_store: SqlAlchemyUserPreferencesStore | None,
        runner_router: RunnerRouter | None,
        owner_for: Callable[[Conversation], str | None],
        owns_parent: Callable[[Conversation], bool],
        true_state: Callable[[Conversation], Awaitable[tuple[str, bool | None]]],
        post_event: Callable[..., Awaitable[Any]],
    ) -> None:
        self._store = conversation_store
        self._permissions = permission_store
        self._prefs = prefs_store
        self._router = runner_router
        self._owner_for = owner_for
        self._owns = owns_parent
        self._state = true_state
        self._post = post_event
        self._due: dict[tuple[int, str], int] = {}
        self._retry: dict[tuple[int, str], _Retry] = {}
        self._deliveries: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._task: asyncio.Task[None] | None = None
        self._app: Any = None

    def _status(self, conv: Conversation) -> AutoRotationStatus:
        return auto_rotation_for(conv, self._store, self._permissions, self._prefs)

    def mark_due(self, session_id: str, marker: int) -> None:
        key = (current_workspace_id(), session_id)
        previous = self._due.get(key)
        self._due[key] = marker
        if self._app is not None and previous != marker:
            self._schedule(key)

    def track(self, session_id: str, revision: str) -> None:
        key = (current_workspace_id(), session_id)
        conv = self._store.get_conversation(session_id)
        if conv is None or attempt_failed(conv):
            return
        attempt = rotation_attempt(conv.labels, revision)
        prior = self._retry.get(key)
        if prior is None or prior.attempt != attempt:
            self._retry[key] = _Retry(revision, attempt)

    def _rediscover(self) -> None:
        for session_id in self._store.list_label_values(FRESH_ROUND_LABEL_KEY):
            conv = self._store.get_conversation(session_id)
            if conv is not None:
                status = self._status(conv)
                if status.due:
                    self._due[(current_workspace_id(), session_id)] = status.round_marker
        for session_id, revision in self._store.list_label_values(
            ROTATE_REQUESTED_LABEL_KEY
        ).items():
            conv = self._store.get_conversation(session_id)
            if conv is not None:
                # Older runners stored the draft warning only in the failure item.
                if not conv.labels.get(ATTEMPT_LABEL_KEY):
                    legacy_id = hashlib.sha256(
                        f"rotation-failed:{session_id}:{revision}".encode()
                    ).hexdigest()[:32]
                    failure = self._store.get_item(session_id, legacy_id)
                    if (
                        failure is not None
                        and isinstance(failure.data, ErrorData)
                        and failure.data.code == "session_rotation_failed"
                        and "draft may remain" in failure.data.message
                    ):
                        self._store.set_labels(session_id, {DRAFT_LABEL_KEY: "true"})
                        conv = replace(conv, labels=conv.labels | {DRAFT_LABEL_KEY: "true"})
                status = self._status(conv)
                # The switch only decides retry or report, so off requests are rebuilt too.
                if status.eligible and not conv.labels.get(SUCCEEDED_BY_LABEL_KEY):
                    if not attempt_failed(conv):
                        self.track(session_id, revision)

    async def start(self, app: Any) -> None:
        self._app = app
        try:
            await asyncio.to_thread(self._rediscover)
        except Exception:
            _logger.exception("Could not rediscover pending rotations at startup")
        for key in self._due:
            self._schedule(key)
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="auto-rotation-notices")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.tick()
            except Exception:
                _logger.exception("Auto-rotation tick failed; continuing")

    async def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        tasks = list(self._deliveries.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _schedule(self, key: tuple[int, str]) -> None:
        if key not in self._deliveries:
            self._deliveries[key] = asyncio.create_task(
                self._deliver(key, self._due[key]), name="context-notice"
            )

    def _forget_due(self, key: tuple[int, str], marker: int) -> None:
        if self._due.get(key) == marker:
            self._due.pop(key, None)

    async def _deliver(self, key: tuple[int, str], marker: int) -> None:
        workspace, session_id = key
        try:
            with workspace_scope(workspace):
                conv = await asyncio.to_thread(self._store.get_conversation, session_id)
                if conv is None:
                    self._forget_due(key, marker)
                    return
                status = await asyncio.to_thread(self._status, conv)
                if not status.due or marker != status.round_marker:
                    self._forget_due(key, marker)
                    return
                if not self._owns(conv):
                    return
                state, _ = await self._state(conv)
                if state not in {"idle", "steerable"}:
                    return
                # Once delivered, wait for the agent's turn to finish before reminding it.
                if conv.labels.get(NOTICED_COUNT_LABEL_KEY) == str(marker) and state != "idle":
                    return
                fresh = await asyncio.to_thread(self._store.get_conversation, session_id)
                if fresh is None or fresh.runner_id != conv.runner_id or not self._owns(fresh):
                    return
                status = await asyncio.to_thread(self._status, fresh)
                if not status.due or marker != status.round_marker:
                    self._forget_due(key, marker)
                    return
                owner = await asyncio.to_thread(self._owner_for, fresh)
                result = await self._post(
                    PeerSweeper._synthetic_request(session_id, self._app, runtime_notice=True),
                    session_id,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": context_notice(status)}],
                        },
                    ),
                    acting_user_id=owner,
                )
                if isinstance(result, dict) and result.get("denied") is True:
                    self._forget_due(key, marker)
                    return
                if not isinstance(result, dict) or result.get("forwarded") is not True:
                    return

                def mark(labels: dict[str, str]) -> LabelGroupChange:
                    # A new round arriving during delivery must remain un-noticed.
                    latest = self._store.get_conversation(session_id)
                    if latest is not None:
                        current = self._status(replace(latest, labels=labels))
                        if current.due and current.round_marker == marker:
                            return LabelGroupChange({NOTICED_COUNT_LABEL_KEY: str(marker)}, set())
                    return LabelGroupChange({}, set())

                await asyncio.to_thread(
                    self._store.mutate_label_group, session_id, "omnigent.", mark
                )
                # Forwarding a notice is not a completed rotation. Retain it for the next tick.
        except Exception as exc:
            from omnigent.errors import ErrorCode, OmnigentError

            if isinstance(exc, OmnigentError) and exc.code == ErrorCode.QUOTA_STOPPED:
                self._forget_due(key, marker)
                return
            _logger.exception("Context notice delivery failed for %s", session_id)
        finally:
            self._deliveries.pop(key, None)
            if key in self._due and self._due[key] != marker:
                self._schedule(key)

    async def tick(self) -> None:
        for key in list(self._due):
            self._schedule(key)
        for key, retry in list(self._retry.items()):
            try:
                with workspace_scope(key[0]):
                    await self._retry_one(key, retry)
            except Exception:
                _logger.exception("Rotation recovery failed for %s", key[1])

    async def _prompt_busy(self, session_id: str, retry: _Retry, conv: Conversation) -> None:
        """Ask a session that stays busy, once per attempt, to wind down for its rotation."""
        # Without auto-rotation nothing retries, so the prompt's promise would not hold.
        if not (await asyncio.to_thread(self._status, conv)).enabled:
            return
        owner = await asyncio.to_thread(self._owner_for, conv)
        state, _ = await self._state(conv)
        # Revalidated just before posting: a stale or finished request sends nothing.
        fresh = await asyncio.to_thread(self._pending_snapshot, session_id, retry)
        if (
            state not in {"busy", "steerable"}
            or fresh is None
            or fresh.runner_id != conv.runner_id
            or not self._owns(fresh)
        ):
            return
        retry.prompted = True
        await self._post(
            PeerSweeper._synthetic_request(session_id, self._app, runtime_notice=True),
            session_id,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": ROTATION_PENDING_NOTICE}],
                },
            ),
            acting_user_id=owner,
        )

    def _pending_snapshot(self, session_id: str, retry: _Retry) -> Conversation | None:
        conv = self._store.get_conversation(session_id)
        status = self._status(conv) if conv is not None else None
        if (
            conv is None
            or status is None
            or not status.eligible
            or conv.labels.get(SUCCEEDED_BY_LABEL_KEY)
            or conv.labels.get(ROTATE_REQUESTED_LABEL_KEY) != retry.revision
            or str(conv.archive_revision) != retry.revision
            or attempt_failed(conv)
            or rotation_attempt(conv.labels, conv.archive_revision) != retry.attempt
        ):
            return None
        return conv

    async def _retry_one(self, key: tuple[int, str], retry: _Retry) -> None:
        session_id = key[1]
        conv = await asyncio.to_thread(self._pending_snapshot, session_id, retry)
        if conv is None:
            if self._retry.get(key) is retry:
                self._retry.pop(key, None)
            return
        if not self._owns(conv):
            retry.idle_ticks = 0
            return
        state, _ = await self._state(conv)
        retry.idle_ticks = retry.idle_ticks + 1 if state == "idle" else 0
        retry.busy_ticks = retry.busy_ticks + 1 if state in {"busy", "steerable"} else 0
        if retry.busy_ticks >= 2 and not retry.prompted:
            await self._prompt_busy(session_id, retry, conv)
        if retry.idle_ticks < 2:
            return
        retry.idle_ticks = 0
        fresh = await asyncio.to_thread(self._pending_snapshot, session_id, retry)
        if fresh is None or fresh.runner_id != conv.runner_id or not self._owns(fresh):
            if self._retry.get(key) is retry:
                self._retry.pop(key, None)
            return
        enabled = (await asyncio.to_thread(self._status, fresh)).enabled
        if not enabled:
            # Nothing retries with auto-rotation off: report the request that did not run.
            retry.unconfirmed = rotation_injected(fresh)
            retry.draft_may_remain = bool(fresh.labels.get(DRAFT_LABEL_KEY))
        elif retry.attempts < 2 and not retry.unconfirmed:
            if self._router is None:
                return
            routed = await asyncio.to_thread(self._router.client_for_session_resources, session_id)
            fresh = await asyncio.to_thread(self._pending_snapshot, session_id, retry)
            if fresh is None or fresh.runner_id != conv.runner_id or not self._owns(fresh):
                if self._retry.get(key) is retry:
                    self._retry.pop(key, None)
                return
            retry.attempts += 1
            response = await routed.client.post(
                f"/v1/sessions/{quote(session_id, safe='')}/pending-rotation",
                json={"archive_revision": retry.revision, "attempt": retry.attempt},
                timeout=30,
            )
            response.raise_for_status()
            result = response.json()
            retry.unconfirmed = result.get("status") in {"unconfirmed", "draft_may_remain"}
            retry.draft_may_remain = result.get("status") == "draft_may_remain"
            if not retry.unconfirmed:
                return
        if not enabled or retry.attempts >= 2 or retry.unconfirmed:
            fresh = await asyncio.to_thread(self._pending_snapshot, session_id, retry)
            if fresh is None:
                if self._retry.get(key) is retry:
                    self._retry.pop(key, None)
                return
            attempt = rotation_attempt(fresh.labels, fresh.archive_revision)

            def fail(labels: dict[str, str]) -> LabelGroupChange:
                if (
                    labels.get(ROTATE_REQUESTED_LABEL_KEY) != retry.revision
                    or labels.get(SUCCEEDED_BY_LABEL_KEY)
                    or rotation_attempt(labels, fresh.archive_revision) != attempt
                ):
                    return LabelGroupChange({}, set())
                updates = {FAILED_ATTEMPT_LABEL_KEY: attempt}
                if retry.unconfirmed:
                    updates[INJECTED_ATTEMPT_LABEL_KEY] = attempt
                if ATTEMPT_COMPACTIONS_LABEL_KEY not in labels:
                    updates[ATTEMPT_COMPACTIONS_LABEL_KEY] = str(self._status(fresh).compactions)
                if retry.draft_may_remain:
                    updates[DRAFT_LABEL_KEY] = "true"
                return LabelGroupChange(updates, set())

            await asyncio.to_thread(self._store.mutate_label_group, session_id, "omnigent.", fail)
            latest = await asyncio.to_thread(self._store.get_conversation, session_id)
            if latest is None or latest.labels.get(FAILED_ATTEMPT_LABEL_KEY) != attempt:
                if self._retry.get(key) is retry:
                    self._retry.pop(key, None)
                return
            status = await asyncio.to_thread(self._status, latest)
            if status.due:
                self._due[key] = status.round_marker
            items = await asyncio.to_thread(
                self._store.append,
                session_id,
                [
                    NewConversationItem(
                        type="error",
                        response_id=generate_task_id(),
                        data=ErrorData(
                            source="harness",
                            code="session_rotation_failed",
                            level="warning",
                            message=(
                                "Rotation unconfirmed; draft may remain. Inspect and clear "
                                "the terminal input before pressing Enter."
                                if retry.draft_may_remain
                                else "Rotation unconfirmed. An injection attempt was recorded "
                                "and will not be retried automatically. Inspect the terminal "
                                "before typing /clear."
                                if retry.unconfirmed
                                else "This session could not continue in a new session "
                                "automatically. Type /clear to continue."
                            ),
                        ),
                        stable_id=hashlib.sha256(
                            f"rotation-failed:{session_id}:{attempt}".encode()
                        ).hexdigest()[:32],
                    )
                ],
            )
            for item in items:
                if not item.deduplicated:
                    _publish_external_conversation_item(session_id, item)
            if self._retry.get(key) is retry:
                self._retry.pop(key, None)
            return
