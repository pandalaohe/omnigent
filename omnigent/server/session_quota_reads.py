"""Metadata shared only while assembling one authorized session quota response."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from omnigent.db.db_models import current_workspace_id

if TYPE_CHECKING:
    from omnigent.entities import Agent
    from omnigent.server.user_preferences_store import CollabSettings
    from omnigent.stores.agent_store import AgentStore


@dataclass
class QuotaReads:
    workspace: int
    preferences: dict[tuple[int, str], bytes] = field(default_factory=dict)
    settings: dict[tuple[int, str], CollabSettings] = field(default_factory=dict)
    agents: dict[tuple[int, str], Agent] = field(default_factory=dict)
    host_names: dict[tuple[int, str], str] = field(default_factory=dict)
    active: bool = True


_current: ContextVar[QuotaReads | None] = ContextVar("quota_reads", default=None)


@contextmanager
def session_quota_reads() -> Iterator[None]:
    """to_thread inherits the scope. A detached task must not keep using it after exit."""
    reads = QuotaReads(current_workspace_id())
    token = _current.set(reads)
    try:
        yield
    finally:
        reads.active = False
        _current.reset(token)


def quota_reads() -> QuotaReads | None:
    reads = _current.get()
    if reads is not None and reads.active and reads.workspace == current_workspace_id():
        return reads
    return None


@contextmanager
def without_quota_reads() -> Iterator[None]:
    """Force authoritative store reads to bypass any active request scope."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


def display_agent(store: AgentStore, agent_id: str) -> Agent | None:
    """Only for model/harness metadata. Authorization always uses its own store reads."""
    reads = quota_reads()
    if reads is None:
        return store.get(agent_id)
    key = (id(store), agent_id)
    if key in reads.agents:
        return reads.agents[key]
    agent = store.get(agent_id)
    if agent is not None:
        reads.agents[key] = agent
    return agent
