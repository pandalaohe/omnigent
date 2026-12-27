"""Read-only evidence for the Agents rail. Never feeds session scheduling."""

from __future__ import annotations

import json
import time
from functools import cached_property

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
from omnigent.stores.conversation_store import runner_seen_is_fresh
from omnigent.util.session_lifecycle import is_session_closed
from omnigent.util.uuid import parse_uuid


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
    """One lazy queue snapshot per page, only if an explicit test wait needs it."""

    def __init__(self, visible: list[Conversation] | None = None) -> None:
        self.visible = {child.id: child for child in visible or [] if not child.archived}
        self.observed_at_ms = time.time_ns() // 1_000_000
        self.now = self.observed_at_ms // 1000

    @cached_property
    def _runs(self) -> dict[tuple[str, str], TestRunView | None]:
        runs: dict[tuple[str, str], TestRunView | None] = {}
        for environment in read_test_environments(resolve_data_dir(), now=self.now):
            if environment.state == "live":
                for run in environment.runs:
                    key = (environment.id, run.id)
                    runs[key] = run if key not in runs else None
        return runs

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
        raw = conv.labels.get(WAIT_TEST_KEY)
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
        run = self._runs.get((binding[1], binding[2]))
        # The requesting viewer already sees conv. Never surface any evidence
        # for runs with another owner, missing linkage or ambiguous identity.
        if run and run.session and parse_uuid(run.session) == conv.id:
            result.test = run.status
            result.state = "testing" if run.status == "running" else "test-queued"
            if run.status == "queued" and run.rank is not None:
                result.ahead = run.rank - 1
        return result

    def project(
        self, conv: Conversation, row: ChildSessionSummary, latest: ConversationItem | None
    ) -> ChildDisplayActivity:
        """Resolve only current, independently observable activity."""
        from omnigent.server.child_reply_wait import reply_target, reply_wait_for
        from omnigent.server.routes._sessions.common import (
            _session_background_task_count_cache,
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
        if conv.archived or is_session_closed(conv.labels, conv.title):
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
            if wait:
                result.test = wait.test
                result.ahead = wait.ahead
            return result
        if wait:
            return wait
        if live == "waiting":
            result.state = "waiting"
            return result
        if pending_inputs.has_pending(conv.id):
            result.state = "queued"
            return result
        if (
            row.busy
            or row.pending_elicitations_count
            or conv.pending_elicitation_count
            or live not in (None, "idle")
        ):
            return result
        if (
            conv.background_work_running
            or _session_background_task_count_cache.get(conv.id)
            or conv.task_board_shell_count
        ):
            result.state = "waiting"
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
