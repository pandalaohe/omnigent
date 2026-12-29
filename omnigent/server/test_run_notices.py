"""Deliver finished test-run results as runtime notices under the user's policy."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from omnigent.child_checkin import CHECKIN_LABEL_PREFIX
from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.test_results import RunResult
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.owner_wake import (
    TRN_DISPOSITION_PREFIX,
    TRN_PENDING_INDEX_KEY,
    TRN_VERIFY_MAX_PER_SESSION,
    TRN_VERIFY_PREFIX,
    WAIT_OWNER_WAKE_KEY,
    WAIT_SEND_KEY,
    WAIT_TURN_VERIFY_TIMEOUT_S,
    TestRunVerifyReceipt,
    WaitOwnerWakeReceipt,
    decode_owner_wake_receipt,
    decode_trn_verify_receipt,
    decode_wait_reviewing_marker,
    encode_owner_wake_receipt,
    encode_trn_verify_receipt,
    expected_owner_wake_sid,
    expected_trn_sid,
    sync_trn_pending_index,
    trn_notice_stable_id,
    trn_verify_key,
    wait_binding_intact,
    wait_matches_test_run,
)
from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.routes.sessions.routes_peer import resolve_succeeded_by
from omnigent.server.schemas import SessionEventInput
from omnigent.server.session_live_state import RUNNING_SINCE_LABEL_KEY
from omnigent.server.user_preferences_store import read_child_idle_settings
from omnigent.session_wait import decode_wait_meta, decode_wait_spec, decode_wait_state
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY, LabelGroupChange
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
_MAX_DEFERRED_FALLBACK_PARENTS = 512
_MAX_DEFERRED_TARGETS_PER_PARENT = 64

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


@dataclass
class _Pending:
    result: RunResult
    expires_at: float
    binding: tuple[str, int] | None = None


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
        parent_fallback: Callable[[Conversation, str], Awaitable[Any]] | None = None,
        on_matching_wait: Callable[[str, str], None] | None = None,
    ) -> None:
        self._store = conversation_store
        self._owner_for = owner_for
        self._owns_parent = owns_parent
        self._true_state = true_state
        self._post_event = post_event
        self._prefs_store = prefs_store
        self._clock = clock
        self._parent_fallback = parent_fallback
        self._on_matching_wait = on_matching_wait
        self._pending: dict[_Key, _Pending] = {}
        self._delivered: dict[_Key, float] = {}
        self._tasks: dict[_Key, asyncio.Task[None]] = {}
        self._awaiting_verify: dict[_Key, tuple[int, str, RunResult, str]] = {}
        self._startup_recovered = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._shutting_down = False
        self._deferred_fallback_parents: dict[str, set[tuple[int, str]]] = {}
        self._reconciling_targets: set[tuple[int, str]] = set()
        self._recheck_targets: set[tuple[int, str]] = set()
        self._retry_tasks: dict[tuple[int, str], asyncio.Task[None]] = {}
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

    def _effective_host_id(self, target: Conversation) -> str | None:
        from omnigent.server.attention.dispatcher import effective_host_id

        return effective_host_id(self._store, target)

    def _maybe_nudge_matching_wait(
        self, workspace_id: int, caller: str | None, result: RunResult
    ) -> tuple[str, str] | None:
        if result.session is None:
            return None
        with workspace_scope(workspace_id):
            resolution = self._inspect(workspace_id, result.session, caller)
            if resolution.state != "ready" or resolution.target is None:
                return None
            target = resolution.target
            if not self._owns_parent(target):
                return None
            owner = caller or RESERVED_USER_LOCAL
            if not read_child_idle_settings(self._prefs_store, owner).wait_owner_resume_enabled:
                return None
            spec = decode_wait_spec(target.labels)
            if spec is None or spec.kind == "manual":
                return None
            existing_wake = decode_owner_wake_receipt(target.labels)
            if existing_wake is not None and existing_wake.id == spec.id:
                return None
            state = decode_wait_state(target.labels)
            state_for_spec = state if state is not None and state.id == spec.id else None
            if state_for_spec is not None and state_for_spec.status in (
                "ended",
                "failed",
                "overdue",
            ):
                return None
            eff_host_id = self._effective_host_id(target)
            if not wait_binding_intact(
                target, spec, eff_host_id=eff_host_id, state=state_for_spec
            ):
                return None
            meta = decode_wait_meta(target.labels)
            if not wait_matches_test_run(spec, meta, result):
                return None
            return target.id, spec.id

    async def receive(
        self,
        *,
        workspace_id: int,
        caller: str | None,
        results: list[RunResult],
        received_at: float,
    ) -> list[str]:
        """Queue or consume each posted result; return the run ids the host may delete."""
        self._loop = asyncio.get_running_loop()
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
                _logger.warning(
                    "Dropping test result %s for %s: missing session id",
                    result.run,
                    result.environment_id,
                )
                consumed.append(result.run)
                continue
            policy = await asyncio.to_thread(self._policy, caller, result.environment_id)
            if not should_notify(result, policy):
                if self._on_matching_wait is not None:
                    match = await asyncio.to_thread(
                        self._maybe_nudge_matching_wait, workspace_id, caller, result
                    )
                    if match is not None:
                        self._on_matching_wait(match[0], match[1])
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

    def _track_deferred_fallback(self, parent_id: str, target_key: tuple[int, str]) -> None:
        targets = self._deferred_fallback_parents.get(parent_id)
        if targets is None:
            if len(self._deferred_fallback_parents) >= _MAX_DEFERRED_FALLBACK_PARENTS:
                self._deferred_fallback_parents.pop(next(iter(self._deferred_fallback_parents)))
            targets = set()
            self._deferred_fallback_parents[parent_id] = targets
        if target_key not in targets and len(targets) >= _MAX_DEFERRED_TARGETS_PER_PARENT:
            targets.pop()
        targets.add(target_key)

    def _untrack_deferred_fallback(
        self, parent_id: str | None, target_key: tuple[int, str]
    ) -> None:
        if parent_id is not None:
            targets = self._deferred_fallback_parents.get(parent_id)
            if targets is not None:
                targets.discard(target_key)
                if not targets:
                    self._deferred_fallback_parents.pop(parent_id, None)
            return
        for pid, targets in list(self._deferred_fallback_parents.items()):
            targets.discard(target_key)
            if not targets:
                self._deferred_fallback_parents.pop(pid, None)

    def schedule_idle_retry(self, parent_id: str) -> None:
        """Retry only targets whose fallback was deferred on ``parent_id``."""
        if self._shutting_down:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not loop:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._schedule_idle_retry_on_loop, parent_id)
                return
            self._schedule_idle_retry_on_loop(parent_id)
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._loop = running
        self._schedule_idle_retry_on_loop(parent_id)

    def _schedule_idle_retry_on_loop(self, parent_id: str) -> None:
        if self._shutting_down:
            return
        targets = self._deferred_fallback_parents.pop(parent_id, None)
        if not targets:
            return
        for target_key in targets:
            if target_key in self._reconciling_targets or target_key in self._retry_tasks:
                self._recheck_targets.add(target_key)
                continue
            ws_id, target_id = target_key
            self._retry_tasks[target_key] = asyncio.create_task(
                self._run_idle_retry(ws_id, target_id, parent_id=parent_id),
                name="test-run-notice-idle-retry",
            )

    async def _run_idle_retry(
        self, workspace: int, target_id: str, *, parent_id: str | None = None
    ) -> None:
        target_key = (workspace, target_id)
        try:
            await self._reconcile_durable_trn_target(workspace, target_id, int(self._clock()))
        except asyncio.CancelledError:
            raise
        except Exception:
            if parent_id is not None and not self._shutting_down:
                self._track_deferred_fallback(parent_id, target_key)
            _logger.warning(
                "Test-run idle retry failed for %s",
                target_id,
                exc_info=True,
                extra={"session_id": target_id},
            )
        finally:
            self._retry_tasks.pop(target_key, None)

    async def _reconcile_durable_trn_target(
        self,
        workspace: int,
        target_id: str,
        now: int,
        *,
        marker_key: str | None = None,
        result: RunResult | None = None,
        mem_key: _Key | None = None,
    ) -> None:
        self._loop = asyncio.get_running_loop()
        target_key = (workspace, target_id)
        if target_key in self._reconciling_targets:
            self._recheck_targets.add(target_key)
            return
        self._reconciling_targets.add(target_key)
        try:
            first = True
            while True:
                if first:
                    first = False
                    await self._reconcile_durable_trn_target_once(
                        workspace,
                        target_id,
                        now,
                        marker_key=marker_key,
                        result=result,
                        mem_key=mem_key,
                    )
                else:
                    await self._reconcile_durable_trn_target_once(
                        workspace,
                        target_id,
                        int(self._clock()),
                    )
                if target_key not in self._recheck_targets or self._shutting_down:
                    break
                self._recheck_targets.discard(target_key)
        finally:
            self._recheck_targets.discard(target_key)
            self._reconciling_targets.discard(target_key)

    async def _reconcile_durable_trn_target_once(
        self,
        workspace: int,
        target_id: str,
        now: int,
        *,
        marker_key: str | None = None,
        result: RunResult | None = None,
        mem_key: _Key | None = None,
    ) -> None:
        import json

        from omnigent.child_checkin import CHECKIN_LABEL_PREFIX

        with workspace_scope(workspace):
            target = await asyncio.to_thread(self._store.get_conversation, target_id)
            if target is None:
                self._untrack_deferred_fallback(None, (workspace, target_id))
                if mem_key is not None:
                    self._awaiting_verify.pop(mem_key, None)
                return
            keys = (
                [marker_key]
                if marker_key is not None
                else sorted(k for k in target.labels if k.startswith(TRN_VERIFY_PREFIX))
            )
            expired_items: list[tuple[str, TestRunVerifyReceipt]] = []
            for mk in keys:
                raw = target.labels.get(mk)
                receipt = decode_trn_verify_receipt(raw) if raw else None
                if receipt is None or receipt.st != "awaiting_turn_verify":
                    if mem_key is not None and mk == marker_key:
                        self._awaiting_verify.pop(mem_key, None)
                    continue
                if now >= receipt.at + WAIT_TURN_VERIFY_TIMEOUT_S:
                    expired_items.append((mk, receipt))
            if not expired_items:
                self._untrack_deferred_fallback(
                    target.parent_conversation_id, (workspace, target.id)
                )

                # Prune any stale terminal unverified markers via sync_trn_pending_index.
                def _prune_only(current: dict[str, str]) -> LabelGroupChange:
                    upserts: dict[str, str] = {}
                    deletes: set[str] = set()
                    sync_trn_pending_index(current, upserts, deletes, now=now)
                    return LabelGroupChange(upserts, deletes)

                if any(k.startswith(TRN_VERIFY_PREFIX) for k in target.labels) or (
                    TRN_PENDING_INDEX_KEY in target.labels
                ):
                    await asyncio.to_thread(
                        self._store.mutate_label_group,
                        target.id,
                        CHECKIN_LABEL_PREFIX,
                        _prune_only,
                    )
                return

            delivered_items: list[tuple[str, TestRunVerifyReceipt]] = []
            deferred_any = False
            if self._parent_fallback is not None and target.parent_conversation_id:
                # Track before awaiting so an idle edge firing mid-await triggers a recheck.
                self._track_deferred_fallback(
                    target.parent_conversation_id, (workspace, target.id)
                )
                for mk, receipt in expired_items:
                    run_id = result.run if result is not None else receipt.run
                    env_id = result.environment_id if result is not None else receipt.env
                    concl = result.conclusion if result is not None else receipt.con
                    rec_val = result.record if result is not None else (receipt.rec or None)
                    fallback_text = (
                        "[System: test run notice fallback (turn_unverified)]\n"
                        + json.dumps(
                            {
                                "session_id": target.id,
                                "run": run_id,
                                "environment_id": env_id,
                                "conclusion": concl,
                                "record": rec_val,
                                "reason": "turn_unverified",
                            },
                            ensure_ascii=False,
                        )
                    )
                    try:
                        outcome = await self._parent_fallback(target, fallback_text)
                    except Exception:
                        _logger.warning(
                            "Test-run parent fallback failed for %s (%s)",
                            target.id,
                            run_id,
                            exc_info=True,
                        )
                        outcome = "uncertain"
                    if outcome == "deferred":
                        # Parent busy/offline: keep awaiting_turn_verify so idle/tick retries.
                        deferred_any = True
                        continue
                    delivered_items.append((mk, receipt))
                if deferred_any:
                    self._track_deferred_fallback(
                        target.parent_conversation_id, (workspace, target.id)
                    )
                else:
                    self._untrack_deferred_fallback(
                        target.parent_conversation_id, (workspace, target.id)
                    )
            else:
                delivered_items = list(expired_items)

            if not delivered_items:
                return

            delivered_keys = {mk for mk, _ in delivered_items}
            matched_spec = decode_wait_spec(target.labels)
            matched_wake = decode_owner_wake_receipt(target.labels)
            if (
                matched_spec is not None
                and matched_wake is not None
                and matched_wake.id == matched_spec.id
                and matched_wake.src == "test_run"
                and matched_wake.st in ("dispatched", "uncertain")
                and matched_wake.a.startswith("trn:")
                and f"{TRN_VERIFY_PREFIX}{matched_wake.a.removeprefix('trn:')}" in delivered_keys
            ):
                # Transition WAIT_OWNER_WAKE_KEY before flipping the TRN marker out of
                # awaiting_turn_verify so child_idle never observes an unguarded gap.
                fb_wake = WaitOwnerWakeReceipt(
                    id=matched_wake.id,
                    a=matched_wake.a,
                    st="fallback",
                    at=now,
                    cl=now,
                    rs=matched_wake.rs,
                    sp=matched_wake.sp,
                    src="test_run",
                    why="turn_unverified",
                    sid=matched_wake.sid,
                )
                await asyncio.to_thread(
                    self._store.mutate_wait_owner_wake_fenced,
                    target.id,
                    expected_spec_id=matched_spec.id,
                    expected_cancel_gen=matched_spec.cancel_gen,
                    expected_archive_rev=matched_spec.archive_rev,
                    expected_settled_pos=None,
                    expected_owner_wake_raw=target.labels.get(WAIT_OWNER_WAKE_KEY),
                    new_owner_wake_raw=encode_owner_wake_receipt(fb_wake),
                    allow_terminal_fallback=True,
                )

            def _mark_unverified(current: dict[str, str]) -> LabelGroupChange:
                upserts: dict[str, str] = {}
                deletes: set[str] = set()
                for mk, receipt in delivered_items:
                    raw_cur = current.get(mk)
                    cur = decode_trn_verify_receipt(raw_cur) if raw_cur else None
                    if cur is None or cur.st != "awaiting_turn_verify":
                        continue
                    updated = TestRunVerifyReceipt(
                        run=receipt.run,
                        env=receipt.env,
                        st="unverified",
                        at=now,
                        rs=receipt.rs,
                        sp=receipt.sp,
                        rec=receipt.rec,
                        con=receipt.con,
                        why="turn_unverified",
                        sid=receipt.sid,
                    )
                    upserts[mk] = encode_trn_verify_receipt(updated)
                    disposition_key = TRN_DISPOSITION_PREFIX + expected_trn_sid(cur)
                    if current.get(disposition_key, "").startswith("?"):
                        upserts[disposition_key] = current[disposition_key][1:]
                sync_trn_pending_index(current, upserts, deletes, now=now)
                return LabelGroupChange(upserts, deletes)

            await asyncio.to_thread(
                self._store.mutate_label_group,
                target.id,
                CHECKIN_LABEL_PREFIX,
                _mark_unverified,
            )
            for mk_key, (mw, mtid, _mres, mmk) in list(self._awaiting_verify.items()):
                if mw == workspace and mtid == target.id and mmk in delivered_keys:
                    self._awaiting_verify.pop(mk_key, None)
            if mem_key is not None and (
                marker_key is None or any(mk == marker_key for mk, _ in delivered_items)
            ):
                self._awaiting_verify.pop(mem_key, None)

    async def _reconcile_verifications(self) -> None:
        from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id

        now = int(self._clock())
        tracked_targets: set[tuple[int, str]] = set()
        for key, (workspace, target_id, result, marker_key) in list(self._awaiting_verify.items()):
            tracked_targets.add((workspace, target_id))
            await self._reconcile_durable_trn_target(
                workspace, target_id, now, marker_key=marker_key, result=result, mem_key=key
            )
        raw_workspace_ids = (
            await asyncio.to_thread(self._store.list_active_workspace_ids)
            if hasattr(self._store, "list_active_workspace_ids")
            else [current_workspace_id()]
        )
        workspace_ids = [
            ws_id if type(ws_id) is int else DEFAULT_WORKSPACE_ID for ws_id in raw_workspace_ids
        ] or [current_workspace_id()]
        for ws_id in workspace_ids:
            with workspace_scope(ws_id):
                pending_map = await asyncio.to_thread(
                    self._store.list_label_values, TRN_PENDING_INDEX_KEY
                )
            for target_id, raw_earliest in pending_map.items():
                if (ws_id, target_id) in tracked_targets:
                    continue
                try:
                    earliest = int(raw_earliest)
                except ValueError:
                    earliest = 0
                if not self._startup_recovered or now >= earliest + WAIT_TURN_VERIFY_TIMEOUT_S:
                    await self._reconcile_durable_trn_target(ws_id, target_id, now)
        self._startup_recovered = True

    async def tick(self, app: Any) -> None:
        """Prune expired state, verify in-flight turns, and start pending deliveries."""
        self._loop = asyncio.get_running_loop()
        now = self._clock()
        for key, item in list(self._pending.items()):
            if item.expires_at <= now:
                self._pending.pop(key, None)
        for key, expires_at in list(self._delivered.items()):
            if expires_at <= now:
                self._delivered.pop(key, None)
        await self._reconcile_verifications()
        for key, item in list(self._pending.items()):
            if key in self._tasks:
                continue
            self._tasks[key] = asyncio.create_task(
                self._run_delivery(app, key, item), name="test-run-notice"
            )

    async def shutdown(self) -> None:
        self._shutting_down = True
        tasks = list(self._tasks.values()) + list(self._retry_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._retry_tasks.clear()
        self._deferred_fallback_parents.clear()
        self._reconciling_targets.clear()
        self._recheck_targets.clear()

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
        if item.binding is None or item.binding[0] != target.id:
            item.binding = (target.id, target.cancel_generation)
        if not self._owns_parent(target):
            return
        state, online = await self._true_state(target, receiver=True)
        if online is False or state not in {"idle", "steerable"}:
            return

        # Use the same per-session lock as commit_succession_move. A notice
        # must never follow a redirect without rechecking the new receiver.
        from omnigent.server.session_succession import scheduled_send_lock

        async with scheduled_send_lock(target.id):
            current = await asyncio.to_thread(self._inspect, workspace, session_id, caller)
            fresh = current.target
            if (
                fresh is None
                or fresh.id != target.id
                or fresh.runner_id != target.runner_id
                or SUCCEEDED_BY_LABEL_KEY in fresh.labels
                or not self._owns_parent(fresh)
                or self._pending.get(key) is not item
                or self._clock() >= item.expires_at
            ):
                return
            if fresh.cancel_fenced_generation is not None or (
                fresh.cancel_generation != item.binding[1]
            ):
                self._settle_delivered(key, item)
                return
            await self._dispatch_ready(app, key, item, fresh, state)

    async def _dispatch_ready(
        self, app: Any, key: _Key, item: _Pending, target: Conversation, state: str
    ) -> None:
        workspace, caller, environment_id, run = key
        stable_id = trn_notice_stable_id(run, environment_id)
        marker_key = trn_verify_key(run, environment_id)
        seen_key = TRN_DISPOSITION_PREFIX + stable_id
        disposition = target.labels.get(seen_key)
        expiry = str(int(item.expires_at))
        prior = decode_trn_verify_receipt(target.labels.get(marker_key, ""))
        reviewing = decode_wait_reviewing_marker(target.labels)
        if (disposition and not disposition.startswith("?")) or (
            reviewing is not None and reviewing.cid == target.id and reviewing.sid == stable_id
        ):
            self._settle_delivered(key, item)
            return
        if prior is not None and expected_trn_sid(prior) == stable_id:
            # An in-flight attempt can still be rejected and release its marker.
            if prior.st != "awaiting_turn_verify":
                self._settle_delivered(key, item)
            return
        # Only a pre-send reservation carries an origin. A plain "?expiry"
        # belongs to a posted notice pending successor verification.
        wait_sid, _, reserved_at = (disposition or "").partition(":")[2].partition(":")
        recovering = disposition is not None and not wait_sid
        # Coordinate with any declared wait on this target to avoid duplicate owner turns.
        matched_spec = decode_wait_spec(target.labels)
        matched_meta = decode_wait_meta(target.labels)
        matched_state = decode_wait_state(target.labels)
        existing_wake = decode_owner_wake_receipt(target.labels)
        eff_host_id: str | None = None
        matched_state_for_spec = (
            matched_state
            if matched_spec is not None
            and matched_state is not None
            and matched_state.id == matched_spec.id
            else None
        )
        matched_valid = False
        if not recovering and matched_spec is not None and matched_spec.session_id == target.id:
            eff_host_id = await asyncio.to_thread(self._effective_host_id, target)
            matched_valid = wait_binding_intact(
                target,
                matched_spec,
                eff_host_id=eff_host_id,
                state=matched_state_for_spec,
            ) and wait_matches_test_run(matched_spec, matched_meta, item.result)
        now_i = int(self._clock())

        def _expired_dispositions(current: dict[str, str]) -> set[str]:
            return {
                k
                for k, v in current.items()
                if k.startswith(TRN_DISPOSITION_PREFIX)
                and k != seen_key
                and (deadline := v.removeprefix("?").partition(":")[0]).isdecimal()
                and int(deadline) <= now_i
            }

        async def _settle_wait_result(wait_id: str, expected_sid: str) -> None:
            # Confirmation removes the executable wait. Remember the matching run
            # separately so a lost host ACK cannot wake the owner again on restart.
            settled = False

            def _consume(current: dict[str, str]) -> LabelGroupChange:
                nonlocal settled
                settled = False
                if marker_key in current or current.get(seen_key) != disposition:
                    return LabelGroupChange({}, set())
                wake = decode_owner_wake_receipt(current)
                review = decode_wait_reviewing_marker(current)
                if (
                    review is not None
                    and review.src == "wait"
                    and review.sid == expected_sid
                    # A move transfers both labels, but keeps the original review's cid.
                    and (review.cid == target.id or review.sid == wait_sid)
                ):
                    settled = True
                elif wake is not None and wake.id == wait_id and wake.src == "wait":
                    # A pre-send claim can expire without posting anything.
                    if wake.st in ("claimed", "uncertain"):
                        sid = expected_owner_wake_sid(wake)
                        provisional = f"?{expiry}:{sid}"
                        if wake.st == "claimed" and current.get(WAIT_SEND_KEY) != sid:
                            provisional += f":{target.id}"
                        if provisional == disposition:
                            return LabelGroupChange({}, set())
                        return LabelGroupChange(
                            {seen_key: provisional}, _expired_dispositions(current)
                        )
                    settled = wake.st in ("dispatched", "verified")
                if not settled:
                    return LabelGroupChange({}, set())
                return LabelGroupChange({seen_key: expiry}, _expired_dispositions(current))

            await asyncio.to_thread(
                self._store.mutate_label_group, target.id, CHECKIN_LABEL_PREFIX, _consume
            )
            if settled:
                self._settle_delivered(key, item)

        if wait_sid and reviewing is not None and reviewing.sid == wait_sid:
            await _settle_wait_result(reviewing.id, wait_sid)
            return
        if wait_sid:
            # The sender consumes the origin under the same row lock as a move.
            # An absent wait alone says nothing about whether it was sent.
            if not reserved_at:
                return
            if not matched_valid and (
                reserved_at == target.id
                or await asyncio.to_thread(resolve_succeeded_by, self._store, reserved_at)
                != target.id
            ):
                return
        if (
            matched_valid
            and matched_spec is not None
            and existing_wake is not None
            and existing_wake.id == matched_spec.id
            and existing_wake.st in ("claimed", "dispatched", "uncertain", "verified")
        ):
            if existing_wake.src == "wait":
                if existing_wake.st in (
                    "claimed",
                    "uncertain",
                ) and wait_sid == expected_owner_wake_sid(existing_wake):
                    return
                await _settle_wait_result(matched_spec.id, expected_owner_wake_sid(existing_wake))
            return
        if (
            state == "steerable"
            and existing_wake is not None
            and existing_wake.st in ("claimed", "dispatched", "uncertain")
        ):
            # Do not double-steer into an active unverified owner-wake continuation turn.
            return
        pre_rs = target.labels.get(RUNNING_SINCE_LABEL_KEY)
        pre_pos = target.next_position or 0
        claimed_wait_raw: str | None = None
        if (
            matched_valid
            and matched_spec is not None
            and (existing_wake is None or existing_wake.id != matched_spec.id)
        ):
            claim_receipt = WaitOwnerWakeReceipt(
                id=matched_spec.id,
                a=f"trn:{marker_key.removeprefix(TRN_VERIFY_PREFIX)}",
                st="claimed",
                at=now_i,
                cl=now_i + 60,
                rs=pre_rs,
                sp=pre_pos,
                src="test_run",
                sid=stable_id,
            )
            claimed_wait_raw = encode_owner_wake_receipt(claim_receipt)
            claim_res = await asyncio.to_thread(
                self._store.mutate_wait_owner_wake_fenced,
                target.id,
                expected_spec_id=matched_spec.id,
                expected_cancel_gen=matched_spec.cancel_gen,
                expected_archive_rev=matched_spec.archive_rev,
                expected_host_id=matched_spec.host_id,
                check_host_id=True,
                resolved_host_id=eff_host_id,
                expected_settled_pos=(
                    matched_state_for_spec.settled_pos
                    if matched_state_for_spec is not None
                    else None
                ),
                expected_owner_wake_raw=target.labels.get(WAIT_OWNER_WAKE_KEY),
                new_owner_wake_raw=claimed_wait_raw,
            )
            if claim_res == "conflict":
                await _settle_wait_result(matched_spec.id, wait_sid)
                return
            if claim_res != "ok":
                claimed_wait_raw = None

        async def _write_awaiting_verify(why: str) -> bool:
            receipt = TestRunVerifyReceipt(
                run=run,
                env=environment_id,
                st="awaiting_turn_verify",
                at=int(self._clock()),
                rs=pre_rs,
                sp=pre_pos,
                rec=item.result.record or "",
                con=item.result.conclusion,
                why=why,
                sid=stable_id,
            )
            encoded = encode_trn_verify_receipt(receipt)
            marker_written = False

            def _write_marker(current: dict[str, str]) -> LabelGroupChange:
                nonlocal marker_written
                marker_written = False
                # A host can repost while the previous delivery is still
                # awaiting confirmation, including after a server restart.
                if marker_key in current or current.get(seen_key) != disposition:
                    return LabelGroupChange({}, set())
                active = [
                    k
                    for k, v in current.items()
                    if k.startswith(TRN_VERIFY_PREFIX)
                    and k != marker_key
                    and (dec := decode_trn_verify_receipt(v)) is not None
                    and dec.st == "awaiting_turn_verify"
                ]
                if len(active) >= TRN_VERIFY_MAX_PER_SESSION:
                    return LabelGroupChange({}, set())
                # The successor can recover verification from a host repost,
                # without transferring executable wait state or replaying work.
                upserts = {marker_key: encoded, seen_key: "?" + expiry}
                deletes = _expired_dispositions(current)
                sync_trn_pending_index(current, upserts, deletes, now=int(self._clock()))
                marker_written = True
                return LabelGroupChange(upserts, deletes)

            await asyncio.to_thread(
                self._store.mutate_label_group, target.id, CHECKIN_LABEL_PREFIX, _write_marker
            )
            if not marker_written:
                return False
            self._awaiting_verify[key] = (workspace, target.id, item.result, marker_key)
            return True

        async def _update_wait_after_send(why: str) -> None:
            if claimed_wait_raw is not None and matched_spec is not None:
                wait_next = WaitOwnerWakeReceipt(
                    id=matched_spec.id,
                    a=f"trn:{marker_key.removeprefix(TRN_VERIFY_PREFIX)}",
                    st="uncertain" if why == "timeout" else "dispatched",
                    at=int(self._clock()),
                    cl=int(self._clock()) + WAIT_TURN_VERIFY_TIMEOUT_S,
                    rs=pre_rs,
                    sp=pre_pos,
                    src="test_run",
                    why=why,
                    sid=stable_id,
                )
                await asyncio.to_thread(
                    self._store.mutate_wait_owner_wake_fenced,
                    target.id,
                    expected_spec_id=matched_spec.id,
                    expected_cancel_gen=matched_spec.cancel_gen,
                    expected_archive_rev=matched_spec.archive_rev,
                    expected_host_id=matched_spec.host_id,
                    check_host_id=True,
                    resolved_host_id=eff_host_id,
                    expected_settled_pos=None,
                    expected_owner_wake_raw=claimed_wait_raw,
                    new_owner_wake_raw=encode_owner_wake_receipt(wait_next),
                )

        async def _clear_pre_send_marker(*, terminal: bool = False) -> None:
            self._awaiting_verify.pop(key, None)
            latest = await asyncio.to_thread(self._store.get_conversation, target.id)
            if latest is None or latest.cancel_generation != target.cancel_generation:
                terminal = True
            matched = False

            def _drop_marker(current: dict[str, str]) -> LabelGroupChange:
                nonlocal matched
                if current.get(seen_key) != "?" + expiry:
                    return LabelGroupChange({}, set())
                matched = True
                upserts = {seen_key: expiry} if terminal else {}
                deletes = {marker_key} if terminal else {marker_key, seen_key}
                sync_trn_pending_index(current, upserts, deletes, now=int(self._clock()))
                return LabelGroupChange(upserts, deletes)

            # A remote succession can move the reservation before the events
            # route rejects the old target. Release it on the current owner.
            destination = target.id
            if latest is not None and latest.labels.get(SUCCEEDED_BY_LABEL_KEY):
                destination = await asyncio.to_thread(resolve_succeeded_by, self._store, target.id)
            await asyncio.to_thread(
                self._store.mutate_label_group,
                destination,
                CHECKIN_LABEL_PREFIX,
                _drop_marker,
            )
            if not matched and destination == target.id:
                after = await asyncio.to_thread(self._store.get_conversation, target.id)
                if after is not None and after.labels.get(SUCCEEDED_BY_LABEL_KEY):
                    if after.cancel_generation != target.cancel_generation:
                        terminal = True
                    moved_dest = await asyncio.to_thread(
                        resolve_succeeded_by, self._store, target.id
                    )
                    if moved_dest != destination:
                        await asyncio.to_thread(
                            self._store.mutate_label_group,
                            moved_dest,
                            CHECKIN_LABEL_PREFIX,
                            _drop_marker,
                        )
            await _release_wait_claim()
            if terminal:
                self._settle_delivered(key, item)

        async def _release_wait_claim() -> None:
            if claimed_wait_raw is not None and matched_spec is not None:
                await asyncio.to_thread(
                    self._store.mutate_wait_owner_wake_fenced,
                    target.id,
                    expected_spec_id=matched_spec.id,
                    expected_cancel_gen=matched_spec.cancel_gen,
                    expected_archive_rev=matched_spec.archive_rev,
                    expected_host_id=matched_spec.host_id,
                    check_host_id=True,
                    resolved_host_id=eff_host_id,
                    expected_settled_pos=None,
                    expected_owner_wake_raw=claimed_wait_raw,
                    new_owner_wake_raw=None,
                    allow_terminal_fallback=True,
                )

        # Write before posting so a fast receiver cannot lose its confirmation.
        if not await _write_awaiting_verify(
            "successor_unverified" if recovering else "dispatching"
        ):
            await _release_wait_claim()
            return
        if recovering:
            self._settle_delivered(key, item)
            return

        text = notice_text(item.result, include_preexisting_info=True)
        request = PeerSweeper._synthetic_request(target.id, app, runtime_notice=True)
        request.state.notice_target = (target.id, target.runner_id)
        try:
            result = await asyncio.wait_for(
                self._post_event(
                    request,
                    target.id,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": text}],
                            "stable_id": stable_id,
                            "_cancel_generation": target.cancel_generation,
                        },
                    ),
                    acting_user_id=caller,
                ),
                timeout=_POST_TIMEOUT_S,
            )
        except TimeoutError:
            _logger.warning(
                "Test-run notice delivery to %s timed out; recording unverified without replay",
                target.id,
                extra={"session_id": target.id},
            )
            await _update_wait_after_send("timeout")
            self._settle_delivered(key, item)
            return
        except Exception as exc:
            await _clear_pre_send_marker()
            if isinstance(exc, OmnigentError) and exc.code in (
                ErrorCode.QUOTA_STOPPED,
                ErrorCode.RUNNER_UNAVAILABLE,
            ):
                return
            _logger.warning(
                "Test-run notice delivery failed for %s",
                target.id,
                exc_info=True,
                extra={"session_id": target.id},
            )
            return
        if isinstance(result, dict):
            if result.get("denied") is True or result.get("reason") == "subtree_cancelled":
                await _clear_pre_send_marker(terminal=True)
                return
            if result.get("forwarded") is False or (
                result.get("queued") is False and "forwarded" not in result
            ):
                await _clear_pre_send_marker()
                return
        await _update_wait_after_send("dispatched")
        self._settle_delivered(key, item)
