"""Parse and format router and upstream refusal diagnostics in plain words."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

ROUTER_QUOTA_EXHAUSTED_CODE = "router_quota_exhausted"
ROUTER_UPSTREAM_BUSY_CODE = "router_upstream_busy"
ROUTER_REFUSED_CODE = "router_refused"
ROUTER_REFUSAL_ERROR_CODES = frozenset(
    {
        ROUTER_QUOTA_EXHAUSTED_CODE,
        ROUTER_UPSTREAM_BUSY_CODE,
        ROUTER_REFUSED_CODE,
    }
)
ROUTER_RECLASSIFIABLE_ERROR_CODES = frozenset(
    {
        "native_turn_error",
        "codex_turn_error",
        "executor_error",
        "runner_error",
        "codex_reauth_required",
        *ROUTER_REFUSAL_ERROR_CODES,
    }
)
QUOTA_REFUSAL_REASONS = frozenset(
    {
        "quota_exhausted",
        "quota_cooldown",
        "quota_recheck",
        "quota_stop",
    }
)
BUSY_REFUSAL_REASONS = frozenset({"health", "busy"})
RESUMABLE_NON_QUOTA_REASONS = frozenset({"health", "busy", "cooldown"})
_INACTIVE_BLOCKER_REASONS = frozenset(
    {"disabled", "excluded", "unavailable", "profile_unavailable"}
)
_ALLOWED_QUOTA_MIX = QUOTA_REFUSAL_REASONS | _INACTIVE_BLOCKER_REASONS
_ALLOWED_RESUMABLE_MIX = (
    QUOTA_REFUSAL_REASONS | RESUMABLE_NON_QUOTA_REASONS | _INACTIVE_BLOCKER_REASONS
)

# Exact refusal labels from the kit router reason table (collab/router/refusal.py).
KIT_REFUSAL_REASON_LABELS: dict[str, str] = {
    "auth": "authentication failed",
    "capability": "CLI capability check failed",
    "cooldown": "temporarily on cooldown",
    "disabled": "disabled by configuration or account state",
    "excluded": "excluded from this attempt",
    "health": "upstream unhealthy or busy",
    "lease_lost": "admission lease lost before launch",
    "login": "login required",
    "model_not_on_route": "this route cannot serve the requested model",
    "model_unavailable": "no candidate serves this model",
    "no_candidates": "no candidates configured",
    "preflight": "profile preflight failed",
    "profile_unavailable": "account profile unavailable",
    "quota_cooldown": "quota-triggered cooldown",
    "quota_exhausted": "quota used up for routing",
    "quota_recheck": "quota recovery awaiting a fresh reading",
    "quota_stop": "quota reached its stop line",
    "route_missing": "route is no longer configured",
    "timeout": "preflight overall deadline exceeded",
    "unavailable": "no eligible candidate",
    "unknown_candidate": "requested candidate is not in this pool",
    "version": "CLI version incompatible",
}
_LABEL_TO_REASON: dict[str, str] = {
    label.lower(): reason for reason, label in KIT_REFUSAL_REASON_LABELS.items()
}
_SORTED_KIT_LABELS: tuple[tuple[str, str], ...] = tuple(
    sorted(
        ((label.lower(), reason) for reason, label in KIT_REFUSAL_REASON_LABELS.items()),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)
_NON_QUOTA_LABEL_ALT = "|".join(
    re.escape(label)
    for label, reason in _SORTED_KIT_LABELS
    if reason not in QUOTA_REFUSAL_REASONS and reason not in BUSY_REFUSAL_REASONS
)
_ALL_NON_QUOTA_LABEL_ALT = "|".join(
    re.escape(label) for label, reason in _SORTED_KIT_LABELS if reason not in QUOTA_REFUSAL_REASONS
)

_RELAY_CODE_TO_REASON: dict[str, str] = {
    "auth": "auth",
    "audit_backend_auth": "auth",
    "audit_official_auth": "login",
    "busy": "health",
    "capability": "capability",
    "cooldown": "cooldown",
    "disabled": "disabled",
    "excluded": "excluded",
    "exhausted": "quota_exhausted",
    "health": "health",
    "lease_lost": "lease_lost",
    "login": "login",
    "model_not_on_route": "model_not_on_route",
    "model_unavailable": "model_unavailable",
    "no_candidates": "no_candidates",
    "preflight": "preflight",
    "profile_unavailable": "profile_unavailable",
    "quota_cooldown": "quota_cooldown",
    "quota_exhausted": "quota_exhausted",
    "quota_recheck": "quota_recheck",
    "quota_stop": "quota_stop",
    "route_missing": "route_missing",
    "route_refused": "route_missing",
    "stop": "quota_stop",
    "timeout": "timeout",
    "unavailable": "unavailable",
    "unknown_candidate": "unknown_candidate",
    "upstream_unavailable": "health",
    "version": "version",
}

_MAX_REPRESENTABLE_EPOCH = 1e11

_HTTP_WRAPPER_RE = re.compile(
    r"^(?:(?:ERROR:\s*)?unexpected status \d{3}(?: [A-Za-z][A-Za-z ]*)?:\s*"
    r"|API Error:\s*\d{3}\s*:?\s*"
    r"|(?:Error|ACP error|Internal error):\s*)",
    re.IGNORECASE | re.DOTALL,
)
_RELAY_MARKER_RE = re.compile(
    r"\[codex-relay-refused:(?P<relay_code>[^\s\]]+)"
    r"(?:\s+clears_at=(?P<clears_at>[^\s\]]+))?"
    r"(?:\s+retry_after=(?P<retry_after>[^\s\]]+))?[^\]]*\]",
    re.IGNORECASE,
)
_ACP_STDERR_ENVELOPE_RE = re.compile(
    r"^(?:[^\n]*?;\s*)?[A-Za-z][A-Za-z0-9._-]*(?:\s+[A-Za-z0-9._-]+){0,2}\s+stderr:\s*([^\n]+)$",
    re.IGNORECASE,
)
_HARNESS_LOG_SUFFIX_RE = re.compile(r"\s*\(harness log:\s*[^)\n]+\)\s*$", re.IGNORECASE)
_ROUTER_LINE_RE = re.compile(
    r"^(?P<engine>ag|cx)router:\s*(?:[a-z0-9_-]+/)?(?P<pool>[a-z0-9._-]+)"
    r"(?:\s*\(model\s+(?P<model>[^)]+)\))?:\s*(?P<summary>[^\n]+?)"
    r"(?=\.\s*Earliest expected recovery:|\n|$)",
    re.IGNORECASE,
)
_EARLIEST_RECOVERY_RE = re.compile(
    r"Earliest expected recovery:\s*(?:(?P<candidate>\S+)\s+at\s+)?(?P<local_time>.+?)\s*"
    r"\((?P<utc_time>[^)]+?)\s*(?:UTC)?\)",
    re.IGNORECASE,
)
_FORMATTED_RECOVERY_RE = re.compile(
    r"^Pool\s+(?:(?P<pool>\S+?)\s+)?quota is used up;\s*"
    r"(?:recovers\s+(?P<local_time>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})"
    r"(?:\s+\((?:(?P<utc_time>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)"
    r"(?:,\s*(?P<utc_cand>[^)]+))?|(?P<candidate>[^)]+))\))?"
    r"|recovery time unavailable)\.?$",
    re.IGNORECASE,
)
_FORMATTED_BUSY_RE = re.compile(
    r"^Upstream\s+(?:(?P<pool>\S+?)\s+)?busy(?:\s*\((?P<bare_cand>[^)]+)\))?;\s*"
    r"(?:retry\s+at\s+(?P<local_time>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})"
    r"(?:\s+\((?:(?P<utc_time>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)"
    r"(?:,\s*(?P<utc_cand>[^)]+))?|(?P<candidate>[^)]+))\))?"
    r"|retry\s+later)\.?$",
    re.IGNORECASE,
)
_FORMATTED_REFUSED_RE = re.compile(
    rf"^(?:Pool\s+(?P<pool>\S+?):\s+)?"
    rf"(?P<label>(?:{_NON_QUOTA_LABEL_ALT})(?:,\s*(?:{_ALL_NON_QUOTA_LABEL_ALT}))*)"
    r"(?:\s*\((?P<bare_cand>[^)]+)\))?"
    r"(?:;\s*retry\s+at\s+(?P<local_time>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})"
    r"(?:\s+\((?:(?P<utc_time>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)"
    r"(?:,\s*(?P<utc_cand>[^)]+))?|(?P<candidate>[^)]+))\))?)?\.?$",
    re.IGNORECASE,
)
_LEGACY_AGROUTER_RE = re.compile(
    r"^agrouter:\s*no\s+ag\s+account\s+ready\b",
    re.IGNORECASE,
)
_AG_THIRD_PARTY_QUOTA_RE = re.compile(
    r"^\s*(?:(?:Error|ACP error|Internal error):\s*)?"
    r"(?:⚠\s*)?(?:Error:\s*)?"
    r"(?:RESOURCE_EXHAUSTED(?:\s*\(code\s+\d+\))?:\s*)?"
    r"(?:⚠\s*)?"
    r"Third-party\s+quota\s+(?:reached|exceeded)\b"
    r"(?:.{0,2048}?\bresets\s+in\s+"
    r"(?:(?P<days>\d{1,3})d)?\s*(?:(?P<hours>\d{1,4})h)?\s*"
    r"(?:(?P<minutes>\d{1,4})m)?\s*(?:(?P<seconds>\d{1,4})s)?(?!\w))?",
    re.IGNORECASE | re.DOTALL,
)
_UTC_ISO_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
)


@dataclass(frozen=True)
class RouterRefusalInfo:
    """Normalized fields extracted from a router or AG refusal."""

    pool: str | None = None
    engine: str | None = None
    model: str | None = None
    reason: str | None = None
    quota_windows: tuple[str, ...] = ()
    clears_at: float | None = None
    clears_at_local: str | None = None
    earliest_candidate: str | None = None
    relay_code: str | None = None
    blocker_reasons: tuple[str, ...] = ()
    source: Literal["router", "ag_third_party_quota"] = "router"

    @property
    def _has_non_resumable_blocker(self) -> bool:
        if self.blocker_reasons and any(
            r not in _ALLOWED_RESUMABLE_MIX for r in self.blocker_reasons
        ):
            return True
        return (
            self.reason is not None
            and self.reason != "mixed"
            and self.reason not in _ALLOWED_RESUMABLE_MIX
        )

    @property
    def is_quota(self) -> bool:
        if self.source == "ag_third_party_quota":
            return True
        if self._has_non_resumable_blocker:
            return False
        if self.reason in QUOTA_REFUSAL_REASONS:
            return True
        if self.reason == "mixed" and self.blocker_reasons and self.relay_code != "busy":
            return any(r in QUOTA_REFUSAL_REASONS for r in self.blocker_reasons) and all(
                r in _ALLOWED_QUOTA_MIX for r in self.blocker_reasons
            )
        return False

    @property
    def is_busy(self) -> bool:
        if self.is_quota or self._has_non_resumable_blocker:
            return False
        if self.reason in BUSY_REFUSAL_REASONS:
            return True
        if self.reason == "mixed" and self.blocker_reasons:
            return any(r in BUSY_REFUSAL_REASONS for r in self.blocker_reasons)
        return self.relay_code == "busy" and (
            self.reason is None or self.reason in BUSY_REFUSAL_REASONS
        )

    @property
    def auto_resumable(self) -> bool:
        if self._has_non_resumable_blocker:
            return False
        if self.is_quota or self.is_busy or self.reason in RESUMABLE_NON_QUOTA_REASONS:
            return True
        if self.reason == "mixed" and self.blocker_reasons:
            return any(r in RESUMABLE_NON_QUOTA_REASONS for r in self.blocker_reasons)
        return False

    @property
    def error_code(self) -> str:
        if self.is_quota:
            return ROUTER_QUOTA_EXHAUSTED_CODE
        if self.auto_resumable:
            return ROUTER_UPSTREAM_BUSY_CODE
        return ROUTER_REFUSED_CODE


def _valid_epoch(ts: float) -> float | None:
    if not math.isfinite(ts) or ts <= 0 or ts >= _MAX_REPRESENTABLE_EPOCH:
        return None
    try:
        datetime.fromtimestamp(ts, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return ts


def parse_timestamp(value: Any) -> float | None:
    """Parse an epoch number or timestamp string into a UTC UNIX timestamp."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        try:
            numeric = float(value)
        except (OverflowError, ValueError):
            return None
        return _valid_epoch(numeric)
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
        return _valid_epoch(numeric)
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        epoch = parsed.astimezone(UTC).timestamp()
    except (OverflowError, OSError, ValueError):
        return None
    return _valid_epoch(epoch)


def format_local_recovery(clears_at: float) -> str:
    """Format a UNIX timestamp in the host's local timezone as ``YYYY-MM-DD HH:MM``."""
    return datetime.fromtimestamp(clears_at, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M")


def _format_time_detail(clears_at: float, earliest_candidate: str | None) -> tuple[str, str]:
    when = format_local_recovery(clears_at)
    utc_iso = datetime.fromtimestamp(clears_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    detail = f"{utc_iso}, {earliest_candidate}" if earliest_candidate else utc_iso
    return when, detail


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
    valid_ts = _valid_epoch(clears_at) if clears_at is not None else None
    if valid_ts is not None:
        when, detail = _format_time_detail(valid_ts, earliest_candidate)
        return f"{subject}; recovers {when} ({detail})."
    return f"{subject}; recovery time unavailable."


def refusal_reason_label(info: RouterRefusalInfo) -> str:
    """Return the plain kit label for a non-quota refusal."""
    if info.reason and info.reason in KIT_REFUSAL_REASON_LABELS:
        return KIT_REFUSAL_REASON_LABELS[info.reason]
    if info.reason == "mixed" and info.blocker_reasons:
        candidates = (
            [r for r in info.blocker_reasons if r not in QUOTA_REFUSAL_REASONS]
            if not info.is_quota
            else list(info.blocker_reasons)
        )
        if not info.is_quota:
            ordered = sorted(
                candidates,
                key=lambda r: (
                    0
                    if r not in _ALLOWED_RESUMABLE_MIX
                    else 1
                    if r in RESUMABLE_NON_QUOTA_REASONS
                    else 2
                ),
            )
        else:
            ordered = candidates
        labels: list[str] = []
        for reason in ordered:
            label = KIT_REFUSAL_REASON_LABELS.get(reason, reason.replace("_", " "))
            if label not in labels:
                labels.append(label)
        if labels:
            return ", ".join(labels)
    if info.reason:
        return info.reason.replace("_", " ")
    return KIT_REFUSAL_REASON_LABELS["unavailable"]


def format_router_refusal_info(info: RouterRefusalInfo, *, pool: str | None = None) -> str:
    """Format a parsed refusal according to its family (quota, busy/health, or kit label)."""
    effective_pool = info.pool or _normalize_pool_name(pool)
    if info.is_quota:
        return format_pool_recovery_message(
            pool=effective_pool,
            clears_at=info.clears_at,
            earliest_candidate=info.earliest_candidate,
            quota_windows=info.quota_windows,
        )
    valid_ts = _valid_epoch(info.clears_at) if info.clears_at is not None else None
    if info.is_busy:
        subject = f"Upstream {effective_pool} busy" if effective_pool else "Upstream busy"
        if valid_ts is not None:
            when, detail = _format_time_detail(valid_ts, info.earliest_candidate)
            return f"{subject}; retry at {when} ({detail})."
        suffix = f" ({info.earliest_candidate})" if info.earliest_candidate else ""
        return f"{subject}{suffix}; retry later."
    label = refusal_reason_label(info)
    subject = f"Pool {effective_pool}: {label}" if effective_pool else label
    if valid_ts is not None:
        when, detail = _format_time_detail(valid_ts, info.earliest_candidate)
        return f"{subject}; retry at {when} ({detail})."
    suffix = f" ({info.earliest_candidate})" if info.earliest_candidate else ""
    return f"{subject}{suffix}."


def _normalize_pool_name(pool: Any) -> str | None:
    if not isinstance(pool, str):
        return None
    cleaned = pool.strip()
    if not cleaned:
        return None
    if ":" not in cleaned and "/" in cleaned:
        _, _, suffix = cleaned.partition("/")
        cleaned = suffix.strip() or cleaned
    return cleaned


def _unwrap_failure_body(text: str) -> str:
    """Strip known transport/harness prefixes while leaving diagnostic prose anchored."""
    body = text.strip()
    for _ in range(4):
        if body.startswith("stream error: "):
            body = body.removeprefix("stream error: ").lstrip()
            continue
        if body.startswith("[antigravity: ") and body.endswith("]"):
            body = body[len("[antigravity: ") : -1].strip()
            continue
        wrapped = _HTTP_WRAPPER_RE.match(body)
        if wrapped:
            body = body[wrapped.end() :].lstrip()
            continue
        break
    return body


def _extract_anchored_json(text: str) -> list[dict[str, Any]]:
    body = _unwrap_failure_body(text)
    if not body.startswith("{") or len(body) > 65_536:
        return []
    try:
        obj, end_idx = json.JSONDecoder().raw_decode(body)
    except (json.JSONDecodeError, RecursionError):
        return []
    tail = body[end_idx:].strip()
    if tail and not tail.startswith(", url: "):
        return []
    return [obj] if isinstance(obj, dict) else []


def _parse_json_refusal(text: str, *, now: float | None = None) -> RouterRefusalInfo | None:
    for payload in _extract_anchored_json(text):
        error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
        refusal = error.get("refusal") if isinstance(error.get("refusal"), dict) else None
        source = refusal or error
        has_router_fields = refusal is not None or any(
            key in source
            for key in ("earliest_candidate", "quota_windows", "blockers", "clears_at_local")
        )
        nested_msg = source.get("message") or error.get("message") or ""
        msg_str = str(nested_msg) if isinstance(nested_msg, str) else ""
        msg_body = _unwrap_failure_body(msg_str) if msg_str else ""
        msg_line_info = _parse_anchored_router_line(msg_str, now=now) if msg_str else None
        marker_match = _RELAY_MARKER_RE.match(msg_body) if msg_body else None
        raw_relay_code = error.get("relay_code") or (
            marker_match.group("relay_code") if marker_match is not None else None
        )
        relay_code = (
            raw_relay_code.strip().lower()
            if isinstance(raw_relay_code, str) and raw_relay_code.strip()
            else (msg_line_info.relay_code if msg_line_info is not None else None)
        )
        if (
            not has_router_fields
            and relay_code is None
            and marker_match is None
            and msg_line_info is None
        ):
            continue

        windows_raw = source.get("quota_windows")
        structured_windows = (
            tuple(str(w) for w in windows_raw if isinstance(w, str) and w.strip())
            if isinstance(windows_raw, list)
            else ()
        )
        windows = structured_windows or (
            msg_line_info.quota_windows if msg_line_info is not None else ()
        )
        blockers_raw = source.get("blockers")
        structured_blocker_reasons = (
            tuple(
                entry["reason"].strip().lower()
                for entry in blockers_raw
                if isinstance(entry, dict)
                and isinstance(entry.get("reason"), str)
                and entry["reason"].strip()
            )
            if isinstance(blockers_raw, list)
            else ()
        )
        blocker_reasons = structured_blocker_reasons or (
            msg_line_info.blocker_reasons if msg_line_info is not None else ()
        )
        blocker_has_windows = isinstance(blockers_raw, list) and any(
            isinstance(entry, dict) and bool(entry.get("quota_windows")) for entry in blockers_raw
        )

        refusal_reason = (
            refusal.get("reason").strip().lower()
            if refusal is not None
            and isinstance(refusal.get("reason"), str)
            and refusal["reason"].strip()
            else None
        )
        source_reason = (
            source.get("reason").strip().lower()
            if isinstance(source.get("reason"), str) and source["reason"].strip()
            else None
        )
        raw_error_code = (
            error.get("code").strip().lower()
            if isinstance(error.get("code"), str) and error["code"].strip()
            else None
        )
        known_error_reason = (
            raw_error_code
            if raw_error_code in KIT_REFUSAL_REASON_LABELS
            else _RELAY_CODE_TO_REASON.get(raw_error_code or "")
        )
        msg_lower = msg_str.lower()
        if len(blocker_reasons) > 1 or (
            blocker_reasons
            and refusal_reason is None
            and source_reason is None
            and known_error_reason is None
        ):
            unique_reasons = set(blocker_reasons)
            reason = (
                next(iter(unique_reasons))
                if len(unique_reasons) == 1
                else refusal_reason or source_reason or known_error_reason or "mixed"
            )
            if len(unique_reasons) > 1 and (
                reason == "mixed" or reason in (QUOTA_REFUSAL_REASONS | BUSY_REFUSAL_REASONS)
            ):
                reason = "mixed"
        elif refusal_reason is not None:
            reason = refusal_reason
        elif source_reason is not None:
            reason = source_reason
        elif known_error_reason is not None:
            reason = known_error_reason
        elif msg_line_info is not None and msg_line_info.reason is not None:
            reason = msg_line_info.reason
        elif relay_code is not None and relay_code in _RELAY_CODE_TO_REASON:
            reason = _RELAY_CODE_TO_REASON[relay_code]
        elif (
            windows
            or blocker_has_windows
            or (
                (relay_code is not None or has_router_fields)
                and (
                    "quota" in msg_lower
                    or "exhausted" in msg_lower
                    or "no ag account ready" in msg_lower
                )
            )
        ):
            reason = "quota_exhausted"
        elif refusal is not None:
            reason = "unavailable"
        else:
            continue

        earliest_blocker: tuple[float, str | None] | None = None
        if isinstance(blockers_raw, list):
            for entry in blockers_raw:
                if not isinstance(entry, dict):
                    continue
                b_ts = parse_timestamp(entry.get("clears_at"))
                if b_ts is not None:
                    raw_cand = entry.get("candidate")
                    cand = (
                        raw_cand.strip()
                        if isinstance(raw_cand, str) and raw_cand.strip()
                        else None
                    )
                    if earliest_blocker is None or b_ts < earliest_blocker[0]:
                        earliest_blocker = (b_ts, cand)
        top_clears = parse_timestamp(source.get("clears_at")) or parse_timestamp(
            error.get("clears_at")
        )
        clears_at = (
            top_clears
            if top_clears is not None
            else (earliest_blocker[0] if earliest_blocker is not None else None)
        )
        if clears_at is None and msg_body:
            clears_at = _clears_from_marker(msg_body, now=now)
        if clears_at is None and msg_line_info is not None:
            clears_at = msg_line_info.clears_at
        raw_earliest = source.get("earliest_candidate")
        if isinstance(raw_earliest, str) and raw_earliest.strip():
            earliest_candidate = raw_earliest.strip()
        elif earliest_blocker is not None and (
            top_clears is None or top_clears == earliest_blocker[0]
        ):
            earliest_candidate = earliest_blocker[1]
        elif msg_line_info is not None:
            earliest_candidate = msg_line_info.earliest_candidate
        else:
            earliest_candidate = None
        raw_local = source.get("clears_at_local")
        clears_at_local = (
            raw_local.strip()
            if isinstance(raw_local, str) and raw_local.strip()
            else (msg_line_info.clears_at_local if msg_line_info is not None else None)
        )
        return RouterRefusalInfo(
            pool=_normalize_pool_name(source.get("pool"))
            or (msg_line_info.pool if msg_line_info is not None else None),
            engine=(str(source.get("engine")).strip() if source.get("engine") else None)
            or (msg_line_info.engine if msg_line_info is not None else None),
            model=(str(source.get("model")).strip() if source.get("model") else None)
            or (msg_line_info.model if msg_line_info is not None else None),
            reason=reason,
            quota_windows=windows,
            clears_at=clears_at,
            clears_at_local=clears_at_local,
            earliest_candidate=earliest_candidate,
            relay_code=relay_code,
            blocker_reasons=blocker_reasons,
        )
    return None


def _clears_from_marker(text: str, *, now: float | None = None) -> float | None:
    match = _RELAY_MARKER_RE.match(text.lstrip())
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
        except (OverflowError, ValueError):
            seconds = 0.0
        if math.isfinite(seconds) and 0 < seconds <= 366 * 86400:
            return _valid_epoch(now + seconds)
    return None


def _extract_summary_reasons_and_windows(summary: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    lowered = summary.lower()
    found_reasons: list[str] = []
    windows: list[str] = []
    cursor = 0
    while cursor < len(lowered):
        best_pos: int | None = None
        best_label = ""
        best_reason = ""
        for label, reason in _SORTED_KIT_LABELS:
            pos = lowered.find(label, cursor)
            if pos == -1:
                continue
            if (
                best_pos is None
                or pos < best_pos
                or (pos == best_pos and len(label) > len(best_label))
            ):
                best_pos, best_label, best_reason = pos, label, reason
        if best_pos is None:
            break
        if best_reason not in found_reasons:
            found_reasons.append(best_reason)
        if best_reason in {"cooldown", "quota_cooldown"}:
            after = lowered[best_pos + len(best_label) :]
            win_match = re.match(r"\s+with\s+([a-z0-9._+/-]+)\s+quota\s+also\s+blocking\b", after)
            if win_match:
                for win in win_match.group(1).split("/"):
                    if win and win not in windows:
                        windows.append(win)
        else:
            before = lowered[:best_pos]
            win_match = re.search(r"(?:^|[\s,:])([a-z0-9._+/-]+)\s+$", before)
            if win_match and not win_match.group(1).endswith(":"):
                for win in win_match.group(1).split("/"):
                    if win and win not in windows:
                        windows.append(win)
        cursor = best_pos + len(best_label)
    return tuple(found_reasons), tuple(windows)


def parse_ag_third_party_quota(text: str, *, now: float | None = None) -> RouterRefusalInfo | None:
    """Parse AG's ``Third-party quota reached ... Resets in`` turn failure."""
    if not text or not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped.startswith("[antigravity: ") and stripped.endswith("]"):
        stripped = stripped[len("[antigravity: ") : -1].strip()
    stripped = re.split(r"terminal output:", stripped, maxsplit=1, flags=re.IGNORECASE)[0]
    match = _AG_THIRD_PARTY_QUOTA_RE.match(stripped)
    if match is None:
        return None
    seconds = sum(
        int(match.group(name) or 0) * unit
        for name, unit in (("days", 86400), ("hours", 3600), ("minutes", 60), ("seconds", 1))
    )
    clears_at: float | None = None
    if 0 < seconds <= 366 * 86400:
        base_now = time.time() if now is None else now
        clears_at = _valid_epoch(base_now + seconds)
    return RouterRefusalInfo(
        pool=None,
        engine="ag",
        model=None,
        reason="quota_exhausted",
        quota_windows=("third_party",),
        clears_at=clears_at,
        source="ag_third_party_quota",
    )


def parse_router_refusal(text: str, *, now: float | None = None) -> RouterRefusalInfo | None:
    """Extract normalized refusal info from router JSON, text, or AG quota lines."""
    if not text or not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    unwrapped = _unwrap_failure_body(stripped)

    if unwrapped.startswith("{"):
        json_info = _parse_json_refusal(stripped, now=now)
        if json_info is not None:
            return json_info

    formatted = _FORMATTED_RECOVERY_RE.match(stripped)
    if formatted is not None:
        local_time = formatted.group("local_time")
        utc_time = formatted.group("utc_time")
        cand = formatted.group("utc_cand") or formatted.group("candidate")
        raw_ts = utc_time or local_time
        return RouterRefusalInfo(
            pool=_normalize_pool_name(formatted.group("pool")),
            reason="quota_exhausted",
            clears_at=parse_timestamp(raw_ts) if raw_ts else None,
            clears_at_local=local_time,
            earliest_candidate=cand.strip() if cand else None,
        )

    formatted_busy = _FORMATTED_BUSY_RE.match(stripped)
    if formatted_busy is not None:
        local_time = formatted_busy.group("local_time")
        utc_time = formatted_busy.group("utc_time")
        cand = (
            formatted_busy.group("utc_cand")
            or formatted_busy.group("candidate")
            or formatted_busy.group("bare_cand")
        )
        raw_ts = utc_time or local_time
        return RouterRefusalInfo(
            pool=_normalize_pool_name(formatted_busy.group("pool")),
            reason="health",
            relay_code="busy",
            clears_at=parse_timestamp(raw_ts) if raw_ts else None,
            clears_at_local=local_time,
            earliest_candidate=cand.strip() if cand else None,
        )

    formatted_refused = _FORMATTED_REFUSED_RE.match(stripped)
    if formatted_refused is not None:
        raw_labels = [part.strip().lower() for part in formatted_refused.group("label").split(",")]
        mapped_reasons = tuple(
            _LABEL_TO_REASON[lbl] for lbl in raw_labels if lbl in _LABEL_TO_REASON
        )
        if mapped_reasons and len(mapped_reasons) == len(raw_labels):
            local_time = formatted_refused.group("local_time")
            utc_time = formatted_refused.group("utc_time")
            cand = (
                formatted_refused.group("utc_cand")
                or formatted_refused.group("candidate")
                or formatted_refused.group("bare_cand")
            )
            raw_ts = utc_time or local_time
            return RouterRefusalInfo(
                pool=_normalize_pool_name(formatted_refused.group("pool")),
                reason=mapped_reasons[0] if len(mapped_reasons) == 1 else "mixed",
                blocker_reasons=mapped_reasons if len(mapped_reasons) > 1 else (),
                clears_at=parse_timestamp(raw_ts) if raw_ts else None,
                clears_at_local=local_time,
                earliest_candidate=cand.strip() if cand else None,
            )

    ag_third_party = parse_ag_third_party_quota(stripped, now=now)
    if ag_third_party is not None:
        return ag_third_party

    return _parse_anchored_router_line(stripped, now=now)


def _iter_anchored_candidates(text: str) -> list[str]:
    """Return unwrapped failure start and any explicit ``<agent> stderr:`` tail candidates."""
    unwrapped = _unwrap_failure_body(text)
    if not unwrapped:
        return []
    candidates = [unwrapped]
    stderr_match = _ACP_STDERR_ENVELOPE_RE.match(unwrapped)
    if stderr_match is not None:
        tail = _HARNESS_LOG_SUFFIX_RE.sub("", stderr_match.group(1)).strip()
        parts = [_unwrap_failure_body(part) for part in tail.split(" | ")]
        parts = [part for part in parts if part]
        for idx in range(len(parts)):
            joined = "\n".join(parts[idx:])
            if joined not in candidates:
                candidates.append(joined)
            if parts[idx] != joined and parts[idx] not in candidates:
                candidates.append(parts[idx])
    return candidates


def _parse_anchored_router_line(
    text: str, *, now: float | None = None
) -> RouterRefusalInfo | None:
    """Parse anchored marker, ``agrouter:``/``cxrouter:`` diagnostic, or ACP stderr tail."""
    for candidate in _iter_anchored_candidates(text):
        if _LEGACY_AGROUTER_RE.match(candidate):
            return RouterRefusalInfo(
                engine="ag",
                reason="quota_exhausted",
                clears_at=_clears_from_marker(candidate, now=now),
            )

        relay_match = _RELAY_MARKER_RE.match(candidate)
        relay_code = (
            relay_match.group("relay_code").strip().lower() if relay_match is not None else None
        )
        after_marker = (
            candidate[relay_match.end() :].lstrip() if relay_match is not None else candidate
        )
        line_match = _ROUTER_LINE_RE.match(after_marker)
        if line_match is not None:
            engine = line_match.group("engine").lower()
            pool = _normalize_pool_name(line_match.group("pool"))
            model = line_match.group("model").strip() if line_match.group("model") else None
            summary = line_match.group("summary")
            matched_reasons, windows = _extract_summary_reasons_and_windows(summary)
            if len(matched_reasons) == 1:
                reason: str = matched_reasons[0]
            elif len(matched_reasons) > 1:
                reason = "mixed"
            elif relay_code and relay_code in _RELAY_CODE_TO_REASON:
                reason = _RELAY_CODE_TO_REASON[relay_code]
            elif "quota" in summary.lower() or "exhausted" in summary.lower():
                reason = "quota_exhausted"
            else:
                reason = "unavailable"

            clears_at: float | None = None
            clears_at_local: str | None = None
            earliest_candidate: str | None = None
            if rec_match := _EARLIEST_RECOVERY_RE.search(candidate):
                raw_cand = rec_match.group("candidate")
                earliest_candidate = raw_cand.strip() or None if raw_cand else None
                raw_local = rec_match.group("local_time").strip()
                clears_at_local = re.sub(r"\s+local$", "", raw_local, flags=re.IGNORECASE) or None
                utc_raw = rec_match.group("utc_time").strip()
                iso_hit = _UTC_ISO_RE.search(utc_raw)
                clears_at = parse_timestamp(iso_hit.group(0) if iso_hit else utc_raw)
            if clears_at is None:
                clears_at = _clears_from_marker(candidate, now=now)

            return RouterRefusalInfo(
                pool=pool,
                engine=engine,
                model=model,
                reason=reason,
                quota_windows=windows,
                clears_at=clears_at,
                clears_at_local=clears_at_local,
                earliest_candidate=earliest_candidate,
                relay_code=relay_code,
                blocker_reasons=matched_reasons,
            )

        if relay_match is not None and relay_code is not None:
            first_line = candidate.split("\n", 1)[0].lower()
            mapped = _RELAY_CODE_TO_REASON.get(relay_code)
            if mapped is None and ("quota" in first_line or "exhausted" in first_line):
                mapped = "quota_exhausted"
            if mapped is None:
                continue
            return RouterRefusalInfo(
                engine="cx",
                reason=mapped,
                clears_at=_clears_from_marker(candidate, now=now),
                relay_code=relay_code,
            )

    return None


def format_router_refusal_message(
    text: str, *, now: float | None = None, pool: str | None = None
) -> str | None:
    """Format raw router or AG refusal text as a plain-words line when recognized."""
    info = parse_router_refusal(text, now=now)
    if info is None:
        return None
    return format_router_refusal_info(info, pool=pool)


def sanitize_router_error_fields(
    error: Mapping[str, Any], *, pool: str | None = None
) -> dict[str, Any] | None:
    """Classify and sanitize router refusals across message, cause, and title fields."""
    raw_code = error.get("code")
    if not isinstance(raw_code, str) or not raw_code:
        raw_type = error.get("type")
        raw_code = raw_type if isinstance(raw_type, str) and raw_type else "runner_error"
    if raw_code not in ROUTER_RECLASSIFIABLE_ERROR_CODES:
        return None
    info: RouterRefusalInfo | None = None
    formatted: str | None = None
    for key in ("message", "cause", "title"):
        candidate = error.get(key)
        if isinstance(candidate, str) and (parsed := parse_router_refusal(candidate)) is not None:
            info = parsed
            formatted = format_router_refusal_info(parsed, pool=pool)
            break
    if info is None or formatted is None:
        if raw_code != ROUTER_QUOTA_EXHAUSTED_CODE:
            return None
        sanitized = dict(error)
        fallback = format_pool_recovery_message(pool=_normalize_pool_name(pool))
        sanitized["code"] = ROUTER_QUOTA_EXHAUSTED_CODE
        sanitized["message"] = fallback
        return sanitized
    sanitized = dict(error)
    sanitized["code"] = info.error_code
    sanitized["message"] = formatted
    for key in ("title", "cause"):
        value = sanitized.get(key)
        if isinstance(value, str) and parse_router_refusal(value) is not None:
            sanitized[key] = formatted
    return sanitized
