"""Child-session context pressure: self-checkpoint steers and anomaly notices."""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import ConversationStore, LabelGroupChange
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

CHILD_CONTEXT_PREFIX = "omnigent.child_context."
CHECKPOINT_ROUND_LABEL = f"{CHILD_CONTEXT_PREFIX}checkpoint_round"
COMPACTIONS_LABEL = f"{CHILD_CONTEXT_PREFIX}compactions"
COMPACTION_ITEMS_LABEL = f"{CHILD_CONTEXT_PREFIX}compaction_items"
LOOP_STAMPS_LABEL = f"{CHILD_CONTEXT_PREFIX}compaction_stamps"
LOOP_NOTIFIED_LABEL = f"{CHILD_CONTEXT_PREFIX}loop_notified"
OVER_LINE_ROUND_LABEL = f"{CHILD_CONTEXT_PREFIX}over_line_round"
DEATH_MARKER_LABEL = f"{CHILD_CONTEXT_PREFIX}death_marker"

CHECKPOINT_RATIO_NUMERATOR = 9
CHECKPOINT_RATIO_DENOMINATOR = 10
COMPACTION_LOOP_WINDOW_S = 600
COMPACTION_LOOP_MIN = 3
LOOP_STAMP_LIMIT = 8

_TOKEN_LABEL = "omnigent.last_context_tokens"
_WINDOW_LABEL = "omnigent.last_context_window"
_LIMIT_LABEL = "omnigent.last_auto_compact_token_limit"

SignalKind = Literal["checkpoint", "over_line", "compaction_loop", "death_near_line"]
PostEvent = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class ChildContextSignal:
    """One child context-pressure action observed for one context round."""

    kind: SignalKind
    marker: str
    round: int
    tokens: int | None
    line: int | None
    detail: str | None = None


def _label_int(value: str | None, minimum: int = 0) -> int | None:
    if value is None or not value.isascii() or not value.isdecimal():
        return None
    number = int(value)
    return number if number >= minimum else None


def child_context_line(labels: Mapping[str, str]) -> int | None:
    """Return min(context_window, auto_compact_token_limit), or the known side."""
    window = _label_int(labels.get(_WINDOW_LABEL), 1)
    limit = _label_int(labels.get(_LIMIT_LABEL), 1)
    if window is not None and limit is not None:
        return min(window, limit)
    return window if window is not None else limit


def _crossed_checkpoint(tokens: int, line: int) -> bool:
    return tokens * CHECKPOINT_RATIO_DENOMINATOR >= line * CHECKPOINT_RATIO_NUMERATOR


def child_near_line(labels: Mapping[str, str]) -> bool:
    """Whether the child has reached 90 percent of its context line."""
    line = child_context_line(labels)
    tokens = _label_int(labels.get(_TOKEN_LABEL))
    return line is not None and tokens is not None and _crossed_checkpoint(tokens, line)


def _parse_stamps(raw: str | None) -> list[int]:
    if not raw:
        return []
    stamps: list[int] = []
    for part in raw.split(","):
        value = _label_int(part.strip())
        if value is not None:
            stamps.append(value)
    return sorted(stamps)


def _parse_items_marker(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    count, separator, last_at = raw.partition(":")
    if not separator:
        return None
    count_value = _label_int(count)
    last_value = _label_int(last_at)
    if count_value is None or last_value is None:
        return None
    return count_value, last_value


def observe_child_context(
    conv: Conversation,
    current_labels: Mapping[str, str],
    labels: Mapping[str, str],
    conversation_store: ConversationStore,
    *,
    tokens_observed: bool,
    now: int | None = None,
) -> tuple[dict[str, str], set[str], list[ChildContextSignal]]:
    """Update child context state labels and list due actions for one usage reading."""
    updates: dict[str, str] = {}
    deletes: set[str] = set()
    signals: list[ChildContextSignal] = []
    if not tokens_observed:
        return updates, deletes, signals

    before_tokens = _label_int(current_labels.get(_TOKEN_LABEL))
    tokens = _label_int(labels.get(_TOKEN_LABEL))
    line = child_context_line(labels)
    if tokens is None or line is None:
        return updates, deletes, signals

    stats = None
    try:
        stats = conversation_store.get_compaction_stats(conv.id)
    except Exception:
        _logger.warning("Could not read child compaction stats for %s", conv.id, exc_info=True)
    items_compacted = 0
    if stats is not None:
        marker = f"{stats.count}:{stats.last_compaction_at or 0}"
        stored_raw = current_labels.get(COMPACTION_ITEMS_LABEL)
        if stored_raw is None:
            updates[COMPACTION_ITEMS_LABEL] = marker
        elif stored_raw != marker:
            stored = _parse_items_marker(stored_raw)
            updates[COMPACTION_ITEMS_LABEL] = marker
            if stored is None:
                items_compacted = 1
            elif stats.count > stored[0]:
                items_compacted = stats.count - stored[0]
            elif (stats.last_compaction_at or 0) > stored[1]:
                items_compacted = 1

    token_dropped = (
        before_tokens is not None and before_tokens * 2 >= line and tokens * 2 < before_tokens
    )
    new_compactions = max(items_compacted, 1 if token_dropped else 0)
    round_count = _label_int(current_labels.get(COMPACTIONS_LABEL)) or 0
    if new_compactions:
        round_count += new_compactions
        updates[COMPACTIONS_LABEL] = str(round_count)

    clock = now_epoch() if now is None else now
    stamps = [
        stamp
        for stamp in _parse_stamps(current_labels.get(LOOP_STAMPS_LABEL))
        if clock - stamp <= COMPACTION_LOOP_WINDOW_S
    ]
    if new_compactions:
        stamps.extend([clock] * min(new_compactions, LOOP_STAMP_LIMIT))
        stamps = stamps[-LOOP_STAMP_LIMIT:]
    previous_stamps = _parse_stamps(current_labels.get(LOOP_STAMPS_LABEL))
    if stamps != previous_stamps:
        if stamps:
            updates[LOOP_STAMPS_LABEL] = ",".join(str(stamp) for stamp in stamps)
        elif LOOP_STAMPS_LABEL in current_labels:
            deletes.add(LOOP_STAMPS_LABEL)

    loop_active = len(stamps) >= COMPACTION_LOOP_MIN
    loop_notified = current_labels.get(LOOP_NOTIFIED_LABEL) == "1"
    if not loop_active and loop_notified:
        deletes.add(LOOP_NOTIFIED_LABEL)
    elif loop_active and not loop_notified:
        signals.append(
            ChildContextSignal(
                kind="compaction_loop",
                marker="1",
                round=round_count,
                tokens=tokens,
                line=line,
            )
        )

    if conv.live_status != "failed" and _crossed_checkpoint(tokens, line):
        if current_labels.get(CHECKPOINT_ROUND_LABEL) != str(round_count):
            signals.append(
                ChildContextSignal(
                    kind="checkpoint",
                    marker=str(round_count),
                    round=round_count,
                    tokens=tokens,
                    line=line,
                )
            )

    limit_absent = _label_int(labels.get(_LIMIT_LABEL), 1) is None
    was_over = before_tokens is not None and before_tokens >= line
    if tokens >= line and not new_compactions and (limit_absent or was_over):
        if current_labels.get(OVER_LINE_ROUND_LABEL) != str(round_count):
            signals.append(
                ChildContextSignal(
                    kind="over_line",
                    marker=str(round_count),
                    round=round_count,
                    tokens=tokens,
                    line=line,
                )
            )
    return updates, deletes, signals


def signal_for_child_death(
    conv: Conversation, *, detail: str | None = None
) -> ChildContextSignal | None:
    """Build the near-line failure signal for a child that disconnected or failed."""
    if (
        conv.parent_conversation_id is None
        or conv.archived
        or is_session_closed(conv.labels, conv.title)
    ):
        return None
    labels = conv.labels
    line = child_context_line(labels)
    tokens = _label_int(labels.get(_TOKEN_LABEL))
    if line is None or tokens is None or not _crossed_checkpoint(tokens, line):
        return None
    round_count = _label_int(labels.get(COMPACTIONS_LABEL)) or 0
    marker = f"{round_count}:{tokens}"
    if labels.get(DEATH_MARKER_LABEL) == marker:
        return None
    if detail is None:
        code = labels.get("omnigent.last_task_error_code")
        message = labels.get("omnigent.last_task_error_message")
        if code and message:
            detail = f"{code}: {message}"
        elif code or message:
            detail = code or message
    return ChildContextSignal(
        kind="death_near_line",
        marker=marker,
        round=round_count,
        tokens=tokens,
        line=line,
        detail=detail,
    )


def _subject(conv: Conversation) -> str:
    title = conv.title.strip() if isinstance(conv.title, str) else ""
    return f"Child session {conv.id} ({title})" if title else f"Child session {conv.id}"


def checkpoint_notice_text(tokens: int, line: int) -> str:
    percent = 100 * tokens // line if line else 0
    return (
        f"[System: context checkpoint] This session is at {percent}% of its context line "
        f"({tokens} of {line} tokens). Before continuing, write your resume point (where you "
        "are, the next step, unfinished items) into your pretask Updates, then make a pathspec "
        "commit and push it (git add -- <paths>, never git add -A). This notice is sent once "
        "per crossing."
    )


def over_line_notice_text(conv: Conversation, tokens: int, line: int) -> str:
    return (
        f"[System: child context anomaly] {_subject(conv)} is past its compaction line "
        f"({tokens} of {line} tokens) and did not compact (compaction off or failed). Check "
        "it before its context overflows."
    )


def compaction_loop_notice_text(
    conv: Conversation, count: int, tokens: int | None, line: int | None
) -> str:
    usage = f" at {tokens} of {line} tokens" if tokens is not None and line is not None else ""
    minutes = COMPACTION_LOOP_WINDOW_S // 60
    return (
        f"[System: child context anomaly] {_subject(conv)} compacted {count} times within "
        f"{minutes} minutes (compaction loop){usage}. Check it; repeated compaction may stall "
        "its work."
    )


def death_notice_text(conv: Conversation, signal: ChildContextSignal) -> str:
    usage = (
        f" at {signal.tokens} of {signal.line} tokens"
        if signal.tokens is not None and signal.line is not None
        else ""
    )
    failure = f" (failure: {signal.detail})" if signal.detail else ""
    return (
        f"[System: child context anomaly] {_subject(conv)} disconnected or failed near its "
        f"compaction line{usage}{failure}. Its work may be uncheckpointed."
    )


# custom-lint: disable-next=workspace-scoped-cache -- keyed by app-owned ConversationStore
_child_context_notices: weakref.WeakKeyDictionary[Any, weakref.ReferenceType[Any]] = (
    weakref.WeakKeyDictionary()
)


def register_child_context_notices(
    conversation_store: Any, notices: ChildContextNotices | None
) -> None:
    """Bind or clear the notices service that belongs to one app's store."""
    try:
        if notices is None:
            _child_context_notices.pop(conversation_store, None)
        else:
            _child_context_notices[conversation_store] = weakref.ref(notices)
    except TypeError:
        pass


def child_context_notices_for(conversation_store: Any) -> ChildContextNotices | None:
    """Return the live notices service registered for a store, if any."""
    try:
        reference = _child_context_notices.get(conversation_store)
    except TypeError:
        return None
    return reference() if reference is not None else None


class ChildContextNotices:
    """Deliver one-shot checkpoint steers and mother anomaly notices."""

    def __init__(
        self,
        *,
        conversation_store: ConversationStore,
        owner_for: Callable[[Conversation], str | None],
        post_event: PostEvent,
        owns: Callable[[Conversation], bool] | None = None,
    ) -> None:
        self._store = conversation_store
        self._owner_for = owner_for
        self._post = post_event
        self._owns = owns
        self._app: Any = None
        self._deliveries: dict[tuple[int, str, str, str], asyncio.Task[None]] = {}

    async def start(self, app: Any) -> None:
        self._app = app

    async def shutdown(self) -> None:
        tasks = list(self._deliveries.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._deliveries.clear()

    def mark_due(self, session_id: str, signals: list[ChildContextSignal]) -> None:
        """Schedule one delivery per new signal; repeated readings dedupe in flight."""
        for signal in signals:
            key = (current_workspace_id(), session_id, signal.kind, signal.marker)
            if key in self._deliveries:
                continue
            try:
                task = asyncio.create_task(
                    self._deliver(key, signal), name=f"child-context-{signal.kind}"
                )
            except RuntimeError:
                return
            self._deliveries[key] = task
            task.add_done_callback(lambda done, key=key: self._done(key, done))

    def _done(self, key: tuple[int, str, str, str], task: asyncio.Task[None]) -> None:
        if self._deliveries.get(key) is task:
            self._deliveries.pop(key, None)

    async def _deliver(self, key: tuple[int, str, str, str], signal: ChildContextSignal) -> None:
        workspace, session_id, kind, _marker = key
        try:
            with workspace_scope(workspace):
                await self.deliver(session_id, signal)
        except Exception:
            _logger.warning(
                "Child context %s delivery failed for %s", kind, session_id, exc_info=True
            )

    async def deliver(self, session_id: str, signal: ChildContextSignal) -> None:
        """Attempt one delivery and mark its state label only when forwarded."""
        conv = await asyncio.to_thread(self._store.get_conversation, session_id)
        if conv is None or conv.archived or is_session_closed(conv.labels, conv.title):
            return
        labels = conv.labels
        if signal.kind == "checkpoint":
            if conv.live_status == "failed":
                return
            line = child_context_line(labels)
            tokens = _label_int(labels.get(_TOKEN_LABEL))
            round_now = str(_label_int(labels.get(COMPACTIONS_LABEL)) or 0)
            if line is None or tokens is None or not _crossed_checkpoint(tokens, line):
                return
            if round_now != signal.marker or labels.get(CHECKPOINT_ROUND_LABEL) == signal.marker:
                return
            target = conv
            text = checkpoint_notice_text(tokens, line)
            marker_key, marker_value = CHECKPOINT_ROUND_LABEL, signal.marker
        else:
            parent_id = conv.parent_conversation_id
            if parent_id is None:
                return
            parent = await asyncio.to_thread(self._store.get_conversation, parent_id)
            if parent is None or parent.archived or is_session_closed(parent.labels, parent.title):
                return
            if self._owns is not None and not self._owns(parent):
                return
            if signal.kind == "over_line":
                line = child_context_line(labels)
                tokens = _label_int(labels.get(_TOKEN_LABEL))
                round_now = str(_label_int(labels.get(COMPACTIONS_LABEL)) or 0)
                if line is None or tokens is None or tokens < line or round_now != signal.marker:
                    return
                if labels.get(OVER_LINE_ROUND_LABEL) == signal.marker:
                    return
                text = over_line_notice_text(conv, tokens, line)
                marker_key, marker_value = OVER_LINE_ROUND_LABEL, signal.marker
            elif signal.kind == "compaction_loop":
                if labels.get(LOOP_NOTIFIED_LABEL) == "1":
                    return
                recent = [
                    stamp
                    for stamp in _parse_stamps(labels.get(LOOP_STAMPS_LABEL))
                    if now_epoch() - stamp <= COMPACTION_LOOP_WINDOW_S
                ]
                if len(recent) < COMPACTION_LOOP_MIN:
                    return
                text = compaction_loop_notice_text(conv, len(recent), signal.tokens, signal.line)
                marker_key, marker_value = LOOP_NOTIFIED_LABEL, "1"
            else:
                if labels.get(DEATH_MARKER_LABEL) == signal.marker:
                    return
                if not child_near_line(labels):
                    return
                text = death_notice_text(conv, signal)
                marker_key, marker_value = DEATH_MARKER_LABEL, signal.marker
            target = parent
        owner = await asyncio.to_thread(self._owner_for, target)
        from omnigent.server.peer_sweeper import PeerSweeper

        result = await self._post(
            PeerSweeper._synthetic_request(target.id, self._app, runtime_notice=True),
            target.id,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": text}]},
            ),
            acting_user_id=owner,
        )
        if isinstance(result, dict) and result.get("forwarded") is True:
            await asyncio.to_thread(self._mark_delivered, session_id, marker_key, marker_value)

    def _mark_delivered(self, session_id: str, key: str, value: str) -> None:
        def apply(labels: dict[str, str]) -> LabelGroupChange:
            current = labels.get(key)
            if current == value:
                return LabelGroupChange({}, set())
            if key in (CHECKPOINT_ROUND_LABEL, OVER_LINE_ROUND_LABEL):
                current_round = _label_int(current)
                incoming_round = _label_int(value)
                if (
                    current_round is not None
                    and incoming_round is not None
                    and current_round > incoming_round
                ):
                    return LabelGroupChange({}, set())
            return LabelGroupChange({key: value}, set())

        self._store.mutate_label_group(session_id, "omnigent.", apply)


async def note_child_failure(
    conversation_store: ConversationStore, child_id: str, *, detail: str | None = None
) -> None:
    """Emit the near-line death signal for a child that failed or lost its runner."""
    try:
        conv = await asyncio.to_thread(conversation_store.get_conversation, child_id)
    except Exception:
        _logger.warning("Could not read child %s for failure anomaly", child_id, exc_info=True)
        return
    if conv is None:
        return
    signal = signal_for_child_death(conv, detail=detail)
    if signal is None:
        return
    notices = child_context_notices_for(conversation_store)
    if notices is not None:
        notices.mark_due(child_id, [signal])
