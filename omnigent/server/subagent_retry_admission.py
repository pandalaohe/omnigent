"""Admit child-session inputs through the journal and order control inputs."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from omnigent.entities.subagent_retry import (
    ControlInputReference,
    InputExecutionClaim,
    InputExecutionReceipt,
)
from omnigent.errors import OmnigentError
from omnigent.server.host_registry import HostRegistry
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.subagent_retry_store import SubagentRetryStore


class ControlDeliveryRefused(OmnigentError):
    """A definite receiver refusal, distinct from an ambiguous transport loss."""


@dataclass
class ControlDispatch:
    reference: ControlInputReference
    not_sent: bool = False


_control_dispatch: ContextVar[ControlDispatch | None] = ContextVar(
    "control_dispatch", default=None
)


@contextmanager
def control_dispatch_scope(dispatch: ControlDispatch | None) -> Iterator[None]:
    token = _control_dispatch.set(dispatch)
    try:
        yield
    finally:
        _control_dispatch.reset(token)


def control_transport_event(event: dict[str, Any]) -> dict[str, Any]:
    current = _control_dispatch.get()
    return (
        {**event, "input_control": current.reference.model_dump()}
        if current and event.get("type") in {"interrupt", "stop_session"}
        else event
    )


def control_not_sent() -> None:
    current = _control_dispatch.get()
    if current is not None:
        current.not_sent = True


def control_was_not_sent() -> bool:
    current = _control_dispatch.get()
    return bool(current and current.not_sent)


class SubagentRetryAdmission:
    """Server-side admission service over the shared journal."""

    def __init__(
        self,
        journal: SubagentRetryStore,
        conversations: ConversationStore,
        *,
        host_store: HostStore | None,
        host_registry: HostRegistry | None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.journal = journal
        self.conversations = conversations
        self.host_store = host_store
        self.host_registry = host_registry
        self.clock = clock
        self.control_tasks: set[asyncio.Task[Any]] = set()

    async def admit_execution(
        self, child_id: str, claim: InputExecutionClaim, *, runner_id: str | None
    ) -> InputExecutionReceipt:
        try:
            return await asyncio.to_thread(
                self.journal.admit_execution, child_id, claim, runner_id=runner_id
            )
        except (SQLAlchemyError, OSError, ValueError, RuntimeError):
            return InputExecutionReceipt(state="pending", reason="input_admission_unavailable")
