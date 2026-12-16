"""Live state and CI of GitHub pull requests, read-only and briefly cached.

Feeds the status pills on a Factory ticket's pull request links. Reads use the
viewer's own connected GitHub account when they have one, then GitHub's public API
without credentials, and each account's results are cached apart, so nobody sees
a status read with someone else's credentials. A PR GitHub won't show (no network,
rate limit, private repo) has no status, and its link stays plain.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from cachetools import LRUCache

from omnigent.db.utils import now_epoch
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.check_handback_models import Outcome, evidence_url, stable_id

#: How long an account's read is reused: a glance, not a feed.
CACHE_TTL_S = 60.0
#: Reads without credentials share the server's small hourly allowance, so they last longer.
PUBLIC_CACHE_TTL_S = 300.0
#: Cache scope of reads made without credentials, which every viewer may share.
PUBLIC_SCOPE = "public"
_FETCH_TIMEOUT_S = 6.0
#: Longest a whole batch reads; the PRs read in time keep their status.
STATUS_DEADLINE_S = 15.0
_CONCURRENT_READS = 4
_API_BASE = "https://api.github.com/"
# GitHub's owner and repository names; a dot-only name would leave the repository's path.
_PR_URL = re.compile(
    r"^https://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>(?!\.+/)[A-Za-z0-9_.-]+)"
    r"/pull/(?P<number>[1-9][0-9]*)$"
)
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
# Any other conclusion of a completed run, including ones GitHub adds later, is a failure.
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_FAILED_STATES = frozenset({"failure", "error"})
_NO_CHECKS = {"failing": 0, "pending": 0, "total": 0, "partial": False}
# Reads a token may not see are retried without one; errors and rate limits aren't.
_RETRY_PUBLIC = frozenset({401, 403, 404})
#: Longest pause GitHub's rate-limit headers may set.
_PAUSE_MAX_S = 3600.0

_cache: WorkspaceScopedCache[tuple[str, str], tuple[float, dict[str, Any] | None]] = (
    WorkspaceScopedCache(lambda: LRUCache(maxsize=4096))
)
# Until when GitHub has refused the server's reads without credentials, in epoch seconds.
# The allowance is the server's own, whichever workspace spent it.
_public_paused_until = 0.0
_PUBLIC_HANDOFF_READS_PER_HOUR = 40
_public_handoff_reads: deque[float] = deque()

#: Reads one GitHub REST path, raising :class:`GitHubReadError` when it can't.
Fetch = Callable[[str], Awaitable[Any]]


class GitHubReadError(Exception):
    """GitHub didn't answer a read."""


def is_github_pull_request(url: str) -> bool:
    """Whether *url* is a GitHub pull request this module can read."""
    return _PR_URL.match(url) is not None


async def viewer_credential(app_state: Any, user_id: str | None) -> tuple[str, str | None]:
    """The cache scope and token for reads as *user_id*'s connected GitHub account.

    The stored token is used as it is and never refreshed here. Without the server's
    GitHub integration, a connection or an unexpired token, reads go without
    credentials under :data:`PUBLIC_SCOPE`.

    :returns: ``(scope, token)``; *token* is ``None`` for unauthenticated reads.
    """
    store = getattr(app_state, "github_store", None)
    if store is None:
        return PUBLIC_SCOPE, None
    user = user_id if user_id is not None else RESERVED_USER_LOCAL
    connection = await asyncio.to_thread(store.get, user, with_tokens=True)
    if connection is None or not connection.access_token:
        return PUBLIC_SCOPE, None
    expires_at = connection.token_expires_at
    if expires_at is not None and expires_at <= now_epoch():
        return PUBLIC_SCOPE, None
    # Reconnecting another GitHub account starts a new scope, never reading the last one's.
    return f"user:{user}:github:{connection.github_user_id}", connection.access_token


def _rate_limited(response: httpx.Response) -> bool:
    """A primary (no requests left) or secondary (``retry-after``) rate limit."""
    if response.status_code not in (403, 429):
        return False
    headers = response.headers
    return (
        response.status_code == 429
        or headers.get("x-ratelimit-remaining") == "0"
        or "retry-after" in headers
    )


def _pause_public(response: httpx.Response) -> None:
    global _public_paused_until
    now = time.time()
    try:
        if "retry-after" in response.headers:
            until = now + float(response.headers["retry-after"])
        else:
            until = float(response.headers.get("x-ratelimit-reset", ""))
    except ValueError:
        until = now + PUBLIC_CACHE_TTL_S
    _public_paused_until = max(_public_paused_until, min(until, now + _PAUSE_MAX_S))


def _client_fetch(client: httpx.AsyncClient, token: str | None, *, handoff: bool = False) -> Fetch:
    """Read paths as *token*'s account, then without credentials when it can't see them."""
    accept = {"Accept": "application/vnd.github+json"}
    reads = asyncio.Semaphore(_CONCURRENT_READS)

    async def get(path: str, headers: dict[str, str], *, public: bool) -> httpx.Response | None:
        async with reads:
            # Checked as each read starts, so reads queued behind a refused one don't go out.
            if public and time.time() < _public_paused_until:
                return None
            if public and handoff:
                now = time.monotonic()
                while _public_handoff_reads and _public_handoff_reads[0] <= now - 3600:
                    _public_handoff_reads.popleft()
                if len(_public_handoff_reads) >= _PUBLIC_HANDOFF_READS_PER_HOUR:
                    return None
                _public_handoff_reads.append(now)
            try:
                response = await client.get(path, headers=headers)
            except httpx.HTTPError:
                return None
        if public and _rate_limited(response):
            _pause_public(response)
        return response

    async def fetch(path: str) -> Any:
        if token:
            authorized = {**accept, "Authorization": f"Bearer {token}"}
            response = await get(path, authorized, public=False)
            # Not seeing it, unlike a rate limit or error, is worth a read without credentials.
            if response is None or response.status_code not in _RETRY_PUBLIC:
                return _json(response, path)
            if _rate_limited(response):
                return _json(response, path)
        return _json(await get(path, accept, public=True), path)

    return fetch


def _json(response: httpx.Response | None, path: str) -> Any:
    if response is None or response.status_code != 200:
        raise GitHubReadError(path)
    try:
        return response.json()
    except ValueError as exc:
        raise GitHubReadError(path) from exc


async def _checks(owner: str, repo: str, sha: str, fetch: Fetch) -> tuple[dict[str, Any], bool]:
    """Bucket the head commit's check runs and commit statuses into failing / pending / total."""
    runs, combined = await asyncio.gather(
        fetch(f"repos/{owner}/{repo}/commits/{sha}/check-runs?per_page=100"),
        fetch(f"repos/{owner}/{repo}/commits/{sha}/status?per_page=100"),
        return_exceptions=True,
    )
    failing = pending = total = 0
    partial = False
    read_any = False
    try:
        if isinstance(runs, BaseException):
            raise runs
        listed = runs.get("check_runs") or []
        read_any = True
        partial = int(runs.get("total_count") or 0) > len(listed)
        for run in listed:
            total += 1
            if run.get("status") != "completed":
                pending += 1
            elif run.get("conclusion") not in _PASSING_CONCLUSIONS:
                failing += 1
    except (GitHubReadError, AttributeError, TypeError, ValueError):
        partial = True
    try:
        if isinstance(combined, BaseException):
            raise combined
        statuses = combined.get("statuses") or []
        read_any = True
        status_failing = status_pending = 0
        for status in statuses:
            total += 1
            if status.get("state") == "pending":
                status_pending += 1
            elif status.get("state") in _FAILED_STATES:
                status_failing += 1
        failing += status_failing
        pending += status_pending
        listed_total = int(combined.get("total_count") or 0)
        # A page short of the total, or an overall state its entries don't explain, hides
        # a status: GitHub reports "pending" for none at all, so only returned entries count.
        overall = combined.get("state")
        partial = partial or listed_total > len(statuses)
        if statuses and (
            (overall in _FAILED_STATES and not status_failing)
            or (overall == "pending" and not status_pending)
        ):
            partial = True
    except (GitHubReadError, AttributeError, TypeError, ValueError):
        partial = True
    checks = {"failing": failing, "pending": pending, "total": total, "partial": partial}
    return checks, read_any


def _merge_state(pr: dict[str, Any]) -> str | None:
    # A draft reports ``mergeable_state`` "draft" even with conflicts; ``mergeable`` still says so.
    if pr.get("mergeable") is False:
        return "DIRTY"
    mergeable = pr.get("mergeable_state")
    return mergeable.upper() if isinstance(mergeable, str) else None


async def _read_status(url: str, fetch: Fetch) -> dict[str, Any] | None:
    match = _PR_URL.match(url)
    if match is None:
        return None
    owner, repo, number = match["owner"], match["repo"], match["number"]
    try:
        pr = await fetch(f"repos/{owner}/{repo}/pulls/{number}")
    except GitHubReadError:
        return None
    if not isinstance(pr, dict) or pr.get("state") not in ("open", "closed"):
        return None
    state = "MERGED" if pr.get("merged_at") else "OPEN" if pr["state"] == "open" else "CLOSED"
    head = pr.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    if state == "OPEN" and isinstance(sha, str) and _SHA.match(sha):
        checks, supported = await _checks(owner, repo, sha, fetch)
    else:
        checks, supported = dict(_NO_CHECKS), state != "OPEN"
    return {
        "url": url,
        "state": state,
        "is_draft": pr.get("draft") is True,
        "merge_state_status": _merge_state(pr),
        "checks_supported": supported,
        "checks": checks,
    }


async def _status(
    url: str, scope: str, fetch: Fetch, now: Callable[[], float], slots: asyncio.Semaphore
) -> dict[str, Any] | None:
    cached = _cache.get((scope, url))
    if cached is not None and cached[0] > now():
        return cached[1]
    # A few PRs at a time, each through its CI, so the first ones finish before the deadline.
    async with slots:
        status = await _read_status(url, fetch)
    current = now()
    # Drop expired entries so the cache holds only PRs viewed in the last few minutes.
    for key, (expires, _) in _cache.items():
        if expires <= current:
            _cache.pop(key, None)
    # Failures are cached too, so an unreachable GitHub isn't asked again on every view.
    ttl = PUBLIC_CACHE_TTL_S if scope == PUBLIC_SCOPE else CACHE_TTL_S
    _cache[(scope, url)] = (current + ttl, status)
    return status


async def pull_request_statuses(
    urls: Sequence[str],
    *,
    scope: str,
    token: str | None = None,
    fetch: Fetch | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: Callable[[], float] = time.monotonic,
    deadline_s: float = STATUS_DEADLINE_S,
) -> list[dict[str, Any]]:
    """The live status of each PR at *urls* that GitHub shows, in order; others are left out.

    Each status is cached under *scope*: :data:`CACHE_TTL_S` for an account's reads,
    :data:`PUBLIC_CACHE_TTL_S` for reads without credentials. Reads still going at
    *deadline_s* stop uncached, so those links have no status until a later view.

    :param urls: Canonical ``https://github.com/<owner>/<repo>/pull/<n>`` URLs; others
        have no status.
    :param scope: Whose reads these are: :data:`PUBLIC_SCOPE`, or the account *token* is.
    :param token: The viewer's GitHub token, from :func:`viewer_credential`.
    :param fetch: Reads one REST path; defaults to the GitHub API as *token*, then
        without credentials.
    :param transport: The GitHub API's HTTP transport (tests); ``None`` uses the network.
    :param deadline_s: Longest the whole batch reads, in seconds.
    """
    if not urls:
        return []
    if fetch is None:
        async with httpx.AsyncClient(
            base_url=_API_BASE, timeout=_FETCH_TIMEOUT_S, transport=transport
        ) as client:
            return await pull_request_statuses(
                urls,
                scope=scope,
                fetch=_client_fetch(client, token),
                now=now,
                deadline_s=deadline_s,
            )
    statuses: list[dict[str, Any] | None] = [None] * len(urls)
    slots = asyncio.Semaphore(_CONCURRENT_READS)

    async def read(index: int, url: str) -> None:
        statuses[index] = await _status(url, scope, fetch, now, slots)

    deadline = asyncio.timeout(deadline_s)
    try:
        async with deadline, asyncio.TaskGroup() as reads:
            for index, url in enumerate(urls):
                reads.create_task(read(index, url))
    except TimeoutError:
        # Reads still going were cancelled, so their links have no status this time. A read's
        # own failure arrives as an ExceptionGroup, which this doesn't catch.
        if not deadline.expired():
            raise
    return [status for status in statuses if status is not None]


@dataclass(frozen=True)
class GitHubCheck:
    key: str
    attempt: str
    title: str
    outcome: Outcome
    url: str
    excerpt: str = ""


@dataclass(frozen=True)
class GitHubCheckSnapshot:
    head: str | None
    checks: tuple[GitHubCheck, ...] = ()


_HANDOFF_CONCLUSIONS: dict[str, Outcome] = {
    "success": "passed",
    "neutral": "passed",
    "skipped": "passed",
    "failure": "failed",
    "timed_out": "timed_out",
    "cancelled": "execution_error",
    "action_required": "execution_error",
    "stale": "execution_error",
    "startup_failure": "execution_error",
}
_HANDOFF_STATUSES: dict[str, Outcome] = {
    "success": "passed",
    "pending": "running",
    "failure": "failed",
    "error": "execution_error",
}


def _handoff_url(raw: Any, fallback: str) -> str:
    try:
        return (
            evidence_url(raw) if isinstance(raw, str) and len(raw) <= 480 else None
        ) or fallback
    except ValueError:
        return fallback


def _complete_entries(payload: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(entries := payload.get(field), list):
        raise GitHubReadError("missing check results")
    if payload.get("total_count") != len(entries) or any(
        not isinstance(entry, dict) for entry in entries
    ):
        raise GitHubReadError("partial check results")
    return entries


def _handoff_check(url: str, entry: dict[str, Any], *, run: bool) -> GitHubCheck:
    identity = entry.get("id")
    if type(identity) is not int or identity <= 0:
        raise GitHubReadError("missing check identity")
    if run:
        app = entry.get("app")
        title = entry.get("name")
        publisher = app.get("id") if isinstance(app, dict) else None
        state = entry.get("status")
        outcome = (
            _HANDOFF_CONCLUSIONS.get(str(entry.get("conclusion")))
            if state == "completed"
            else "running"
            if state in ("queued", "in_progress", "pending", "requested", "waiting")
            else None
        )
        link = entry.get("details_url")
        output = entry.get("output")
        excerpt = output.get("summary") if isinstance(output, dict) else None
    else:
        title = entry.get("context")
        publisher = "commit status"
        outcome = _HANDOFF_STATUSES.get(str(entry.get("state")))
        link = entry.get("target_url")
        excerpt = entry.get("description")
    if (
        not isinstance(title, str)
        or not title
        or not isinstance(publisher, (str, int))
        or outcome is None
    ):
        raise GitHubReadError("ambiguous check result")
    return GitHubCheck(
        stable_id("run" if run else "status", title, publisher),
        str(identity),
        title[:512],
        outcome,
        _handoff_url(link, url),
        excerpt[-32768:] if isinstance(excerpt, str) else "",
    )


async def check_handoff_snapshot(
    url: str,
    *,
    token: str | None = None,
    fetch: Fetch | None = None,
) -> GitHubCheckSnapshot | None:
    """Read complete current attempts without reusing the display cache."""
    match = _PR_URL.fullmatch(url)
    if match is None:
        return None
    if fetch is None:
        async with httpx.AsyncClient(base_url=_API_BASE, timeout=_FETCH_TIMEOUT_S) as client:
            return await check_handoff_snapshot(
                url, fetch=_client_fetch(client, token, handoff=True)
            )
    repo = f"repos/{match['owner']}/{match['repo']}"
    pull = f"{repo}/pulls/{match['number']}"

    async def read_head() -> str | None:
        response = await fetch(pull)
        if not isinstance(response, dict):
            raise GitHubReadError("missing pull request")
        if response.get("state") == "closed":
            return None
        head = response.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        if (
            response.get("state") != "open"
            or not isinstance(sha, str)
            or _SHA.fullmatch(sha) is None
        ):
            raise GitHubReadError("unknown pull request revision")
        return sha

    try:
        async with asyncio.timeout(STATUS_DEADLINE_S):
            head = await read_head()
            if head is None:
                return GitHubCheckSnapshot(None)
            commits = f"{repo}/commits/{head}"
            runs, statuses = await asyncio.gather(
                fetch(f"{commits}/check-runs?per_page=100&filter=latest"),
                fetch(f"{commits}/status?per_page=100"),
            )
            checks = tuple(
                _handoff_check(url, entry, run=run)
                for entries, run in (
                    (_complete_entries(runs, "check_runs"), True),
                    (_complete_entries(statuses, "statuses"), False),
                )
                for entry in entries
            )
            if statuses.get("state") in _FAILED_STATES and not any(
                entry.get("state") in _FAILED_STATES for entry in statuses["statuses"]
            ):
                return None
            if len({check.key for check in checks}) != len(checks) or await read_head() != head:
                return None
            return GitHubCheckSnapshot(head, checks)
    except (GitHubReadError, TimeoutError):
        return None


_observation_cache: WorkspaceScopedCache[
    tuple[str, str], tuple[float, GitHubCheckSnapshot | None]
] = WorkspaceScopedCache(lambda: LRUCache(maxsize=512))


async def observe_check_handoffs(
    url: str, *, scope: str, token: str | None
) -> GitHubCheckSnapshot | None:
    """Reuse a recent watch observation within the viewer's account and workspace."""
    key = (scope, url)
    cached = _observation_cache.get(key)
    if cached is not None and time.monotonic() < cached[0]:
        return cached[1]
    snapshot = await check_handoff_snapshot(url, token=token)
    ttl = PUBLIC_CACHE_TTL_S if scope == PUBLIC_SCOPE else CACHE_TTL_S
    _observation_cache[key] = (time.monotonic() + ttl, snapshot)
    return snapshot


def clear_cache() -> None:
    """Forget cached statuses and any rate-limit pause (tests)."""
    global _public_paused_until
    _cache.clear()
    _observation_cache.clear()
    _public_handoff_reads.clear()
    _public_paused_until = 0.0
