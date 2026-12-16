"""Single owner for a Runner session's runtime generation and reclaim lock."""

from __future__ import annotations

import asyncio
import secrets
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

RuntimePhase = Literal["absent", "starting", "live", "reclaiming"]

# The runner-side route that accepts a message only into an already-live runtime.
CHECK_HANDBACK_WARM_SUFFIX = "/check-handback"


class SessionRuntimeLock:
    """Shared/exclusive lock over one session's CLI runtime.

    Session-init, a background turn and terminal creation all *use* the
    runtime, so they hold it shared and may overlap: a parent reconnecting
    mid-turn has to get its handshake answered instead of waiting the turn out.
    CLI retention's reclaim and the archive fence *replace or destroy* the
    runtime, so they hold it exclusive and wait for every user to leave.

    Waiters are granted in arrival order, which keeps a stream of overlapping
    turns from starving a pending reclaim and a stream of reclaims from
    starving a turn. Hand-rolled on futures because asyncio ships no
    reader/writer lock; the release path is deliberately synchronous, so a
    cancelled turn — which is how archive teardown reclaims the runtime —
    cannot lose its release to a second cancellation at an ``await``.
    """

    def __init__(self) -> None:
        self._shared_holders = 0
        self._exclusive_held = False
        # (exclusive?, future) in arrival order.
        self._waiters: deque[tuple[bool, asyncio.Future[None]]] = deque()

    def locked(self) -> bool:
        """Whether the runtime is held at all, in either mode."""
        return self._exclusive_held or self._shared_holders > 0

    @asynccontextmanager
    async def shared(self) -> AsyncIterator[None]:
        """Hold the runtime as a user, concurrently with other users."""
        await self._acquire(exclusive=False)
        try:
            yield
        finally:
            self._release(exclusive=False)

    @asynccontextmanager
    async def exclusive(self, *, timeout: float | None = None) -> AsyncIterator[None]:
        """Hold the runtime as its owner, with no user overlapping."""
        if timeout is None:
            await self._acquire(exclusive=True)
        else:
            async with asyncio.timeout(timeout):
                await self._acquire(exclusive=True)
        try:
            yield
        finally:
            self._release(exclusive=True)

    def _grantable(self, exclusive: bool) -> bool:
        if self._exclusive_held:
            return False
        return not exclusive or self._shared_holders == 0

    async def _acquire(self, *, exclusive: bool) -> None:
        if not self._waiters and self._grantable(exclusive):
            self._take(exclusive)
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((exclusive, waiter))
        try:
            await waiter
        except BaseException:
            # Cancelled after the grant already landed: the hold was taken on
            # this task's behalf, so hand it back rather than leave the runtime
            # held by a task that is unwinding.
            if waiter.done() and not waiter.cancelled():
                self._release(exclusive=exclusive)
            else:
                self._drain()
            raise

    def _take(self, exclusive: bool) -> None:
        if exclusive:
            self._exclusive_held = True
        else:
            self._shared_holders += 1

    def _release(self, *, exclusive: bool) -> None:
        if exclusive:
            self._exclusive_held = False
        else:
            self._shared_holders -= 1
        self._drain()

    def _drain(self) -> None:
        """Grant the queue head, plus the shared run behind a shared head."""
        while self._waiters:
            exclusive, waiter = self._waiters[0]
            if waiter.done():  # cancelled while queued
                self._waiters.popleft()
                continue
            if not self._grantable(exclusive):
                return
            self._waiters.popleft()
            self._take(exclusive)
            waiter.set_result(None)
            if exclusive:
                return


@dataclass
class _SessionRuntimeState:
    generation: int = 0
    turn_generation: int = 0
    cancel_generation: int = 0
    cancel_turn_generation: int = 0
    phase: RuntimePhase = "absent"
    policy_host_id: str | None = None
    policy_revision: int | None = None
    archive_states: dict[str, tuple[int, bool]] = field(default_factory=dict)
    archive_interrupt_revisions: dict[str, int] = field(default_factory=dict)
    archive_interrupt_pending: bool = False


class SessionRuntimeLifecycle:
    """Linearize runtime creation/reclaim and fence stale destructive work."""

    def __init__(self, *, boot_id: str | None = None) -> None:
        self._boot_id = boot_id or secrets.token_hex(16)
        self._locks: dict[str, SessionRuntimeLock] = {}
        self._states: dict[str, _SessionRuntimeState] = {}

    @property
    def boot_id(self) -> str:
        return self._boot_id

    def lock_for(self, session_id: str) -> SessionRuntimeLock:
        """Return the stable process-lifetime lock for one session."""
        return self._locks.setdefault(session_id, SessionRuntimeLock())

    def _state(self, session_id: str) -> _SessionRuntimeState:
        return self._states.setdefault(session_id, _SessionRuntimeState())

    def runtime_token(self, session_id: str) -> str:
        state = self._state(session_id)
        return f"{self._boot_id}:{state.generation}"

    def runtime_token_matches(self, session_id: str, token: str) -> bool:
        """Return whether queued work still targets the current generation."""
        return token == self.runtime_token(session_id)

    def turn_token(self, session_id: str) -> str:
        """Fence queued turns across archive/reclaim, allowing initialization."""
        return f"{self._boot_id}:{self._state(session_id).turn_generation}"

    def turn_start_error(self, session_id: str, token: str) -> str | None:
        """Explain why queued work cannot enter the current runtime."""
        if not self.runtime_start_allowed(session_id):
            return "turn blocked because session is archived"
        if token != self.turn_token(session_id):
            return "turn superseded by runtime lifecycle change"
        return None

    def observe_cancel_generation(self, session_id: str, generation: int) -> bool:
        """Advance the cancel generation and bump turn_generation without moving runtime_token."""
        if generation < 0:
            return False
        state = self._state(session_id)
        if generation <= state.cancel_generation:
            return False
        state.cancel_generation = generation
        state.turn_generation += 1
        state.cancel_turn_generation = state.turn_generation
        return True

    def cancel_generation(self, session_id: str) -> int:
        """Return the highest subtree-cancel generation observed for *session_id*."""
        return self._state(session_id).cancel_generation

    def turn_superseded_by_cancel(self, session_id: str, token: str) -> bool:
        """Return whether *token* predates the most recent subtree-cancel generation bump."""
        state = self._state(session_id)
        if state.cancel_turn_generation <= 0:
            return False
        prefix = f"{self._boot_id}:"
        if not token.startswith(prefix):
            return False
        try:
            token_gen = int(token[len(prefix) :])
        except ValueError:
            return False
        return token_gen < state.cancel_turn_generation

    def observe_archive_state(
        self,
        session_id: str,
        *,
        scope_id: str,
        revision: int,
        archived: bool,
    ) -> bool:
        """Apply a versioned archive fence and reject superseded messages."""
        state = self._state(session_id)
        current = state.archive_states.get(scope_id)
        if current is not None:
            current_revision, current_archived = current
            if revision < current_revision:
                return False
            if revision == current_revision and archived != current_archived:
                return False
        changed = current != (revision, archived)
        state.archive_states[scope_id] = (revision, archived)
        if changed:
            # Invalidate work queued before either archive or unarchive won.
            state.generation += 1
            state.turn_generation += 1
        return True

    def runtime_start_allowed(self, session_id: str) -> bool:
        """Return whether the Server has left this runtime unfenced."""
        state = self._state(session_id)
        if state.archive_interrupt_pending:
            return False
        return not any(archived for _revision, archived in state.archive_states.values())

    def begin_archive_interrupt(self, session_id: str, *, scope_id: str, revision: int) -> bool:
        """Claim the control once and keep new turns out until it returns."""
        state = self._state(session_id)
        if revision <= state.archive_interrupt_revisions.get(scope_id, -1):
            return False
        state.archive_interrupt_revisions[scope_id] = revision
        if state.archive_interrupt_pending:
            return False
        state.archive_interrupt_pending = True
        return True

    def finish_archive_interrupt(self, session_id: str) -> None:
        """Allow admission after an in-flight archive control returns."""
        self._state(session_id).archive_interrupt_pending = False

    def archive_revision(self, session_id: str, scope_id: str) -> int:
        """Return the latest revision observed for one archive-operation scope."""
        return self._state(session_id).archive_states.get(scope_id, (-1, False))[0]

    def archive_scope_ids(self, session_id: str) -> tuple[str, ...]:
        """Return the archive-operation scopes currently cached for one session."""
        return tuple(self._state(session_id).archive_states)

    def forget_archive_scope(self, session_id: str, scope_id: str) -> None:
        """Drop a cached archive scope that no longer covers the session."""
        state = self._state(session_id)
        state.archive_states.pop(scope_id, None)
        state.archive_interrupt_revisions.pop(scope_id, None)

    def archive_fence_matches(
        self,
        session_id: str,
        *,
        scope_id: str,
        revision: int,
    ) -> bool:
        """Confirm a delayed close still owns the same active archive fence."""
        return self._state(session_id).archive_states.get(scope_id) == (revision, True)

    def observe_policy(self, session_id: str, *, host_id: str, revision: int) -> bool:
        """Remember the exact Host policy scope applied by the latest snapshot."""
        state = self._state(session_id)
        if state.policy_host_id != host_id:
            state.policy_host_id = host_id
            state.policy_revision = revision
            return True
        if state.policy_revision is not None and revision < state.policy_revision:
            return False
        if state.policy_revision is None or revision > state.policy_revision:
            state.policy_revision = revision
        return True

    def observe_reset(self, session_id: str, *, host_id: str, revision: int) -> bool:
        """Accept a reset only from the host currently owning this policy scope."""
        state = self._state(session_id)
        if state.policy_host_id is not None and state.policy_host_id != host_id:
            return False
        return self.observe_policy(session_id, host_id=host_id, revision=revision)

    def policy_matches(self, session_id: str, *, host_id: str, revision: int) -> bool:
        state = self._state(session_id)
        return state.policy_host_id == host_id and state.policy_revision == revision

    def mark_starting(self, session_id: str) -> None:
        state = self._state(session_id)
        # A create/ensure request is the linearization point for a new runtime
        # incarnation. Advancing here fences an idle intent captured before
        # the request even when the ensure path reuses some underlying pieces.
        state.generation += 1
        state.phase = "starting"

    def mark_live(self, session_id: str) -> None:
        self._state(session_id).phase = "live"

    def claim_reclaim(
        self,
        session_id: str,
        *,
        expected_runtime_token: str | None = None,
        policy_host_id: str | None = None,
        policy_revision: int | None = None,
    ) -> bool:
        """Advance the generation and enter reclaiming after all fences match."""
        state = self._state(session_id)
        if expected_runtime_token is not None and expected_runtime_token != self.runtime_token(
            session_id
        ):
            return False
        if policy_host_id is not None and policy_revision is not None:
            if not self.policy_matches(
                session_id, host_id=policy_host_id, revision=policy_revision
            ):
                return False
        if state.phase == "reclaiming":
            return False
        state.phase = "reclaiming"
        state.generation += 1
        state.turn_generation += 1
        return True

    def finish_reclaim(self, session_id: str, *, present: bool = False) -> None:
        self._state(session_id).phase = "live" if present else "absent"

    def phase(self, session_id: str) -> RuntimePhase:
        return self._state(session_id).phase


@dataclass(frozen=True)
class WarmRuntime:
    """A no-create snapshot of one session's warm runtime.

    :param status: ``ready`` for a live registered harness, ``busy`` while its
        turn slot is occupied, or ``cold`` when anything is absent or replaced.
    :param client: The registered harness client when ready, else ``None``.
    :param runtime_token: The lifecycle runtime token the snapshot was checked
        against, for a later late guard.
    """

    status: Literal["ready", "busy", "cold"]
    client: Any | None = None
    runtime_token: str | None = None


def warm_runtime_state(
    lifecycle: SessionRuntimeLifecycle,
    process_manager: Any | None,
    session_id: str,
    *,
    busy: bool = False,
    expected_runtime_token: str | None = None,
) -> WarmRuntime:
    """Snapshot whether a session runtime is live without initializing it.

    Only the registered client snapshot is consulted; a missing, dead, or
    replaced runtime reads as ``cold`` and is never spawned, relaunched, or
    inferred from a turn generation token alone.
    """
    if not lifecycle.runtime_start_allowed(session_id):
        return WarmRuntime("cold")
    if lifecycle.phase(session_id) != "live":
        return WarmRuntime("cold")
    token = lifecycle.runtime_token(session_id)
    if expected_runtime_token is not None and token != expected_runtime_token:
        return WarmRuntime("cold")
    if process_manager is None:
        return WarmRuntime("cold")
    client = process_manager.running_client(session_id)
    if client is None:
        return WarmRuntime("cold")
    if busy:
        return WarmRuntime("busy", None, token)
    return WarmRuntime("ready", client, token)
