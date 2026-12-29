"""Subtree cancel admission fencing, operation core, and durable coordinator."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
import time
from collections.abc import Mapping
from typing import Any

import httpx

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities import Conversation, MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import CAP_SUBTREE_CANCEL
from omnigent.runner.native.interrupt import native_cancel_capability
from omnigent.runner.subagent_work import (
    SUBAGENT_DELIVERED_ID_LABEL_KEY,
    undelivered_subagent_dispatch_id,
)
from omnigent.runtime import pending_elicitations, pending_inputs
from omnigent.server.child_checkin import (
    CHECKIN_LABEL_PREFIX,
    FOLLOWUP_PREFIX,
    settle_checkin_followups,
)
from omnigent.server.child_idle import CHILD_IDLE_LABEL, CHILD_RESUME_LABEL, _IdleState
from omnigent.server.child_session_recovery import is_parent_owned_subagent
from omnigent.session_wait import WAIT_LABEL_PREFIX
from omnigent.stores.conversation_store import (
    RUNNER_LIVENESS_TTL_S,
    SUBTREE_CANCEL_CLAIM_STALE_AFTER_S,
    SUBTREE_CANCEL_TERMINAL_STATES,
    ConversationStore,
    LabelGroupChange,
    SubtreeCancelOp,
    SubtreeCancelTarget,
    runner_seen_is_fresh,
)

_logger = logging.getLogger(__name__)

SUBTREE_CANCEL_REASON = "subtree_cancelled"
SUBTREE_CANCEL_IN_PROGRESS_DETAIL = "Subtree cancellation is in progress for this session."

_MAX_TARGET_REJECTIONS = 5
_TARGET_CONCURRENCY = 8
_LEASE_HEARTBEAT_S = 20.0
_MIN_BACKOFF_S = 5
_MAX_BACKOFF_S = 300
_CONTROL_TIMEOUT_S = 15.0
_TRANSIENT_ERROR_LABELS: tuple[str, ...] = (
    "omnigent.last_task_error_code",
    "omnigent.last_task_error_message",
    "omnigent.last_task_error_runner_id",
    "omnigent.last_task_error_at",
    "omnigent.last_task_error_item_id",
)


def parse_wake_generation(raw: object) -> int | None:
    """Accept only a non-negative plain ``int`` wake generation; ignore all other values."""
    return raw if type(raw) is int and raw >= 0 else None


def parse_cancel_generation_stamp(data: Mapping[str, object] | None) -> int | None:
    """Read a server-stamped ``_cancel_generation`` from event data, if valid."""
    if data is None:
        return None
    raw = data.get("_cancel_generation")
    return raw if type(raw) is int and raw >= 0 else None


def strip_client_cancel_keys(data: dict[str, Any]) -> None:
    """Drop client-supplied ``cancel_*``, ``subtree_*``, and ``codex_side_*`` keys."""
    for key in [k for k in data if k.startswith(("cancel_", "subtree_", "codex_side_"))]:
        data.pop(key, None)


class _ClaimLostError(Exception):
    """Raised when a coordinator worker loses ownership of an operation lease."""


def strip_http_cancel_stamp(data: dict[str, Any]) -> None:
    """Remove client-supplied ``_cancel_generation`` at external HTTP/tunnel boundaries."""
    data.pop("_cancel_generation", None)


def conv_cancel_generation(conv: object) -> int:
    """Return *conv*'s non-negative integer cancel generation, defaulting to 0."""
    raw = getattr(conv, "cancel_generation", 0)
    return raw if type(raw) is int and raw >= 0 else 0


def conv_cancel_fenced_generation(conv: object) -> int | None:
    """Return *conv*'s active cancel-fence generation, or ``None`` if unfenced."""
    raw = getattr(conv, "cancel_fenced_generation", None)
    return raw if type(raw) is int and raw >= 0 else None


def subtree_cancel_admission(conv: Conversation) -> int:
    """Refuse new work while *conv* is fenced by subtree cancel; else return generation."""
    if conv_cancel_fenced_generation(conv) is not None:
        raise OmnigentError(
            SUBTREE_CANCEL_IN_PROGRESS_DETAIL,
            code=ErrorCode.CONFLICT,
        )
    return conv_cancel_generation(conv)


def is_runner_subtree_cancelled_response(response: Any) -> bool:
    """Return whether a runner 409 response indicates stale cancel-generation rejection."""
    if getattr(response, "status_code", None) != 409:
        return False
    payload: object = None
    json_fn = getattr(response, "json", None)
    if callable(json_fn):
        try:
            payload = json_fn()
        except ValueError:
            return False
    else:
        raw_body = getattr(response, "body", None)
        if not isinstance(raw_body, str) or not raw_body:
            return False
        import json as _json

        try:
            payload = _json.loads(raw_body)
        except ValueError:
            return False
    return isinstance(payload, dict) and payload.get("error") == SUBTREE_CANCEL_REASON


def _target_backoff_seconds(op_created_at: int, now: int) -> int:
    """Compute per-target retry delay: clamp(age / 4, 5 s, 5 min)."""
    age = max(0, now - op_created_at)
    return max(_MIN_BACKOFF_S, min(_MAX_BACKOFF_S, age // 4))


def format_subtree_cancel_response(op: SubtreeCancelOp) -> dict[str, Any]:
    """Build the route JSON payload for one subtree cancel operation."""
    counts: dict[str, int] = {}
    unconfirmed: list[str] = []
    not_stoppable: list[str] = []
    not_stoppable_details: list[dict[str, Any]] = []
    legacy = False
    for target in op.targets:
        counts[target.state] = counts.get(target.state, 0) + 1
        if target.state == "unconfirmed":
            unconfirmed.append(target.target_id)
        elif target.state == "not_stoppable":
            not_stoppable.append(target.target_id)
            not_stoppable_details.append(
                {
                    "session_id": target.target_id,
                    "owner_id": target.owner_id,
                    "stop_route": "parent_session_interrupt",
                }
            )
        if target.last_detail == "legacy_runner":
            legacy = True
    payload: dict[str, Any] = {
        "root": op.root_id,
        "generation": op.root_generation,
        "state": op.state,
        "targets": counts,
        "unconfirmed": unconfirmed,
        "not_stoppable": not_stoppable,
        "legacy": legacy,
    }
    if not_stoppable_details:
        payload["not_stoppable_details"] = not_stoppable_details
    return payload


class SubtreeCancelCoordinator:
    """Durable coordinator executing, resuming, and settling subtree cancel operations."""

    def __init__(
        self,
        *,
        conversation_store: ConversationStore,
        runner_router: Any,
        host_registry: Any = None,
        peer_message_store: Any = None,
        scheduled_task_store: Any = None,
        startup_inputs: Any = None,
        host_load_inputs: Any = None,
        host_load_queue: Any = None,
        host_session_recoverer: Any = None,
        tunnel_registry: Any = None,
        scan_interval_seconds: float = 30.0,
        wait_timeout_seconds: float = 25.0,
        observe_idle_timeout_seconds: float = 10.0,
        observe_idle_poll_seconds: float = 0.2,
    ) -> None:
        self._conversation_store = conversation_store
        self._runner_router = runner_router
        self._host_registry = host_registry
        self._peer_message_store = peer_message_store
        self._scheduled_task_store = scheduled_task_store
        self._startup_inputs = startup_inputs
        self._host_load_inputs = host_load_inputs
        self._host_load_queue = host_load_queue
        self._host_session_recoverer = host_session_recoverer
        self._tunnel_registry = tunnel_registry
        self._scan_interval_seconds = scan_interval_seconds
        self._wait_timeout_seconds = wait_timeout_seconds
        self._observe_idle_timeout_seconds = observe_idle_timeout_seconds
        self._observe_idle_poll_seconds = observe_idle_poll_seconds
        self._install_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._op_tasks: dict[tuple[int, str, int], asyncio.Task[None]] = {}
        self._scan_task: asyncio.Task[None] | None = None

    def bind_runtime(
        self,
        *,
        scheduled_task_store: Any = None,
        startup_inputs: Any = None,
        host_load_inputs: Any = None,
        host_load_queue: Any = None,
        host_session_recoverer: Any = None,
    ) -> None:
        """Attach runtime collaborators created after the coordinator is instantiated."""
        if scheduled_task_store is not None:
            self._scheduled_task_store = scheduled_task_store
        if startup_inputs is not None:
            self._startup_inputs = startup_inputs
        if host_load_inputs is not None:
            self._host_load_inputs = host_load_inputs
        if host_load_queue is not None:
            self._host_load_queue = host_load_queue
        if host_session_recoverer is not None:
            self._host_session_recoverer = host_session_recoverer

    async def start(self) -> None:
        """Start periodic recovery scanning and trigger any active operations on boot."""
        if self._scan_task is None or self._scan_task.done():
            self._scan_task = asyncio.create_task(
                self._scan_loop(), name="subtree-cancel-reconcile"
            )
        try:
            await self._trigger_all_workspaces()
        except Exception:
            _logger.warning("Could not start subtree cancel recovery scan", exc_info=True)

    async def shutdown(self) -> None:
        """Stop the periodic scanner and cancel in-flight coordinator tasks."""
        if self._scan_task is not None and not self._scan_task.done():
            self._scan_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scan_task
        self._scan_task = None
        tasks = list(self._op_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._op_tasks.clear()

    async def _trigger_all_workspaces(self) -> None:
        workspaces = await asyncio.to_thread(
            self._conversation_store.active_subtree_cancel_workspaces
        )
        if not workspaces:
            workspaces.add(current_workspace_id())
        for ws_id in workspaces:
            with workspace_scope(ws_id):
                await self.trigger_pending()

    async def trigger_pending(
        self,
        *,
        host_id: str | None = None,
        runner_id: str | None = None,
    ) -> None:
        """Schedule execution for active operations in the current workspace."""
        del host_id, runner_id
        try:
            ops = await asyncio.to_thread(
                self._conversation_store.list_active_subtree_cancel_ops, limit=200
            )
        except Exception:
            _logger.warning("Could not list active subtree cancel operations", exc_info=True)
            return
        ws_id = current_workspace_id()
        for op in ops:
            self._ensure_op_task(ws_id, op.root_id, op.root_generation)

    async def _scan_loop(self) -> None:
        while True:
            await asyncio.sleep(self._scan_interval_seconds)
            try:
                await self._trigger_all_workspaces()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.warning("Subtree cancel recovery scan failed", exc_info=True)

    def _ensure_op_task(
        self, workspace_id: int, root_id: str, root_generation: int
    ) -> asyncio.Task[None]:
        key = (workspace_id, root_id, root_generation)
        existing = self._op_tasks.get(key)
        if existing is not None and not existing.done():
            return existing
        task = asyncio.create_task(
            self._execute_operation(workspace_id, root_id, root_generation),
            name=f"subtree-cancel:{root_id}:{root_generation}",
        )
        self._op_tasks[key] = task

        def _done(done: asyncio.Task[None]) -> None:
            if self._op_tasks.get(key) is done:
                self._op_tasks.pop(key, None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                done.result()

        task.add_done_callback(_done)
        return task

    async def request_cancel(
        self,
        root_id: str,
        *,
        requested_by: str | None = None,
    ) -> dict[str, Any]:
        """Install (or join) a subtree cancel op, run it, and wait up to 25 s for settle."""
        ws_id = current_workspace_id()
        lock = self._install_locks.setdefault((ws_id, root_id), asyncio.Lock())
        async with lock:
            installed = await asyncio.to_thread(
                self._conversation_store.install_subtree_cancel,
                root_id,
                requested_by=requested_by,
            )
        op = installed.op
        if op.state != "active":
            return format_subtree_cancel_response(op)
        task = self._ensure_op_task(ws_id, op.root_id, op.root_generation)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=self._wait_timeout_seconds)
        except TimeoutError:
            pass
        except Exception:
            _logger.warning(
                "Subtree cancel execution errored for root=%s gen=%d",
                op.root_id,
                op.root_generation,
                exc_info=True,
            )
        latest = await asyncio.to_thread(
            self._conversation_store.get_subtree_cancel_op,
            op.root_id,
            op.root_generation,
        )
        if latest is None:
            return format_subtree_cancel_response(op)
        return format_subtree_cancel_response(latest)

    async def _execute_operation(
        self, workspace_id: int, root_id: str, root_generation: int
    ) -> None:
        with workspace_scope(workspace_id):
            claim_token = secrets.token_hex(16)
            now = int(time.time())
            claim_result = await asyncio.to_thread(
                self._conversation_store.claim_subtree_cancel_op,
                root_id,
                root_generation,
                claim_token,
                claimed_at=now,
                stale_before=now - SUBTREE_CANCEL_CLAIM_STALE_AFTER_S,
            )
            if claim_result != "claimed":
                return
            op = await asyncio.to_thread(
                self._conversation_store.get_subtree_cancel_op,
                root_id,
                root_generation,
            )
            if op is None or op.state != "active":
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        self._conversation_store.release_subtree_cancel_claim,
                        root_id,
                        root_generation,
                        claim_token,
                    )
                return

            drive_task = asyncio.create_task(
                self._drive_claimed_operation(op, claim_token=claim_token),
                name=f"subtree-cancel-drive:{root_id}:{root_generation}",
            )
            heartbeat_task = asyncio.create_task(
                self._renew_claim_loop(
                    workspace_id, root_id, root_generation, claim_token, drive_task
                ),
                name=f"subtree-cancel-hb:{root_id}:{root_generation}",
            )
            try:
                await drive_task
            except (_ClaimLostError, asyncio.CancelledError):
                pass
            finally:
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
                if not drive_task.done():
                    drive_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, _ClaimLostError, Exception):
                        await drive_task
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        self._conversation_store.release_subtree_cancel_claim,
                        root_id,
                        root_generation,
                        claim_token,
                    )

    async def _renew_claim_loop(
        self,
        workspace_id: int,
        root_id: str,
        root_generation: int,
        claim_token: str,
        drive_task: asyncio.Task[None],
    ) -> None:
        while True:
            await asyncio.sleep(_LEASE_HEARTBEAT_S)
            with workspace_scope(workspace_id):
                try:
                    ok = await asyncio.to_thread(
                        self._conversation_store.renew_subtree_cancel_claim,
                        root_id,
                        root_generation,
                        claim_token,
                        claimed_at=int(time.time()),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _logger.warning(
                        "Subtree cancel lease renewal failed for root=%s gen=%d; aborting drive",
                        root_id,
                        root_generation,
                        exc_info=True,
                    )
                    if not drive_task.done():
                        drive_task.cancel()
                    return
                if not ok:
                    if not drive_task.done():
                        drive_task.cancel()
                    return

    async def _update_target_owned(
        self,
        op: SubtreeCancelOp,
        target_id: str,
        *,
        claim_token: str | None,
        state: Any,
        attempts: int | None = None,
        next_attempt_at: int | None = None,
        last_status: int | None = None,
        last_detail: str | None = None,
        owner_id: str | None = None,
    ) -> None:
        updated = await asyncio.to_thread(
            self._conversation_store.update_subtree_cancel_target,
            op.root_id,
            op.root_generation,
            target_id,
            state=state,
            claim_token=claim_token,
            attempts=attempts,
            next_attempt_at=next_attempt_at,
            last_status=last_status,
            last_detail=last_detail,
            owner_id=owner_id,
        )
        if updated is None:
            raise _ClaimLostError()

    async def _drive_claimed_operation(
        self, op: SubtreeCancelOp, *, claim_token: str | None = None
    ) -> None:
        member_ids = {t.target_id for t in op.targets}
        # Step 3: snapshot pending UI bubbles and run idempotent server-side cleanups.
        pending_snapshots: dict[str, list[str]] = {
            tid: list(pending_inputs.pending_ids(tid)) for tid in member_ids
        }
        await self._cleanup_server_queues(op, member_ids)

        # Step 4: send controls (non-mirrors first so mirror owners settle before mirrors).
        now = int(time.time())
        non_mirrors: list[SubtreeCancelTarget] = []
        mirrors: list[SubtreeCancelTarget] = []
        convs_by_id: dict[str, Conversation | None] = {}
        for target in op.targets:
            if target.state in SUBTREE_CANCEL_TERMINAL_STATES:
                continue
            conv = await asyncio.to_thread(
                self._conversation_store.get_conversation, target.target_id
            )
            convs_by_id[target.target_id] = conv
            if conv is not None and self._is_non_sidechat_mirror(conv):
                mirrors.append(target)
            else:
                non_mirrors.append(target)

        sem = asyncio.Semaphore(_TARGET_CONCURRENCY)

        async def _bounded_control(target: SubtreeCancelTarget) -> None:
            if target.next_attempt_at is not None and target.next_attempt_at > now:
                return
            async with sem:
                await self._control_target(
                    op,
                    target,
                    convs_by_id.get(target.target_id),
                    claim_token=claim_token,
                    member_ids=member_ids,
                    pending_snapshot=pending_snapshots.get(target.target_id, []),
                )

        if non_mirrors:
            tasks = [asyncio.create_task(_bounded_control(t)) for t in non_mirrors]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        # Re-read target states before resolving mirrors against their owners.
        if mirrors:
            refreshed = await asyncio.to_thread(
                self._conversation_store.get_subtree_cancel_op,
                op.root_id,
                op.root_generation,
            )
            target_states = {
                t.target_id: t.state for t in (refreshed.targets if refreshed else ())
            }
            for mirror in mirrors:
                await self._resolve_mirror_target(
                    op,
                    mirror,
                    convs_by_id.get(mirror.target_id),
                    claim_token=claim_token,
                    member_ids=member_ids,
                    target_states=target_states,
                    pending_snapshot=pending_snapshots.get(mirror.target_id, []),
                )

        # Step 6: settle the operation if every target is now terminal.
        final_op = await asyncio.to_thread(
            self._conversation_store.get_subtree_cancel_op,
            op.root_id,
            op.root_generation,
        )
        if final_op is not None and all(
            t.state in SUBTREE_CANCEL_TERMINAL_STATES for t in final_op.targets
        ):
            await asyncio.to_thread(
                self._conversation_store.settle_subtree_cancel_op,
                op.root_id,
                op.root_generation,
                claim_token=claim_token,
            )

    def _is_non_sidechat_mirror(self, conv: Conversation) -> bool:
        from omnigent.server.routes._sessions.orchestration import _codex_side_chat_thread_id

        if not is_parent_owned_subagent(conv):
            return False
        return _codex_side_chat_thread_id(conv) is None

    async def _cleanup_server_queues(self, op: SubtreeCancelOp, member_ids: set[str]) -> None:
        """Step 3: idempotent server-side queue, timer, and reminder cleanups."""
        now = int(time.time())
        for target in op.targets:
            tid = target.target_id
            if self._startup_inputs is not None:
                await self._startup_inputs.cancel(tid, settle_peer_records=False)
            if self._host_load_inputs is not None:
                await self._host_load_inputs.cancel(tid, settle_peer_records=False)
            if self._host_load_queue is not None:
                self._host_load_queue.cancel_session(tid)
            if self._peer_message_store is not None:
                await self._cancel_peer_messages(tid, member_ids)
            if self._scheduled_task_store is not None:
                await self._cancel_session_timers(tid)
            conv = await asyncio.to_thread(self._conversation_store.get_conversation, tid)
            if conv is None:
                continue
            if self._host_session_recoverer is not None:
                await asyncio.to_thread(self._host_session_recoverer.stop_recovery, conv)
            # Mark undelivered dispatch markers of children whose parent is in S delivered.
            if target.parent_id in member_ids:
                dispatch_id = undelivered_subagent_dispatch_id(conv.labels)
                if dispatch_id is not None:
                    await asyncio.to_thread(
                        self._conversation_store.set_labels,
                        tid,
                        {SUBAGENT_DELIVERED_ID_LABEL_KEY: dispatch_id},
                    )
            # Mark child-idle reminder already reported for this idle period & settle follow-ups.
            idle_label = _IdleState(
                turn=conv.labels.get("omnigent.running_since"),
                since=now,
                queued=1,
                attempted=1,
                signal=SUBTREE_CANCEL_REASON,
            ).label()
            await asyncio.to_thread(
                self._conversation_store.set_labels,
                tid,
                {CHILD_IDLE_LABEL: idle_label},
            )
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    self._conversation_store.delete_label,
                    tid,
                    CHILD_RESUME_LABEL,
                )
            followup_labels = {
                k: v
                for k, v in conv.labels.items()
                if k.startswith(CHECKIN_LABEL_PREFIX + FOLLOWUP_PREFIX)
            }
            if followup_labels:
                await asyncio.to_thread(
                    settle_checkin_followups,
                    self._conversation_store,
                    tid,
                    followup_labels,
                    "accepted",
                )
            await self._delete_wait_labels(tid, conv.labels)

    async def _delete_wait_labels(self, target_id: str, snapshot: Mapping[str, str]) -> None:
        """Step 3: drop wait specs, TRN verify markers, and cancelled digest items."""
        from omnigent.server.owner_wake import (
            CHILD_IDLE_REVIEW_LABEL,
            TRN_DISPOSITION_PREFIX,
            TRN_VERIFY_PREFIX,
            WAIT_REVIEWING_KEY,
            purge_cancelled_digest_items,
        )

        conv = await asyncio.to_thread(self._conversation_store.get_conversation, target_id)
        min_cancel_gen = conv.cancel_generation if conv is not None else 0

        def change(current: dict[str, str]) -> LabelGroupChange:
            digest_change = purge_cancelled_digest_items(current, min_cancel_gen)
            deletes = set(digest_change.deletes) | {
                key
                for key in current
                if key.startswith((WAIT_LABEL_PREFIX, TRN_VERIFY_PREFIX))
                or key in (WAIT_REVIEWING_KEY, CHILD_IDLE_REVIEW_LABEL)
            }
            return LabelGroupChange(digest_change.upserts, deletes)

        mutate = getattr(self._conversation_store, "mutate_label_group", None)
        try:
            if callable(mutate):
                # Re-read under the conversation lock so a wait written after the
                # snapshot above cannot survive the cancel.
                await asyncio.to_thread(mutate, target_id, CHECKIN_LABEL_PREFIX, change)
                return
            for key in snapshot:
                if key.startswith((WAIT_LABEL_PREFIX, TRN_VERIFY_PREFIX)) or key in (
                    WAIT_REVIEWING_KEY,
                    CHILD_IDLE_REVIEW_LABEL,
                ):
                    await asyncio.to_thread(self._conversation_store.delete_label, target_id, key)
            settled = {
                key: value[1:]
                for key, value in snapshot.items()
                if key.startswith(TRN_DISPOSITION_PREFIX) and value.startswith("?")
            }
            if settled:
                await asyncio.to_thread(self._conversation_store.set_labels, target_id, settled)
        except Exception:
            # Cleanup is best-effort and idempotent; a vanished target is settled
            # by the target-state reconciliation that follows this step.
            _logger.debug("wait-label cleanup failed for %s", target_id, exc_info=True)

    async def _cancel_peer_messages(self, target_id: str, member_ids: set[str]) -> None:
        seen_ids: set[str] = set()
        while True:
            records = await asyncio.to_thread(
                self._peer_message_store.list_for_session,
                target_id,
                ("queued", "held", "delivering"),
                500,
            )
            if not records:
                return
            progressed = False
            for msg in records:
                if msg.id in seen_ids:
                    continue
                seen_ids.add(msg.id)
                progressed = True
                await asyncio.to_thread(
                    self._peer_message_store.transition,
                    msg.id,
                    "failed",
                    SUBTREE_CANCEL_REASON,
                    ("queued", "held", "delivering"),
                    notice=(msg.sender_session_id not in member_ids),
                )
            if not progressed or len(records) < 500:
                return

    async def _cancel_session_timers(self, target_id: str) -> None:
        active_tasks = await asyncio.to_thread(self._scheduled_task_store.list_active)
        for task in active_tasks:
            if getattr(task, "kind", None) == "timer" and getattr(task, "session_id", None) == (
                target_id
            ):
                await asyncio.to_thread(self._scheduled_task_store.delete, task.id)

    async def _resolve_mirror_target(
        self,
        op: SubtreeCancelOp,
        target: SubtreeCancelTarget,
        conv: Conversation | None,
        *,
        claim_token: str | None,
        member_ids: set[str],
        target_states: Mapping[str, str],
        pending_snapshot: list[str],
    ) -> None:
        if conv is None or conv.archived or conv.archive_close_requested_revision is not None:
            await self._update_target_owned(
                op,
                target.target_id,
                claim_token=claim_token,
                state="gone",
                last_detail="archived_or_deleted",
            )
            return
        owner_id = conv.parent_conversation_id
        if owner_id is None or owner_id not in member_ids:
            await self._update_target_owned(
                op,
                target.target_id,
                claim_token=claim_token,
                state="not_stoppable",
                owner_id=owner_id,
                last_detail="parent_session_interrupt",
            )
            return
        owner_state = target_states.get(owner_id)
        if owner_state in {"confirmed", "owner_resolved"}:
            await self._settle_confirmed_target(
                op,
                conv,
                pending_snapshot=pending_snapshot,
                runner_discarded=[],
            )
            await self._update_target_owned(
                op,
                target.target_id,
                claim_token=claim_token,
                state="owner_resolved",
                owner_id=owner_id,
                last_detail="owner_confirmed",
            )
        elif owner_state in {"unconfirmed", "not_stoppable", "gone"}:
            await self._update_target_owned(
                op,
                target.target_id,
                claim_token=claim_token,
                state="unconfirmed",
                owner_id=owner_id,
                last_detail=f"owner_{owner_state}",
            )

    def _runner_supports_subtree_cancel(self, runner_id: str | None) -> bool:
        if runner_id is None:
            return True
        registry = self._tunnel_registry
        if registry is None and self._runner_router is not None:
            registry = getattr(self._runner_router, "_tunnel_registry", None)
        if registry is None:
            return True
        conn = registry.get(runner_id)
        if conn is None:
            return True
        hello = getattr(conn, "hello", None)
        caps = getattr(hello, "capabilities", None)
        if caps is None:
            return True
        return CAP_SUBTREE_CANCEL in caps

    async def _observe_non_running(self, target_id: str) -> bool:
        from omnigent.server.routes._sessions.helpers import _session_status_from_cache

        deadline = time.monotonic() + max(0.0, self._observe_idle_timeout_seconds)
        while True:
            conv = await asyncio.to_thread(self._conversation_store.get_conversation, target_id)
            if conv is None or conv.archived:
                return True
            live = _session_status_from_cache(target_id, conv.live_status)
            if live not in ("running", "waiting") and conv.live_status not in (
                "running",
                "waiting",
            ):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(self._observe_idle_poll_seconds, remaining))

    async def _control_target(
        self,
        op: SubtreeCancelOp,
        target: SubtreeCancelTarget,
        conv: Conversation | None,
        *,
        claim_token: str | None,
        member_ids: set[str],
        pending_snapshot: list[str],
    ) -> None:
        del member_ids
        from omnigent.server.routes._sessions.common import _session_active_response_cache
        from omnigent.server.routes._sessions.helpers import (
            _publish_status,
            _resolve_harness_async,
            _session_status_from_cache,
            reconcile_orphaned_running_status,
        )
        from omnigent.server.routes._sessions.orchestration import (
            _codex_side_chat_thread_id,
            _get_runner_client,
        )

        tid = target.target_id
        if conv is None or conv.archived or conv.archive_close_requested_revision is not None:
            await self._update_target_owned(
                op,
                tid,
                claim_token=claim_token,
                state="gone",
                last_detail="archived_or_deleted",
            )
            return

        side_thread_id = _codex_side_chat_thread_id(conv)
        control_session_id = (
            conv.parent_conversation_id
            if side_thread_id is not None and conv.parent_conversation_id
            else tid
        )
        runner_client = await _get_runner_client(
            control_session_id,
            self._runner_router,
            conversation=None if control_session_id != tid else conv,
            for_control=True,
        )
        if runner_client is None:
            connectivity = await asyncio.to_thread(
                self._conversation_store.get_session_connectivity, [control_session_id]
            )
            conn = connectivity.get(control_session_id)
            runner_fresh = (
                conn is not None
                and conn.runner_id is not None
                and runner_seen_is_fresh(conn.runner_last_seen)
            )
            if not runner_fresh:
                # Reconcile stale running rows as Stop's backstop does (Audit F-2).
                if (
                    conn is not None
                    and conn.runner_id is not None
                    and _session_status_from_cache(tid, conv.live_status) in ("running", "waiting")
                ):
                    await asyncio.to_thread(
                        reconcile_orphaned_running_status,
                        tid,
                        self._conversation_store,
                        int(time.time()) - RUNNER_LIVENESS_TTL_S,
                        host_session_recoverer=self._host_session_recoverer,
                    )
                    # Recheck binding and liveness in case the orphan CAS lost to a reconnect.
                    recheck_conn = (
                        await asyncio.to_thread(
                            self._conversation_store.get_session_connectivity,
                            [control_session_id],
                        )
                    ).get(control_session_id)
                    recheck_conv = await asyncio.to_thread(
                        self._conversation_store.get_conversation, tid
                    )
                    if (
                        recheck_conn is not None
                        and recheck_conn.runner_id is not None
                        and runner_seen_is_fresh(recheck_conn.runner_last_seen)
                    ) or (
                        recheck_conv is not None
                        and recheck_conv.live_status in ("running", "waiting")
                    ):
                        now = int(time.time())
                        await self._update_target_owned(
                            op,
                            tid,
                            claim_token=claim_token,
                            state="pending",
                            next_attempt_at=now + _target_backoff_seconds(op.created_at, now),
                            last_detail="runner_reconnected",
                        )
                        return
                elif conv.live_status in ("running", "waiting") or _session_status_from_cache(
                    tid, conv.live_status
                ) in ("running", "waiting"):
                    _publish_status(tid, "idle", background_task_count=0)
                await self._settle_confirmed_target(
                    op,
                    conv,
                    pending_snapshot=pending_snapshot,
                    runner_discarded=[],
                )
                await self._update_target_owned(
                    op,
                    tid,
                    claim_token=claim_token,
                    state="confirmed",
                    last_detail="no_runtime",
                )
                return
            now = int(time.time())
            await self._update_target_owned(
                op,
                tid,
                claim_token=claim_token,
                state="pending",
                next_attempt_at=now + _target_backoff_seconds(op.created_at, now),
                last_detail="runner_unreachable",
            )
            return

        wrapper_label = conv.labels.get("omnigent.wrapper")
        harness = wrapper_label or await _resolve_harness_async(conv)
        mode = "stop" if native_cancel_capability(harness) == "stop" else "interrupt"
        runner_id = conv.runner_id
        if control_session_id != tid:
            parent_conv = await asyncio.to_thread(
                self._conversation_store.get_conversation, control_session_id
            )
            runner_id = parent_conv.runner_id if parent_conv is not None else None
        supports_modern = self._runner_supports_subtree_cancel(runner_id)

        if supports_modern:
            payload: dict[str, Any] = {
                "type": "subtree_cancel",
                "generation": target.target_generation,
                "mode": mode,
                "op": f"{op.root_id}:{op.root_generation}",
            }
            if side_thread_id is not None:
                payload["codex_side_thread_id"] = side_thread_id
                payload["codex_side_session_id"] = tid
        else:
            payload = {"type": "stop_session" if mode == "stop" else "interrupt"}
            if side_thread_id is not None:
                payload["type"] = "interrupt"
                payload["codex_side_thread_id"] = side_thread_id
                active_resp = _session_active_response_cache.get(tid)
                if (
                    isinstance(active_resp, str)
                    and active_resp.startswith("codex_")
                    and active_resp not in ("codex_", "codex_native")
                ):
                    payload["codex_side_turn_id"] = active_resp.removeprefix("codex_")

        try:
            resp = await runner_client.post(
                f"/v1/sessions/{control_session_id}/events",
                json=payload,
                timeout=_CONTROL_TIMEOUT_S,
            )
        except (httpx.HTTPError, ConnectionError, TimeoutError) as exc:
            now = int(time.time())
            await self._update_target_owned(
                op,
                tid,
                claim_token=claim_token,
                state="pending",
                next_attempt_at=now + _target_backoff_seconds(op.created_at, now),
                last_detail=f"transport_error: {type(exc).__name__}"[:512],
            )
            return

        if resp.status_code >= 500:
            now = int(time.time())
            await self._update_target_owned(
                op,
                tid,
                claim_token=claim_token,
                state="pending",
                next_attempt_at=now + _target_backoff_seconds(op.created_at, now),
                last_status=resp.status_code,
                last_detail=resp.text[:512],
            )
            return

        if 400 <= resp.status_code < 500:
            await self._record_rejection(
                op,
                target,
                claim_token=claim_token,
                runner_client=runner_client if supports_modern else None,
                control_session_id=control_session_id,
                status_code=resp.status_code,
                detail=resp.text[:512],
                pending_snapshot=pending_snapshot,
            )
            return

        # 2xx response from runner: verify confirmed payload and observed non-running.
        discarded: list[str] = []
        if supports_modern:
            body = {}
            with contextlib.suppress(ValueError):
                parsed = resp.json()
                if isinstance(parsed, dict):
                    body = parsed
            confirmed_gen = body.get("confirmed_generation")
            if (
                body.get("confirmed") is not True
                or type(confirmed_gen) is not int
                or confirmed_gen < target.target_generation
            ):
                await self._record_rejection(
                    op,
                    target,
                    claim_token=claim_token,
                    runner_client=runner_client,
                    control_session_id=control_session_id,
                    status_code=resp.status_code,
                    detail="unconfirmed_generation",
                    pending_snapshot=pending_snapshot,
                )
                return
            raw_discarded = body.get("discarded")
            if isinstance(raw_discarded, list):
                discarded = [x for x in raw_discarded if isinstance(x, str)]

        observed_idle = await self._observe_non_running(tid)
        if not observed_idle:
            await self._record_rejection(
                op,
                target,
                claim_token=claim_token,
                runner_client=runner_client if supports_modern else None,
                control_session_id=control_session_id,
                status_code=resp.status_code,
                detail="still_running_after_control",
                pending_snapshot=pending_snapshot,
            )
            return

        # Settle target effects BEFORE recording confirmed so a crash replays them.
        await self._settle_confirmed_target(
            op,
            conv,
            pending_snapshot=pending_snapshot,
            runner_discarded=discarded,
        )
        await self._update_target_owned(
            op,
            tid,
            claim_token=claim_token,
            state="confirmed",
            last_status=resp.status_code,
            last_detail="confirmed" if supports_modern else "legacy_runner",
        )

    async def _record_rejection(
        self,
        op: SubtreeCancelOp,
        target: SubtreeCancelTarget,
        *,
        claim_token: str | None,
        runner_client: httpx.AsyncClient | None,
        control_session_id: str,
        status_code: int,
        detail: str,
        pending_snapshot: list[str],
    ) -> None:
        attempts = target.attempts + 1
        now = int(time.time())
        if attempts >= _MAX_TARGET_REJECTIONS:
            released_ids: list[str] = []
            if runner_client is not None:
                with contextlib.suppress(Exception):
                    rel_resp = await runner_client.post(
                        f"/v1/sessions/{control_session_id}/events",
                        json={
                            "type": "subtree_cancel_release",
                            "generation": target.target_generation,
                        },
                        timeout=5.0,
                    )
                    if 200 <= rel_resp.status_code < 300:
                        rel_body = rel_resp.json()
                        if isinstance(rel_body, dict) and isinstance(
                            rel_body.get("discarded"), list
                        ):
                            released_ids = [x for x in rel_body["discarded"] if isinstance(x, str)]
            all_ids = list(dict.fromkeys([*pending_snapshot, *released_ids]))
            if all_ids:
                with contextlib.suppress(Exception):
                    pending_inputs.mark_interrupted(target.target_id, all_ids)
            await self._update_target_owned(
                op,
                target.target_id,
                claim_token=claim_token,
                state="unconfirmed",
                attempts=attempts,
                next_attempt_at=None,
                last_status=status_code,
                last_detail=detail[:512],
            )
            return

        await self._update_target_owned(
            op,
            target.target_id,
            claim_token=claim_token,
            state="rejected",
            attempts=attempts,
            next_attempt_at=now + _target_backoff_seconds(op.created_at, now),
            last_status=status_code,
            last_detail=detail[:512],
        )

    async def _settle_confirmed_target(
        self,
        op: SubtreeCancelOp,
        conv: Conversation,
        *,
        pending_snapshot: list[str],
        runner_discarded: list[str],
    ) -> None:
        """Step 5: settle UI bubbles, elicitations, terminal/error labels, and notice item."""
        from omnigent.server.routes._sessions.common import (
            _SUBAGENT_TERMINAL_STATUS_LABEL_KEY,
        )
        from omnigent.server.routes._sessions.orchestration import _resolve_elicitation

        tid = conv.id
        all_pending = list(dict.fromkeys([*pending_snapshot, *runner_discarded]))
        if all_pending:
            with contextlib.suppress(Exception):
                pending_inputs.mark_interrupted(tid, all_pending)

        for pending in pending_elicitations.snapshot_for(tid):
            elicitation_id = pending.get("elicitation_id")
            if isinstance(elicitation_id, str) and elicitation_id:
                with contextlib.suppress(Exception):
                    await _resolve_elicitation(
                        tid,
                        {"elicitation_id": elicitation_id, "action": "cancel"},
                        self._runner_router,
                        self._conversation_store,
                    )

        for key in _TRANSIENT_ERROR_LABELS:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._conversation_store.delete_label, tid, key)
        if conv.kind == "sub_agent":
            await asyncio.to_thread(
                self._conversation_store.set_labels,
                tid,
                {_SUBAGENT_TERMINAL_STATUS_LABEL_KEY: "stopped"},
            )

        notice_digest = hashlib.sha256(
            f"subtree-cancel:{op.root_id}:{op.root_generation}:{tid}".encode()
        ).hexdigest()[:32]
        notice_item = NewConversationItem(
            type="message",
            stable_id=notice_digest,
            response_id=f"sc_{notice_digest}",
            data=MessageData(
                role="assistant",
                agent=conv.agent_id or "system",
                content=[{"type": "output_text", "text": "Stopped with its parent session."}],
                is_meta=True,
            ),
        )
        await asyncio.to_thread(
            self._conversation_store.append,
            tid,
            [notice_item],
        )
