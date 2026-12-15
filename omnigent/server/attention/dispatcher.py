"""Attention hub dispatcher: 60 s tick, lease CAS, host affinity, caps, idle gate, dead targets."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import replace
from typing import Any

from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.server.attention.digests import process_due_digests
from omnigent.server.attention.hub import (
    AttentionHub,
    Delivery,
    format_wake_batch,
    in_quiet_hours,
    next_quiet_end,
    split_user_inbox_batches,
)
from omnigent.server.attention.reminders import Reminder, ReminderStore
from omnigent.server.attention.star import (
    _is_owned_live_session,
    follow_successor,
    resolve_coordinator_session,
    resolve_star_target,
)
from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.routes._sessions.helpers import (
    Placement,
    _effective_placement,
    _inherited_placement,
)
from omnigent.server.scheduled.schedule import host_ownership_key
from omnigent.server.schemas import SessionEventInput
from omnigent.server.task_board.settings import (
    PersonalAttentionSettings,
    parse_runnable_attention,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

_DEFAULT_TICK_SECONDS = 60.0
_HOUSEKEEPING_INTERVAL_SECONDS = 24 * 3600.0
_DEFAULT_LEASE_SECONDS = 120
_SCAN_PAGE_SIZE = 200
_MAX_OWNED_PER_TICK = 200

TrueStateFn = Callable[[Conversation], Awaitable[tuple[str, bool | None]]]
PostEventFn = Callable[..., Awaitable[Any]]
OwnedHostsFn = Callable[[Sequence[str]], Awaitable[Collection[str]]]


async def _owns_every_host(keys: Sequence[str]) -> Collection[str]:
    return set(keys)


def effective_host_id(
    conversation_store: ConversationStore, conv: Conversation | None
) -> str | None:
    """Return a session's effective host id, inheriting from its parent when absent."""
    if conv is None:
        return None
    inherited = (
        _inherited_placement(conversation_store, conv.parent_conversation_id)
        if conv.parent_conversation_id is not None
        else Placement(None, None, None)
    )
    return _effective_placement(conv, inherited).host_id


class AttentionDispatcher:
    """Periodic hub dispatcher with lease CAS, host affinity, caps, idle gate, and housekeeping."""

    def __init__(
        self,
        *,
        hub: AttentionHub,
        reminders: ReminderStore,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None,
        inbox_item_store: InboxItemStore | None,
        user_preferences_store: Any | None,
        task_board_store: TaskBoardStore | None = None,
        project_store: ProjectStore | None = None,
        true_state: TrueStateFn,
        post_event: PostEventFn,
        owned_hosts: OwnedHostsFn | None = None,
        lease_owner: str | None = None,
        interval: float = _DEFAULT_TICK_SECONDS,
        lease_seconds: int = _DEFAULT_LEASE_SECONDS,
        clock: Callable[[], float] = time.time,
        all_workspaces: bool = True,
    ) -> None:
        self._hub = hub
        self._reminders = reminders
        self._conversation_store = conversation_store
        self._permission_store = permission_store
        self._inbox_item_store = inbox_item_store
        self._user_preferences_store = user_preferences_store
        self._task_board_store = task_board_store
        self._project_store = project_store
        self._true_state = true_state
        self._post_event = post_event
        self._owned_hosts: OwnedHostsFn = owned_hosts or _owns_every_host
        self._lease_owner = lease_owner or f"attention-{uuid.uuid4().hex[:12]}"
        self._interval = interval
        self._lease_seconds = lease_seconds
        self._clock = clock
        self._all_workspaces = all_workspaces
        self._last_housekeeping_at: float | None = None
        self._session_idle_cursor: str | None = None
        self._stall_candidates: Any | None = None
        self._app: Any | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self, app: Any) -> None:
        self._app = app
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="attention-hub-dispatcher")

    async def shutdown(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Attention hub tick failed")
            await asyncio.sleep(self._interval)

    def _personal_settings(self, owner: str) -> PersonalAttentionSettings:
        if self._user_preferences_store is None:
            return PersonalAttentionSettings()
        try:
            envelope = self._user_preferences_store.get(owner)
        except Exception:  # noqa: BLE001
            _logger.warning("Could not read personal attention settings for %s", owner)
            return PersonalAttentionSettings()
        raw = (envelope or {}).get("settings", {}).get("attention", {})
        try:
            return parse_runnable_attention(raw or {})
        except Exception:  # noqa: BLE001
            _logger.warning("Invalid personal attention settings for %s; using defaults", owner)
            return PersonalAttentionSettings()

    def _target_host_key(
        self,
        workspace_id: int,
        target: str,
        *,
        owner_id: str | None = None,
        channel: str | None = None,
    ) -> str:
        if channel == "inbox":
            return host_ownership_key(workspace_id, None)
        if target.startswith("session:"):
            session_id = target.removeprefix("session:")
            with workspace_scope(workspace_id):
                conv = self._conversation_store.get_conversation(session_id)
                host = effective_host_id(self._conversation_store, conv)
            return host_ownership_key(workspace_id, host)
        if target.startswith("coordinator:") and self._project_store is not None:
            project_id = target.removeprefix("coordinator:")
            with workspace_scope(workspace_id):
                coord_id: str | None = None
                if owner_id is not None:
                    coord_id = resolve_coordinator_session(
                        owner_id,
                        project_id,
                        project_store=self._project_store,
                        conversation_store=self._conversation_store,
                        permission_store=self._permission_store,
                    )
                else:
                    normalized_project = parse_uuid(project_id)
                    project = (
                        self._project_store.get(normalized_project, user_id=None)
                        if normalized_project is not None
                        else None
                    )
                    if project is not None:
                        raw_orch = (project.config or {}).get("orchestration")
                        raw_att = raw_orch.get("attention") if isinstance(raw_orch, dict) else None
                        raw_cid = (
                            raw_att.get("coordinator_session_id")
                            if isinstance(raw_att, dict)
                            else None
                        )
                        if isinstance(raw_cid, str) and raw_cid:
                            coord_id = raw_cid
                if coord_id:
                    conv = self._conversation_store.get_conversation(coord_id)
                    host = effective_host_id(self._conversation_store, conv)
                    return host_ownership_key(workspace_id, host)
        return host_ownership_key(workspace_id, None)

    async def _process_due_reminders(self, now: float) -> int:
        fired = 0
        owned_processed = 0
        after: tuple[float, str] | None = None
        while owned_processed < _MAX_OWNED_PER_TICK:
            due = await asyncio.to_thread(
                self._reminders.list_due_reminders,
                now,
                all_workspaces=self._all_workspaces,
                limit=_SCAN_PAGE_SIZE,
                after=after,
            )
            if not due:
                break
            last = due[-1]
            assert last.next_due_at is not None
            after = (last.next_due_at, last.id)
            key_by_id = await asyncio.to_thread(
                lambda batch: {
                    rem.id: self._target_host_key(
                        rem.workspace_id,
                        rem.target,
                        owner_id=rem.owner_id,
                        channel=rem.channel,
                    )
                    for rem in batch
                },
                due,
            )
            owned = set(await self._owned_hosts(sorted(set(key_by_id.values()))))
            for rem in due:
                if key_by_id[rem.id] not in owned:
                    continue
                with workspace_scope(rem.workspace_id):
                    advanced = await asyncio.to_thread(self._advance_one_reminder, rem, now)
                    if advanced:
                        fired += 1
                owned_processed += 1
                if owned_processed >= _MAX_OWNED_PER_TICK:
                    break
            if len(due) < _SCAN_PAGE_SIZE:
                break
        return fired

    def _advance_one_reminder(self, rem: Reminder, now: float) -> bool:
        delivery_target: str | None = None
        if rem.channel == "inbox":
            delivery_target = "user"
        elif rem.target.startswith("coordinator:"):
            project_id = rem.target.removeprefix("coordinator:")
            live_coord = resolve_coordinator_session(
                rem.owner_id,
                project_id,
                project_store=self._project_store,
                conversation_store=self._conversation_store,
                permission_store=self._permission_store,
            )
            if live_coord is not None:
                delivery_target = f"session:{live_coord}"
            else:
                try:
                    self._reminders.deactivate_dead_target(
                        rem.workspace_id,
                        rem.id,
                        rem.target,
                        now=now,
                        inbox_item_store=self._inbox_item_store,
                        inbox_owner_id=rem.owner_id,
                        inbox_title="Reminder paused: project coordinator unavailable",
                        inbox_body_md=(
                            f"Reminder `{rem.id}` for `{rem.target}` was deactivated because "
                            f"the project has no live coordinator session.\n\n{rem.text}"
                        ),
                        inbox_dedupe_key=f"dead-target:reminder:{rem.id}",
                    )
                except Exception:
                    _logger.warning(
                        "Could not deactivate dead-coordinator reminder %s with Inbox notice",
                        rem.id,
                        exc_info=True,
                    )
                return False
        elif rem.target.startswith("session:"):
            session_id = rem.target.removeprefix("session:")
            conv = self._conversation_store.get_conversation(session_id)
            if not _is_owned_live_session(
                rem.owner_id, conv, self._conversation_store, self._permission_store
            ):
                successor = follow_successor(
                    self._conversation_store,
                    session_id,
                    owner=rem.owner_id,
                    permission_store=self._permission_store,
                )
                if successor is not None and successor != session_id:
                    new_target = f"session:{successor}"
                    if self._reminders.move_target(
                        rem.workspace_id, rem.id, rem.target, new_target, now=now
                    ):
                        rem = replace(rem, target=new_target, updated_at=now)
                else:
                    try:
                        self._reminders.deactivate_dead_target(
                            rem.workspace_id,
                            rem.id,
                            rem.target,
                            now=now,
                            inbox_item_store=self._inbox_item_store,
                            inbox_owner_id=rem.owner_id,
                            inbox_title="Reminder paused: target session closed",
                            inbox_body_md=(
                                f"Reminder `{rem.id}` for `{rem.target}` was deactivated because "
                                f"the session is archived with no successor.\n\n{rem.text}"
                            ),
                            inbox_dedupe_key=f"dead-target:reminder:{rem.id}",
                        )
                    except Exception:
                        _logger.warning(
                            "Could not deactivate dead-target reminder %s with Inbox notice",
                            rem.id,
                            exc_info=True,
                        )
                    return False
        settings = self._personal_settings(rem.owner_id)
        created = self._reminders.advance_and_enqueue(
            rem,
            now=now,
            window_minutes=settings.window_minutes,
            delivery_target=delivery_target,
        )
        return created is not None

    async def tick(self, now: float | None = None) -> dict[str, int]:
        ts = self._clock() if now is None else float(now)
        stats = {
            "reminders_fired": 0,
            "digests_run": 0,
            "conditions_fired": 0,
            "stalls_enqueued": 0,
            "done_unticked_enqueued": 0,
            "batches_delivered": 0,
            "batches_deferred": 0,
            "batches_failed": 0,
            "batches_handed_back": 0,
            "expired": 0,
        }
        stats["expired"] = await asyncio.to_thread(
            self._hub.expire_stale, ts, all_workspaces=self._all_workspaces
        )
        stats["reminders_fired"] = await self._process_due_reminders(ts)
        try:
            stats["digests_run"] = await process_due_digests(
                ts,
                hub=self._hub,
                task_board_store=self._task_board_store,
                conversation_store=self._conversation_store,
                permission_store=self._permission_store,
                project_store=self._project_store,
                inbox_item_store=self._inbox_item_store,
                user_preferences_store=self._user_preferences_store,
                owned_hosts=self._owned_hosts,
                all_workspaces=self._all_workspaces,
            )
        except Exception:
            _logger.warning("Digest tick scan failed; continuing with wake scan", exc_info=True)

        from omnigent.server.attention.conditions import evaluate_tick_conditions
        from omnigent.server.attention.stall import (
            StallCandidateIndex,
            evaluate_stalls_and_done_unticked_tick,
        )

        if self._stall_candidates is None:
            self._stall_candidates = StallCandidateIndex()

        try:
            cond_fired, self._session_idle_cursor = await evaluate_tick_conditions(
                reminders=self._reminders,
                task_board_store=self._task_board_store,
                conversation_store=self._conversation_store,
                permission_store=self._permission_store,
                project_store=self._project_store,
                inbox_item_store=self._inbox_item_store,
                user_preferences_store=self._user_preferences_store,
                owned_hosts=self._owned_hosts,
                target_host_key=self._target_host_key,
                now=ts,
                all_workspaces=self._all_workspaces,
                session_idle_cursor=self._session_idle_cursor,
            )
            stats["conditions_fired"] = cond_fired
        except Exception:
            _logger.warning(
                "Attention condition tick failed; continuing wake dispatch", exc_info=True
            )
        try:
            stall_stats = await evaluate_stalls_and_done_unticked_tick(
                hub=self._hub,
                task_board_store=self._task_board_store,
                project_store=self._project_store,
                conversation_store=self._conversation_store,
                permission_store=self._permission_store,
                user_preferences_store=self._user_preferences_store,
                owned_hosts=self._owned_hosts,
                target_host_key=self._target_host_key,
                now=ts,
                all_workspaces=self._all_workspaces,
                candidate_index=self._stall_candidates,
            )
            stats["stalls_enqueued"] = stall_stats["stalls_enqueued"]
            stats["done_unticked_enqueued"] = stall_stats["done_unticked_enqueued"]
        except Exception:
            _logger.warning("Attention stall tick failed; continuing wake dispatch", exc_info=True)

        grouped: dict[tuple[int, str, str], list[str]] = defaultdict(list)
        after: tuple[float, float, str] | None = None
        while len(grouped) < _MAX_OWNED_PER_TICK:
            candidates = await asyncio.to_thread(
                self._hub.list_due_wake_candidates,
                ts,
                all_workspaces=self._all_workspaces,
                limit=_SCAN_PAGE_SIZE,
                after=after,
            )
            if not candidates:
                break
            last = candidates[-1]
            after = (last.window_at, last.created_at, last.id)
            target_keys = await asyncio.to_thread(
                lambda batch: {
                    (c.workspace_id, c.target): self._target_host_key(c.workspace_id, c.target)
                    for c in batch
                },
                candidates,
            )
            owned = set(await self._owned_hosts(sorted(set(target_keys.values()))))
            for item in candidates:
                if target_keys[(item.workspace_id, item.target)] in owned:
                    key = (item.workspace_id, item.owner_id, item.target)
                    if key not in grouped and len(grouped) >= _MAX_OWNED_PER_TICK:
                        continue
                    grouped[key].append(item.id)
            if len(candidates) < _SCAN_PAGE_SIZE:
                break

        for (workspace_id, owner_id, target), ids in grouped.items():
            token, batch = await asyncio.to_thread(
                self._hub.claim_group,
                workspace_id,
                ids,
                lease_owner=self._lease_owner,
                lease_seconds=self._lease_seconds,
                now=ts,
            )
            if not batch:
                continue
            with workspace_scope(workspace_id):
                outcome = await self._deliver_batch(
                    owner_id, target, batch, token, ts, explicit_now=now
                )
            stats[outcome] += 1

        if (
            self._last_housekeeping_at is None
            or ts - self._last_housekeeping_at >= _HOUSEKEEPING_INTERVAL_SECONDS
        ):
            await self.run_housekeeping(ts)
            self._last_housekeeping_at = ts
        return stats

    async def run_housekeeping(self, now: float | None = None) -> dict[str, int]:
        ts = self._clock() if now is None else float(now)
        return await asyncio.to_thread(
            self._hub.prune_housekeeping, ts, all_workspaces=self._all_workspaces
        )

    def _batch_accepted_durably(self, session_id: str, batch_id: str) -> bool:
        """Return True only when durable session state proves runner acceptance or a live hold."""
        persisted = self._conversation_store.get_item(session_id, batch_id)
        if persisted is None:
            return False
        if persisted.response_id == PENDING_INPUT_RESPONSE_ID:
            return persisted.status != "failed"
        # On the SDK path, the user item is persisted before runner forwarding; only a
        # subsequent transcript item after it proves the runner actually accepted the wake.
        following = self._conversation_store.list_items(session_id, after=persisted.id, limit=1)
        return bool(following.data)

    async def _deliver_batch(
        self,
        owner_id: str,
        target: str,
        batch: list[Delivery],
        token: str,
        now: float,
        *,
        explicit_now: float | None = None,
    ) -> str:
        settings = await asyncio.to_thread(self._personal_settings, owner_id)

        if target == "user":
            decisions = [item for item in batch if item.urgency == "decision"]
            normals = [item for item in batch if item.urgency != "decision"]
            if normals and in_quiet_hours(now, settings):
                quiet_end = next_quiet_end(now, settings)
                await asyncio.to_thread(
                    self._hub.release,
                    [item.id for item in normals],
                    token,
                    window_at=quiet_end,
                    now=now,
                )
                if not decisions:
                    return "batches_deferred"
                batch = decisions
            return await self._deliver_user_inbox(owner_id, batch, token, now)

        session_id = target.removeprefix("session:")
        conv = await asyncio.to_thread(self._conversation_store.get_conversation, session_id)
        owned_live = await asyncio.to_thread(
            _is_owned_live_session,
            owner_id,
            conv,
            self._conversation_store,
            self._permission_store,
        )
        if not owned_live:
            return await self._handle_dead_session_batch(owner_id, session_id, batch, token, now)
        assert conv is not None

        # Re-check host affinity on fresh conversation state before posting.
        fresh_key = await asyncio.to_thread(
            lambda: host_ownership_key(
                batch[0].workspace_id, effective_host_id(self._conversation_store, conv)
            )
        )
        if fresh_key not in set(await self._owned_hosts([fresh_key])):
            await asyncio.to_thread(self._hub.release, [item.id for item in batch], token, now=now)
            return "batches_handed_back"

        # Partition stamped reclaimed batches (immutable membership) and fresh batches
        # (keeping decision and normal rows separate so stamped batches are never mixed).
        reclaimed_by_batch: dict[str, list[Delivery]] = defaultdict(list)
        fresh_decisions: list[Delivery] = []
        fresh_normals: list[Delivery] = []
        for item in batch:
            if item.batch_id:
                reclaimed_by_batch[item.batch_id].append(item)
            elif item.urgency == "decision":
                fresh_decisions.append(item)
            else:
                fresh_normals.append(item)

        # Reconcile any already-accepted reclaimed batches immediately regardless of
        # idle state or quiet hours/caps (no new post is issued).
        outcomes: list[str] = []
        pending_groups: list[tuple[str | None, list[Delivery]]] = []
        for existing_batch_id, rows in reclaimed_by_batch.items():
            accepted_prior = await asyncio.to_thread(
                self._batch_accepted_durably, session_id, existing_batch_id
            )
            if accepted_prior:
                await asyncio.to_thread(
                    self._hub.finalize,
                    [r.id for r in rows],
                    token,
                    True,
                    batch_id=existing_batch_id,
                    now=now,
                    on_delivered=lambda sess, delivered: (
                        self._reminders.on_deliveries_finalized_in_session(
                            sess, delivered, now=now
                        )
                    ),
                )
                outcomes.append("batches_delivered")
            else:
                pending_groups.append((existing_batch_id, rows))
        if fresh_decisions:
            pending_groups.append((None, fresh_decisions))
        if fresh_normals:
            pending_groups.append((None, fresh_normals))

        if not pending_groups:
            return "batches_delivered"

        state, runner_online = await self._true_state(conv)
        if state != "idle":
            all_ids = [r.id for _, rows in pending_groups for r in rows]
            await asyncio.to_thread(self._hub.release, all_ids, token, now=now)
            return "batches_delivered" if "batches_delivered" in outcomes else "batches_deferred"

        # Gate and dispatch each outgoing group independently so every normal batch
        # checks wake caps against previously delivered batches and stamped groups
        # keep their exact membership.
        for existing_batch_id, rows in pending_groups:
            has_normal = any(item.urgency != "decision" for item in rows)
            row_ids = [item.id for item in rows]
            if has_normal:
                if runner_online is False:
                    await asyncio.to_thread(self._hub.release, row_ids, token, now=now)
                    outcomes.append("batches_deferred")
                    continue
                slot = max(item.window_at for item in rows)
                quiet_now = in_quiet_hours(now, settings)
                caps_pass = (
                    False
                    if quiet_now
                    else await asyncio.to_thread(
                        self._hub.caps_ok, owner_id, target, slot, settings
                    )
                )
                if quiet_now or not caps_pass:
                    deferred = await asyncio.to_thread(
                        self._hub.next_eligible_slot, owner_id, target, slot, now, settings
                    )
                    await asyncio.to_thread(
                        self._hub.release, row_ids, token, window_at=deferred, now=now
                    )
                    outcomes.append("batches_deferred")
                    continue

            outcomes.append(
                await self._dispatch_session_group(
                    owner_id,
                    session_id,
                    rows,
                    token,
                    settings,
                    now,
                    explicit_now=explicit_now,
                    existing_batch_id=existing_batch_id,
                )
            )

        if "batches_delivered" in outcomes:
            return "batches_delivered"
        if "batches_handed_back" in outcomes:
            return "batches_handed_back"
        if "batches_deferred" in outcomes and "batches_failed" not in outcomes:
            return "batches_deferred"
        return "batches_failed"

    async def _dispatch_session_group(
        self,
        owner_id: str,
        session_id: str,
        rows: list[Delivery],
        token: str,
        settings: PersonalAttentionSettings,
        now: float,
        *,
        explicit_now: float | None,
        existing_batch_id: str | None,
    ) -> str:
        ids = [item.id for item in rows]
        batch_id = existing_batch_id or uuid.uuid4().hex
        prep_now = self._clock() if explicit_now is None else float(explicit_now)

        prepared_rows = await asyncio.to_thread(
            self._hub.prepare_dispatch,
            ids,
            token,
            batch_id,
            lease_seconds=self._lease_seconds,
            now=prep_now,
        )
        if not prepared_rows:
            return "batches_handed_back"

        prepared_ids = [item.id for item in prepared_rows]
        slot = max(item.window_at for item in prepared_rows)
        text = format_wake_batch(prepared_rows, slot, settings.timezone)
        request = PeerSweeper._synthetic_request(session_id, self._app, runtime_notice=True)
        request.state.require_owner = True
        body = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
                "delivery_mode": "queue",
                "stable_id": batch_id,
            },
        )
        uncertain = False
        try:
            ack = await self._post_event(
                request,
                session_id,
                body,
                acting_user_id=owner_id,
            )
        except WrongReplicaError:
            await asyncio.to_thread(
                self._hub.release,
                prepared_ids,
                token,
                clear_batch_id=existing_batch_id is None,
                now=now,
            )
            return "batches_handed_back"
        except OmnigentError as exc:
            _logger.warning(
                "Attention wake rejected for %s (%s): %s",
                session_id,
                exc.code,
                exc.message,
            )
            uncertain = exc.code not in {
                ErrorCode.RUNNER_UNAVAILABLE,
                ErrorCode.CONFLICT,
                ErrorCode.FORBIDDEN,
                ErrorCode.UNAUTHORIZED,
                ErrorCode.INVALID_INPUT,
            }
            ack = {}
        except Exception:
            _logger.warning(
                "Attention wake post failed for %s; preserving batch_id %s for reconciliation",
                session_id,
                batch_id,
                exc_info=True,
            )
            uncertain = True
            ack = {}

        accepted = isinstance(ack, dict) and (
            ack.get("forwarded") is True
            or (ack.get("queued") is True and bool(ack.get("pending_id")))
        )
        await asyncio.to_thread(
            self._hub.finalize,
            prepared_ids,
            token,
            accepted,
            batch_id=batch_id,
            preserve_batch_id=not accepted and uncertain,
            now=now,
            on_delivered=(
                (
                    lambda sess, delivered: self._reminders.on_deliveries_finalized_in_session(
                        sess, delivered, now=now
                    )
                )
                if accepted
                else None
            ),
        )
        return "batches_delivered" if accepted else "batches_failed"

    async def _deliver_user_inbox(
        self,
        owner_id: str,
        batch: list[Delivery],
        token: str,
        now: float,
    ) -> str:
        ids = [item.id for item in batch]
        if self._inbox_item_store is None:
            await asyncio.to_thread(self._hub.finalize, ids, token, False, now=now)
            return "batches_failed"
        chunks = split_user_inbox_batches(batch)
        delivered_any = False
        failed_ids: list[str] = []
        for chunk, _title, _body_md in chunks:
            chunk_ids = [item.id for item in chunk]
            if failed_ids:
                failed_ids.extend(chunk_ids)
                continue
            batch_id = uuid.uuid4().hex
            try:
                changed = await asyncio.to_thread(
                    self._hub.finalize_user_inbox_chunk,
                    chunk_ids,
                    token,
                    batch_id=batch_id,
                    inbox_item_store=self._inbox_item_store,
                    owner_id=owner_id,
                    now=now,
                    on_delivered=lambda sess, delivered: (
                        self._reminders.on_deliveries_finalized_in_session(
                            sess, delivered, now=now
                        )
                    ),
                )
            except Exception:
                _logger.warning("Attention user Inbox post failed for %s", owner_id, exc_info=True)
                failed_ids.extend(chunk_ids)
                continue
            if changed > 0:
                delivered_any = True
        if failed_ids:
            await asyncio.to_thread(self._hub.finalize, failed_ids, token, False, now=now)
            return "batches_failed" if not delivered_any else "batches_delivered"
        return "batches_delivered" if delivered_any else "batches_handed_back"

    async def _handle_dead_session_batch(
        self,
        owner_id: str,
        session_id: str,
        batch: list[Delivery],
        token: str,
        now: float,
    ) -> str:
        ids = [item.id for item in batch]
        successor = await asyncio.to_thread(
            follow_successor,
            self._conversation_store,
            session_id,
            owner=owner_id,
            permission_store=self._permission_store,
        )
        if successor is not None and successor != session_id:
            await asyncio.to_thread(
                self._hub.release, ids, token, new_target=f"session:{successor}", now=now
            )
            return "batches_deferred"

        any_moved = False
        any_failed = False
        for item in batch:
            resolved: str | None = None
            if item.ref:
                resolved = await asyncio.to_thread(
                    resolve_star_target,
                    owner_id,
                    item.ref,
                    task_board_store=self._task_board_store,
                    project_store=self._project_store,
                    conversation_store=self._conversation_store,
                    permission_store=self._permission_store,
                )
            if resolved is not None and resolved != session_id:
                await asyncio.to_thread(
                    self._hub.release, [item.id], token, new_target=f"session:{resolved}", now=now
                )
                any_moved = True
            else:
                try:
                    changed = await asyncio.to_thread(
                        self._hub.fail_leased,
                        [item.id],
                        token,
                        now=now,
                        inbox_item_store=self._inbox_item_store,
                        inbox_owner_id=owner_id,
                        inbox_title="Attention delivery failed: target session closed",
                        inbox_body_md=(
                            f"Delivery `{item.id}` ({item.kind}) could not reach "
                            f"`session:{session_id}` because it is archived with no successor.\n\n"
                            f"{item.text}"
                        ),
                        inbox_dedupe_key=f"dead-target:delivery:{item.id}",
                    )
                    if changed:
                        any_failed = True
                except Exception:
                    _logger.warning(
                        "Could not fail dead-target delivery %s with Inbox notice; deferring",
                        item.id,
                        exc_info=True,
                    )
                    # Release with backoff rather than finalize(False) so a transient Inbox
                    # failure on the final attempt never drops the dead-target notice.
                    await asyncio.to_thread(
                        self._hub.release,
                        [item.id],
                        token,
                        next_attempt_at=now + 60.0,
                        now=now,
                    )
                    any_failed = True
        return "batches_failed" if any_failed and not any_moved else "batches_deferred"
