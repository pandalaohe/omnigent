"""Project check observation and delivery without a model-operated watcher."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cachetools import LRUCache

from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import github_pr_status, session_pull_requests
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.check_handback_models import (
    FAILURES,
    Arrangement,
    CheckObservation,
    build_handoff_prompt,
    stable_id,
)
from omnigent.server.feature_flags import Feature
from omnigent.server.scheduled.lead_session import lead_is_eligible
from omnigent.stores.check_handback_store import CheckDelivery, CheckHandbackStore
from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from fastapi import FastAPI

_logger = logging.getLogger(__name__)


def check_location(session: Conversation) -> str:
    return stable_id(
        session.host_id or session.runner_id or "", session.worktree or session.workspace or ""
    )


@dataclass(frozen=True)
class _Scope:
    workspace: int
    project: str
    owner: str | None
    item: str


class CheckHandbackService:
    def __init__(self, app: FastAPI, storage_location: str) -> None:
        self.app = app
        self.store = CheckHandbackStore(storage_location)
        self._wake = asyncio.Event()
        self._observed: LRUCache[tuple[int, str], dict[str, str]] = LRUCache(maxsize=256)

    def wake(self) -> None:
        self._wake.set()

    def project(self, project_id: str, owner: str | None) -> Any:
        project = self.app.state.project_store.get(project_id, user_id=owner)
        if project is None or project.archived_at is not None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        return project

    def _private_project(self, project_id: str, owner: str | None) -> bool:
        project = self.project(project_id, owner)
        access = self.app.state.project_access_provider
        return not access.grants(project, after=None, limit=1).items

    def original(self, project_id: str, owner: str | None, session_id: str) -> Conversation:
        state = self.app.state
        session = state.conversation_store.get_conversation(session_id)
        permission = state.permission_store
        grant = (
            permission.get(owner or RESERVED_USER_LOCAL, session.root_conversation_id)
            if permission is not None and session is not None
            else None
        )
        if (
            session is None
            or session.project_id != project_id
            or session.archived
            or is_session_closed(session.labels, session.title)
            or (permission is not None and (grant is None or grant.level < LEVEL_OWNER))
        ):
            raise OmnigentError(
                "Source session is unavailable in this project", code=ErrorCode.NOT_FOUND
            )
        return session

    def _parent_eligible(self, project_id: str, owner: str | None, session: Conversation) -> bool:
        return lead_is_eligible(
            session,
            self.app.state.permission_store,
            owner=owner or RESERVED_USER_LOCAL,
            project_id=project_id,
        )

    def check_arrangement(
        self, project_id: str, owner: str | None, route: Arrangement | None
    ) -> None:
        if route is not None and route.parent_session_id is not None:
            parent = self.original(project_id, owner, route.parent_session_id)
            if not self._parent_eligible(project_id, owner, parent):
                raise OmnigentError(
                    "Choose a private parent session in this project", code=ErrorCode.FORBIDDEN
                )

    def inbox(self, project_id: str, owner: str | None) -> dict[str, Any]:
        value = self.store.inbox(project_id, owner)
        state = self.app.state
        page = state.conversation_store.list_conversations(
            project_id=project_id,
            include_archived=False,
            kind=None,
            limit=100,
            owned_by=(owner or RESERVED_USER_LOCAL)
            if state.permission_store is not None
            else None,
        )
        value["sessions"] = [
            {
                "id": row.id,
                "title": row.title,
                "is_parent": self._parent_eligible(project_id, owner, row),
            }
            for row in page.data
            if not is_session_closed(row.labels, row.title)
        ]
        return value

    def linked_github_url(
        self, project_id: str, owner: str | None, session_id: str, url: str
    ) -> Conversation:
        original = self.original(project_id, owner, session_id)
        registry = session_pull_requests.open_store(self.app.state.conversation_store)
        registered = registry.read(session_id) if registry is not None else None
        if (
            not github_pr_status.is_github_pull_request(url)
            or registered is None
            or not any(pr.url == url and pr.provider == "github" for pr in registered.entries)
        ):
            raise OmnigentError(
                "Choose a GitHub pull request already linked to the source session",
                code=ErrorCode.NOT_FOUND,
            )
        return original

    def observe(
        self, project_id: str, owner: str | None, observation: CheckObservation
    ) -> dict[str, Any] | None:
        original = self.original(project_id, owner, observation.original_session_id)
        return self.store.observe(
            project_id,
            owner,
            "ci",
            stable_id("ci", original.id),
            check_location(original),
            observation,
            int(time.time()),
        )

    async def _snapshot(
        self, owner: str | None, url: str, *, fresh: bool = True
    ) -> github_pr_status.GitHubCheckSnapshot | None:
        scope, token = await github_pr_status.viewer_credential(self.app.state, owner)
        if fresh:
            return await github_pr_status.check_handoff_snapshot(url, token=token)
        return await github_pr_status.observe_check_handoffs(url, scope=scope, token=token)

    async def _poll(self, item: _Scope) -> None:
        with workspace_scope(item.workspace):
            now = int(time.time())
            watch = await asyncio.to_thread(
                self.store.claim_watch, item.project, item.owner, item.item, now
            )
            if watch is None:
                return
            try:
                original = await asyncio.to_thread(
                    self.linked_github_url,
                    item.project,
                    item.owner,
                    watch["original_session_id"],
                    watch["url"],
                )
            except OmnigentError:
                await asyncio.to_thread(
                    self.store.finish_watch, watch, None, "source_unavailable", now, closed=True
                )
                return
            snapshot = await self._snapshot(item.owner, watch["url"], fresh=False)
            if snapshot is None:
                await asyncio.to_thread(
                    self.store.finish_watch, watch, None, "checks_unavailable", now
                )
                return
            await asyncio.to_thread(
                self.store.finish_watch,
                watch,
                snapshot.head,
                "pr_closed" if snapshot.head is None else None,
                now,
                closed=snapshot.head is None,
                current_keys=frozenset(check.key for check in snapshot.checks),
            )
            if snapshot.head is None:
                return
            cache_key = (item.workspace, item.item)
            previous = self._observed.get(cache_key, {})
            current: dict[str, str] = {}
            for check in snapshot.checks:
                if not self.enabled():
                    return
                fingerprint = stable_id(snapshot.head, check.attempt, check.outcome)
                current[check.key] = fingerprint
                if previous.get(check.key) == fingerprint:
                    continue
                observation = CheckObservation(
                    original_session_id=original.id,
                    check_key=check.key,
                    attempt=check.attempt,
                    sequence=watch["sequence"],
                    revision=snapshot.head,
                    outcome=check.outcome,
                    title=check.title,
                    url=check.url,
                    excerpt=check.excerpt,
                )
                await asyncio.to_thread(
                    self.store.observe,
                    item.project,
                    item.owner,
                    "github",
                    item.item,
                    check_location(original),
                    observation,
                    now,
                    watch_sequence=watch["sequence"],
                )
            self._observed[cache_key] = current

    async def _stale_checks(self, claim: CheckDelivery) -> dict[str, tuple[str, str | None]]:
        snapshots: dict[str, github_pr_status.GitHubCheckSnapshot | None] = {}
        stale: dict[str, tuple[str, str | None]] = {}
        for check in claim.checks:
            try:
                original = await asyncio.to_thread(
                    self.original, claim.project_id, claim.owner, check["original_session_id"]
                )
            except OmnigentError:
                stale[check["id"]] = ("held", "source_unavailable")
                continue
            if check_location(original) != check["location"]:
                stale[check["id"]] = ("held", "source_moved")
                continue
            if check["source"] != "github":
                continue
            watch = await asyncio.to_thread(
                self.store.watch, claim.project_id, claim.owner, check["source_key"]
            )
            if watch is None:
                stale[check["id"]] = ("superseded", None)
                continue
            url = watch["url"]
            try:
                await asyncio.to_thread(
                    self.linked_github_url, claim.project_id, claim.owner, original.id, url
                )
            except OmnigentError:
                stale[check["id"]] = ("held", "source_unavailable")
                continue
            if url not in snapshots:
                snapshots[url] = await self._snapshot(claim.owner, url)
            snapshot = snapshots[url]
            if snapshot is None:
                stale[check["id"]] = ("held", "checks_unavailable")
            elif snapshot.head != check["revision"] or not any(
                observed.key == check["check_key"]
                and observed.attempt == check["attempt"]
                and observed.outcome in FAILURES
                for observed in snapshot.checks
            ):
                stale[check["id"]] = ("superseded", None)
        return stale

    def enabled(self) -> bool:
        return self.app.state.feature_flags.enabled(Feature.CHECK_HANDBACKS)

    def _admit(self, claim: CheckDelivery, route: Arrangement) -> bool:
        roots: set[str] = set()
        if self.app.state.permission_store is not None:
            sources = {check["original_session_id"] for check in claim.checks}
            if route.parent_session_id is not None:
                sources.add(route.parent_session_id)
            try:
                for session_id in sources:
                    source = self.original(claim.project_id, claim.owner, session_id)
                    roots.add(source.root_conversation_id)
                    if side_source := source.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY):
                        source = self.original(claim.project_id, claim.owner, side_source)
                        roots.add(source.root_conversation_id)
            except OmnigentError:
                return False
        return self.store.admit(claim, int(time.time()), private_roots=tuple(sorted(roots)))

    async def _dispatch(self, item: _Scope) -> None:
        from omnigent.server.check_handback_delivery import (
            deliver_check_handback,
            recover_check_handback,
        )

        with workspace_scope(item.workspace):
            claim = await asyncio.to_thread(
                self.store.claim, item.project, item.owner, item.item, int(time.time())
            )
            if claim is None:
                return
            if claim.recovering:
                first = claim.checks[0]
                route = Arrangement.model_validate(first["arrangement"])
                result = await recover_check_handback(
                    self.app, claim.id, first["original_session_id"], route.target
                )
                await asyncio.to_thread(
                    self.store.finish,
                    claim,
                    result.status,
                    result.reason,
                    result.session_id,
                    int(time.time()),
                )
                return
            if not await asyncio.to_thread(self._private_project, item.project, item.owner):
                await asyncio.to_thread(
                    self.store.finish, claim, "held", "project_shared", None, int(time.time())
                )
                return
            if stale := await self._stale_checks(claim):
                claim = await asyncio.to_thread(
                    self.store.remove_stale_members, claim, stale, int(time.time())
                )
                if claim is None:
                    return
            if not claim.checks:
                return
            first = claim.checks[0]
            route = Arrangement.model_validate(first["arrangement"])
            payload = [
                {key: check[key] for key in ("title", "revision", "outcome", "url", "excerpt")}
                for check in claim.checks
            ]
            active_claim = claim

            async def admit() -> bool:
                return (
                    self.enabled()
                    and await asyncio.to_thread(self._private_project, item.project, item.owner)
                    and await asyncio.to_thread(self._admit, active_claim, route)
                )

            result = await deliver_check_handback(
                self.app,
                owner=item.owner,
                project_id=item.project,
                original_session_id=first["original_session_id"],
                target=route.target,
                parent_session_id=route.parent_session_id,
                expected_head=first["revision"],
                text=build_handoff_prompt(payload),
                delivery_id=claim.id,
                allow_cold=first["allow_cold"],
                admit=admit,
            )
            await asyncio.to_thread(
                self.store.finish,
                claim,
                result.status,
                result.reason,
                result.session_id,
                int(time.time()),
            )

    async def _work(self, worker: Any, group: list[tuple[int, str, str | None, str]]) -> None:
        for row in group:
            if not self.enabled():
                break
            try:
                await worker(_Scope(*row))
            except OmnigentError as exc:
                if exc.code != ErrorCode.NOT_FOUND:
                    _logger.warning("Check handback operation was refused: %s", exc.code)
            except Exception:
                _logger.exception("Check handback operation failed")

    async def run(self) -> None:
        while True:
            try:
                self._wake.clear()
                if self.enabled():
                    now = int(time.time())
                    watches, deliveries = await asyncio.gather(
                        asyncio.to_thread(self.store.due_watches, now),
                        asyncio.to_thread(self.store.due_deliveries, now),
                    )
                    await asyncio.gather(
                        self._work(self._poll, watches), self._work(self._dispatch, deliveries)
                    )
                await asyncio.wait_for(self._wake.wait(), timeout=15)
            except TimeoutError:
                continue
            except Exception:
                _logger.exception("Check handback scheduler step failed")
                await asyncio.sleep(15)
