"""Shared owner-pid marker, orphan prune and instruction preamble for bridge dirs.

Each native coding-agent harness (claude / codex / antigravity / opencode /
pi) keeps a per-session bridge directory under its own bridge root holding the
``bridge.json`` token, MCP/policy config, and hook state. Some harnesses also
co-locate persistent resume state there. When a launcher crashes or a session
is abandoned, disposable bridge material must be reclaimed without deleting
state the native runtime needs to resume.

Every bridge dir carries an ``owner.pid`` marker naming the process that
prepared it. The marker is refreshed on every turn's bridge prep. The sweep
considers dirs whose owner is provably dead while leaving live dirs alone;
harnesses may apply an additional retention policy, which also decides
whether an unmarked dir is reclaimable.

This module factors the marker write and the per-root sweep so all five
harnesses share one implementation (the per-harness modules only supply their
own bridge root), plus a dynamic cross-harness reaper for host maintenance or
standalone runner startup. It mirrors the terminal orphan sweep
(``inner/terminal.py:reap_orphaned_terminals``) and reuses that module's
canonical process-liveness predicate.

It also owns the session-scoped instruction preamble: the composed startup
text a launch stages in the bridge dir, which the harness's executor prepends
to the first injected user message and clears only once that injection lands.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from omnigent.process_logging import data_dir

_logger = logging.getLogger(__name__)

OWNER_PID_FILENAME = "owner.pid"
_LOCK_DIR_NAME = ".locks"
#: A dead-owner bridge dir for a replay-capable harness is kept this long.
ORPHAN_RETENTION_SECONDS = 30 * 24 * 60 * 60
#: Native attachment caches are read directly by active transcripts and nothing
#: restores them, so they stay longer than common bridge dirs.
ATTACHMENT_CACHE_RETENTION_SECONDS = 70 * 24 * 60 * 60


def native_bridge_data_dir() -> Path:
    """
    Return the configured data dir as an absolute path for native bridge roots.

    Native harness children run in the session's workspace, not the host's
    launch directory, so a relative ``OMNIGENT_DATA_DIR`` must be anchored in
    the originating process before bridge paths or the relay's pinned data dir
    cross that boundary. Like the relay's bridge-dir validation, this only
    normalizes syntactically and never follows symlinks.

    :returns: Absolute data dir, e.g. ``Path("/home/me/.omnigent")``.
    """
    return Path(os.path.abspath(os.fspath(data_dir())))


def _bridge_dir_lock(bridge_dir: Path) -> FileLock:
    """Return the stable cross-process lock for one bridge directory."""
    lock_dir = bridge_dir.parent / _LOCK_DIR_NAME
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return FileLock(str(lock_dir / f"{bridge_dir.name}.lock"), mode=0o600)


@contextmanager
def bridge_dir_preparation_lock(bridge_dir: Path, *, timeout_s: float = -1) -> Iterator[None]:
    """Exclude cleanup while preparing a bridge or updating its ownership."""
    with _bridge_dir_lock(bridge_dir).acquire(timeout=timeout_s):
        yield


@contextmanager
def attachment_dir_lock(attachments_dir: Path) -> Iterator[None]:
    """Keep the expired-cache sweep off *attachments_dir* while a file is placed there."""
    with _bridge_dir_lock(attachments_dir):
        yield


@contextmanager
def try_bridge_dir_cleanup_lock(bridge_dir: Path) -> Iterator[bool]:
    """Try to exclude bridge preparation without ever blocking cleanup."""
    lock = _bridge_dir_lock(bridge_dir)
    try:
        lock.acquire(timeout=0)
    except FileLockTimeout:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


def read_bridge_session_id(bridge_dir: Path, *, filename: str = "state.json") -> str | None:
    """Read the owner independently of runtime fields; invalid existing state raises."""
    try:
        raw = json.loads((bridge_dir / filename).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    session_id = raw.get("session_id") if isinstance(raw, dict) else None
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("ownership metadata has no session id")
    return session_id


def write_owner_pid_marker(bridge_dir: Path) -> None:
    """
    Record the current process pid as the owner of *bridge_dir*.

    Written on every bridge prep so the marker always names the live
    runner; :func:`prune_orphaned_dirs` reaps only dirs whose marker
    names a provably-dead process. Best-effort: a failed write (e.g. the
    dir vanished mid-crash) never raises, matching ``inner/terminal.py``'s
    owner.pid convention.

    :param bridge_dir: Per-session bridge directory to mark.
    """
    with contextlib.suppress(OSError):
        (bridge_dir / OWNER_PID_FILENAME).write_text(str(os.getpid()), encoding="utf-8")


def orphan_retention_expired(
    bridge_dir: Path,
    *,
    retention_seconds: int | None = None,
) -> bool:
    """
    Return whether a dead-owner bridge dir is past its retention window.

    True only when every file under *bridge_dir* was last modified at or
    before the cutoff; an empty directory uses its own modification time.
    Symlinks are lstat'ed, never followed. Fails closed
    (keeps the directory) whenever a file's activity cannot be established.

    :param bridge_dir: Per-session bridge directory to evaluate.
    :param retention_seconds: Optional override retention window in seconds
        (defaults to :data:`ORPHAN_RETENTION_SECONDS`).
    :returns: ``True`` when the directory may be reclaimed.
    """
    window = ORPHAN_RETENTION_SECONDS if retention_seconds is None else retention_seconds
    cutoff = time.time() - window
    scan_failed = False
    saw_file = False

    def _record_scan_failure(_error: OSError) -> None:
        nonlocal scan_failed
        scan_failed = True

    for directory, _subdirs, filenames in os.walk(
        bridge_dir,
        onerror=_record_scan_failure,
        followlinks=False,
    ):
        for filename in filenames:
            saw_file = True
            try:
                if os.lstat(Path(directory) / filename).st_mtime > cutoff:
                    return False
            except OSError:
                return False
    if not saw_file:
        try:
            return not scan_failed and os.lstat(bridge_dir).st_mtime <= cutoff
        except OSError:
            return False
    return not scan_failed


def prune_orphaned_dirs(
    bridge_root: Path,
    *,
    should_prune: Callable[[Path], bool] | None = None,
    on_keep: Callable[[Path], None] | None = None,
) -> int:
    """
    Remove per-session bridge dirs under *bridge_root* whose owner is dead.

    The in-run analog of the terminal/process orphan sweeps: scans
    *bridge_root* and removes each immediate child dir whose ``owner.pid``
    marker names a process that no longer exists. A harness may provide an
    additional eligibility predicate, such as a minimum inactivity period.
    Conservative in the dangerous direction — a reused/foreign pid reads as
    alive and is left.
    Cleanup holds the bridge directory's stable lock while checking the owner
    marker, liveness, and harness-specific eligibility and while removing the
    directory. A replacement runner holds the same lock throughout bridge
    preparation, so cleanup either finishes before preparation begins or skips
    the actively prepared directory. The final marker reread remains as a
    conservative guard against uncoordinated marker writers.
    A dir with no marker predates the marker or never had a bridge prepared,
    so there is no owner to prove dead: it is removed only when *should_prune*
    accepts it, and kept when the harness has no retention policy. A dir with
    an unparseable marker is always kept.
    The session's attachment cache is left in place because a resumed
    transcript still reads it; :func:`prune_expired_attachment_caches` retires it.

    Reuses ``inner/terminal.py:_process_alive`` as the liveness predicate.

    :param bridge_root: The harness's bridge root, e.g.
        ``~/.omnigent/codex-native``.
    :param should_prune: Optional harness-specific eligibility predicate called
        once the owner is proven dead or the marker is missing. The predicate
        runs under the directory's cleanup lock, so it may trim in place before
        answering. ``None`` removes every dead-owner directory and keeps
        every unmarked one.
    :param on_keep: Optional hook called, under the cleanup lock, for a
        dead-owner directory *should_prune* decided to keep (adapted from
        omnigent-ae-public, Copyright 2026 Analytic Endeavors LLC, Apache-2.0).
    :returns: The number of orphaned bridge dirs removed.
    """
    if not bridge_root.exists():
        return 0
    from omnigent.inner.terminal import _process_alive

    pruned = 0
    for entry in bridge_root.iterdir():
        if not entry.is_dir() or entry.name == _LOCK_DIR_NAME:
            continue
        with try_bridge_dir_cleanup_lock(entry) as acquired:
            if not acquired or entry.is_symlink() or entry.is_junction():
                continue
            marker = entry / OWNER_PID_FILENAME
            pid: int | None
            try:
                pid = int(marker.read_text(encoding="utf-8").strip())
            except FileNotFoundError:
                pid = None
            except (OSError, ValueError):
                continue
            if pid is None and should_prune is None:
                continue
            if pid is not None and _process_alive(pid):
                continue
            if should_prune is not None:
                try:
                    eligible = should_prune(entry)
                except Exception:
                    _logger.exception("Error checking orphaned bridge dir %s", entry)
                    continue
                if not eligible:
                    if on_keep is not None and pid is not None:
                        try:
                            on_keep(entry)
                        except Exception:
                            _logger.exception("Error keeping orphaned bridge dir %s", entry)
                    continue
            confirmed_pid: int | None
            try:
                confirmed_pid = int(marker.read_text(encoding="utf-8").strip())
            except FileNotFoundError:
                confirmed_pid = None
            except (OSError, ValueError):
                continue
            if confirmed_pid != pid or (
                confirmed_pid is not None and _process_alive(confirmed_pid)
            ):
                continue
            shutil.rmtree(entry, ignore_errors=True)
            pruned += 1
    return pruned


_ATTACHMENT_CACHE_NAME = re.compile(r"(?:s-)?[0-9a-f]{32}")


def prune_expired_attachment_caches(attachments_dir: Path | None = None) -> int:
    """
    Remove attachment dirs whose newest file is past :data:`ATTACHMENT_CACHE_RETENTION_SECONDS`.

    Covers bridge-keyed caches and session-keyed ``s-*`` dirs; symlinks, files
    and other names are left alone. A dir is re-checked under the lock its
    writers hold, and skipped while one holds it.

    :param attachments_dir: The attachments directory to sweep. Defaults to
        ``native_attachments.attachments_root()``.
    :returns: The number of attachment caches removed.
    """
    if attachments_dir is None:
        from omnigent.inner.native_attachments import attachments_root

        attachments_dir = attachments_root()
    if not attachments_dir.exists():
        return 0
    removed = 0
    try:
        for entry in attachments_dir.iterdir():
            if not _ATTACHMENT_CACHE_NAME.fullmatch(entry.name):
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            with try_bridge_dir_cleanup_lock(entry) as acquired:
                if not acquired or not orphan_retention_expired(
                    entry, retention_seconds=ATTACHMENT_CACHE_RETENTION_SECONDS
                ):
                    continue
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    removed += 1
    except OSError:
        _logger.warning(
            "Error scanning attachment caches under %s", attachments_dir, exc_info=True
        )
    return removed


def reap_orphaned_native_bridge_dirs(*, expire_history: bool | None = None) -> int:
    """
    Sweep orphaned bridge dirs across every native harness during maintenance.

    Iterates the registered native coding agents and invokes each one's
    module-level ``prune_orphaned_bridge_dirs`` when history expiry is enabled.
    Otherwise it invokes ``prune_orphaned_bridge_runtime_files`` if defined.
    The bridge module name is derived from the
    agent key (``omnigent.harnesses.<key>_native.bridge``). Each harness's prune is
    isolated: an import failure, a missing pruner, or a raising pruner
    never aborts the sweep of the others.

    Mirrors ``inner/terminal.py:reap_orphaned_terminals``; host maintenance and
    standalone runners call this to reclaim dirs leaked by a prior runner that
    died without running the explicit delete path.

    :param expire_history: The host's resolved opt-in, read here for standalone runners.
    :returns: The total number of orphaned bridge dirs and expired attachment caches removed.
    """
    # Imported lazily to avoid an import cycle: the per-harness bridge
    # modules import this module for the marker/prune helpers.
    from omnigent.harness_plugins import native_agents

    if expire_history is None:
        from omnigent.config import native_history_cleanup_enabled

        expire_history = native_history_cleanup_enabled()
    prune_method = (
        "prune_orphaned_bridge_dirs" if expire_history else "prune_orphaned_bridge_runtime_files"
    )
    pruned = 0
    for agent in native_agents():
        module_name = f"omnigent.harnesses.{agent.key}_native.bridge"
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            # The harness is simply not importable here — a stdlib module its
            # bridge needs was not built into this interpreter, an extra is not
            # installed. Skipping it is the documented behaviour, so it does not
            # rank as a session error.
            _logger.warning(
                "Skipping native bridge module %s in the orphan sweep: not importable",
                module_name,
                exc_info=True,
            )
            continue
        except Exception:
            # The module imported and then raised — a defect in the bridge, not
            # an absent harness. Still skipped, but worth an error.
            _logger.exception(
                "Error importing native bridge module %s for orphan sweep",
                module_name,
            )
            continue
        prune = getattr(module, prune_method, None)
        if prune is None:
            continue
        try:
            pruned += prune()
        except Exception:
            _logger.exception(
                "Error pruning orphaned bridge dirs for native agent %s",
                agent.key,
            )
    if expire_history:
        try:
            pruned += prune_expired_attachment_caches()
        except Exception:
            _logger.exception("Error pruning expired native attachment caches")
    return pruned


#: Session-scoped startup instructions staged for the first injected message.
_INSTRUCTIONS_PREAMBLE_FILE = "instructions_preamble.txt"
AGENT_INSTRUCTIONS_OPEN_TAG = "<omnigent_agent_instructions>"
AGENT_INSTRUCTIONS_CLOSE_TAG = "</omnigent_agent_instructions>"
_AGENT_INSTRUCTIONS_HEADER = (
    "These are your operating instructions for this session; follow them "
    "throughout, not just for this message:"
)
# Second alternative: an unterminated block (truncated, no close tag) strips
# to end-of-text rather than mirroring the raw block.
_AGENT_INSTRUCTIONS_BLOCK_RE = re.compile(
    rf"{re.escape(AGENT_INSTRUCTIONS_OPEN_TAG)}.*?{re.escape(AGENT_INSTRUCTIONS_CLOSE_TAG)}"
    rf"|{re.escape(AGENT_INSTRUCTIONS_OPEN_TAG)}.*",
    re.DOTALL,
)


def write_agent_instructions_preamble(bridge_dir: Path, instructions: str) -> None:
    """Stage the session's startup instructions for the first injected message.

    The harness reads them once, so unlike a vendor startup flag this is a
    weaker channel — used where no session-scoped startup channel exists.

    :param bridge_dir: Per-session bridge directory.
    :param instructions: Instructions for the session; blank writes nothing.
    """
    if not instructions.strip():
        return
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (bridge_dir / _INSTRUCTIONS_PREAMBLE_FILE).write_text(instructions, encoding="utf-8")


def read_agent_instructions_preamble(bridge_dir: Path) -> str | None:
    """Return staged instructions, or ``None`` when there are none.

    Left in place until :func:`clear_agent_instructions_preamble`, so a failed
    first injection retries with the instructions rather than losing them.
    """
    try:
        text = (bridge_dir / _INSTRUCTIONS_PREAMBLE_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    return text or None


def clear_agent_instructions_preamble(bridge_dir: Path) -> None:
    """Drop the staged instructions once they have been delivered."""
    with contextlib.suppress(OSError):
        (bridge_dir / _INSTRUCTIONS_PREAMBLE_FILE).unlink()


def wrap_agent_instructions(instructions: str, user_text: str) -> str:
    """Frame staged instructions ahead of the session's first user message.

    :param instructions: Verbatim session instructions.
    :param user_text: The message text this call prefixes.
    :returns: The framed instructions followed by the user text.
    """
    body = instructions.strip()
    body = body.replace(AGENT_INSTRUCTIONS_OPEN_TAG, "[omnigent_agent_instructions]").replace(
        AGENT_INSTRUCTIONS_CLOSE_TAG, "[/omnigent_agent_instructions]"
    )
    return (
        f"{AGENT_INSTRUCTIONS_OPEN_TAG}\n"
        f"{_AGENT_INSTRUCTIONS_HEADER}\n\n"
        f"{body}\n"
        f"{AGENT_INSTRUCTIONS_CLOSE_TAG}\n\n"
        f"{user_text}"
    )


def strip_agent_instructions_block(text: str) -> str:
    """Drop a ``wrap_agent_instructions`` block from a mirrored user turn.

    The executor's injected instructions are context for the harness, not
    something the user typed; a forwarder mirroring the TUI's stored turn back
    to the server must strip them so the mirrored text matches what the server
    queued (pending-input reconciliation matches normalized text exactly).

    :param text: The stored/mirrored text, which may carry the block anywhere
        in it (harnesses that also fence fork-history strip that separately).
    :returns: *text* with the block removed, not yet whitespace-trimmed.
    """
    return _AGENT_INSTRUCTIONS_BLOCK_RE.sub("", text)
