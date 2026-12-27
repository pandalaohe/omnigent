"""Content-free correlation for web messages delivered to native harnesses."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import time
from collections.abc import Iterator, Mapping
from contextvars import ContextVar

NATIVE_INPUT_TIMING_ENV_VAR = "OMNIGENT_NATIVE_INPUT_TIMING"
_POLICY_REQUEST_ID = re.compile(r"elicit_evaluate_[0-9a-f]{32}")

_IDENTIFIERS = {
    "input_stable_id": re.compile(r"[0-9a-f]{32}"),
    "pending_id": re.compile(r"pending_[0-9a-f]{32}"),
    "delivery_attempt_id": re.compile(r"[0-9a-f]{32}"),
}
INPUT_FIELDS = frozenset((*_IDENTIFIERS, "input_enqueued_at_ms"))
_DETAIL_IDS = frozenset(
    {
        "response_id",
        "item_id",
        "error_item_id",
        "matched_item_id",
        "matched_response_id",
        "matched_pending_id",
        "thread_id",
        "native_turn_id",
        "requested_native_turn_id",
        "native_rpc_attempt_id",
        "initial_thread_id",
        "initial_native_turn_id",
        "lifecycle_response_id",
    }
)
_DETAIL_LABELS = frozenset(
    {
        "last_delivery_stage",
        "outcome",
        "stage",
        "error_code",
        "exception_type",
        "cancellation_reason",
        "match_method",
        "harness",
        "cause_class",
        "reason_code",
    }
)
_DETAIL_ID_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
_DETAIL_LABEL_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_input_context: ContextVar[dict[str, object] | None] = ContextVar(
    "native_input_delivery", default=None
)


def input_attributes(source: Mapping[str, object] | None) -> dict[str, str | int]:
    """Keep only server-generated IDs and the server's enqueue timestamp."""
    attrs: dict[str, str | int] = {}
    if source is None:
        return attrs
    for key, pattern in _IDENTIFIERS.items():
        value = source.get(key)
        if isinstance(value, str) and pattern.fullmatch(value):
            attrs[key] = value
    enqueued_at = source.get("input_enqueued_at_ms")
    if (
        isinstance(enqueued_at, int)
        and not isinstance(enqueued_at, bool)
        and 0 < enqueued_at < 10**15
    ):
        attrs["input_enqueued_at_ms"] = enqueued_at
    return attrs


def _diagnostic_attributes(source: Mapping[str, object]) -> dict[str, object]:
    """Allow named identifiers, short code values, and bounded integers; reject content."""
    attrs: dict[str, object] = dict(input_attributes(source))
    for keys, pattern in (
        (_DETAIL_IDS, _DETAIL_ID_PATTERN),
        (_DETAIL_LABELS, _DETAIL_LABEL_PATTERN),
    ):
        for key in keys & source.keys():
            value = source[key]
            if value is None or (isinstance(value, str) and pattern.fullmatch(value)):
                attrs[key] = value
    for key in ("pending_age_ms", "rpc_error_code"):
        value = source.get(key)
        minimum = 0 if key == "pending_age_ms" else -(2**31)
        if isinstance(value, int) and not isinstance(value, bool) and minimum <= value < 10**15:
            attrs[key] = value
    return attrs


@contextlib.contextmanager
def input_delivery_scope(
    source: Mapping[str, object] | None, *, response_id: str | None = None
) -> Iterator[None]:
    """Bind one input, including across to_thread, without inheriting another input's IDs."""
    attrs: dict[str, object] = dict(input_attributes(source))
    if attrs and response_id is not None and _DETAIL_ID_PATTERN.fullmatch(response_id):
        attrs["response_id"] = response_id
    token = _input_context.set(attrs)
    try:
        yield
    finally:
        _input_context.reset(token)


def current_input_attributes() -> dict[str, object]:
    """Return a copy so one diagnostic cannot change another's correlation."""
    return dict(_input_context.get() or {})


def with_input_attributes(
    extra: dict[str, object], source: Mapping[str, object] | None = None
) -> dict[str, object]:
    """Add input identity to an existing structured log without replacing its other fields."""
    existing = extra.get("attributes")
    extra["attributes"] = {
        **(existing if isinstance(existing, dict) else {}),
        **(current_input_attributes() if source is None else input_attributes(source)),
    }
    return extra


def log_input_event(
    logger: logging.Logger,
    event_name: str,
    *,
    session_id: str | None = None,
    attributes: Mapping[str, object] | None = None,
    **fields: object,
) -> None:
    """Emit only allowed ID/code fields; callers must never use them for message content."""
    try:
        # Hooks import native modules at startup; load the logging sink only on use.
        from omnigent.debug_logging import debug_event

        correlation = current_input_attributes() if attributes is None else dict(attributes)
        if not correlation:
            return
        extra = debug_event(event_name, session_id=session_id)
        extra["attributes"] = _diagnostic_attributes({**correlation, **fields})
        logger.info("%s", event_name, extra=extra)
    except Exception as exc:  # noqa: BLE001 — diagnostics must not interrupt delivery.
        with contextlib.suppress(Exception):
            logger.debug("Native input diagnostic could not be emitted (%s)", type(exc).__name__)


def native_input_timing_start() -> int | None:
    """Start an opt-in measurement without enabling harness stderr capture."""
    if os.environ.get(NATIVE_INPUT_TIMING_ENV_VAR) == "1":
        return time.monotonic_ns()
    return None


def log_native_init_wait(
    logger: logging.Logger, input_stable_id: object, init_attempt_id: str
) -> None:
    """Link each waiting input to its shared attempt without logging request data."""
    if not isinstance(input_stable_id, str) or os.environ.get(NATIVE_INPUT_TIMING_ENV_VAR) != "1":
        return
    if not _IDENTIFIERS["input_stable_id"].fullmatch(input_stable_id):
        return
    if not _IDENTIFIERS["delivery_attempt_id"].fullmatch(init_attempt_id):
        return
    with contextlib.suppress(Exception):
        logger.info(
            "native_runner_init_wait input_stable_id=%s init_attempt_id=%s",
            input_stable_id,
            init_attempt_id,
        )


def prompt_policy_timing_id(payload: object) -> str | None:
    """Join a prompt policy request across the relay and server by its existing ID."""
    if not isinstance(payload, dict):
        return None
    event = payload.get("event")
    if not isinstance(event, dict) or event.get("type") != "PHASE_REQUEST":
        return None
    request_id = payload.get("_omnigent_elicitation_id")
    if isinstance(request_id, str) and _POLICY_REQUEST_ID.fullmatch(request_id):
        return request_id
    return None


def log_native_input_timing(
    logger: logging.Logger,
    event: str,
    session_id: str,
    correlation_id: object,
    started_ns: int | None,
    stage: str,
    *,
    status_code: int | None = None,
) -> None:
    """Keep the join fields in the message itself for compact local logs."""
    if started_ns is None or not _DETAIL_ID_PATTERN.fullmatch(session_id):
        return
    if not isinstance(correlation_id, str) or not (
        _IDENTIFIERS["input_stable_id"].fullmatch(correlation_id)
        or _POLICY_REQUEST_ID.fullmatch(correlation_id)
    ):
        return
    # A failing log handler must not abort delivery or mask a transport error.
    with contextlib.suppress(Exception):
        logger.info(
            "%s stage=%s session_id=%s correlation_id=%s elapsed_ms=%d status_code=%s",
            event,
            stage,
            session_id,
            correlation_id,
            (time.monotonic_ns() - started_ns) // 1_000_000,
            status_code if status_code is not None else "-",
        )
