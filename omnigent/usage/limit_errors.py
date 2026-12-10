"""Read only limit signals and bounded reset times from provider failures."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime

_MAX_WAIT = 366 * 86400
_MAX_BODY = 16384
_STATUS = re.compile(
    r"^(?:(?:unexpected status|HTTP(?: error)?|Error)\s+)?"
    r"(429|503)(?=[\s:]|$)(?:\s+(?:Too Many Requests|Service Unavailable))?\s*:?\s*",
    re.IGNORECASE,
)
_LIMIT_CODES = frozenset(
    {
        "rate_limit_error",
        "rate_limit_exceeded",
        "ratelimit",
        "ratelimiterror",
        "usage_limit_exceeded",
        "usage_limit_reached",
        "usagelimitexceeded",
        "too_many_requests",
    }
)
_CC_SWITCH_FAILURES = frozenset(
    {"所有供应商已熔断，无可用渠道", "超过最大重试次数", "无可用的Provider"}
)


@dataclass(frozen=True)
class LimitError:
    code: str
    until: float | None


def _object(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _future(value: float | None, now: float) -> float | None:
    return value if value is not None and 0 < value - now <= _MAX_WAIT else None


def _instant(value: object) -> float | None:
    if (number := _number(value)) is not None:
        return number
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return timestamp.timestamp() if timestamp.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _retry_after(value: object, now: float) -> float | None:
    seconds = _number(value)
    if seconds is not None:
        return _future(now + seconds, now)
    if isinstance(value, str):
        try:
            parsed = parsedate_to_datetime(value)
            return _future(parsed.timestamp(), now) if parsed.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _wire_error(message: str) -> tuple[int | None, Mapping[str, object]]:
    body = message.removeprefix("stream error: ").removeprefix("Pi model error: ")
    body = body.removeprefix("API Error: ").removeprefix("ERROR: ")[:_MAX_BODY]
    match = _STATUS.match(body)
    status = int(match[1]) if match is not None else None
    body = body[match.end() :] if match is not None else body
    if not body.startswith("{"):
        return status, {}
    try:
        data, end = json.JSONDecoder().raw_decode(body)
    except (ValueError, RecursionError):
        return status, {}
    trailing = body[end:].strip()
    return status, _object(data) if not trailing or trailing.startswith(", url: ") else {}


def provider_limit_error(
    message: str,
    now: float,
    *,
    context: object = None,
    circuit_timeout_seconds: float | None = None,
) -> LimitError | None:
    """Parse a failure envelope or known typed fields from the authenticated runner."""
    status, envelope = _wire_error(message)
    error = _object(envelope.get("error", envelope))
    context = _object(context)
    status = (
        context.get("http_status")
        or envelope.get("status_code")
        or envelope.get("status")
        or status
    )
    codes = (
        context.get("provider_error_type"),
        context.get("provider_error_code"),
        context.get("native_error_category"),
        error.get("type"),
        error.get("code"),
    )
    recognised = any(isinstance(code, str) and code.casefold() in _LIMIT_CODES for code in codes)
    detail = error.get("message")
    if (
        status == 503
        and "proxy_error" in codes
        and isinstance(detail, str)
        and detail in _CC_SWITCH_FAILURES
    ):
        until = _future(now + circuit_timeout_seconds, now) if circuit_timeout_seconds else None
        return LimitError("cc_switch_failover_exhausted", until)
    if status != 429 and not recognised:
        return None

    for fields in (context, error, envelope):
        headers = {name.lower(): value for name, value in _object(fields.get("headers")).items()}
        retry_ms = _number(headers.get("retry-after-ms", fields.get("retry_after_ms")))
        retry_until = _future(now + retry_ms / 1000, now) if retry_ms is not None else None
        retry_until = retry_until or _retry_after(
            headers.get("retry-after", fields.get("retry_after")), now
        )
        if retry_until is not None:
            return LimitError("provider_rate_limit", retry_until)
        for value in (
            fields.get("resets_at"),
            fields.get("reset_at"),
            headers.get("ratelimit-reset"),
            headers.get("x-ratelimit-reset"),
        ):
            if (reset := _future(_instant(value), now)) is not None:
                return LimitError("provider_rate_limit", reset)
    return LimitError("provider_rate_limit", None)
