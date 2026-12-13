"""Idle session auto-archive — a backstop for sessions nobody archived.

Archiving is normally an explicit act: whoever finishes with a session archives
it. Sessions that no one tidied up then stay in the sidebar, in the task board's
stopped counts and in the live database forever, because tier-2 retention
(:class:`~omnigent.server.session_retention.SessionRetention`) only moves
**archived** trees. This sweep fills that gap: with a configured idle window
(product default ``0`` = off), unarchived sessions whose last activity is older
than the window are archived, and they immediately enter the ordinary archive
search and the rolling hot window.

The sweep is deliberately conservative, because the harm it could do is hiding
work a human still expects to see:

* Cost tracks **candidates**, not table size. Each tier is a keyset seek on
  ``ix_conversations_archived_updated`` (``archived = false AND updated_at <
  cutoff``, ``LIMIT`` pages of :data:`_PAGE_SIZE`), capped at
  :data:`SESSION_CAP` archives per sweep. Nothing is backfilled and no query
  scans the conversations table. This is the lesson of upstream ``#17285``,
  reverted by ``#17501`` for per-replica full-table scans and backfills.
* Every exclusion is rechecked **inside the write transaction**
  (:meth:`~omnigent.stores.conversation_store.sqlalchemy_store.SqlAlchemyConversationStore.archive_conversation_if_idle`):
  a running turn, background work, a pending approval or question (durable card
  included), a scheduled-task bind or run in flight, a future durable wake, an
  active keep-warm episode, a pin, a family pin, a ``omnigent.retain`` mark, or
  any non-archived descendant. A message, pin or child that lands after the scan
  wins over the archive.
* The sweep never escalates: no worktree deletion, no CLI teardown, no pin
  removal. It only sets the archive flag with its provenance.
* Bottom-up: a parent is skipped while any descendant is unarchived, so a tree
  retires leaf by leaf across passes (and across sweeps) instead of hiding live
  children.

``dry_run`` (config key ``session_auto_archive_dry_run``) runs the same scan and
classification, logs and records candidates, and writes no archive transition.
``last_run`` lands in ``<data_dir>/system-status/session-auto-archive.json``
and is surfaced by ``GET /v1/session-archive``.

The loop is shaped like :class:`~omnigent.server.session_retention.SessionRetention`:
``start``/``shutdown`` own one task, ``_run`` loops ``sweep_once`` plus
``asyncio.sleep`` swallowing errors, and tests drive ``sweep_once`` directly
with an injected clock.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.runtime import pending_elicitations
from omnigent.server.routes._sessions.common import (
    _ARCHIVE_REASON_IDLE_AUTO_ARCHIVE,
    _ARCHIVE_REASON_LABEL_KEY,
    _ARCHIVED_BY_AUTO_ARCHIVE,
    _ARCHIVED_BY_LABEL_KEY,
)
from omnigent.server.routes._sessions.helpers import (
    _prune_session_read_state,
    _publish_child_status_to_parent,
)
from omnigent.server.server_config import (
    session_auto_archive_child_days,
    session_auto_archive_child_days_config_default,
    session_auto_archive_days,
    session_auto_archive_days_config_default,
    session_auto_archive_dry_run,
)
from omnigent.server.sharing_settings import (
    read_session_auto_archive_child_days_override,
    read_session_auto_archive_days_override,
)
from omnigent.stores.conversation_store import IdleArchiveCandidate, IdleArchiveOutcome
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_logger = logging.getLogger(__name__)

SECONDS_PER_DAY = 86_400
FIRST_SWEEP_DELAY_S = 300
SWEEP_INTERVAL_S = 3_600
# Most sessions one sweep archives; the rest wait for the next hour.
SESSION_CAP = 500
_PAGE_SIZE = 200
# Passes over one tier per sweep: the first archives leaves, later passes pick
# up parents whose children just archived. A pass that archives nothing ends it.
_MAX_PASSES = 4
# Bound on the rows a preview or a dry run classifies, so an admin preview can
# never walk a whole idle backlog of millions of rows.
PREVIEW_SCAN_CAP = 2_000
PREVIEW_LIMIT_DEFAULT = 50
PREVIEW_LIMIT_MAX = 500
_SAMPLE_CAP = 50
# Small yield every N archives so normal HTTP traffic is unaffected.
_YIELD_EVERY = 25
_YIELD_S = 0.02
STATUS_FILENAME = "session-auto-archive.json"
# How long the discovered workspace list is reused. Discovery reads the whole
# eligible index range to find tenant partitions, so it stays off the hourly
# path; a workspace that appears later joins within a day.
WORKSPACE_REFRESH_S = 86_400

# Provenance the sweep stamps so an operator can tell auto-archived rows apart
# and the unarchive route can clear it.
PROVENANCE_LABELS: Mapping[str, str] = {
    _ARCHIVE_REASON_LABEL_KEY: _ARCHIVE_REASON_IDLE_AUTO_ARCHIVE,
    _ARCHIVED_BY_LABEL_KEY: _ARCHIVED_BY_AUTO_ARCHIVE,
}

# Every exclusion the sweep can report; ``excluded_counts`` always carries all
# of them so an operator sees a zero instead of a missing key.
EXCLUSION_REASONS: tuple[str, ...] = (
    "busy",
    "pending_prompt",
    "scheduled_or_timer",
    "keep_warm",
    "pinned",
    "active_descendant",
)

# A row that moved between the page read and its check (a new message, another
# archive, a delete): not a protection, just no longer a candidate.
REFRESHED_REASON = "refreshed"

Tier = Literal["top_level", "child"]


async def _sleep(seconds: float) -> None:
    """Indirection over ``asyncio.sleep`` so tests can observe pacing safely."""
    await asyncio.sleep(seconds)


@dataclass
class AutoArchiveSummary:
    """One sweep's or dry run's totals across processed workspaces."""

    mode: str
    days: int = 0
    child_days: int = 0
    top_level_archived: int = 0
    child_archived: int = 0
    archived: int = 0
    would_archive: int = 0
    skipped: int = 0
    refreshed: int = 0
    examined: int = 0
    errors: int = 0
    capped: bool = False
    orphaned_under_archived: int = 0
    excluded_counts: dict[str, int] = field(default_factory=dict)
    top_level_cutoff: int | None = None
    child_cutoff: int | None = None
    ran_at: int | None = None
    workspaces: list[int] = field(default_factory=list)
    workspaces_discovered_at: int | None = None
    samples: list[dict[str, Any]] = field(default_factory=list)


def _iso(epoch: int | None) -> str | None:
    """Render an epoch second as a UTC ISO-8601 stamp."""
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")


def _local_session_busy(session_id: str) -> bool:
    """Whether this replica's live caches say the session is working right now.

    The relay status cache and the background-work caches update before their
    best-effort row writes, so on the replica that owns a session's tunnel they
    are fresher than ``omnigent_conversation_metadata``. A replica that does not
    own the tunnel reads the row value instead; both are checked.
    """
    from omnigent.server.routes._sessions.orchestration import (
        _session_background_agents_cache,
        _session_background_task_count_cache,
        _session_status_cache,
    )

    if _session_status_cache.get(session_id) in ("running", "waiting"):
        return True
    if _session_background_task_count_cache.get(session_id):
        return True
    return bool(_session_background_agents_cache.get(session_id))


def _candidate_payload(
    candidate: IdleArchiveCandidate, now: int, *, workspace_id: int
) -> dict[str, Any]:
    """Describe one candidate the way the preview and dry-run samples show it."""
    return {
        "id": candidate.id,
        "title": candidate.title,
        "workspace_id": workspace_id,
        "tier": candidate.tier,
        "parent_id": candidate.parent_conversation_id,
        "root_id": candidate.root_conversation_id,
        "updated_at": candidate.updated_at,
        "idle_seconds": max(0, now - candidate.updated_at),
        "parent_archived": candidate.parent_archived,
    }


class SessionAutoArchive:
    """Archive unarchived sessions idle past the configured window."""

    def __init__(
        self,
        conversation_store: SqlAlchemyConversationStore,
        *,
        data_dir: Path | Callable[[], Path],
        clock: Callable[[], int] = now_epoch,
        pending_prompt_count: Callable[[str], int] = pending_elicitations.count_for,
        local_busy: Callable[[str], bool] = _local_session_busy,
    ) -> None:
        self._store = conversation_store
        self._data_dir = data_dir
        self._clock = clock
        self._pending_prompt_count = pending_prompt_count
        self._local_busy = local_busy
        self._task: asyncio.Task[None] | None = None
        self._sweep_lock = asyncio.Lock()

    def _resolve_data_dir(self) -> Path:
        return self._data_dir() if callable(self._data_dir) else self._data_dir

    @property
    def status_path(self) -> Path:
        """Where the last sweep's status JSON lives."""
        return self._resolve_data_dir() / "system-status" / STATUS_FILENAME

    def read_last_status(self) -> dict[str, Any] | None:
        """Return the last recorded sweep status JSON, or ``None`` if absent."""
        path = self.status_path
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="session-auto-archive")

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
                _logger.exception("Idle session auto-archive sweep failed; retrying next hour")
            await asyncio.sleep(SWEEP_INTERVAL_S)

    # -- settings -------------------------------------------------------

    @staticmethod
    def _windows() -> tuple[int, int]:
        """Effective ``(top_level_days, child_days)``; ``0`` disables that tier."""
        return session_auto_archive_days(), session_auto_archive_child_days()

    @staticmethod
    def settings_payload() -> dict[str, Any]:
        """The ``auto_archive`` block ``GET /v1/session-archive`` returns."""
        days, child_days = SessionAutoArchive._windows()
        dry_run = session_auto_archive_dry_run()
        if days <= 0 and child_days <= 0:
            state = "off"
        elif dry_run:
            state = "dry-run"
        else:
            state = "running"
        return {
            "days": days,
            "days_config_default": session_auto_archive_days_config_default(),
            "days_override": read_session_auto_archive_days_override(),
            "child_days": child_days,
            "child_days_config_default": session_auto_archive_child_days_config_default(),
            "child_days_override": read_session_auto_archive_child_days_override(),
            "max_days": _max_days(),
            "dry_run": dry_run,
            "state": state,
        }

    # -- preview --------------------------------------------------------

    async def preview(
        self,
        workspace_id: int,
        *,
        days: int | None = None,
        child_days: int | None = None,
        limit: int = PREVIEW_LIMIT_DEFAULT,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Classify the idle backlog without writing anything.

        The same scan, exclusions and ordering the sweep uses, bounded by
        :data:`PREVIEW_SCAN_CAP` rows per tier; ``truncated`` says whether the
        cap cut the scan short.

        :param workspace_id: Workspace whose backlog is previewed.
        :param days: Top-level window to preview, or the configured one.
        :param child_days: Child window to preview, or the configured one.
        :param limit: Most candidate rows to list.
        :param now: Reference epoch second, default: the injected clock.
        :returns: Cutoffs, per-tier counts, exclusion counts and candidate rows.
        """

        def _scan() -> dict[str, Any]:
            configured_days, configured_child = self._windows()
            top_days = configured_days if days is None else days
            child_window_days = configured_child if child_days is None else child_days
            reference = self._clock() if now is None else now
            top_cutoff = reference - top_days * SECONDS_PER_DAY if top_days > 0 else None
            child_cutoff = (
                reference - child_window_days * SECONDS_PER_DAY if child_window_days > 0 else None
            )
            excluded = dict.fromkeys(EXCLUSION_REASONS, 0)
            counts = {"top_level": 0, "child": 0}
            listed: list[dict[str, Any]] = []
            truncated = False
            orphaned = 0
            refreshed = 0
            with workspace_scope(workspace_id):
                for tier, cutoff in (("child", child_cutoff), ("top_level", top_cutoff)):
                    if cutoff is None:
                        continue
                    page_cursor: tuple[int, str] | None = None
                    scanned = 0
                    while scanned < PREVIEW_SCAN_CAP:
                        page = self._store.list_idle_archive_candidates(
                            updated_before=cutoff,
                            tier=tier,
                            limit=min(_PAGE_SIZE, PREVIEW_SCAN_CAP - scanned),
                            after=page_cursor,
                            with_parent_state=True,
                        )
                        if not page:
                            break
                        scanned += len(page)
                        for candidate, reason in self._classify_page(page, cutoff, reference):
                            if candidate.parent_archived:
                                orphaned += 1
                            if reason is not None:
                                if reason == REFRESHED_REASON:
                                    refreshed += 1
                                else:
                                    excluded[reason] += 1
                                continue
                            counts[tier] += 1
                            if len(listed) < limit:
                                listed.append(
                                    _candidate_payload(
                                        candidate, reference, workspace_id=workspace_id
                                    )
                                )
                        if len(page) < _PAGE_SIZE:
                            break
                        page_cursor = (page[-1].updated_at, page[-1].id)
                    if scanned >= PREVIEW_SCAN_CAP:
                        truncated = True
            return {
                "workspace_id": workspace_id,
                "days": top_days,
                "child_days": child_window_days,
                "top_level_cutoff": top_cutoff,
                "top_level_cutoff_iso": _iso(top_cutoff),
                "child_cutoff": child_cutoff,
                "child_cutoff_iso": _iso(child_cutoff),
                "top_level_count": counts["top_level"],
                "child_count": counts["child"],
                "total_count": counts["top_level"] + counts["child"],
                "truncated": truncated,
                "excluded_counts": excluded,
                "refreshed_count": refreshed,
                "orphaned_under_archived": orphaned,
                "candidates": listed,
                "dry_run": session_auto_archive_dry_run(),
                "state": "off" if top_days <= 0 and child_window_days <= 0 else "running",
                "ran_at": reference,
            }

        return await asyncio.to_thread(_scan)

    def _classify_page(
        self,
        page: Sequence[IdleArchiveCandidate],
        cutoff: int,
        now: int,
    ) -> list[tuple[IdleArchiveCandidate, str | None]]:
        """Attach each candidate's reason for not being archived, if it has one.

        Blocking (run in a worker thread): the database-visible protections in
        one bulk read, then this replica's live state, the in-memory prompt
        count and the child check for rows that survived.
        """
        reasons = self._store.idle_archive_blockers(
            [candidate.id for candidate in page], idle_before=cutoff, now=now
        )
        classified: list[tuple[IdleArchiveCandidate, str | None]] = []
        parents: set[str] | None = None
        for candidate in page:
            reason = reasons.get(candidate.id)
            if reason is not None:
                classified.append((candidate, _exclusion_reason(reason)))
                continue
            if self._local_busy(candidate.id):
                classified.append((candidate, "busy"))
                continue
            if self._pending_prompt_count(candidate.id) > 0:
                classified.append((candidate, "pending_prompt"))
                continue
            if parents is None:
                parents = self._store.idle_archive_parent_ids([c.id for c in page])
            classified.append(
                (candidate, "active_descendant" if candidate.id in parents else None)
            )
        return classified

    # -- sweep ----------------------------------------------------------

    async def sweep_once(
        self,
        *,
        now: int | None = None,
        max_archives: int | None = None,
        dry_run: bool | None = None,
        workspace_ids: Sequence[int] | None = None,
    ) -> AutoArchiveSummary:
        """Run one bounded sweep over every workspace, then record its status."""
        async with self._sweep_lock:
            return await self._sweep_locked(
                now=now,
                max_archives=max_archives,
                dry_run=dry_run,
                workspace_ids=workspace_ids,
            )

    async def _sweep_locked(
        self,
        *,
        now: int | None,
        max_archives: int | None,
        dry_run: bool | None,
        workspace_ids: Sequence[int] | None,
    ) -> AutoArchiveSummary:
        days, child_days = self._windows()
        ran_at = self._clock() if now is None else now
        if days <= 0 and child_days <= 0:
            summary = AutoArchiveSummary(mode="off", ran_at=ran_at)
            await asyncio.to_thread(self._write_summary, summary)
            _logger.info("Idle session auto-archive: %s", asdict(summary))
            return summary

        dry = session_auto_archive_dry_run() if dry_run is None else dry_run
        top_cutoff = ran_at - days * SECONDS_PER_DAY if days > 0 else None
        child_cutoff = ran_at - child_days * SECONDS_PER_DAY if child_days > 0 else None
        cutoffs = [cutoff for cutoff in (top_cutoff, child_cutoff) if cutoff is not None]
        cap = SESSION_CAP if max_archives is None else max_archives
        summary = AutoArchiveSummary(
            mode="dry-run" if dry else "on",
            days=days,
            child_days=child_days,
            excluded_counts=dict.fromkeys(EXCLUSION_REASONS, 0),
            top_level_cutoff=top_cutoff,
            child_cutoff=child_cutoff,
            ran_at=ran_at,
        )
        if workspace_ids is not None:
            targets = list(workspace_ids)
            discovered_at = ran_at
        else:
            targets, discovered_at = await asyncio.to_thread(
                self._target_workspaces, ran_at, max(cutoffs)
            )
        summary.workspaces = list(targets)
        summary.workspaces_discovered_at = discovered_at
        for workspace_id in targets:
            # A session whose protection is not "a descendant is still live"
            # cannot become eligible again inside this sweep; skipping it in a
            # later pass keeps one exclusion from being counted twice.
            settled: set[str] = set()
            try:
                with workspace_scope(workspace_id):
                    for tier, cutoff in (("child", child_cutoff), ("top_level", top_cutoff)):
                        if cutoff is None:
                            continue
                        await self._sweep_tier(
                            tier, cutoff, dry, summary, cap, ran_at, settled, workspace_id
                        )
                        if summary.capped:
                            break
            except Exception:
                summary.errors += 1
                _logger.exception("Idle session auto-archive failed in workspace %s", workspace_id)
            if summary.capped:
                break

        await asyncio.to_thread(self._write_summary, summary)
        _logger.info("Idle session auto-archive: %s", asdict(summary))
        return summary

    def _fresh_discovery(self, now: int) -> list[int] | None:
        """The recorded workspace list while its discovery is still fresh."""
        last = self.read_last_status()
        if last is None:
            return None
        discovered_at = last.get("workspaces_discovered_at")
        workspaces = last.get("workspaces")
        if not isinstance(discovered_at, int) or not isinstance(workspaces, list):
            return None
        if now - discovered_at >= WORKSPACE_REFRESH_S:
            return None
        return [int(workspace_id) for workspace_id in workspaces]

    def _target_workspaces(self, now: int, updated_before: int) -> tuple[list[int], int]:
        """Workspaces to sweep, discovering them at most once per refresh window.

        Finding tenant partitions means reading every eligible index entry, so a
        sweep reuses the recorded list and refreshes it once a day instead of
        paying that scan every hour.

        :returns: The workspace ids and the discovery stamp to record.
        """
        known = self._fresh_discovery(now)
        if known is not None:
            last = self.read_last_status() or {}
            stamp = last.get("workspaces_discovered_at")
            return known, stamp if isinstance(stamp, int) else now
        discovered = self._store.list_workspace_ids_with_unarchived_before(
            updated_before=updated_before
        )
        return discovered, now

    async def _sweep_tier(
        self,
        tier: Tier,
        cutoff: int,
        dry_run: bool,
        summary: AutoArchiveSummary,
        cap: int,
        now: int,
        settled: set[str],
        workspace_id: int,
    ) -> None:
        """Walk one tier's idle rows once, repeating only to pick up freed parents."""
        for pass_index in range(_MAX_PASSES):
            progressed = 0
            cursor: tuple[int, str] | None = None
            while True:
                page = await asyncio.to_thread(
                    self._store.list_idle_archive_candidates,
                    updated_before=cutoff,
                    tier=tier,
                    limit=_PAGE_SIZE,
                    after=cursor,
                    # Only the dry run reports the parent-archived bucket; the
                    # sweep's write path never reads it, so it keeps the plain
                    # index-ordered statement.
                    with_parent_state=dry_run,
                )
                if not page:
                    break
                reasons = (
                    {
                        candidate.id: reason
                        for candidate, reason in await asyncio.to_thread(
                            self._classify_page, page, cutoff, now
                        )
                    }
                    if dry_run
                    else None
                )
                for candidate in page:
                    if candidate.id in settled:
                        continue
                    summary.examined += 1
                    if summary.archived + summary.would_archive >= cap:
                        summary.capped = True
                        return
                    if reasons is not None:
                        reason = reasons.get(candidate.id)
                        if candidate.parent_archived:
                            summary.orphaned_under_archived += 1
                        if reason is not None:
                            if pass_index == 0:
                                _count_reason(summary, reason)
                            settled.add(candidate.id)
                            continue
                        summary.would_archive += 1
                        progressed += 1
                        if len(summary.samples) < _SAMPLE_CAP:
                            summary.samples.append(
                                _candidate_payload(candidate, now, workspace_id=workspace_id)
                            )
                        continue
                    if self._local_busy(candidate.id) or self._pending_prompt_count(candidate.id):
                        # A card or a running turn this replica holds in memory may
                        # not have reached the metadata row yet; the store cannot
                        # see it.
                        if pass_index == 0:
                            _count_reason(
                                summary,
                                "busy" if self._local_busy(candidate.id) else "pending_prompt",
                            )
                        settled.add(candidate.id)
                        continue
                    outcome = await asyncio.to_thread(
                        self._store.archive_conversation_if_idle,
                        candidate.id,
                        idle_before=cutoff,
                        now=now,
                        provenance=PROVENANCE_LABELS,
                    )
                    if outcome != "archived":
                        reason = _exclusion_reason(outcome)
                        if reason is not None and pass_index == 0:
                            # Later passes re-see a persisted protection; count
                            # each candidate once per sweep.
                            _count_reason(summary, reason)
                        if outcome != "active_descendant":
                            # Only a freed child can make this row eligible again.
                            settled.add(candidate.id)
                        continue
                    summary.archived += 1
                    if tier == "child":
                        summary.child_archived += 1
                    else:
                        summary.top_level_archived += 1
                    progressed += 1
                    self._after_archive(candidate)
                    if summary.archived % _YIELD_EVERY == 0:
                        await _sleep(_YIELD_S)
                if len(page) < _PAGE_SIZE:
                    break
                cursor = (page[-1].updated_at, page[-1].id)
            if summary.archived + summary.would_archive >= cap:
                # The cap can be reached on the last row of a page; stop the
                # whole sweep instead of asking the next tier for a page.
                summary.capped = True
                return
            if dry_run or progressed == 0:
                return

    @staticmethod
    def _after_archive(candidate: IdleArchiveCandidate) -> None:
        """Publish the row's new (hidden) state to a live parent and drop read state."""
        if candidate.parent_conversation_id is not None:
            _publish_child_status_to_parent(candidate.id, None)
        _prune_session_read_state(candidate.id)

    # -- status ---------------------------------------------------------

    def _write_summary(self, summary: AutoArchiveSummary) -> None:
        """Replace the status JSON atomically; a write failure never fails a sweep."""
        path = self.status_path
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
            _logger.warning("Could not write idle auto-archive summary", exc_info=True)


def _max_days() -> int:
    """The admin bound on an idle window, imported lazily to avoid a cycle."""
    from omnigent.server.server_config import MAX_SESSION_AUTO_ARCHIVE_DAYS

    return MAX_SESSION_AUTO_ARCHIVE_DAYS


def _count_reason(summary: AutoArchiveSummary, reason: str) -> None:
    """Record one candidate's outcome, in its exclusion bucket or as refreshed."""
    if reason == REFRESHED_REASON:
        summary.refreshed += 1
        return
    summary.skipped += 1
    summary.excluded_counts[reason] = summary.excluded_counts.get(reason, 0) + 1


def _exclusion_reason(outcome: IdleArchiveOutcome) -> str | None:
    """Map a store outcome onto the preview's exclusion buckets."""
    if outcome == "not_idle":
        return REFRESHED_REASON
    if outcome in EXCLUSION_REASONS:
        return outcome
    return None
