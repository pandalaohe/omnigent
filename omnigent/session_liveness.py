"""Session activity rules shared by task-board reads and the live-state writer."""

import json
from dataclasses import dataclass
from typing import Literal

StoredState = Literal[
    "archived",
    "inbox",
    "parent_wait",
    "running",
    "children",
    "failed",
    "background",
    "keep_warm",
    "idle",
]
SessionLiveness = Literal[
    "archived",
    "inbox",
    "parent_wait",
    "running",
    "children",
    "failed",
    "background",
    "keep_warm",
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
KEEP_WARM_LABEL_KEY = "omnigent.keep_warm"


def is_keep_warm_label_active(raw: str | None) -> bool:
    """Return whether a raw keep-warm label encodes an active (``s == "w"``) episode."""
    if not raw:
        return False
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return False
    return isinstance(parsed, dict) and parsed.get("s") == "w"


@dataclass(frozen=True, slots=True)
class Liveness:
    state: StoredState
    idle_since: float | None = None
    next_wake_at: float | None = None
    child_idle_until: float | None = None
    child_next_wake_at: float | None = None


@dataclass(frozen=True, slots=True)
class RunnerLivenessEdge:
    runner_id: str
    reported_at: int
    busy: bool = False
    wake_at: float | None = None
    clear: bool = False
    connection_at: float = 0.0
    stale_before: int | None = None
    has_user_terminals: bool = False


def stored_state(
    *,
    archived: bool = False,
    inbox: bool = False,
    parent_wait: bool = False,
    turn: str | None = None,
    child_active: bool = False,
    background: bool = False,
    keep_warm: bool = False,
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
    if keep_warm:
        return "keep_warm"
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
