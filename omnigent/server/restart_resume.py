"""Resume a turn a host restart interrupted, without waking idle sessions.

A host restart kills every runner on that host mid-turn. The sessions that
were executing a turn then sit "relaunchable" until someone messages them:
their transcript ends on a tool output the runner never got to answer.

The server records that fact durably when it observes the runner go away
(:func:`mark_restart_resume`) and resumes the session once, on the same
runner id, when the host reconnects (:func:`restart_resume_pending` read by
the runner-connect handler). Nothing is written for a session that was idle,
so an idle session is never woken.

The resume rides the existing one-shot continuation contract: a
``resume_interrupted_turn`` session initialization with a fixed prompt and a
stable ``recovery_id``. The runner dedupes a recovery id, the marker is
consumed before the initialization is sent, and a queued user input wins over
the automatic resume (the message is the newer intent).

Only the server's own observation is stored: an in-flight live status when
the runner went away. No harness-specific state is read.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

# Durable marker; also the label key. Empty string means "no pending resume".
RESTART_RESUME_LABEL = "omnigent.restart_resume"
RESTART_RESUME_NOTICE = "[System: session resumed]"
RESTART_RESUME_PROMPT = (
    f"{RESTART_RESUME_NOTICE}\n"
    "The host restarted while your turn was still running. "
    "Continue the existing task from its current state; "
    "check any interrupted operation's outcome before repeating it."
)
# A host that restarts more often than this is not an interruption to resume.
MAX_RESTART_RESUME_AGE_S = 86400
MAX_RESTART_RESUME_ATTEMPTS = 3


@dataclass(frozen=True)
class RestartResume:
    """One pending resume, bound to the host whose restart interrupted it."""

    host_id: str
    interrupted_at: int
    attempts: int = 0
    runner_id: str | None = None

    @property
    def recovery_id(self) -> str:
        """Stable id so a duplicate dispatch resumes the turn only once."""
        return f"host-restart-{self.interrupted_at}"

    def expired(self, now: int) -> bool:
        return now - self.interrupted_at > MAX_RESTART_RESUME_AGE_S

    def failed_attempt(self) -> RestartResume:
        return replace(self, attempts=self.attempts + 1)

    def exhausted(self) -> bool:
        return self.attempts >= MAX_RESTART_RESUME_ATTEMPTS

    def dump(self) -> str:
        return json.dumps(
            {
                "host_id": self.host_id,
                "interrupted_at": self.interrupted_at,
                "attempts": self.attempts,
                "runner_id": self.runner_id,
            }
        )

    @classmethod
    def parse(cls, raw: str | None) -> RestartResume | None:
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return cls(
                host_id=str(data["host_id"]),
                interrupted_at=int(data["interrupted_at"]),
                attempts=int(data.get("attempts") or 0),
                runner_id=data.get("runner_id") or None,
            )
        except (TypeError, ValueError, KeyError):
            # A user or an older server may have written this key: ignore it.
            return None


def restart_resume_pending(
    conv: Conversation, *, host_id: str | None = None, now: int | None = None
) -> RestartResume | None:
    """
    Return the pending resume this session may still perform on its host.

    A restart replaces the runner, so the episode is matched by host, not by
    the runner id that happened to be interrupted. A closed or archived
    session, an expired episode and an exhausted attempt budget all read as
    "nothing pending".

    :param conv: Session row, with ``labels`` and ``runner_id``.
    :param host_id: The session's effective host, when the caller resolved one.
    :param now: Epoch seconds for the age check, default: the wall clock.
    :returns: The pending resume, or ``None``.
    """
    resume = RestartResume.parse((conv.labels or {}).get(RESTART_RESUME_LABEL))
    if resume is None or (host_id or conv.host_id) != resume.host_id:
        return None
    if conv.archived or is_session_closed(conv.labels, conv.title):
        return None
    if resume.expired(now if now is not None else now_epoch()) or resume.exhausted():
        return None
    return resume


def mark_restart_resume(
    store: ConversationStore,
    conv: Conversation,
    *,
    host_id: str | None = None,
    interrupted_at: int | None = None,
) -> RestartResume | None:
    """
    Remember that this session's turn was running when its runner went away.

    Idempotent per runner id: a second observation of the same interruption
    keeps the first episode. A marker written for an older interruption of a
    different runner is replaced.

    :param store: Conversation store accepting ``set_labels`` /
        ``get_session_recovery``. The host-session-recovery ledger owns a
        session with its own recovery episode, so it is left alone.
    :param conv: Session row observed mid-turn.
    :param host_id: Effective host, default: ``conv.host_id``.
    :param interrupted_at: Epoch seconds of the observation.
    :returns: The stored marker, or ``None`` when nothing was written.
    """
    host = host_id or conv.host_id
    if host is None or conv.archived or is_session_closed(conv.labels, conv.title):
        return None
    existing = RestartResume.parse((conv.labels or {}).get(RESTART_RESUME_LABEL))
    if existing is not None and existing.host_id == host:
        return existing
    if conv.parent_conversation_id is None:
        # The opt-in host recovery ledger owns an episode it can still resume.
        try:
            recovery = store.get_session_recovery(conv.id)
        except Exception:  # a ledger read failure keeps the safer duplicate
            _logger.warning("Could not read recovery ledger for %s", conv.id, exc_info=True)
        else:
            if recovery is not None and recovery.phase in {
                "active",
                "pending",
                "launching",
                "dispatching",
                "submitted",
            }:
                return None
    resume = RestartResume(
        host_id=host,
        interrupted_at=interrupted_at if interrupted_at is not None else now_epoch(),
        runner_id=conv.runner_id,
    )
    store.set_labels(conv.id, {RESTART_RESUME_LABEL: resume.dump()})
    _logger.info(
        "Session %s was mid-turn when its runner went away; it will resume on reconnect",
        conv.id,
    )
    return resume


def _current_marker(store: ConversationStore, session_id: str) -> RestartResume | None:
    conv = store.get_conversation(session_id)
    return RestartResume.parse((conv.labels or {}).get(RESTART_RESUME_LABEL)) if conv else None


def note_restart_resume_failure(
    store: ConversationStore, session_id: str, resume: RestartResume
) -> None:
    """Keep the marker with one more failed attempt, until the budget runs out."""
    current = _current_marker(store, session_id)
    if current != resume:
        # Another replica or a newer interruption owns the marker now.
        return
    failed = resume.failed_attempt()
    if failed.exhausted():
        store.set_labels(session_id, {RESTART_RESUME_LABEL: ""})
        return
    store.set_labels(session_id, {RESTART_RESUME_LABEL: failed.dump()})


def clear_restart_resume(
    store: ConversationStore, session_id: str, *, expected: RestartResume | None = None
) -> None:
    """
    Consume the marker; a later runner loss writes a fresh one.

    :param expected: Only clear this episode. ``None`` clears whatever is
        stored, for a caller that just decided a queued input supersedes it.
    """
    if expected is not None and _current_marker(store, session_id) != expected:
        return
    store.set_labels(session_id, {RESTART_RESUME_LABEL: ""})
