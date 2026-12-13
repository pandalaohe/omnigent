"""Pack-before-delete retention of long-archived and idle session trees."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.server.server_config import (
    session_archive_dir,
    session_retention_days,
    session_retention_dry_run,
)
from omnigent.server.session_archive import (
    ColdArchive,
    PackRecord,
    day_cutoff_epoch,
    normalize_root_id,
)
from omnigent.server.session_archive_tables import RetentionDeleteGuard, RetentionGuardError
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_logger = logging.getLogger(__name__)
FIRST_SWEEP_DELAY_S = 600
SWEEP_INTERVAL_S = 86400
DELETE_DELAY_S = 0.2
SESSION_CAP = 2000
_PAGE_SIZE = 200
STATUS_FILENAME = "session-archive.json"


async def _sleep(seconds: float) -> None:
    """Indirection over ``asyncio.sleep`` so tests can observe pacing safely."""
    await asyncio.sleep(seconds)


@dataclass
class RetentionSummary:
    """Last sweep's totals across processed workspaces."""

    mode: str
    trees_seen: int = 0
    trees_packed: int = 0
    trees_deleted: int = 0
    sessions_deleted: int = 0
    skipped: int = 0
    errors: int = 0
    capped: bool = False
    blocked_reason: str | None = None
    blocked_detail: str | None = None
    cutoff: int | None = None
    ran_at: int | None = None


@dataclass(frozen=True)
class PreviewSummary:
    """Dry-run eligibility preview for one workspace."""

    workspace_id: int
    days: int
    cutoff: int | None
    cutoff_iso: str | None
    tree_count: int
    session_count: int
    trees: list[dict[str, Any]]


class SessionRetention:
    """Pack each expired tree durably, then delete bottom-up via the authorized route."""

    def __init__(
        self,
        conversation_store: SqlAlchemyConversationStore,
        delete_session: Callable[[str], Awaitable[object]],
        *,
        session_tree_idle: Callable[[list[str]], Awaitable[bool]],
        data_dir: Path | Callable[[], Path],
        artifact_store: ArtifactStore | None = None,
        archive_factory: Callable[[Path | None], ColdArchive] | None = None,
    ) -> None:
        self._store = conversation_store
        self._delete_session = delete_session
        self._session_tree_idle = session_tree_idle
        self._data_dir = data_dir
        self._artifact_store = artifact_store
        self._archive_factory = archive_factory
        self._task: asyncio.Task[None] | None = None
        self._sweep_lock = asyncio.Lock()

    def _resolve_data_dir(self) -> Path:
        return self._data_dir() if callable(self._data_dir) else self._data_dir

    def build_archive(self) -> ColdArchive:
        """Build a :class:`ColdArchive` bound to the current ``session_archive_dir``."""
        root = session_archive_dir()
        if self._archive_factory is not None:
            return self._archive_factory(root)
        return ColdArchive(root, self._store, artifact_store=self._artifact_store)

    def read_last_status(self) -> dict[str, Any] | None:
        """Return the last recorded sweep status JSON, or ``None`` if absent."""
        path = self._resolve_data_dir() / "system-status" / STATUS_FILENAME
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="session-retention")

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        await asyncio.sleep(FIRST_SWEEP_DELAY_S)
        while True:
            try:
                await self.sweep_once()
            except Exception:
                _logger.exception("Session retention sweep failed; retrying tomorrow")
            await asyncio.sleep(SWEEP_INTERVAL_S)

    async def preview_workspace(
        self,
        workspace_id: int,
        *,
        days: int | None = None,
        now: int | None = None,
        max_samples: int = 50,
    ) -> PreviewSummary:
        """Run the live eligibility query dry for *workspace_id* without writing anything."""
        effective_days = session_retention_days() if days is None else days
        if effective_days <= 0:
            return PreviewSummary(
                workspace_id=workspace_id,
                days=0,
                cutoff=None,
                cutoff_iso=None,
                tree_count=0,
                session_count=0,
                trees=[],
            )
        cutoff = day_cutoff_epoch(effective_days, now=now)
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=UTC).isoformat().replace("+00:00", "Z")
        tree_count = 0
        session_count = 0
        samples: list[dict[str, Any]] = []

        def _scan() -> tuple[int, int, list[dict[str, Any]]]:
            count = 0
            sessions = 0
            sample_rows: list[dict[str, Any]] = []
            after: tuple[int, str] | None = None
            seen: set[str] = set()
            with workspace_scope(workspace_id):
                while True:
                    roots = self._store.list_expired_session_trees(cutoff, _PAGE_SIZE, after=after)
                    if not roots:
                        break
                    for root_id, archived_at in roots:
                        if root_id in seen:
                            continue
                        seen.add(root_id)
                        member_ids = self._store.list_session_tree_bottom_up(root_id)
                        count += 1
                        sessions += len(member_ids)
                        if len(sample_rows) < max_samples:
                            convs = self._store.get_conversations(member_ids)
                            root_conv = convs.get(root_id)
                            last_act = max(
                                (c.updated_at for c in convs.values()),
                                default=archived_at,
                            )
                            sample_rows.append(
                                {
                                    "root_id": normalize_root_id(root_id),
                                    "title": (root_conv.title or "") if root_conv else "",
                                    "member_count": len(member_ids),
                                    "archived_at": archived_at,
                                    "last_activity": last_act,
                                }
                            )
                    last_root_id, last_archived_at = roots[-1]
                    after = (last_archived_at, last_root_id)
            return count, sessions, sample_rows

        tree_count, session_count, samples = await asyncio.to_thread(_scan)
        return PreviewSummary(
            workspace_id=workspace_id,
            days=effective_days,
            cutoff=cutoff,
            cutoff_iso=cutoff_iso,
            tree_count=tree_count,
            session_count=session_count,
            trees=samples,
        )

    async def sweep_once(
        self,
        *,
        now: int | None = None,
        max_trees: int | None = None,
        ignore_dry_run: bool = False,
        workspace_ids: list[int] | None = None,
    ) -> RetentionSummary:
        """Read current settings, pack-then-delete bounded trees, and save status JSON."""
        async with self._sweep_lock:
            return await self._sweep_once_locked(
                now=now,
                max_trees=max_trees,
                ignore_dry_run=ignore_dry_run,
                workspace_ids=workspace_ids,
            )

    async def _sweep_once_locked(
        self,
        *,
        now: int | None,
        max_trees: int | None,
        ignore_dry_run: bool,
        workspace_ids: list[int] | None,
    ) -> RetentionSummary:
        days = session_retention_days()
        dry_run = False if ignore_dry_run else session_retention_dry_run()
        ran_at = now_epoch() if now is None else now
        if days <= 0:
            summary = RetentionSummary(mode="off", ran_at=ran_at)
            await asyncio.to_thread(self._write_summary, summary)
            _logger.info("Session archive retention: %s", asdict(summary))
            return summary

        archive = self.build_archive()
        state = await asyncio.to_thread(archive.state)
        cutoff = day_cutoff_epoch(days, now=ran_at)
        if state.status == "blocked":
            summary = RetentionSummary(
                mode="blocked",
                blocked_reason=state.reason,
                blocked_detail=state.detail,
                cutoff=cutoff,
                ran_at=ran_at,
            )
            await asyncio.to_thread(self._write_summary, summary)
            _logger.warning(
                "Session archive retention blocked (%s): %s",
                state.reason,
                state.detail,
            )
            return summary

        summary = RetentionSummary(
            mode="dry-run" if dry_run else "on",
            cutoff=cutoff,
            ran_at=ran_at,
        )
        target_workspaces = (
            list(workspace_ids)
            if workspace_ids is not None
            else await asyncio.to_thread(
                self._store.list_workspace_ids_with_archived_before, archived_before=cutoff
            )
        )
        trees_handled = 0
        for workspace_id in target_workspaces:
            try:
                with workspace_scope(workspace_id):
                    trees_handled = await self._sweep_workspace(
                        archive,
                        workspace_id,
                        cutoff,
                        dry_run,
                        summary,
                        max_trees=max_trees,
                        trees_handled=trees_handled,
                        now_ts=ran_at,
                    )
            except Exception:
                summary.errors += 1
                _logger.exception("Session archive retention failed in workspace %s", workspace_id)
            if summary.capped or (max_trees is not None and trees_handled >= max_trees):
                break

        await asyncio.to_thread(self._write_summary, summary)
        _logger.info("Session archive retention: %s", asdict(summary))
        return summary

    async def _sweep_workspace(
        self,
        archive: ColdArchive,
        workspace_id: int,
        cutoff: int,
        dry_run: bool,
        summary: RetentionSummary,
        *,
        max_trees: int | None,
        trees_handled: int,
        now_ts: int,
    ) -> int:
        after: tuple[int, str] | None = None
        seen: set[str] = set()
        while not summary.capped and (max_trees is None or trees_handled < max_trees):
            roots = await asyncio.to_thread(
                self._store.list_expired_session_trees, cutoff, _PAGE_SIZE, after=after
            )
            if not roots:
                return trees_handled
            for root_id, archived_at in roots:
                if max_trees is not None and trees_handled >= max_trees:
                    return trees_handled
                if root_id in seen:
                    continue
                seen.add(root_id)
                summary.trees_seen += 1
                try:
                    session_ids = await asyncio.to_thread(
                        self._store.list_session_tree_bottom_up, root_id
                    )
                    if not session_ids:
                        continue
                    if dry_run:
                        conversations = await asyncio.to_thread(
                            self._store.get_conversations, session_ids
                        )
                        _logger.info(
                            "Would cold-pack and delete session tree root=%s title=%r "
                            "sessions=%d last_activity=%d",
                            root_id,
                            conversations[root_id].title if root_id in conversations else "",
                            len(session_ids),
                            max(
                                (conv.updated_at for conv in conversations.values()),
                                default=archived_at,
                            ),
                        )
                        trees_handled += 1
                        continue

                    # Pre-check eligibility and idleness before packing or resuming.
                    still_expired = await asyncio.to_thread(
                        self._store.session_tree_still_expired, root_id, archived_at, cutoff
                    )
                    if not still_expired or not await self._session_tree_idle(session_ids):
                        summary.skipped += 1
                        continue

                    (
                        record,
                        members_to_delete,
                        already_deleted,
                        wrote_new_pack,
                    ) = await self._prepare_tree_pack(
                        archive, workspace_id, root_id, session_ids, now_ts=now_ts
                    )
                    if record is None:
                        summary.skipped += 1
                        continue
                    if wrote_new_pack:
                        summary.trees_packed += 1

                    # Charge max_trees before the first destructive attempt so a mid-tree
                    # failure under max_trees=1 never spills over onto another tree.
                    trees_handled += 1
                    deleted_ids, interrupted_reason = await self._delete_packed_tree(
                        archive,
                        root_id,
                        archived_at,
                        cutoff,
                        record,
                        members_to_delete,
                        already_deleted,
                        summary,
                    )
                    if interrupted_reason is not None:
                        surviving = [
                            sid
                            for sid in members_to_delete
                            if normalize_root_id(sid) not in set(deleted_ids)
                        ]
                        await asyncio.to_thread(
                            archive.append_event,
                            record,
                            "interrupted",
                            {
                                "deleted_member_ids": deleted_ids,
                                "surviving_member_ids": [normalize_root_id(s) for s in surviving],
                                "reason": interrupted_reason,
                            },
                        )
                        summary.skipped += 1
                        continue
                    if summary.capped and len(deleted_ids) < len(record.member_ids):
                        # Cap hit mid-tree: leave open as ``packed`` so next sweep resumes.
                        return trees_handled
                    await asyncio.to_thread(
                        archive.append_event,
                        record,
                        "deleted",
                        {"deleted_member_ids": deleted_ids},
                    )
                    summary.trees_deleted += 1
                    if summary.sessions_deleted >= SESSION_CAP:
                        summary.capped = True
                        return trees_handled
                    if DELETE_DELAY_S > 0:
                        await _sleep(DELETE_DELAY_S)
                except Exception:
                    summary.errors += 1
                    _logger.exception(
                        "Session archive retention failed for tree %s; continuing", root_id
                    )
            last_root_id, last_archived_at = roots[-1]
            after = (last_archived_at, last_root_id)
        return trees_handled

    async def _prepare_tree_pack(
        self,
        archive: ColdArchive,
        workspace_id: int,
        root_id: str,
        live_member_ids: list[str],
        *,
        now_ts: int,
    ) -> tuple[PackRecord | None, list[str], list[str], bool]:
        """Either resume an open ``packed`` generation or write a fresh durable pack."""
        open_gen = await asyncio.to_thread(archive.open_packed_generation, workspace_id, root_id)
        if open_gen is not None:
            checksum_ok = await asyncio.to_thread(archive.verify_generation_checksum, open_gen)
            if not checksum_ok:
                await asyncio.to_thread(
                    archive.append_event,
                    open_gen,
                    "interrupted",
                    {
                        "deleted_member_ids": [],
                        "surviving_member_ids": [normalize_root_id(s) for s in live_member_ids],
                        "reason": "checksum_mismatch",
                    },
                )
                return None, [], [], False
            live_norm_set = {normalize_root_id(s) for s in live_member_ids}
            packed_set = set(open_gen.member_ids)
            if not live_norm_set.issubset(packed_set):
                await asyncio.to_thread(
                    archive.append_event,
                    open_gen,
                    "interrupted",
                    {
                        "deleted_member_ids": [],
                        "surviving_member_ids": [normalize_root_id(s) for s in live_member_ids],
                        "reason": "members_changed",
                    },
                )
                return None, [], [], False
            current_fences = await asyncio.to_thread(
                self._store.get_session_tree_fences, live_member_ids
            )
            fences_match = len(current_fences) == len(live_member_ids) and all(
                open_gen.member_fences.get(normalize_root_id(sid)) == fence
                for sid, fence in current_fences.items()
            )
            if not fences_match:
                already_deleted = [m for m in open_gen.member_ids if m not in live_norm_set]
                await asyncio.to_thread(
                    archive.append_event,
                    open_gen,
                    "interrupted",
                    {
                        "deleted_member_ids": already_deleted,
                        "surviving_member_ids": [normalize_root_id(s) for s in live_member_ids],
                        "reason": "fence_mismatch",
                    },
                )
                return None, [], [], False
            already_deleted = [m for m in open_gen.member_ids if m not in live_norm_set]
            await asyncio.to_thread(archive.ensure_pack_durable, open_gen)
            digests, row_hashes, snapshots = await asyncio.to_thread(
                archive.load_pack_digests_and_snapshots, open_gen
            )
            hydrated = replace(
                open_gen,
                member_owned_digests=digests,
                packed_row_hashes=row_hashes,
                member_index_snapshots=snapshots,
            )
            return hydrated, live_member_ids, already_deleted, False

        # Normal path: extract in one read transaction and write a new durable pack.
        tree_rows = await asyncio.to_thread(
            archive.extract_tree_rows, workspace_id, root_id, live_member_ids
        )
        record = await asyncio.to_thread(
            archive.write_pack, workspace_id, tree_rows, packed_at=now_ts
        )
        return record, live_member_ids, [], True

    async def _delete_packed_tree(
        self,
        archive: ColdArchive,
        root_id: str,
        archived_at: int,
        cutoff: int,
        record: PackRecord,
        members_bottom_up: list[str],
        already_deleted: list[str],
        summary: RetentionSummary,
    ) -> tuple[list[str], str | None]:
        """Delete each member bottom-up with per-member recheck and fence verification."""
        deleted_ids = list(already_deleted)
        for index, session_id in enumerate(members_bottom_up):
            remaining = members_bottom_up[index:]
            if not await asyncio.to_thread(
                self._store.session_tree_still_expired, root_id, archived_at, cutoff
            ):
                return deleted_ids, "tree_no_longer_expired"
            if not await self._session_tree_idle(remaining):
                return deleted_ids, "tree_not_idle"
            current_fences = await asyncio.to_thread(
                self._store.get_session_tree_fences, remaining
            )
            if len(current_fences) != len(remaining) or any(
                record.member_fences.get(normalize_root_id(sid)) != fence
                for sid, fence in current_fences.items()
            ):
                return deleted_ids, "fence_mismatch"
            # Deletion leases follow task completion, even on failure.
            norm_sid = normalize_root_id(session_id)
            search_index = getattr(self._store, "search_index", None)
            index_enabled = bool(
                search_index is not None and getattr(search_index, "enabled", False)
            )
            member_snapshot = record.member_index_snapshots.get(norm_sid)
            if index_enabled and member_snapshot is None:
                return deleted_ids, "missing_index_snapshot"
            guard = RetentionDeleteGuard(
                root_id=root_id,
                expected_subtree_ids=frozenset({norm_sid}),
                remaining_member_ids=tuple(remaining),
                expected_fences=dict(record.member_fences),
                expected_archived_at=archived_at,
                cutoff=cutoff,
                expected_owned_digest=record.member_owned_digests.get(norm_sid, ""),
                packed_row_hashes=record.packed_row_hashes,
                io_lock_factory=archive.io_lock,
                member_index_snapshot=member_snapshot,
                require_search_index_snapshot=index_enabled,
            )
            try:
                delete_fn: Any = self._delete_session
                params = inspect.signature(delete_fn).parameters
                accepts_guard = "retention_guard" in params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                if accepts_guard:
                    await asyncio.ensure_future(delete_fn(session_id, retention_guard=guard))
                else:
                    await asyncio.ensure_future(delete_fn(session_id))
            except RetentionGuardError as exc:
                return deleted_ids, exc.reason
            deleted_ids.append(norm_sid)
            summary.sessions_deleted += 1
            if summary.sessions_deleted >= SESSION_CAP:
                summary.capped = True
                return deleted_ids, None
        return deleted_ids, None

    def _write_summary(self, summary: RetentionSummary) -> None:
        path = self._resolve_data_dir() / "system-status" / STATUS_FILENAME
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(asdict(summary), handle)
                os.replace(temporary, path)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(temporary)
        except OSError:
            _logger.warning("Could not write session archive summary", exc_info=True)
