"""Session activity rules shared by task-board reads and the live-state writer."""

from dataclasses import dataclass
from typing import Literal

StoredState = Literal[
    "archived", "inbox", "parent_wait", "running", "children", "failed", "background", "idle"
]
SessionLiveness = Literal[
    "archived",
    "inbox",
    "parent_wait",
    "running",
    "children",
    "failed",
    "background",
    "timer",
    "settling",
    "stopped",
    "offline",
]
HOLD_SECONDS = 120
WAKE_WINDOW_SECONDS = 24 * 60 * 60
STUCK_SECONDS = 20 * 60
MOVING_LIVENESS = frozenset(
    {"parent_wait", "running", "children", "background", "timer", "settling"}
)


@dataclass(frozen=True, slots=True)
class Liveness:
    state: StoredState
    idle_since: float | None = None
    next_wake_at: float | None = None
    child_idle_until: float | None = None
    child_next_wake_at: float | None = None


@dataclass(frozen=True, slots=True)
class LivenessInputs:
    """The conversation fields a refresh reads, when the caller already holds them."""

    archived: bool
    root_conversation_id: str
    parent_conversation_id: str | None
    updated_at: int
    agent_id: str | None


@dataclass(frozen=True, slots=True)
class RunnerLivenessEdge:
    runner_id: str
    reported_at: int
    busy: bool = False
    wake_at: float | None = None
    clear: bool = False
    connection_at: float = 0.0
    stale_before: int | None = None


def stored_state(
    *,
    archived: bool = False,
    inbox: bool = False,
    parent_wait: bool = False,
    turn: str | None = None,
    child_active: bool = False,
    background: bool = False,
) -> StoredState:
    if archived:
        return "archived"
    if inbox:
        return "inbox"
    if parent_wait:
        return "parent_wait"
    if turn in ("running", "waiting"):
        return "running"
    if child_active:
        return "children"
    if turn == "failed":
        return "failed"
    if background:
        return "background"
    return "idle"


def derive_liveness(snapshot: Liveness, *, now: float, online: bool) -> SessionLiveness:
    state = snapshot.state
    if state == "archived":
        return state
    if not online:
        return "offline"
    if state in ("inbox", "parent_wait", "running", "children"):
        return state
    wake_by = now + WAKE_WINDOW_SECONDS
    if (snapshot.child_idle_until is not None and snapshot.child_idle_until > now) or (
        snapshot.child_next_wake_at is not None and snapshot.child_next_wake_at <= wake_by
    ):
        return "children"
    if state != "idle":
        return state
    if snapshot.next_wake_at is not None and snapshot.next_wake_at <= wake_by:
        return "timer"
    if snapshot.idle_since is not None and snapshot.idle_since > now - HOLD_SECONDS:
        return "settling"
    return "stopped"
