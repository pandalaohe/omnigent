"""Read-only evidence for the Agents rail. Never feeds session scheduling."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from functools import cached_property
from typing import Literal

from omnigent.entities import Conversation
from omnigent.entities.conversation import ConversationItem, MessageData
from omnigent.entities.subagent_terminal import (
    EMPTY_SUBAGENT_RESULT_ITEM,
    RESULT_IDENTITY_LABEL_PREFIX,
    SUBAGENT_DISPATCH_ID_LABEL_KEY,
    SUBAGENT_RESULT_ITEM_LABEL_KEY,
    TERMINAL_IDENTITY_LABEL_PREFIX,
)
from omnigent.runtime import pending_elicitations, pending_inputs
from omnigent.server import test_environments as _test_environments
from omnigent.server.admin_list import resolve_data_dir
from omnigent.server.schemas import ChildDisplayActivity, ChildSessionSummary
from omnigent.server.test_environments import TestRunView, read_test_environments
from omnigent.session_wait import (
    WAIT_SPEC_KEY,
    WAIT_STATE_KEY,
    WAIT_TEST_KEY,
    decode_wait_spec,
    decode_wait_state,
)
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY, runner_seen_is_fresh
from omnigent.util.session_lifecycle import is_session_closed
from omnigent.util.uuid import parse_uuid


def _ahead_from_rank(rank: int | None) -> int | None:
    return rank - 1 if type(rank) is int and rank >= 1 else None


def _hold_state(raw: str) -> Literal["queued", "releasing"] | None:
    parts = raw.split("@")
    if len(parts) >= 2 and parts[1]:
        if parts[0] == "releasing":
            return "releasing"
        if parts[0] == "queued":
            return "queued"
    return None


def _startup_queue_reason(
    conv: Conversation,
) -> Literal["host_load", "pool_full", "releasing"] | None:
    from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
    from omnigent.server.host_load_queue import presentation
    from omnigent.server.session_choice import SLOT_LABEL

    hold = presentation(conv)
    if not isinstance(hold, dict):
        return None
    if hold.get("state") == "releasing":
        return "releasing"
    host_state = _hold_state(conv.labels.get(HOST_LOAD_LABEL, ""))
    slot_state = _hold_state(conv.labels.get(SLOT_LABEL, ""))
    if host_state == "releasing" or slot_state == "releasing":
        return "releasing"
    if host_state == "queued":
        return "host_load"
    if slot_state == "queued":
        return "pool_full"
    reason = hold.get("reason")
    if reason == "host_load":
        return "host_load"
    if reason == "pool_full":
        return "pool_full"
    return None


def _has_background_work(conv: Conversation) -> bool:
    from omnigent.server.routes._sessions.common import _session_background_task_count_cache

    return bool(
        conv.background_work_running
        or _session_background_task_count_cache.get(conv.id)
        or conv.task_board_shell_count
        or (
            conv.task_board_liveness is not None and conv.task_board_liveness.state == "background"
        )
    )


@dataclass(frozen=True)
class _TestSnapshotIndex:
    by_key: dict[tuple[str, str], TestRunView | None]
    by_session: dict[str, TestRunView | None]
    incomplete: bool = False


def _delivered(conv: Conversation, latest: ConversationItem | None) -> bool:
    """Require the current dispatch, latest actual result and its drain receipt."""
    labels = conv.labels
    dispatch = labels.get(SUBAGENT_DISPATCH_ID_LABEL_KEY)
    result_item = labels.get(SUBAGENT_RESULT_ITEM_LABEL_KEY)
    empty_result = result_item == f"{dispatch}:completed:{EMPTY_SUBAGENT_RESULT_ITEM}"
    if (
        not dispatch
        or labels.get("omnigent.subagent.terminal_status") != "completed"
        or labels.get("omnigent.subagent.delivered_id") != dispatch
        or (
            empty_result
            and latest is not None
            and latest.id != labels.get(TERMINAL_IDENTITY_LABEL_PREFIX + "input_id")
        )
        or (
            not empty_result
            and (
                latest is None
                or not isinstance(latest.data, MessageData)
                or latest.data.role != "assistant"
                or latest.data.is_meta
                or latest.data.interrupted
                or latest.data.phase not in (None, "final_answer")
                or latest.status != "completed"
                or not latest.data.content
                or result_item != f"{dispatch}:completed:{latest.id}"
            )
        )
    ):
        return False
    # For native turns both identity records have to describe the same input.
    for field in ("turn_id", "input_id", "input_generation", "event_kind"):
        if labels.get(TERMINAL_IDENTITY_LABEL_PREFIX + field) != labels.get(
            RESULT_IDENTITY_LABEL_PREFIX + field
        ):
            return False
    return (
        labels.get(TERMINAL_IDENTITY_LABEL_PREFIX + "event_kind") == "turn_terminal"
        and bool(labels.get(TERMINAL_IDENTITY_LABEL_PREFIX + "turn_id"))
        and bool(labels.get(TERMINAL_IDENTITY_LABEL_PREFIX + "input_id"))
    )


class ChildDisplay:
    """One lazy queue snapshot per page, shared by explicit and unbound test waits."""

    def __init__(
        self,
        visible: list[Conversation] | None = None,
        *,
        authorized_session_ids: set[str] | frozenset[str] | None = None,
    ) -> None:
        self.visible = {child.id: child for child in visible or [] if not child.archived}
        if authorized_session_ids is not None:
            self._authorized_unbound: frozenset[str] = frozenset(authorized_session_ids)
        elif visible is not None:
            self._authorized_unbound = frozenset(self.visible)
        else:
            # Fail closed: unbound test observations require explicit viewer visibility.
            self._authorized_unbound = frozenset()
        self.observed_at_ms = time.time_ns() // 1_000_000
        self.now = self.observed_at_ms // 1000

    @cached_property
    def _test_index(self) -> _TestSnapshotIndex:
        if read_test_environments is _test_environments.read_test_environments:
            snapshot_read = _test_environments.read_test_environments_snapshot(
                resolve_data_dir(), now=self.now
            )
            environments = snapshot_read.environments
            incomplete = snapshot_read.files_truncated
            unranked_by_env = snapshot_read.unranked_queued
        else:
            environments = read_test_environments(resolve_data_dir(), now=self.now)
            incomplete = False
            unranked_by_env = {}
        by_key: dict[tuple[str, str], TestRunView | None] = {}
        unbound_by_key: dict[tuple[str, str], TestRunView | None] = {}
        session_ambiguous: set[str] = set()

        def _record_run(
            table: dict[tuple[str, str], TestRunView | None], env_id: str, run: TestRunView
        ) -> None:
            key = (env_id, run.id)
            if key not in table:
                table[key] = run
                return
            prior = table[key]
            table[key] = None
            if table is unbound_by_key:
                for candidate in (prior, run):
                    if candidate and candidate.session:
                        session_id = parse_uuid(candidate.session)
                        if session_id is not None:
                            session_ambiguous.add(session_id)

        for environment in environments:
            if environment.state != "live":
                continue
            parsed_running = 0
            parsed_queued = 0
            for run in environment.runs:
                if run.status == "running":
                    parsed_running += 1
                elif run.status == "queued":
                    parsed_queued += 1
                _record_run(by_key, environment.id, run)
                _record_run(unbound_by_key, environment.id, run)
            for run in unranked_by_env.get(environment.id, ()):
                parsed_queued += 1
                _record_run(unbound_by_key, environment.id, run)
            if parsed_running < environment.running or parsed_queued < environment.queued:
                incomplete = True
        by_session: dict[str, TestRunView | None] = dict.fromkeys(session_ambiguous)
        for run in unbound_by_key.values():
            if run is None or not run.session:
                continue
            session_id = parse_uuid(run.session)
            if session_id is None:
                continue
            by_session[session_id] = run if session_id not in by_session else None
        return _TestSnapshotIndex(by_key=by_key, by_session=by_session, incomplete=incomplete)

    def _unbound_test(
        self, conv: Conversation, row: ChildSessionSummary
    ) -> ChildDisplayActivity | None:
        if row.id != conv.id or conv.id not in self._authorized_unbound:
            return None
        canonical_id = parse_uuid(conv.id)
        if canonical_id is None:
            return None
        by_session = self._test_index.by_session
        if canonical_id not in by_session:
            return None
        run = by_session[canonical_id]
        if run is None or self._test_index.incomplete:
            return ChildDisplayActivity(
                state="waiting", test="waiting", ahead=None, observed_at_ms=self.observed_at_ms
            )
        if run.status == "running":
            return ChildDisplayActivity(
                state="testing", test="running", observed_at_ms=self.observed_at_ms
            )
        if run.status == "queued":
            return ChildDisplayActivity(
                state="test-queued",
                test="queued",
                ahead=_ahead_from_rank(run.rank),
                observed_at_ms=self.observed_at_ms,
            )
        return ChildDisplayActivity(
            state="waiting", test="waiting", observed_at_ms=self.observed_at_ms
        )

    def _wait(self, conv: Conversation, row: ChildSessionSummary) -> ChildDisplayActivity | None:
        if WAIT_SPEC_KEY not in conv.labels:
            return None
        spec = decode_wait_spec(conv.labels)
        state = decode_wait_state(conv.labels)
        result = ChildDisplayActivity(state="unverified", observed_at_ms=self.observed_at_ms)
        if (
            spec is None
            or spec.session_id != conv.id
            or spec.host_id != row.host_id
            or spec.cancel_gen != conv.cancel_generation
            or spec.archive_rev != conv.archive_revision
            or (spec.deadline_at is not None and spec.deadline_at <= self.now)
            or (WAIT_STATE_KEY in conv.labels and (state is None or state.id != spec.id))
            or (
                state and state.settled_pos is not None and state.settled_pos != conv.next_position
            )
            or (
                spec.declared_running_since is not None
                and spec.declared_running_since != conv.labels.get("omnigent.running_since")
            )
            or (
                not state
                and not spec.declared_running_since
                and spec.declared_pos is not None
                and conv.next_position != spec.declared_pos
            )
        ):
            return result
        if state and state.status != "waiting":
            if state.status == "ended":
                result.state = "pending"
            return result
        result.state = "waiting"
        if WAIT_TEST_KEY not in conv.labels:
            unbound = self._unbound_test(conv, row)
            if unbound is not None:
                return unbound
            if _has_background_work(conv):
                result.background = True
            return result
        raw = conv.labels[WAIT_TEST_KEY]
        if not raw:
            return result
        try:
            binding = json.loads(raw)
        except ValueError:
            return result
        if (
            not isinstance(binding, list)
            or len(binding) != 3
            or binding[0] != spec.id
            or not all(isinstance(k, str) for k in binding)
        ):
            return result
        result.test = "waiting"
        run = self._test_index.by_key.get((binding[1], binding[2]))
        # The requesting viewer already sees conv. Never surface any evidence
        # for runs with another owner, missing linkage or ambiguous identity.
        if run and run.session and parse_uuid(run.session) == conv.id:
            result.test = run.status
            result.state = "testing" if run.status == "running" else "test-queued"
            if run.status == "queued":
                result.ahead = _ahead_from_rank(run.rank)
        return result

    def project(
        self, conv: Conversation, row: ChildSessionSummary, latest: ConversationItem | None
    ) -> ChildDisplayActivity:
        """Resolve only current, independently observable activity."""
        from omnigent.server.child_reply_wait import reply_target, reply_wait_for
        from omnigent.server.routes._sessions.common import (
            _session_blocked_on_cache,
            _session_status_cache,
        )
        from omnigent.server.routes._sessions.helpers import _live_run_supersedes_terminal

        live = _session_status_cache.get(conv.id)
        remote_active = False
        if live is None and runner_seen_is_fresh(conv.runner_last_seen, now=self.now):
            live = conv.live_status
            # Legacy summaries on another replica prefer terminal labels.
            # Leave those fields untouched but let a fresh reusable turn win.
            remote_active = _live_run_supersedes_terminal(conv, live) and not row.last_task_error
        result = ChildDisplayActivity(state="unverified", observed_at_ms=self.observed_at_ms)
        if conv.cancel_fenced_generation is not None or (
            not remote_active
            and row.current_task_status
            in {
                "killed",
                "stopped",
                "cancelled",
            }
        ):
            result.state = "cancelled"
            return result
        if (
            conv.archived
            or is_session_closed(conv.labels, conv.title)
            or bool(conv.labels.get(SUCCEEDED_BY_LABEL_KEY))
        ):
            return result
        if row.last_task_error and row.last_task_error.get("code") in {
            "runner_disconnected",
            "runner_failed_to_start",
            "runner_process_crash",
        }:
            result.state = "disconnected"
            return result
        if row.activity_unverified or row.native_activity_unverified:
            return result
        if (
            conv.runner_id
            and conv.runner_last_seen is not None
            and not runner_seen_is_fresh(conv.runner_last_seen, now=self.now)
        ):
            result.state = "disconnected"
            return result
        inbox, parent = pending_elicitations.own_liveness_for(conv.id)
        nonblocking = (
            inbox
            and live == "running"
            and all(
                isinstance(params := event.get("params"), dict)
                and (
                    params.get("target_session_id") not in (None, conv.id)
                    or params.get("async_kind") in ("question", "approval")
                )
                for event in pending_elicitations.snapshot_for(conv.id)
            )
        )
        if inbox and not nonblocking:
            result.state = "awaiting"
            return result
        result.needs_response = nonblocking
        if parent:
            result.state = "parent"
            return result
        if (row.current_task_status == "failed" and not remote_active) or live == "failed":
            result.state = "failed"
            return result
        if reply := reply_wait_for(conv, self.visible):
            result.state = reply
            result.reply_wait = True
            if reply == "peer":
                target = self.visible.get(reply_target(conv) or "")
                if target and target.parent_conversation_id == conv.parent_conversation_id:
                    result.target = target.title
            return result
        if _session_blocked_on_cache.get(conv.id, conv.blocked_on):
            result.state = "awaiting"
            return result
        wait = self._wait(conv, row)
        if live == "running" and (row.busy or remote_active):
            result.state = "working"
            test_obs = wait if wait is not None else self._unbound_test(conv, row)
            if test_obs:
                result.test = test_obs.test
                result.ahead = test_obs.ahead
            return result
        if wait is not None:
            return wait
        if row.pending_elicitations_count or conv.pending_elicitation_count:
            return result
        if queue_reason := _startup_queue_reason(conv):
            result.state = "queued"
            result.queue_reason = queue_reason
            return result
        if unbound := self._unbound_test(conv, row):
            return unbound
        if live == "waiting":
            result.state = "waiting"
            result.background = _has_background_work(conv)
            return result
        if pending_inputs.has_pending(conv.id):
            result.state = "queued"
            return result
        if row.busy or live not in (None, "idle"):
            return result
        if _has_background_work(conv):
            result.state = "waiting"
            result.background = True
            return result
        if conv.task_board_liveness and conv.task_board_liveness.state not in (
            "idle",
            "keep_warm",
        ):
            return result
        if live != "idle" and conv.live_status != "idle":
            return result
        if row.current_task_status == "completed" and _delivered(conv, latest):
            result.state = "done"
        elif (
            not conv.labels.get(SUBAGENT_DISPATCH_ID_LABEL_KEY)
            and latest is None
            and not conv.task_summary
        ):
            result.state = "idle"
        return result
