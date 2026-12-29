"""Best-effort invalidations for sessions that have requested a service catalog."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import TYPE_CHECKING
from urllib.parse import quote

from omnigent.db.db_models import current_workspace_id

if TYPE_CHECKING:
    from omnigent.runner.routing import RunnerRouter

_logger = logging.getLogger(__name__)


class CatalogSubscribers:
    """Only relay invalidations, never account data, credentials or tool definitions."""

    def __init__(self) -> None:
        self._sessions: dict[tuple[int, str], OrderedDict[str, str]] = {}
        self._pending: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._dirty: set[tuple[int, str]] = set()
        self._slots = asyncio.Semaphore(4)

    def watch(self, service: str, session: str, user: str) -> None:
        sessions = self._sessions.setdefault((current_workspace_id(), service), OrderedDict())
        sessions[session] = user
        sessions.move_to_end(session)
        if len(sessions) > 1024:
            sessions.popitem(last=False)

    def changed(self, router: RunnerRouter | None, service: str, user: str | None = None) -> None:
        if router is None:
            return
        sessions = self._sessions.get((current_workspace_id(), service))
        if not sessions:
            return
        for session, owner in sessions.items():
            if user is None or owner == user:
                key = (current_workspace_id(), session)
                if key in self._pending:
                    self._dirty.add(key)
                else:
                    self._pending[key] = asyncio.create_task(self._notify(router, key))

    async def _notify(self, router: RunnerRouter, key: tuple[int, str]) -> None:
        _, session = key
        try:
            while True:
                async with self._slots:
                    self._dirty.discard(key)
                    target = await asyncio.to_thread(router.client_for_session_control, session)
                    response = await target.client.post(
                        f"/v1/sessions/{quote(session, safe='')}/mcp/refresh", json={}, timeout=5.0
                    )
                    response.raise_for_status()
                if key not in self._dirty:
                    break
        except Exception as exc:  # noqa: BLE001 — a disconnected runner must not fail a save
            _logger.debug("MCP refresh unavailable: %s", type(exc).__name__)
        finally:
            self._pending.pop(key, None)
            self._dirty.discard(key)
