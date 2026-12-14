"""The authenticated test environment snapshot route."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from dataclasses import replace
from itertools import batched
from pathlib import Path

from fastapi import APIRouter, Request, Response

from omnigent.db.utils import shared_read_scope
from omnigent.entities import Conversation
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_PUBLIC, AuthProvider, effective_admin
from omnigent.server.permissions import project_session_levels
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.sharing_settings import effective_public_level
from omnigent.server.test_environments import TestEnvironmentView, read_test_environments
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import parse_uuid

_SESSION_BATCH_SIZE = 500


def _visible_sessions(
    ids: set[str],
    user_id: str | None,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    *,
    auth_enabled: bool,
) -> set[str]:
    if not ids or (auth_enabled and (user_id is None or permissions is None)):
        return set()

    with shared_read_scope():
        rows = _load_sessions(conversations, ids)
        if not auth_enabled:
            return set(rows)
        assert user_id is not None and permissions is not None
        if effective_admin(permissions.is_admin(user_id)):
            return set(rows)

        # Children inherit their parent's access. Fetch ancestors in layers so
        # shared parents are loaded once, and missing parents deny their subtree.
        children: dict[str, list[str]] = defaultdict(list)
        roots: list[Conversation] = []
        frontier = rows
        seen = set(ids)
        while frontier:
            parents: set[str] = set()
            for session in frontier.values():
                parent = session.parent_conversation_id
                if parent is None:
                    roots.append(session)
                else:
                    children[parent].append(session.id)
                    if parent not in seen:
                        parents.add(parent)
            seen.update(parents)
            frontier = _load_sessions(conversations, parents)

        granted: set[str] = set()
        for batch in batched((root.id for root in roots), _SESSION_BATCH_SIZE):
            direct = permissions.list_for_sessions(list(batch), user_id=user_id)
            public = permissions.list_for_sessions(list(batch), user_id=RESERVED_USER_PUBLIC)
            granted.update(
                session_id
                for session_id in batch
                if any(grant.level >= LEVEL_READ for grant in direct[session_id])
                or any(
                    (effective_public_level(grant.level) or 0) >= LEVEL_READ
                    for grant in public[session_id]
                )
            )

        project_levels = project_session_levels(
            user_id, [root for root in roots if root.id not in granted]
        )
        granted.update(
            session_id for session_id, level in project_levels.items() if level >= LEVEL_READ
        )

    readable = list(granted)
    for session_id in readable:
        readable.extend(children.get(session_id, ()))
    return ids.intersection(readable)


def _load_sessions(store: ConversationStore, ids: set[str]) -> dict[str, Conversation]:
    rows: dict[str, Conversation] = {}
    for batch in batched(ids, _SESSION_BATCH_SIZE):
        rows.update(store.get_conversations(list(batch), label_keys=()))
    return rows


def create_test_environments_router(
    data_dir: Path,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> APIRouter:
    router = APIRouter()

    def _view_for_user(user_id: str | None) -> list[TestEnvironmentView]:
        environments = read_test_environments(data_dir, now=time.time())
        reported_ids = {
            run.session for row in environments for run in row.runs if run.session is not None
        }
        session_ids = {
            reported: canonical
            for reported in reported_ids
            if (canonical := parse_uuid(reported)) is not None
        }
        visible = _visible_sessions(
            set(session_ids.values()),
            user_id,
            conversation_store,
            permission_store,
            auth_enabled=auth_provider is not None,
        )
        return [
            replace(
                row,
                runs=[
                    replace(run, session=None)
                    if run.session is not None and session_ids.get(run.session) not in visible
                    else run
                    for run in row.runs
                ],
            )
            for row in environments
        ]

    @router.get("/test-environments")
    async def get_test_environments(
        request: Request, response: Response
    ) -> dict[str, list[TestEnvironmentView]]:
        """List current test environments, queue counts and visible session links."""
        user_id = require_user(request, auth_provider)
        response.headers["Cache-Control"] = "private, no-store"
        return {"environments": await asyncio.to_thread(_view_for_user, user_id)}

    return router
