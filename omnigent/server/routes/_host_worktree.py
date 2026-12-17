"""
Server-side proxies for the host git-worktree tunnel frames.

Like ``_workspace_validation._ask_host_stat``: enqueue a
``host.create_worktree`` / ``host.remove_worktree`` frame, register a
future on the host connection, and await the result with a timeout. The
host (not the server) runs git. See designs/SESSION_GIT_WORKTREE.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import secrets
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.host.frames import (
    CAP_WORKTREE_CREATE_BUDGET,
    HostCreateWorktreeFrame,
    HostFolderFactsFrame,
    HostListWorktreesFrame,
    HostRemoveWorktreeFrame,
    encode_host_frame,
)
from omnigent.host.git_worktree import WORKTREE_CREATE_BUDGET_S
from omnigent.server.host_registry import HostConnection, HostRegistry

_logger = logging.getLogger(__name__)

# Above the host's own git timeout (120 s) so the host's specific error
# surfaces instead of a generic server-side timeout.
_WORKTREE_TIMEOUT_S: float = 150.0

# Optional existing-tree discovery must not hold session persistence behind a busy host.
_WORKTREE_LOOKUP_TIMEOUT_S: float = 5.0

# Folder facts run five short git reads with a 10 s per-command host
# timeout; the settings dialog wants them quickly and can re-read on
# Refresh, so the server waits only modestly longer than one read.
_FOLDER_FACTS_TIMEOUT_S: float = 15.0
# A successful create ends within the host's budget plus at most one trailing
# metadata command; outwait that rather than strand a late success.
_WORKTREE_CREATE_TIMEOUT_S: float = WORKTREE_CREATE_BUDGET_S + _WORKTREE_TIMEOUT_S


WORKTREE_ROOT_LABEL_KEY = "omnigent.git.worktree_root_sha256"


def worktree_root_fingerprint(path: str) -> str:
    """Identify a canonical host root within the 256-character label limit.

    :param path: Canonical absolute worktree root returned by the host.
    :returns: Stable digest, normalizing Windows casing and separators.
    """
    if PureWindowsPath(path).is_absolute():
        path = path.replace("\\", "/").lower()
    return hashlib.sha256(path.rstrip("/").encode()).hexdigest()


def recorded_worktree_root(workspace: str, fingerprint: str | None) -> str | None:
    """Recover the recorded root from canonical workspace ancestors.

    :param workspace: Stored canonical session directory on the host.
    :param fingerprint: Recorded root digest, absent for legacy root sessions.
    :returns: Matching root, or None when the directory belongs to another worktree.
    """
    if fingerprint is None:
        return workspace
    path = (
        PureWindowsPath(workspace)
        if PureWindowsPath(workspace).is_absolute()
        else PurePosixPath(workspace)
    )
    return next(
        (
            str(parent)
            for parent in (path, *path.parents)
            if worktree_root_fingerprint(str(parent)) == fingerprint
        ),
        None,
    )


class WorktreeProxyError(Exception):
    """
    Raised when the host reports a worktree operation failure.

    These are typically user-correctable input problems (branch
    already exists, not a git repo, bad base ref), so the route layer
    maps this to ``INVALID_INPUT`` (400).

    :param message: Human-readable error suitable for the API
        response body, e.g.
        ``"worktree creation failed: branch already exists"``.
    """

    def __init__(self, message: str) -> None:
        """
        Initialize with the user-facing error message.

        :param message: Error string surfaced to the API caller.
        """
        super().__init__(message)
        self.message = message


class WorktreeHostUnavailableError(WorktreeProxyError):
    """
    Raised when the host can't be reached for a worktree operation.

    Connection loss or no reply within the timeout — an infrastructure
    condition, not user input. The route layer maps this to
    ``CONFLICT`` (409). Subclasses :class:`WorktreeProxyError` so
    best-effort callers that catch the base type still catch it.
    """


class WorktreeHostRefusalError(WorktreeProxyError):
    """A pre-send check or the host definitively refused removal."""


class FolderFactsUnsupportedError(WorktreeProxyError):
    """
    Raised when the connected host build predates ``host.folder_facts``.

    The hello carries ``project_code``; without it the host would drop the
    frame silently, so the route answers 501 "update the host" instead of
    waiting out the timeout. Subclasses :class:`WorktreeProxyError` for the
    same best-effort-caller reason as :class:`WorktreeHostUnavailableError`.
    """


@dataclass
class CreatedWorktree:
    """
    Result of a successful host worktree creation.

    :param worktree_path: Absolute path of the created worktree
        directory on the host, e.g.
        ``"/opt/work/myrepo-worktrees/feature-login"``. Used for rollback.
    :param branch: The branch checked out in the worktree, e.g.
        ``"feature/login"``.
    :param workspace: Selected directory relocated into the new worktree.
        ``None`` for results from older hosts.
    """

    worktree_path: str
    branch: str
    workspace: str | None = None


async def _await_host_worktree_result(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    pending: dict[str, asyncio.Future[dict[str, object]]],
    request_id: str,
    frame: str,
    op: str,
    timeout: float | None = None,
    timeout_hint: str = (" (it may be running an older version that does not support worktrees)"),
    older_host_hint: bool = True,
) -> dict[str, object]:
    """
    Send a worktree frame and await its matching result over the tunnel.

    Shared plumbing for the create/remove proxies: register a future on
    ``pending`` keyed by ``request_id``, enqueue ``frame``, await the
    reply, and clean up on every path.

    :param host_registry: Registry used to enqueue the outbound frame.
    :param host_conn: Live host connection.
    :param pending: The connection's pending-future map for this op
        (``pending_create_worktrees`` or ``pending_remove_worktrees``).
    :param request_id: Correlation id already embedded in ``frame``.
    :param frame: Encoded host frame to send.
    :param op: Short label for error messages, e.g.
        ``"worktree creation"``.
    :param timeout: Seconds to await the reply; ``None`` reads
        :data:`_WORKTREE_TIMEOUT_S` at call time.
    :param timeout_hint: Suffix appending the likely cause of silence;
        the empty string omits it.
    :param timeout: Seconds to wait for the host's reply.
    :param older_host_hint: Suggest an outdated host on timeout. ``False``
        when the host already advertised support for this request.
    :returns: The host's result dict (``status`` plus op-specific
        fields).
    :raises WorktreeHostUnavailableError: On connection loss or no
        reply within ``timeout``.
    """
    if timeout is None:
        timeout = _WORKTREE_TIMEOUT_S
    future: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()
    pending[request_id] = future
    try:
        try:
            host_registry.send_text(host_conn, frame)
            # The registry fails the future when the tunnel drops, so a dead
            # host surfaces at once instead of waiting out the bound.
            return await asyncio.wait_for(future, timeout=timeout)
        except ConnectionError as exc:
            raise WorktreeHostUnavailableError(
                f"host '{host_conn.host_id}' connection lost during {op}"
            ) from exc
        except TimeoutError as exc:
            hint = timeout_hint if older_host_hint else ""
            raise WorktreeHostUnavailableError(
                f"host '{host_conn.host_id}' did not respond to {op} within {timeout:.0f}s{hint}"
            ) from exc
    finally:
        pending.pop(request_id, None)


async def create_worktree_on_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    repo_path: str,
    branch_name: str,
    base_branch: str | None,
    existing_branch: bool = False,
    entry: str | None = None,
    path_template: str | None = None,
) -> CreatedWorktree:
    """
    Send a ``host.create_worktree`` frame and await the result.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection to create the worktree on.
    :param repo_path: Absolute path inside the source repo on the
        host — the canonical picked directory, e.g.
        ``"/opt/work/myrepo"``.
    :param branch_name: New branch to create, e.g. ``"feature/login"``.
    :param base_branch: Optional base ref, e.g. ``"main"``. ``None``
        branches from the repo's current ``HEAD``.
    :param existing_branch: When ``True``, the host checks out the
        pre-existing ``branch_name`` into a fresh worktree (the
        deleted-worktree recreate path) instead of creating a branch.
    :param entry: The session project's entry directory on the host, or
        ``None``. Only fills the template's ``{entry}`` token; on its
        own it no longer decides the location.
    :param path_template: The owner's worktree location template, e.g.
        ``"{entry}/.worktrees/{repo}/{branch}"``, or ``None`` for the
        upstream sibling layout. The host validates and renders it.
    :returns: The created worktree's path and branch.
    :raises WorktreeHostUnavailableError: If the host connection drops
        or doesn't respond within :data:`_WORKTREE_CREATE_TIMEOUT_S`
        (:data:`_WORKTREE_TIMEOUT_S` for a host that does not advertise
        ``CAP_WORKTREE_CREATE_BUDGET``).
    :raises WorktreeProxyError: If the host reports a worktree failure.
    """
    request_id = secrets.token_hex(8)
    frame = encode_host_frame(
        HostCreateWorktreeFrame(
            request_id=request_id,
            repo_path=repo_path,
            branch_name=branch_name,
            base_branch=base_branch,
            existing_branch=existing_branch,
            entry=entry,
            path_template=path_template,
            timeout_s=WORKTREE_CREATE_BUDGET_S,
        )
    )
    # Older hosts ignore timeout_s, and some never answer a create at all.
    budgeted_host = CAP_WORKTREE_CREATE_BUDGET in host_conn.hello.capabilities
    result = await _await_host_worktree_result(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_create_worktrees,
        request_id=request_id,
        frame=frame,
        op="worktree creation",
        timeout=_WORKTREE_CREATE_TIMEOUT_S if budgeted_host else _WORKTREE_TIMEOUT_S,
        older_host_hint=not budgeted_host,
    )
    if result.get("status") != "ok":
        raise WorktreeProxyError(
            f"worktree creation failed: {result.get('error') or 'host reported no detail'}"
        )
    worktree_path = result.get("worktree_path")
    branch = result.get("branch")
    if not isinstance(worktree_path, str) or not isinstance(branch, str):
        raise WorktreeProxyError("host returned an incomplete worktree result")
    workspace = result.get("workspace")
    return CreatedWorktree(
        worktree_path=worktree_path,
        branch=branch,
        workspace=workspace if isinstance(workspace, str) else None,
    )


async def remove_worktree_on_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    worktree_path: str,
    branch: str | None,
    delete_branch: bool,
    safe_only: bool = False,
    archive_mode: str | None = None,
    rebuildable_paths: list[str] | None = None,
) -> None:
    """
    Send a ``host.remove_worktree`` frame and await the result.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection that owns the worktree.
    :param worktree_path: Absolute path of the worktree to remove on
        the host, e.g. ``"/opt/work/myrepo-worktrees/feature-login"``.
    :param branch: Branch to delete when ``delete_branch`` is
        ``True``, e.g. ``"feature/login"``. ``None`` skips branch
        deletion.
    :param delete_branch: When ``True``, delete ``branch`` after
        removing the worktree directory.
    :raises WorktreeHostUnavailableError: If the host connection drops
        or doesn't respond within :data:`_WORKTREE_TIMEOUT_S`.
    :raises WorktreeProxyError: If the host reports a removal failure.
    """
    if safe_only:
        from omnigent.host.frames import CAP_WORKTREE_ARCHIVE_CONTENT, CAP_WORKTREE_SAFE_ARCHIVE

        if CAP_WORKTREE_SAFE_ARCHIVE not in host_conn.hello.capabilities:
            raise WorktreeHostRefusalError("host does not support safe archive removal")
        if (
            archive_mode is not None
            and CAP_WORKTREE_ARCHIVE_CONTENT not in host_conn.hello.capabilities
        ):
            raise WorktreeHostRefusalError("host does not support content-aware archive removal")
    request_id = secrets.token_hex(8)
    frame = encode_host_frame(
        HostRemoveWorktreeFrame(
            request_id=request_id,
            worktree_path=worktree_path,
            branch=branch,
            delete_branch=delete_branch,
            safe_only=safe_only,
            archive_mode=archive_mode,
            rebuildable_paths=rebuildable_paths,
        )
    )
    result = await _await_host_worktree_result(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_remove_worktrees,
        request_id=request_id,
        frame=frame,
        op="worktree removal",
        timeout=_WORKTREE_TIMEOUT_S,
    )
    if result.get("status") != "ok":
        raise WorktreeHostRefusalError(
            f"worktree removal failed: {result.get('error') or 'host reported no detail'}"
        )


async def list_worktrees_on_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    repo_path: str,
    for_cleanup: bool = False,
    for_status: bool = False,
    for_all_status: bool = False,
    timeout: float | None = None,
) -> list[dict[str, object]]:
    """
    Send a ``host.list_worktrees`` frame and await the result.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection to list worktrees on.
    :param repo_path: Absolute path inside the source repo on the
        host — the canonical picked directory, e.g.
        ``"/opt/work/myrepo"``.
    :param for_cleanup: Recover a canonical workspace without following replacement symlinks.
    :param timeout: Override the listing wait for a latency-sensitive caller.
    :returns: One dict per worktree with keys ``path``, ``branch``,
        ``is_main``, ``detached``, and optional ``updated_at``
        (main first).
    :raises WorktreeHostUnavailableError: If the host connection drops
        or doesn't respond within :data:`_WORKTREE_TIMEOUT_S`.
    :raises WorktreeProxyError: If the host reports a listing failure.
    """
    request_id = secrets.token_hex(8)
    frame = encode_host_frame(
        HostListWorktreesFrame(
            request_id=request_id,
            repo_path=repo_path,
            for_cleanup=for_cleanup,
            for_status=for_status,
            for_all_status=for_all_status,
        )
    )
    result = await _await_host_worktree_result(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_list_worktrees,
        request_id=request_id,
        frame=frame,
        op="worktree listing",
        timeout=timeout if timeout is not None else (15.0 if for_status else _WORKTREE_TIMEOUT_S),
    )
    if result.get("status") != "ok":
        raise WorktreeProxyError(
            f"worktree listing failed: {result.get('error') or 'host reported no detail'}"
        )
    worktrees = result.get("worktrees")
    if not isinstance(worktrees, list):
        raise WorktreeProxyError("host returned an incomplete worktree list")
    return worktrees


async def existing_linked_worktree(
    *, host_registry: HostRegistry | None, host_id: str | None, workspace: str | None
) -> tuple[str, str] | None:
    """Find a live linked root containing a validated workspace."""
    if host_registry is None or host_id is None or workspace is None:
        return None
    conn = host_registry.get(host_id)
    if conn is None:
        return None
    from omnigent.host.frames import CAP_WORKTREE_ARCHIVE_CONTENT

    if CAP_WORKTREE_ARCHIVE_CONTENT not in conn.hello.capabilities:
        return None
    try:
        trees = await list_worktrees_on_host(
            host_registry=host_registry,
            host_conn=conn,
            repo_path=workspace,
            for_cleanup=True,
            timeout=_WORKTREE_LOOKUP_TIMEOUT_S,
        )
    except WorktreeHostUnavailableError as exc:
        _logger.warning(
            "Existing worktree lookup unavailable for host %s: %s", host_id, exc.message
        )
        return None
    except WorktreeProxyError:
        return None
    from omnigent.server.routes._workspace_validation import _is_subpath_of

    matches = [
        (tree["path"], tree["branch"])
        for tree in trees
        if isinstance(tree.get("path"), str)
        and isinstance(tree.get("branch"), str)
        and not tree.get("is_main")
        and not tree.get("detached")
        and _is_subpath_of(workspace, tree["path"])
    ]
    return max(matches, key=lambda item: len(item[0])) if matches else None


# custom-lint: disable-next=workspace-scoped-cache -- task identities keep in-flight work alive
_worktree_admission_refresh_tasks: set[asyncio.Task[bool]] = set()


async def refresh_worktree_admission_fence(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    conversation_store: Any,
    host_id: str,
    workspace: str,
    branch: str | None,
) -> bool:
    """Revalidate a recreated linked tree before clearing an old removal fence."""
    from omnigent.server.routes._workspace_validation import _is_subpath_of

    check = getattr(conversation_store, "_worktree_admission_fenced", None)
    clear = getattr(conversation_store, "clear_verified_worktree_admission_fence", None)
    host_store = getattr(conversation_store, "_host_binding_store", None)
    if not callable(check) or not callable(clear) or host_store is None:
        return False
    if not await asyncio.to_thread(check, host_id, workspace):
        return False

    async def _under_lease() -> bool:
        token = await asyncio.to_thread(
            host_store.acquire_worktree_admission,
            host_id,
            required=True,
            wait_timeout_s=15.0,
        )
        try:
            trees = await list_worktrees_on_host(
                host_registry=host_registry,
                host_conn=host_conn,
                repo_path=workspace,
                for_cleanup=True,
            )
            matches = [
                tree["path"]
                for tree in trees
                if isinstance(tree.get("path"), str)
                and _is_subpath_of(workspace, tree["path"])
                and not tree.get("is_main", True)
                and not tree.get("detached", True)
                and (branch is None or tree.get("branch") == branch)
            ]
            if not matches:
                raise WorktreeProxyError("worktree binding changed after archive cleanup")
            await asyncio.to_thread(clear, host_id, max(matches, key=len))
            return True
        finally:
            await asyncio.to_thread(host_store.release_cli_retention, host_id, token)

    task = asyncio.create_task(_under_lease())
    _worktree_admission_refresh_tasks.add(task)

    def _finish(completed: asyncio.Task[bool]) -> None:
        _worktree_admission_refresh_tasks.discard(completed)
        if not completed.cancelled():
            completed.exception()

    task.add_done_callback(_finish)
    return await asyncio.shield(task)


async def folder_facts_on_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    path: str,
) -> dict[str, object]:
    """
    Send a ``host.folder_facts`` frame and await the result.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection to read the folder on.
    :param path: Absolute folder path on the host, e.g.
        ``"/opt/work/myrepo"``.
    :returns: The facts dict (``exists``, ``is_dir``, ``is_repo``,
        ``toplevel``, ``branch``, ``head``, ``detached``, ``dirty``,
        ``remotes``, ``setup_command_configured``, ``error``).
    :raises FolderFactsUnsupportedError: When the host build advertises
        no ``project_code`` capability.
    :raises WorktreeHostUnavailableError: If the host connection drops
        or doesn't respond within :data:`_FOLDER_FACTS_TIMEOUT_S`.
    :raises WorktreeProxyError: If the host reports a read failure.
    """
    if not host_conn.hello.project_code:
        raise FolderFactsUnsupportedError(
            f"host '{host_conn.host_id}' does not support folder facts — "
            "update omnigent on the host and retry"
        )
    request_id = secrets.token_hex(8)
    frame = encode_host_frame(HostFolderFactsFrame(request_id=request_id, path=path))
    result = await _await_host_worktree_result(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_folder_facts,
        request_id=request_id,
        frame=frame,
        op="folder facts",
        timeout=_FOLDER_FACTS_TIMEOUT_S,
        timeout_hint="",
    )
    if result.get("status") != "ok":
        raise WorktreeProxyError(
            f"folder facts read failed: {result.get('error') or 'host reported no detail'}"
        )
    facts = dict(result)
    facts.pop("status", None)
    return facts


def match_worktree_branch(
    worktrees: list[dict[str, Any]] | None,
    branch: str | None,
) -> str | None:
    """Return the path of the worktree checking out *branch*, or ``None``.

    The branch-match rule for cross-host member placement (F2b): a session's
    branch maps to the worktree on the target host that has it checked out.
    ``list_worktrees_and_match_branch`` applies it to a fresh listing.

    :param worktrees: Host worktree rows (``path`` / ``branch`` / …), or
        ``None`` when the listing was skipped or failed best-effort.
    :param branch: Branch to match, or ``None`` for no match.
    :returns: The matching worktree's path, or ``None``.
    """
    if not branch or worktrees is None:
        return None
    match = next((w for w in worktrees if w.get("branch") == branch), None)
    return str(match["path"]) if match and match.get("path") is not None else None


async def list_worktrees_and_match_branch(
    *,
    host_registry: Any,
    host_conn: Any,
    repo_path: str,
    branch: str | None,
) -> tuple[list[dict[str, object]], str | None]:
    """List a host repository's worktrees and match *branch* in one step.

    Cross-host member placement (F2b) uses the listing and the branch-match
    rule together, so both exist once.

    :param host_registry: Server host registry (frame transport).
    :param host_conn: Live host connection to list on.
    :param repo_path: Absolute repository path on the host.
    :param branch: Branch to match, or ``None`` for no match.
    :returns: ``(worktrees, matched_path)``.
    :raises WorktreeProxyError: When the host reports a listing failure.
    """
    worktrees = await list_worktrees_on_host(
        host_registry=host_registry, host_conn=host_conn, repo_path=repo_path
    )
    return worktrees, match_worktree_branch(worktrees, branch)


WORKTREE_STATUS_CACHE_TTL_S = 45.0
_WORKTREE_CACHE_MAX_ENTRIES = 256

_WorktreeCacheKey = tuple[int, int, str, str]

_worktree_listing_cache: WorkspaceScopedCache[
    _WorktreeCacheKey, tuple[float, list[dict[str, object]]]
] = WorkspaceScopedCache()
_worktree_listing_inflight: WorkspaceScopedCache[
    _WorktreeCacheKey, asyncio.Task[list[dict[str, object]]]
] = WorkspaceScopedCache()


def clear_worktree_status_cache() -> None:
    """Clear the cached per-repo host worktree listings for tests."""
    _worktree_listing_cache.clear()
    _worktree_listing_inflight.clear()


def _tree_has_status_payload(tree: dict[str, object]) -> bool:
    """Return True when *tree* holds status data (avoiding false unknown siblings)."""
    return (
        isinstance(tree.get("files"), list)
        or bool(tree.get("status_error"))
        or bool(tree.get("is_main"))
        or bool(tree.get("detached"))
    )


def _supports_for_all_status() -> bool:
    try:
        params = inspect.signature(list_worktrees_on_host).parameters
    except (TypeError, ValueError):
        return False
    return "for_all_status" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


async def cached_worktrees_for_repo(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    host_id: str,
    repo_path: str,
    ttl_s: float = WORKTREE_STATUS_CACHE_TTL_S,
    refresh: bool = False,
    for_all_status: bool = False,
    now_fn: Callable[[], float] = time.monotonic,
) -> list[dict[str, object]]:
    """Read host worktree status for *repo_path*, coalescing waiters and caching by TTL."""
    repo_fp = worktree_root_fingerprint(repo_path)
    cache_key: _WorktreeCacheKey = (id(host_registry), id(host_conn), host_id, repo_fp)
    if not refresh and ttl_s > 0:
        cached = _worktree_listing_cache.get(cache_key)
        if cached is not None and cached[0] > now_fn():
            return cached[1]
    inflight = None if refresh else _worktree_listing_inflight.get(cache_key)
    if inflight is not None and not inflight.done():
        return await asyncio.shield(inflight)

    async def _fetch_and_store() -> list[dict[str, object]]:
        kwargs: dict[str, Any] = {
            "host_registry": host_registry,
            "host_conn": host_conn,
            "repo_path": repo_path,
            "for_cleanup": True,
            "for_status": True,
        }
        if for_all_status and _supports_for_all_status():
            kwargs["for_all_status"] = True
        trees = await list_worktrees_on_host(**kwargs)
        if ttl_s > 0:
            expires_at = now_fn() + ttl_s
            fanout_keys = [cache_key]
            seen_keys = {cache_key}
            for tree in trees:
                tpath = tree.get("path")
                if not isinstance(tpath, str):
                    continue
                tfp = worktree_root_fingerprint(tpath)
                if tfp != repo_fp and not _tree_has_status_payload(tree):
                    continue
                fkey: _WorktreeCacheKey = (id(host_registry), id(host_conn), host_id, tfp)
                if fkey not in seen_keys:
                    seen_keys.add(fkey)
                    fanout_keys.append(fkey)
            for fkey in fanout_keys:
                if (
                    fkey not in _worktree_listing_cache
                    and len(_worktree_listing_cache) >= _WORKTREE_CACHE_MAX_ENTRIES
                ):
                    oldest = next(iter(_worktree_listing_cache), None)
                    if oldest is not None:
                        _worktree_listing_cache.pop(oldest, None)
                _worktree_listing_cache[fkey] = (expires_at, trees)
        return trees

    task = asyncio.create_task(_fetch_and_store())

    def _finish(done: asyncio.Task[list[dict[str, object]]]) -> None:
        if _worktree_listing_inflight.get(cache_key) is done:
            _worktree_listing_inflight.pop(cache_key, None)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(_finish)
    _worktree_listing_inflight[cache_key] = task
    return await asyncio.shield(task)


async def batch_worktree_states_for_sessions(
    conversations: Iterable[Any],
    *,
    host_registry: HostRegistry | None,
    bindings: Any | None = None,
    rebuildable_paths_by_session: Mapping[str, Sequence[str]] | None = None,
    ttl_s: float = WORKTREE_STATUS_CACHE_TTL_S,
    wait_budget_s: float | None = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> dict[str, str]:
    """Compute own worktree states with per-repo batching and short TTL cache."""
    from omnigent.host.frames import CAP_WORKTREE_ARCHIVE_CONTENT, CAP_WORKTREE_SAFE_ARCHIVE
    from omnigent.server.routes._workspace_validation import _is_subpath_of
    from omnigent.stores.conversation_store import ARCHIVE_REMOVED_WORKTREE_LABEL_KEY
    from omnigent.worktree_archive import DEFAULT_REBUILDABLE_PATHS, file_kind, worktree_state

    results: dict[str, str] = {}
    to_query: list[tuple[Any, str, HostConnection, str]] = []

    for conv in conversations:
        sid = str(conv.id)
        path = conv.worktree or conv.workspace
        if conv.host_id is None or path is None:
            results[sid] = "none"
            continue
        if conv.archived and conv.labels.get(ARCHIVE_REMOVED_WORKTREE_LABEL_KEY) == str(
            conv.archive_revision
        ):
            results[sid] = "removed"
            continue
        cleanup_root = recorded_worktree_root(path, conv.labels.get(WORKTREE_ROOT_LABEL_KEY))
        if cleanup_root is None:
            results[sid] = "protected"
            continue
        if bindings is not None and await asyncio.to_thread(
            bindings.entry_at_or_under, conv.host_id, cleanup_root
        ):
            results[sid] = "protected"
            continue
        conn = host_registry.get(conv.host_id) if host_registry is not None else None
        if (
            conn is None
            or CAP_WORKTREE_SAFE_ARCHIVE not in conn.hello.capabilities
            or CAP_WORKTREE_ARCHIVE_CONTENT not in conn.hello.capabilities
        ):
            results[sid] = "unknown"
            continue
        to_query.append((conv, conv.host_id, conn, cleanup_root))

    if not to_query:
        return results

    assert host_registry is not None
    # Group by (host_id, project_id) and walk sequentially within a group so the first
    # repo RPC fans out cached entries for every sibling linked worktree carrying status.
    grouped_targets: dict[
        tuple[str, str | None], list[tuple[tuple[str, str], HostConnection, str, str]]
    ] = {}
    for conv, host_id, conn, cleanup_root in to_query:
        group_key = (host_id, getattr(conv, "project_id", None))
        target_key = (host_id, worktree_root_fingerprint(cleanup_root))
        grouped_targets.setdefault(group_key, []).append((target_key, conn, host_id, cleanup_root))

    trees_by_repo: dict[tuple[str, str], list[dict[str, object]] | None] = {}
    semaphore = asyncio.Semaphore(4)

    async def fetch_group(
        targets: list[tuple[tuple[str, str], HostConnection, str, str]],
    ) -> None:
        for key, conn, host_id, repo_path in targets:
            if key in trees_by_repo:
                continue
            cache_key: _WorktreeCacheKey = (id(host_registry), id(conn), host_id, key[1])
            cached = _worktree_listing_cache.get(cache_key) if ttl_s > 0 else None
            if cached is not None and cached[0] > now_fn():
                trees_by_repo[key] = cached[1]
                continue
            async with semaphore:
                if key in trees_by_repo:
                    continue
                try:
                    trees = await cached_worktrees_for_repo(
                        host_registry=host_registry,
                        host_conn=conn,
                        host_id=host_id,
                        repo_path=repo_path,
                        ttl_s=ttl_s,
                        for_all_status=True,
                        now_fn=now_fn,
                    )
                except (WorktreeProxyError, OSError):
                    trees_by_repo[key] = None
                    continue
            trees_by_repo[key] = trees
            for tree in trees:
                tpath = tree.get("path")
                if not isinstance(tpath, str):
                    continue
                tfp = worktree_root_fingerprint(tpath)
                if tfp != key[1] and not _tree_has_status_payload(tree):
                    continue
                trees_by_repo.setdefault((host_id, tfp), trees)

    # A digest may return partial results. Preserve completed groups while
    # the shielded host requests warm the repo cache for a subsequent read.
    budget = asyncio.timeout(wait_budget_s)
    try:
        async with budget:
            await asyncio.gather(*(fetch_group(targets) for targets in grouped_targets.values()))
    except TimeoutError:
        if not budget.expired():
            raise

    for conv, host_id, _, cleanup_root in to_query:
        sid = str(conv.id)
        path = conv.worktree or conv.workspace
        trees = trees_by_repo.get((host_id, worktree_root_fingerprint(cleanup_root)))
        if trees is None:
            results[sid] = "unknown"
            continue
        expected = conv.labels.get(WORKTREE_ROOT_LABEL_KEY)
        if expected is None and conv.git_branch is not None:
            expected = worktree_root_fingerprint(path)
        matches = [
            tree
            for tree in trees
            if isinstance(tree.get("path"), str)
            and _is_subpath_of(path, tree["path"])
            and (expected is None or worktree_root_fingerprint(tree["path"]) == expected)
        ]
        match = max(matches, key=lambda tree: len(str(tree["path"]))) if matches else None
        if match is None:
            results[sid] = "unknown"
        elif (
            match.get("is_main")
            or match.get("detached")
            or (conv.git_branch is not None and match.get("branch") != conv.git_branch)
        ):
            results[sid] = "protected"
        elif match.get("status_error") or not isinstance(match.get("files"), list):
            results[sid] = "unknown"
        else:
            rebuildable = (
                rebuildable_paths_by_session.get(sid, DEFAULT_REBUILDABLE_PATHS)
                if rebuildable_paths_by_session is not None
                else DEFAULT_REBUILDABLE_PATHS
            )
            classified = [
                {
                    **file,
                    "kind": file_kind(str(file["path"]), str(file["status"]), list(rebuildable)),
                }
                for file in match["files"]
                if isinstance(file, dict) and "path" in file and "status" in file
            ]
            state = worktree_state(classified)
            results[sid] = "protected" if conv.git_branch is None else state
    return results
