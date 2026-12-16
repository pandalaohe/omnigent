"""Validate a report without normalizing away absent or unknown JSCalendar properties."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import rfc8785
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from omnigent.server.task_board.display_width import (
    MAX_DISPLAY_COLUMNS,
    display_width,
    has_invalid_display_chars,
)
from omnigent.server.task_board.display_width import (
    clip_display_width as clip_display_width,
)
from omnigent.util.uuid import normalize_uuid

SOURCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
NATIVE_SOURCE = "native"
OPEN_PROGRESS = frozenset({"needs-action", "in-process"})
BOARD_MARK_VALUES = ("shelved", "closed")
Progress = Literal["needs-action", "in-process", "completed", "failed", "cancelled"]
# Strict by default for reported group names; flip to False for temporary legacy tolerance.
STRICT_REPORT_GROUP_NAME_WIDTH = True


def validate_display_width(
    value: str,
    *,
    path: str,
    field_label: str,
    limit: int = MAX_DISPLAY_COLUMNS,
    max_chars: int = 64,
    require_nonblank: bool = False,
    enforce_width: bool = True,
    trim: bool = True,
) -> str:
    """Validate single-line display width and return the validated value."""
    if has_invalid_display_chars(value):
        raise ReportError(
            "bad_value",
            path,
            f"{field_label} cannot contain line breaks or control characters",
            params={"path": path},
        )
    measured = value.strip() if trim else value
    if require_nonblank and not measured.strip():
        raise ReportError(
            "bad_value",
            path,
            f"{field_label} must not be blank",
            params={"path": path},
        )
    width = display_width(measured)
    if enforce_width and width > limit:
        raise ReportError(
            "too_wide",
            path,
            (
                f"{field_label} is {width} display columns; limit {limit} "
                "(CJK, full-width, and emoji count 2, others 1: about 10 CJK characters "
                f"or 20 ASCII). Ask the user for a shorter {field_label.lower()}."
            ),
            status=422,
            params={"path": path, "width": width, "limit": limit},
        )
    if enforce_width and len(measured) > max_chars:
        raise ReportError(
            "too_long",
            path,
            f"{field_label} exceeds {max_chars} characters",
            status=422,
            params={"path": path, "max_chars": max_chars},
        )
    return measured


MAX_WORKED_BY_SPANS = 200
WORKED_BY_HEAD_KEEP = 10
MAX_WORKED_BY_COMPACTED = 9_007_199_254_740_991
WORKED_BY_DIGEST_KEY = "omnigent.ai:workedByDigest"
_MIN_UTC_TIMESTAMP = datetime(1, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp()
_MAX_UTC_TIMESTAMP = math.nextafter(
    datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC).timestamp(), 0.0
)


def normalize_worked_by_session(raw: str) -> str:
    """Normalize a workedBy session identifier idempotently for index storage and queries."""
    if "\x00" in raw:
        return ""
    value = raw.strip()
    while value.startswith("session:"):
        value = value[8:].strip()
    if not value:
        return ""
    return (normalize_uuid(value) or value)[:128]


SEARCH_TEXT_MAX = 1024
WORK_LABEL_MAX = 128


def task_search_text(body: Mapping[str, Any]) -> str:
    """Lowercased key, title, and next step that the history search matches."""
    parts = (body.get(name) for name in ("omnigent.ai:key", "title", "omnigent.ai:next"))
    return "\n".join(part for part in parts if isinstance(part, str) and part).lower()[
        :SEARCH_TEXT_MAX
    ]


def task_work_labels(body: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Distinct hosts and agents named by a task's workedBy spans, sorted."""
    hosts: set[str] = set()
    agents: set[str] = set()
    spans = body.get("omnigent.ai:workedBy")
    for span in spans if isinstance(spans, list) else []:
        if not isinstance(span, Mapping):
            continue
        for key, found in (("host", hosts), ("agent", agents)):
            value = span.get(key)
            if isinstance(value, str) and value.strip():
                found.add(value[:WORK_LABEL_MAX])
    return sorted(hosts), sorted(agents)


def extract_worked_by_sessions(spans: Any) -> dict[str, tuple[float, float]]:
    """Aggregate normalized session_id -> (first_at, last_at) across workedBy spans."""
    if not isinstance(spans, list):
        return {}
    result: dict[str, tuple[float, float]] = {}
    for span in spans:
        if not isinstance(span, Mapping):
            continue
        raw_session = span.get("session")
        raw_from = span.get("from")
        if not isinstance(raw_session, str) or not isinstance(raw_from, str):
            continue
        sid = normalize_worked_by_session(raw_session)
        if not sid:
            continue
        try:
            start_ts = utc_timestamp(raw_from)
        except ValueError:
            continue
        end_ts = start_ts
        raw_to = span.get("to")
        if isinstance(raw_to, str) and raw_to:
            try:
                end_ts = max(start_ts, utc_timestamp(raw_to))
            except ValueError:
                end_ts = start_ts
        existing = result.get(sid)
        if existing is None:
            result[sid] = (start_ts, end_ts)
        else:
            result[sid] = (min(existing[0], start_ts), max(existing[1], end_ts))
    return result


def _span_chrono_key(span: Mapping[str, Any], index: int) -> tuple[str, str, int]:
    start = span.get("from")
    start_key = utc_sort_key(start) if isinstance(start, str) else ""
    end = span.get("to")
    end_key = utc_sort_key(end) if isinstance(end, str) else start_key
    return (start_key, end_key, index)


def compact_worked_by(
    spans: list[dict[str, Any]],
    *,
    existing_compacted: int = 0,
    max_spans: int = MAX_WORKED_BY_SPANS,
    head_keep: int = WORKED_BY_HEAD_KEEP,
) -> tuple[list[dict[str, Any]], int]:
    """Fold excess closed spans in chronological order while never dropping open spans."""
    total = len(spans)
    safe_existing = min(max(0, existing_compacted), MAX_WORKED_BY_COMPACTED)
    if total <= max_spans:
        return spans, safe_existing
    chrono = sorted(range(total), key=lambda i: _span_chrono_key(spans[i], i))
    open_chrono = [i for i in chrono if "to" not in spans[i]]
    closed_chrono = [i for i in chrono if "to" in spans[i]]
    closed_budget = max(0, max_spans - len(open_chrono))
    kept_indices: set[int] = set(open_chrono)
    if len(closed_chrono) <= closed_budget:
        kept_indices.update(closed_chrono)
    elif closed_budget > 0:
        head_limit = min(head_keep, closed_budget)
        tail_limit = closed_budget - head_limit
        kept_indices.update(closed_chrono[:head_limit])
        if tail_limit > 0:
            kept_indices.update(closed_chrono[-tail_limit:])
    compacted = [spans[i] for i in chrono if i in kept_indices]
    folded = min(safe_existing + (total - len(compacted)), MAX_WORKED_BY_COMPACTED)
    return compacted, folded


def normalize_task_body(task: Mapping[str, Any]) -> dict[str, Any]:
    """Strip history and compact >MAX_WORKED_BY_SPANS workedBy arrays consistently."""
    body = {key: value for key, value in task.items() if key != "omnigent.ai:history"}
    raw_spans = body.get("omnigent.ai:workedBy")
    if isinstance(raw_spans, list) and len(raw_spans) > MAX_WORKED_BY_SPANS:
        existing = body.get("omnigent.ai:workedByCompacted")
        existing_count = existing if type(existing) is int and existing > 0 else 0
        compacted, folded = compact_worked_by(raw_spans, existing_compacted=existing_count)
        body["omnigent.ai:workedBy"] = compacted
        if folded > 0:
            body["omnigent.ai:workedByCompacted"] = folded
        if len(compacted) < len(raw_spans):
            body[WORKED_BY_DIGEST_KEY] = hashlib.sha256(rfc8785.dumps(raw_spans)).hexdigest()
    return body


def utc_timestamp(value: str) -> float:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d*[1-9])?Z", value) is None:
        raise ValueError("Expected a UTCDateTime ending in Z")
    return datetime.fromisoformat(value).timestamp()


def utc_text(value: float) -> str:
    clamped = min(max(value, _MIN_UTC_TIMESTAMP), _MAX_UTC_TIMESTAMP)
    text = datetime.fromtimestamp(clamped, UTC).isoformat().removesuffix("+00:00")
    return (text.rstrip("0").rstrip(".") if "." in text else text) + "Z"


def utc_sort_key(value: str) -> str:
    """Canonical UTC text without Z sorts exactly, including sub-microsecond precision."""
    return value.removesuffix("Z")


def planned_timestamp(task: Mapping[str, Any]) -> float | None:
    """Earliest UTC timestamp of start/due for write-time planned_key indexing, or None.

    Uses min(start, due) so an already-started open task still satisfies any future
    planned_before cutoff without requiring read-time re-indexing.
    """
    tz_name = task.get("timeZone")
    tz: Any = UTC
    if isinstance(tz_name, str) and tz_name:
        try:
            tz = ZoneInfo(tz_name)
        except (ValueError, ZoneInfoNotFoundError):
            tz = UTC
    candidates: list[float] = []
    for field_name in ("start", "due"):
        raw = task.get(field_name)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tz)
            ts = parsed.astimezone(UTC).timestamp()
        except (ValueError, OverflowError):
            continue
        if math.isfinite(ts):
            candidates.append(ts)
    return min(candidates) if candidates else None


def _utc(value: str) -> str:
    utc_timestamp(value)
    return value


def _local(value: str) -> str:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d*[1-9])?", value) is None:
        raise ValueError("Expected a LocalDateTime without an offset")
    datetime.fromisoformat(value)
    return value


def _uri(value: str) -> str:
    if not urlsplit(value).scheme or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("Expected an absolute URI")
    return value


UTCDateTime = Annotated[str, AfterValidator(_utc)]
LocalDateTime = Annotated[str, AfterValidator(_local)]
URI = Annotated[str, AfterValidator(_uri)]
Short = Annotated[str, Field(max_length=64)]
Line = Annotated[str, Field(max_length=500)]


def _true(value: Any) -> bool:
    if value is not True:
        raise ValueError("Expected true")
    return True


TrueValue = Annotated[Literal[True], BeforeValidator(_true)]


@dataclass(frozen=True)
class TaskBoardLimits:
    max_body_bytes: int = 8 * 1024 * 1024
    max_entries: int = 10_000
    max_history_per_task: int = 5_000
    max_source_fields: int = 32
    max_sources: int = 64
    max_follows: int = 200

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> TaskBoardLimits:
        board = config.get("task_board", {})
        limits = board.get("limits", {}) if isinstance(board, Mapping) else {}
        names = {item.name for item in fields(cls)}
        if (
            not isinstance(limits, Mapping)
            or set(limits) - names
            or any(type(value) is not int or value <= 0 for value in limits.values())
        ):
            raise ValueError(
                "task_board.limits requires known limits with positive integer values"
            )
        return cls(**limits)


class ReportError(ValueError):
    def __init__(
        self,
        code: str,
        path: str,
        reason: str,
        *,
        status: int = 422,
        params: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.code, self.path, self.reason, self.status = code, path, reason, status
        self.params = params or {}

    def payload(self) -> dict[str, Any]:
        return {"code": self.code, "path": self.path, "reason": self.reason, "params": self.params}


class _Object(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    @field_validator("*", mode="before")
    @classmethod
    def non_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Omit unknown properties instead of sending null")
        return value


class _CalendarObject(_Object):
    uid: str = Field(min_length=1, max_length=255)
    updated: UTCDateTime


class _Participant(_Object):
    roles: dict[str, TrueValue]
    object_type: Literal["Participant"] = Field(alias="@type")
    name: str | None = None
    progress: Progress = "needs-action"
    progressUpdated: UTCDateTime | None = None


class _Relation(_Object):
    object_type: Literal["Relation"] = Field(alias="@type")
    relation: dict[str, TrueValue] = Field(default_factory=dict)


class _Link(_Object):
    object_type: Literal["Link"] = Field(alias="@type")
    href: URI
    rel: str | None = None
    title: str | None = None


class _Waiting(_Object):
    on: Literal["user", "input", "auth", "dependency", "external"]
    since: UTCDateTime | None = None
    note: Line | None = None


class _GroupLabel(_Object):
    id: Short
    name: str | None = Field(default=None, max_length=128)
    description: Line | None = None


class _WorkSpan(_Object):
    session: str = Field(min_length=1, max_length=128)
    agent: Short | None = None
    host: str | None = Field(default=None, max_length=128)
    start: UTCDateTime = Field(alias="from")
    end: UTCDateTime | None = Field(default=None, alias="to")


class _SourceField(_Object):
    label: Short
    value: str = Field(max_length=2_000)


class _TaskAction(_Object):
    kind: Literal["new-session"]
    label: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"[^\x09-\x0d\x20\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]",
    )
    project: str | None = Field(default=None, max_length=128)
    prompt: str = Field(max_length=2_000)


class _ChecklistItem(_Object):
    state: Literal["open", "done", "dropped"]
    text: Line


class _History(_Object):
    id: str = Field(min_length=1, max_length=128)
    time: UTCDateTime
    kind: Literal[
        "created",
        "state",
        "waiting",
        "assignee",
        "parent",
        "relation",
        "field",
        "comment",
        "closed",
        "reopened",
        "commit",
        "other",
    ]
    actor: str | None = Field(default=None, max_length=128)
    label: Short | None = None
    field: Short | None = None
    old: Line | None = Field(default=None, alias="from")
    new: Line | None = Field(default=None, alias="to")
    note: str | None = Field(default=None, max_length=2_000)


_ASK_ID_PATTERN = r"^[A-Za-z0-9:_-]{1,128}$"
_DIGEST_READ_ONLY_PROPS = (
    "digestStatus",
    "digestReason",
    "acceptanceOutcome",
)


class _AskMetadata(_Object):
    """External or native user Ask metadata linking tasks to an origin request."""

    id: str = Field(min_length=1, max_length=128, pattern=_ASK_ID_PATTERN)
    title: str = Field(min_length=1, max_length=200)
    quote: str | None = Field(default=None, max_length=2_000)
    originSessionId: str | None = Field(default=None, min_length=1, max_length=128)
    originMessageId: str | None = Field(default=None, min_length=1, max_length=128)
    originSpan: str | None = Field(default=None, max_length=64)
    createdAt: UTCDateTime | None = None
    reopenedFromAskId: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=_ASK_ID_PATTERN
    )

    @field_validator("title")
    @classmethod
    def nonblank_title(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Ask title must not be blank")
        return value


class _AcceptanceOffer(_Object):
    """Feed-writable acceptance offer payload; server owns deadlines and outcomes."""

    offerId: str = Field(min_length=1, max_length=128, pattern=_ASK_ID_PATTERN)
    state: Literal["pending", "withdrawn"]
    offeredAt: UTCDateTime
    deliverySummary: str | None = Field(default=None, max_length=500)
    deliveryRef: str | None = Field(default=None, max_length=255)


class _Task(_CalendarObject):
    object_type: Literal["Task"] = Field(alias="@type")
    sequence: int = Field(default=0, ge=0, le=9_007_199_254_740_991)
    title: Line | None = None
    description: str | None = Field(default=None, max_length=20_000)
    created: UTCDateTime | None = None
    progress: Progress = "needs-action"
    progressUpdated: UTCDateTime | None = None
    percentComplete: int | None = Field(default=None, ge=0, le=100)
    priority: int | None = Field(default=None, ge=0, le=9)
    start: LocalDateTime | None = None
    due: LocalDateTime | None = None
    timeZone: str | None = None
    participants: dict[str, _Participant] = Field(default_factory=dict)
    relatedTo: dict[str, _Relation] = Field(default_factory=dict)
    links: dict[str, _Link] = Field(default_factory=dict)
    keywords: dict[str, TrueValue] = Field(default_factory=dict)
    key: Short | None = Field(default=None, alias="omnigent.ai:key")
    source_state: Short | None = Field(default=None, alias="omnigent.ai:sourceState")
    resolution: Short | None = Field(default=None, alias="omnigent.ai:resolution")
    waiting: _Waiting | None = Field(default=None, alias="omnigent.ai:waiting")
    group: _GroupLabel | None = Field(default=None, alias="omnigent.ai:group")
    next_step: Line | None = Field(default=None, alias="omnigent.ai:next")
    actions: list[_TaskAction] = Field(
        default_factory=list, max_length=8, alias="omnigent.ai:actions"
    )
    worked_by: list[_WorkSpan] = Field(default_factory=list, alias="omnigent.ai:workedBy")
    worked_by_compacted: int | None = Field(
        default=None, ge=0, le=9_007_199_254_740_991, alias="omnigent.ai:workedByCompacted"
    )
    checklist: list[_ChecklistItem] = Field(default_factory=list, alias="omnigent.ai:checklist")
    owner: str | None = Field(default=None, max_length=136, alias="omnigent.ai:owner")
    source_fields: dict[str, _SourceField] = Field(
        default_factory=dict, alias="omnigent.ai:sourceFields"
    )
    history: list[_History] = Field(default_factory=list, alias="omnigent.ai:history")
    ask: _AskMetadata | None = Field(default=None, alias="omnigent.ai:ask")
    acceptance: _AcceptanceOffer | None = Field(default=None, alias="omnigent.ai:acceptance")
    shelved_at: UTCDateTime | None = Field(default=None, alias="omnigent.ai:shelvedAt")

    @field_validator("timeZone")
    @classmethod
    def known_zone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ValueError, ZoneInfoNotFoundError) as exc:
                raise ValueError("Expected an IANA time zone") from exc
        return value


class _Group(_CalendarObject):
    object_type: Literal["Group"] = Field(alias="@type")
    sequence: int = Field(default=0, ge=0, le=9_007_199_254_740_991)
    entries: list[dict[str, Any]]
    title: str | None = Field(default=None, max_length=128)
    source: URI | None = None
    complete: Literal["open", "all"] | None = Field(default=None, alias="omnigent.ai:complete")
    shadow: bool | None = Field(default=None, alias="omnigent.ai:shadow")
    project: str | None = Field(default=None, max_length=128, alias="omnigent.ai:project")


@dataclass(frozen=True)
class Report:
    tasks: list[dict[str, Any]]
    group: dict[str, Any] | None = None


@dataclass
class WriteOutcome:
    applied: int = 0
    unchanged: int = 0
    held: list[dict[str, str]] = field(default_factory=list)
    returned: int = 0
    gone: int = 0
    complete: str | None = None
    history_added: int = 0


def task_progress(task: dict[str, Any]) -> str:
    if "progress" in task:
        return task["progress"]
    states = [p.get("progress", "needs-action") for p in task.get("participants", {}).values()]
    if states and all(p == "completed" for p in states):
        return "completed"
    for state in ("failed", "in-process"):
        if state in states:
            return state
    return "needs-action"


def _validate(model: type[BaseModel], value: dict[str, Any], prefix: str) -> None:
    try:
        model.model_validate(value)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        path = prefix
        for part in error["loc"]:
            path += f"[{part}]" if isinstance(part, int) else ("." if path else "") + str(part)
        kind = error["type"]
        code = "bad_value"
        if kind == "missing":
            code = "missing_property"
        elif kind in {"string_too_long", "too_long"}:
            code = "too_long"
        elif kind.endswith("_type"):
            code = "bad_type"
        raise ReportError(code, path, "Invalid property", params={"path": path}) from None


def validate_planned_times_in_utc_range(value: Mapping[str, Any], prefix: str = "") -> None:
    """Validate that start/due in timeZone convert to finite UTC timestamps."""
    tz_name = value.get("timeZone")
    tz: Any = ZoneInfo(tz_name) if isinstance(tz_name, str) and tz_name else UTC
    for field_name in ("start", "due"):
        raw = value.get(field_name)
        if not isinstance(raw, str) or not raw:
            continue
        path = f"{prefix}.{field_name}" if prefix else field_name
        try:
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tz)
            ts = parsed.astimezone(UTC).timestamp()
        except (ValueError, OverflowError):
            raise ReportError("bad_value", path, "Planned time overflows UTC range") from None
        if not math.isfinite(ts):
            raise ReportError("bad_value", path, "Planned time overflows UTC range")


def _validate_task_display_widths(
    task: Mapping[str, Any],
    *,
    prefix: str = "",
    check_key: bool = True,
    check_group_name: bool = True,
    strict_group_name: bool = True,
    require_nonblank: bool = False,
    trim: bool = True,
) -> None:
    if check_key:
        raw_key = task.get("omnigent.ai:key")
        if isinstance(raw_key, str):
            key_path = f"{prefix}.omnigent.ai:key" if prefix else "omnigent.ai:key"
            validate_display_width(
                raw_key,
                path=key_path,
                field_label="Key",
                require_nonblank=require_nonblank,
                enforce_width=True,
                trim=trim,
            )
    if check_group_name:
        raw_group = task.get("omnigent.ai:group")
        if isinstance(raw_group, Mapping):
            raw_name = raw_group.get("name")
            if isinstance(raw_name, str):
                name_path = (
                    f"{prefix}.omnigent.ai:group.name" if prefix else "omnigent.ai:group.name"
                )
                validate_display_width(
                    raw_name,
                    path=name_path,
                    field_label="Series name",
                    require_nonblank=require_nonblank,
                    enforce_width=strict_group_name,
                    trim=trim,
                )


def _reject_read_only_props(
    task: Mapping[str, Any], names: tuple[str, ...], prefix: str = ""
) -> None:
    """Reject client writes to server-derived read-only ``omnigent.ai:*`` fields."""
    for read_only in names:
        key = "omnigent.ai:" + read_only
        if key in task:
            raise ReportError(
                "bad_value", f"{prefix}." + key if prefix else key, "Read-only property"
            )


def validate_native_task(
    value: dict[str, Any],
    *,
    check_planned_range: bool = True,
    check_display_width: bool = True,
    check_key_width: bool | None = None,
    check_group_name_width: bool | None = None,
) -> None:
    _reject_read_only_props(value, _DIGEST_READ_ONLY_PROPS)
    key_check = check_display_width if check_key_width is None else check_key_width
    group_check = check_display_width if check_group_name_width is None else check_group_name_width
    if key_check or group_check:
        _validate_task_display_widths(
            value,
            check_key=key_check,
            check_group_name=group_check,
            strict_group_name=True,
            require_nonblank=True,
            trim=True,
        )
    _validate(_Task, value, "")
    owner = value.get("omnigent.ai:owner")
    if owner is not None and (
        owner != "user" and not (owner.startswith("session:") and len(owner) > 8)
    ):
        raise ReportError("bad_value", "owner", "Expected user or a session reference")
    project = value.get("omnigent.ai:project")
    if project is not None and (not isinstance(project, str) or not 1 <= len(project) <= 64):
        raise ReportError("bad_value", "project", "Expected a non-empty project id")
    if check_planned_range:
        validate_planned_times_in_utc_range(value)


def reject_reserved_source(source_id: str) -> None:
    if source_id == NATIVE_SOURCE:
        raise ReportError("reserved_source", "source_id", "Reserved source", status=409)


def parse_report(body: bytes, content_type: str, limits: TaskBoardLimits) -> Report:
    if content_type.split(";", 1)[0].strip().lower() not in {
        "application/json",
        "application/jscalendar+json",
    }:
        raise ReportError("bad_type", "", "Expected a JSON media type", status=415)
    if len(body) > limits.max_body_bytes:
        raise ReportError("body_too_large", "", "Report exceeds the body limit", status=413)
    try:
        value = json.loads(body, parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ReportError("bad_value", "", "Expected valid JSON") from None
    if not isinstance(value, dict):
        raise ReportError("bad_type", "", "Expected a Group or Task")
    group = value if value.get("@type") == "Group" else None
    if group is not None:
        _validate(_Group, group, "")
        entries = group["entries"]
    else:
        entries = [value]
    if len(entries) > limits.max_entries:
        raise ReportError("too_many_entries", "entries", "Too many report entries", status=413)
    tasks, seen = [], set()
    for i, task in enumerate(entries):
        prefix = f"entries[{i}]" if group is not None else ""
        if group is not None and "@type" in task and task["@type"] != "Task":
            continue
        if isinstance(task, Mapping):
            _validate_task_display_widths(
                task,
                prefix=prefix,
                strict_group_name=STRICT_REPORT_GROUP_NAME_WIDTH,
                require_nonblank=False,
                trim=False,
            )
        _validate(_Task, task, prefix)
        validate_planned_times_in_utc_range(task, prefix)
        _reject_read_only_props(
            task,
            (
                "source",
                "gone",
                "closedSeen",
                "unresolved",
                "relatedTargets",
                "relatedSessions",
                "relationStates",
                "project",
                "sessionWork",
                "workedByDigest",
                *_DIGEST_READ_ONLY_PROPS,
            ),
            prefix,
        )
        for span_index, span in enumerate(task.get("omnigent.ai:workedBy", [])):
            if "\x00" in span["session"]:
                span_path = (
                    f"{prefix}.omnigent.ai:workedBy[{span_index}].session"
                    if prefix
                    else f"omnigent.ai:workedBy[{span_index}].session"
                )
                raise ReportError(
                    "bad_value", span_path, "Session identifier cannot contain NUL bytes"
                )
        if task["uid"] in seen:
            raise ReportError("duplicate_uid", prefix + ".uid", "Duplicate task uid")
        seen.add(task["uid"])
        for key, maximum, code in (
            ("omnigent.ai:history", limits.max_history_per_task, "too_many_history"),
            ("omnigent.ai:sourceFields", limits.max_source_fields, "too_many_source_fields"),
        ):
            if len(task.get(key, [])) > maximum:
                raise ReportError(
                    code, (prefix + "." if prefix else "") + key, "Too many entries", status=413
                )
        tasks.append(task)
    from omnigent.server.task_board.display import validate_displays

    validate_displays(tasks, group)
    return Report(tasks, group)


def _reject_constant(_value: str) -> Any:
    raise ValueError("JSON numbers must be finite")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON numbers must be finite")
    return number
