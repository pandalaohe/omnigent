"""Parse and format router quota refusal diagnostics in plain words."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

ROUTER_QUOTA_EXHAUSTED_CODE = "router_quota_exhausted"

_RELAY_MARKER_RE = re.compile(
    r"\[codex-relay-refused:(?P<relay_code>[^\s\]]+)"
    r"(?:\s+clears_at=(?P<clears_at>[^\s\]]+))?"
    r"(?:\s+retry_after=(?P<retry_after>\d+(?:\.\d+)?))?\]",
    re.IGNORECASE,
)
_AGROUTER_POOL_RE = re.compile(
    r"agrouter:\s*(?:[a-z0-9_-]+/)?(?P<pool>[a-z0-9._-]+)"
    r"(?:\s*\(model\s+(?P<model>[^)]+)\))?:\s*(?P<window>[a-z0-9._+-]+)?\s*quota used up",
    re.IGNORECASE,
)
_EARLIEST_RECOVERY_RE = re.compile(
    r"Earliest expected recovery:\s*(?P<candidate>\S+)\s+at\s+"
    r"(?P<local_time>.+?)\s*\((?P<utc_time>[^)]+?)\s*(?:UTC)?\)",
    re.IGNORECASE,
)
_FORMATTED_RECOVERY_RE = re.compile(
    r"^Pool\s+(?:(?P<pool>[a-z0-9._-]+)\s+)?quota is used up;\s*"
    r"(?:recovers\s+(?P<local_time>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})(?:\s+\((?P<candidate>[^)]+)\))?"
    r"|recovery time unavailable)\.?$",
    re.IGNORECASE,
)
_LEGACY_AGROUTER_RE = re.compile(
    r"agrouter:\s*no\s+ag\s+account\s+ready\b",
    re.IGNORECASE,
)
_UTC_ISO_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
)


@dataclass(frozen=True)
class RouterRefusalInfo:
    """Normalized fields extracted from a router quota refusal."""

    pool: str | None = None
    engine: str | None = None
    model: str | None = None
    reason: str | None = None
    quota_windows: tuple[str, ...] = ()
    clears_at: float | None = None
    clears_at_local: str | None = None
    earliest_candidate: str | None = None


def parse_timestamp(value: Any) -> float | None:
    """Parse an epoch number or timestamp string into a UTC UNIX timestamp."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        ts = float(value)
        return ts if ts > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text == "-":
        return None
    if text.endswith(" UTC"):
        text = text[:-4].strip() + "Z"
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        return numeric if numeric > 0 else None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(UTC).timestamp()


def format_local_recovery(clears_at: float) -> str:
    """Format a UNIX timestamp in the host's local timezone as ``YYYY-MM-DD HH:MM``."""
    return datetime.fromtimestamp(clears_at, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M")


def format_pool_recovery_message(
    *,
    pool: str | None = None,
    clears_at: float | None = None,
    earliest_candidate: str | None = None,
    quota_windows: Sequence[str] = (),
) -> str:
    """Render a plain-words recovery summary for logs, 409 responses, and error details."""
    del quota_windows
    subject = f"Pool {pool} quota is used up" if pool else "Pool quota is used up"
    if clears_at is not None and clears_at > 0:
        when = format_local_recovery(clears_at)
        who = f" ({earliest_candidate})" if earliest_candidate else ""
        return f"{subject}; recovers {when}{who}."
    return f"{subject}; recovery time unavailable."


def _normalize_pool_name(pool: Any) -> str | None:
    if not isinstance(pool, str):
        return None
    cleaned = pool.strip()
    if not cleaned:
        return None
    if "/" in cleaned:
        _, _, suffix = cleaned.partition("/")
        cleaned = suffix.strip() or cleaned
    return cleaned


def _extract_json_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    index = text.find("{")
    while index != -1 and len(found) < 4:
        try:
            obj, end_idx = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            index = text.find("{", index + 1)
            continue
        if isinstance(obj, dict):
            found.append(obj)
        index = text.find("{", end_idx)
    return found


def _parse_json_refusal(text: str, *, now: float | None = None) -> RouterRefusalInfo | None:
    for payload in _extract_json_objects(text):
        error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
        refusal = error.get("refusal") if isinstance(error.get("refusal"), dict) else None
        source = refusal or error
        has_router_fields = refusal is not None or any(
            key in source
            for key in ("earliest_candidate", "quota_windows", "blockers", "clears_at_local")
        )
        nested_msg = source.get("message") or error.get("message") or ""
        relay_code = error.get("relay_code") or source.get("reason")
        if not has_router_fields and (
            not isinstance(nested_msg, str) or not _RELAY_MARKER_RE.search(nested_msg)
        ):
            continue
        if (
            refusal is None
            and relay_code == "nothing_admits"
            and "quota" not in str(source.get("reason") or "").lower()
            and "quota" not in str(nested_msg).lower()
            and not source.get("quota_windows")
        ):
            # Non-quota admission rules can use custom markers with nothing_admits.
            if "[codex-relay-refused:" not in str(nested_msg):
                continue

        windows_raw = source.get("quota_windows")
        windows = (
            tuple(str(w) for w in windows_raw if isinstance(w, str) and w.strip())
            if isinstance(windows_raw, list)
            else ()
        )
        blocker_times: list[float] = []
        blocker_candidate: str | None = None
        blockers_raw = source.get("blockers")
        if isinstance(blockers_raw, list):
            for entry in blockers_raw:
                if not isinstance(entry, dict):
                    continue
                b_ts = parse_timestamp(entry.get("clears_at"))
                if b_ts is not None:
                    blocker_times.append(b_ts)
                    if blocker_candidate is None and isinstance(entry.get("candidate"), str):
                        blocker_candidate = entry["candidate"].strip() or None
        clears_at = (
            parse_timestamp(source.get("clears_at"))
            or parse_timestamp(error.get("clears_at"))
            or (min(blocker_times) if blocker_times else None)
        )
        if clears_at is None and isinstance(nested_msg, str):
            clears_at = _clears_from_marker(nested_msg, now=now)
        earliest_candidate = (
            source.get("earliest_candidate").strip()
            if isinstance(source.get("earliest_candidate"), str)
            and source.get("earliest_candidate").strip()
            else blocker_candidate
        )
        raw_local = source.get("clears_at_local")
        clears_at_local = (
            raw_local.strip() if isinstance(raw_local, str) and raw_local.strip() else None
        )
        reason = source.get("reason") or error.get("code") or relay_code
        return RouterRefusalInfo(
            pool=_normalize_pool_name(source.get("pool")),
            engine=str(source.get("engine")).strip() if source.get("engine") else None,
            model=str(source.get("model")).strip() if source.get("model") else None,
            reason=str(reason).strip() if reason else None,
            quota_windows=windows,
            clears_at=clears_at,
            clears_at_local=clears_at_local,
            earliest_candidate=earliest_candidate,
        )
    return None


def _clears_from_marker(text: str, *, now: float | None = None) -> float | None:
    match = _RELAY_MARKER_RE.search(text)
    if match is None:
        return None
    clears_raw = match.group("clears_at")
    if clears_raw and clears_raw != "-":
        parsed = parse_timestamp(clears_raw)
        if parsed is not None:
            return parsed
    retry_after = match.group("retry_after")
    if retry_after and now is not None:
        try:
            seconds = float(retry_after)
        except ValueError:
            seconds = 0.0
        if seconds > 0:
            return now + seconds
    return None


def parse_router_refusal(text: str, *, now: float | None = None) -> RouterRefusalInfo | None:
    """Extract normalized quota-refusal info from router JSON, stderr, or legacy forbid text."""
    if not text or not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None

    if "{" in stripped:
        json_info = _parse_json_refusal(stripped, now=now)
        if json_info is not None:
            return json_info

    formatted = _FORMATTED_RECOVERY_RE.match(stripped)
    if formatted is not None:
        local_time = formatted.group("local_time")
        return RouterRefusalInfo(
            pool=_normalize_pool_name(formatted.group("pool")),
            reason="quota_exhausted",
            clears_at=parse_timestamp(local_time) if local_time else None,
            clears_at_local=local_time,
            earliest_candidate=formatted.group("candidate"),
        )

    lowered = stripped.lower()
    has_ag_text = bool(_LEGACY_AGROUTER_RE.search(stripped))
    has_structured_ag = (
        "quota used up for routing" in lowered or "earliest expected recovery:" in lowered
    )
    relay_match = _RELAY_MARKER_RE.search(stripped)
    has_codex_quota = relay_match is not None and (
        "quota" in lowered or (relay_match.group("clears_at") not in (None, "-"))
    )
    if not (has_ag_text or has_structured_ag or has_codex_quota):
        return None

    pool: str | None = None
    model: str | None = None
    windows: tuple[str, ...] = ()
    clears_at: float | None = None
    clears_at_local: str | None = None
    earliest_candidate: str | None = None

    if ag_match := _AGROUTER_POOL_RE.search(stripped):
        pool = _normalize_pool_name(ag_match.group("pool"))
        model = ag_match.group("model").strip() if ag_match.group("model") else None
        if ag_match.group("window"):
            windows = (ag_match.group("window").strip(),)

    if rec_match := _EARLIEST_RECOVERY_RE.search(stripped):
        earliest_candidate = rec_match.group("candidate").strip() or None
        clears_at_local = rec_match.group("local_time").strip() or None
        utc_raw = rec_match.group("utc_time").strip()
        iso_hit = _UTC_ISO_RE.search(utc_raw)
        clears_at = parse_timestamp(iso_hit.group(0) if iso_hit else utc_raw)

    if clears_at is None:
        clears_at = _clears_from_marker(stripped, now=now)

    return RouterRefusalInfo(
        pool=pool,
        engine="ag" if ("agrouter" in lowered) else ("codex" if has_codex_quota else None),
        model=model,
        reason="quota_exhausted",
        quota_windows=windows,
        clears_at=clears_at,
        clears_at_local=clears_at_local,
        earliest_candidate=earliest_candidate,
    )


def format_router_refusal_message(text: str, *, now: float | None = None) -> str | None:
    """Format raw router refusal text as a plain-words recovery line when recognized."""
    info = parse_router_refusal(text, now=now)
    if info is None:
        return None
    return format_pool_recovery_message(
        pool=info.pool,
        clears_at=info.clears_at,
        earliest_candidate=info.earliest_candidate,
        quota_windows=info.quota_windows,
    )
