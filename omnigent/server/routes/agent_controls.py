"""Read-only route exposing resolved per-agent permission controls."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request

from omnigent.agent_controls import agent_controls_snapshot
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.model_resolution import read_provider_groups
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore


def create_agent_controls_router(
    user_preferences_store: SqlAlchemyUserPreferencesStore | None,
    *,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the router for ``GET /v1/agent-controls``."""
    router = APIRouter()

    @router.get("/agent-controls")
    async def get_agent_controls(request: Request) -> dict[str, Any]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if user_preferences_store is None:
            return agent_controls_snapshot(None, unreadable=False)
        document, unreadable = await asyncio.to_thread(
            user_preferences_store.read_agent_controls, owner
        )
        groups = await asyncio.to_thread(read_provider_groups, user_preferences_store, owner)
        return agent_controls_snapshot(document, unreadable=unreadable, provider_groups=groups)

    return router
