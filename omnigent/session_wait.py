"""Durable wait specs, display metadata, and state labels for session waits.

A wait is a small, backend-agnostic record stored in conversation labels: a
process exiting, a file appearing or matching, a lightweight status command
reporting completion, or a human deadline. Specs never carry secrets and only
the probe layer executes anything; this module only validates and encodes.

Labels are bounded by ``LABEL_VALUE_MAX_LEN`` characters, so larger payloads
are chunked by :func:`omnigent.server.json_labels.encode_json_labels` and the
display metadata/state records shrink their free text to fit.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from omnigent.child_checkin import CHECKIN_LABEL_PREFIX
from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.db.utils import strip_nul_bytes
from omnigent.server.json_labels import decode_json_labels, encode_json_labels

WAIT_LABEL_PREFIX: str = f"{CHECKIN_LABEL_PREFIX}wait."
WAIT_SPEC_KEY: str = f"{CHECKIN_LABEL_PREFIX}wait.spec"
# The optional display join stays private and out of the executable spec, so
# existing probe workers can still read and clear the same wait.
WAIT_TEST_KEY: str = f"{WAIT_SPEC_KEY}.test"
WAIT_META_KEY: str = f"{CHECKIN_LABEL_PREFIX}wait.meta"
WAIT_STATE_KEY: str = f"{CHECKIN_LABEL_PREFIX}wait.state"

WAIT_PROBE_INTERVAL_S: int = 120
WAIT_ENDED_GRACE_S: int = 180
WAIT_FAILED_GRACE_S: int = 60
WAIT_OVERDUE_GRACE_S: int = 0
WAIT_PULL_FORWARD_GAP_S: int = 900
WAIT_PARENT_PROBE_BUDGET_S: float = 20.0
WAIT_TICK_PROBE_BUDGET_S: float = 40.0
WAIT_PROBE_MAX_BATCH: int = 16
WAIT_PROBE_MAX_COMMAND_BATCH: int = 8
WAIT_COMMAND_MAX_CONCURRENCY: int = 2
WAIT_COMMAND_SLOW_MS: int = 2000
WAIT_COMMAND_MAX_BACKOFF_S: int = 600
WAIT_SPEC_MAX_CHUNKS: int = 10
WAIT_COMMAND_TIMEOUT_S: float = 8.0
WAIT_COMMAND_MAX_OUTPUT_BYTES: int = 16 * 1024
WAIT_FILE_MAX_BYTES: int = 64 * 1024
WAIT_PROBE_ERROR_THRESHOLD: int = 3

WaitKind = Literal["process", "file", "command", "manual"]
WaitStatus = Literal["waiting", "ended", "failed", "overdue", "probe_error", "unsupported"]

TERMINAL_WAIT_STATUSES: frozenset[str] = frozenset({"ended", "failed", "overdue"})

SHELL_WRAPPERS: frozenset[str] = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "fish",
        "ksh",
        "dash",
        "ash",
        "csh",
        "tcsh",
        "cmd",
        "powershell",
        "pwsh",
    }
)

HEAVY_COMMAND_DENYLIST: frozenset[str] = frozenset(
    {
        "pytest",
        "py.test",
        "vitest",
        "jest",
        "mocha",
        "playwright",
        "cypress",
        "cargo",
        "rustc",
        "npm",
        "pnpm",
        "yarn",
        "bun",
        "tsc",
        "webpack",
        "vite",
        "esbuild",
        "rollup",
        "xcodebuild",
        "swift",
        "swiftc",
        "make",
        "cmake",
        "ninja",
        "msbuild",
        "gradle",
        "mvn",
        "gcc",
        "clang",
        "g++",
        "clang++",
        "go",
        "uv",
        "pip",
        "pip3",
        "conda",
        "poetry",
        "find",
        "fd",
        "rg",
        "ripgrep",
        "grep",
        "ag",
        "tar",
        "zip",
        "unzip",
        "gzip",
        "bzip2",
        "xz",
        "zstd",
        "rsync",
        "omnigent",
        "python",
        "python3",
        "node",
        "deno",
        "ruby",
        "perl",
        "php",
    }
)

HEAVY_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "docker": frozenset({"build", "run", "exec", "compose"}),
    "git": frozenset({"clone", "gc", "repack"}),
}

_WAIT_KINDS: frozenset[str] = frozenset({"process", "file", "command", "manual"})
_WAIT_STATUSES: frozenset[str] = frozenset(
    {"waiting", "ended", "failed", "overdue", "probe_error", "unsupported"}
)

_COMMAND_PROBE_HINT = (
    "command probes must be lightweight status checks "
    "(for example: ps, test -f, stat, docker ps, docker inspect); "
    "use the process or file wait kind for long-running work"
)

_ARGV_MAX_ARGS = 32
_ARGV_MAX_BYTES = 1024
_BASENAME_SPLIT = re.compile(r"[\\/]+")
_WRAPPER_SUFFIXES: tuple[str, ...] = (".exe", ".cmd", ".bat", ".ps1", ".com")
_PYTHON_BASENAME = re.compile(r"^python\d*(?:\.\d+)*$")
_PIP_BASENAME = re.compile(r"^pip\d*(?:\.\d+)*$")

_TIMEOUT_VALUE_FLAGS: frozenset[str] = frozenset({"-k", "--kill-after", "-s", "--signal"})
_TIMEOUT_PLAIN_FLAGS: frozenset[str] = frozenset(
    {"--preserve-status", "--foreground", "-v", "--verbose"}
)
_TIMEOUT_PREFIX_FLAGS: tuple[str, ...] = ("--kill-after=", "--signal=")
_TIMEOUT_SHORT_PREFIX_FLAGS: tuple[str, ...] = ("-k", "-s")
_GIT_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
)
_GIT_PREFIX_FLAGS: tuple[str, ...] = (
    "--git-dir=",
    "--work-tree=",
    "--namespace=",
    "--exec-path=",
)
_DOCKER_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-H",
        "--host",
        "-c",
        "--context",
        "--config",
        "-l",
        "--log-level",
        "--tlscacert",
        "--tlscert",
        "--tlskey",
    }
)
_DOCKER_PREFIX_FLAGS: tuple[str, ...] = tuple(flag + "=" for flag in _DOCKER_VALUE_FLAGS)
_DOCKER_SHORT_ATTACHED_FLAGS: tuple[str, ...] = ("-H", "-c", "-l")
_WRAPPER_OPTION_ERROR = (
    "command wait rejects {wrapper} options; invoke the target binary directly "
    "(use a process or file wait instead)"
)

_META_MIN_SUMMARY_LEN = 20

# Every detail token a probe layer may put on the wire. Anything else is host
# text (a path, an exception message) and is redacted before it is stored.
_WAIT_PROBE_DETAIL_TOKENS: frozenset[str] = frozenset(
    {
        "process_alive",
        "process_exited",
        "exit_file_failed",
        "process_access_denied",
        "process_probe_error",
        "file_present",
        "file_absent",
        "file_missing",
        "file_fail_match",
        "file_exists",
        "file_match",
        "file_no_match",
        "relative_path_without_cwd",
        "secret_path_blocked",
        "not_regular_file",
        "command_fail_output",
        "command_done_output",
        "command_waiting_output",
        "command_waiting_code",
        "command_exit_zero",
        "command_exit_nonzero",
        "command_not_allowed",
        "command_start_error",
        "command_timeout",
        "manual_wait",
        "unsupported_wait_kind",
        "command_batch_limit_exceeded",
        "batch_limit_exceeded",
        "frame_deadline_exceeded",
        "empty_wait_id",
        "invalid_probe_outcome",
        "invalid_wait_spec",
        "missing_probe_result",
        "host_on_another_replica",
        "host on another replica",
        "host_not_found",
        "host_owner_mismatch",
        "host_offline",
        "host_missing_capability",
        "host_probe_failed",
        "host_probe_incomplete",
        "host_probe_timeout",
        "host_send_failed",
        "unproven_runner_host",
        "wait_probe_unsupported",
        "deadline_expired",
        "probe_dispatch_error",
        "probe_error",
        "probe_detail_redacted",
    }
)
_WAIT_PROBE_DETAIL_PATTERN = re.compile(
    r"^(open_error|read_error):(None|[1-9][0-9]{0,2})$", re.ASCII
)
_MAX_CANONICAL_ERRNO = 150
_WAIT_PROBE_DETAIL_REDACTED = "probe_detail_redacted"


def sanitize_wait_probe_detail(status: str, raw: object) -> str:
    """Map arbitrary host-reported detail text onto a known, inert token.

    A host is a different trust domain: its ``detail`` and ``error`` strings may
    echo a path, an exception message, or command output. Only the fixed tokens
    this deployment writes are allowed through; everything else becomes
    :data:`_WAIT_PROBE_DETAIL_REDACTED` so stored state never carries host text.

    :param status: The probe status the detail belongs to; only known
        statuses carry details.
    :param raw: The untrusted wire value, usually a string.
    :returns: A known detail token, a bounded ``open_error:N`` /
        ``read_error:N`` token, or ``"probe_detail_redacted"``.
    """
    if status not in _WAIT_STATUSES:
        return _WAIT_PROBE_DETAIL_REDACTED
    if not isinstance(raw, str):
        return _WAIT_PROBE_DETAIL_REDACTED
    if raw in _WAIT_PROBE_DETAIL_TOKENS:
        return raw
    match = _WAIT_PROBE_DETAIL_PATTERN.match(raw)
    if match is not None:
        kind, code = match.group(1), match.group(2)
        if code == "None":
            return f"{kind}:None"
        if 1 <= int(code) <= _MAX_CANONICAL_ERRNO:
            return f"{kind}:{int(code)}"
    return _WAIT_PROBE_DETAIL_REDACTED


def _basename(raw: str) -> str:
    """Return a normalized executable basename (no separators or suffixes)."""
    name = _BASENAME_SPLIT.split(raw.strip())[-1].lower()
    for suffix in _WRAPPER_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def _strip_timeout_wrapper(args: Sequence[str]) -> tuple[list[str], str | None]:
    """Drop ``timeout`` flags and its duration positional argument."""
    index = 0
    while index < len(args):
        token = args[index]
        if token in _TIMEOUT_VALUE_FLAGS:
            if index + 1 >= len(args):
                return [], _WRAPPER_OPTION_ERROR.format(wrapper="timeout")
            index += 2
        elif (
            token.startswith(_TIMEOUT_PREFIX_FLAGS)
            or (token.startswith(_TIMEOUT_SHORT_PREFIX_FLAGS) and len(token) > 2)
            or token in _TIMEOUT_PLAIN_FLAGS
        ):
            index += 1
        elif token.startswith("-"):
            return [], _WRAPPER_OPTION_ERROR.format(wrapper="timeout")
        else:
            index += 1
            break
    return list(args[index:]), None


def _strip_wrappers(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """Peel ``timeout`` wrappers so the real command is inspected; reject ``env``."""
    args = list(argv)
    while args:
        name = _basename(args[0])
        if name == "env":
            return [], (
                "wrapper 'env' is not allowed; invoke the target binary directly "
                "(use a process or file wait instead)"
            )
        if name == "timeout":
            args, error = _strip_timeout_wrapper(args[1:])
        else:
            return args, None
        if error is not None:
            return [], error
    return args, None


def _git_subcommand(args: Sequence[str]) -> str | None:
    """Return the first non-flag ``git`` argument, skipping path overrides."""
    index = 0
    while index < len(args):
        token = args[index]
        if token in _GIT_VALUE_FLAGS and index + 1 < len(args):
            index += 2
        elif (
            token.startswith(_GIT_PREFIX_FLAGS)
            or (token.startswith(("-C", "-c")) and len(token) > 2)
            or token.startswith("-")
        ):
            index += 1
        else:
            return token
    return None


def _docker_subcommand(args: Sequence[str]) -> tuple[str | None, str | None]:
    """Return the first non-flag ``docker`` argument and a wrapper-error reason."""
    index = 0
    while index < len(args):
        token = args[index]
        if token in _DOCKER_VALUE_FLAGS:
            if index + 1 >= len(args):
                return None, _WRAPPER_OPTION_ERROR.format(wrapper="docker")
            index += 2
        elif (
            token.startswith(_DOCKER_PREFIX_FLAGS)
            or (token.startswith(_DOCKER_SHORT_ATTACHED_FLAGS) and len(token) > 2)
            or (token.startswith("-") and token != "-")
        ):
            index += 1
        else:
            return token, None
    return None, None


def validate_command_probe_argv(argv: Sequence[str]) -> str | None:
    """Return an error for an unacceptable command probe, else ``None``.

    Command waits re-run a bounded status check, so shells, interpreters,
    package managers, build tools, and bulk scanners are refused: they are slow,
    unbounded, and usually duplicate a process or file wait. ``env`` is rejected
    outright so it cannot alter control flow or the filtered probe environment,
    while ``timeout`` (bounded to safe duration flags) is peeled before the check.
    """
    if not isinstance(argv, (list, tuple)):
        return "command probe argv must be a list of strings"
    if not argv:
        return "command probe argv must not be empty"
    if len(argv) > _ARGV_MAX_ARGS:
        return f"command probe argv must have at most {_ARGV_MAX_ARGS} arguments"
    for item in argv:
        if not isinstance(item, str):
            return "command probe argv entries must be strings"
        if "\0" in item:
            return "command probe argv must not contain NUL bytes"
    if not argv[0].strip():
        return "command probe argv[0] must name an executable"
    total_bytes = sum(len(item.encode("utf-8")) for item in argv) + max(0, len(argv) - 1)
    if total_bytes > _ARGV_MAX_BYTES:
        return f"command probe argv must be at most {_ARGV_MAX_BYTES} bytes"
    args, wrapper_error = _strip_wrappers(argv)
    if wrapper_error is not None:
        return wrapper_error
    if not args:
        return f"command probe argv must name a command after wrappers; {_COMMAND_PROBE_HINT}"
    name = _basename(args[0])
    if not name:
        return "command probe argv[0] must name an executable"
    rest = args[1:]
    if name in SHELL_WRAPPERS:
        return f"shell wrapper {name!r} is not allowed; {_COMMAND_PROBE_HINT}"
    if name in HEAVY_COMMAND_DENYLIST or _PYTHON_BASENAME.match(name) or _PIP_BASENAME.match(name):
        return f"{name!r} is not a lightweight status command; {_COMMAND_PROBE_HINT}"
    if name in HEAVY_SUBCOMMANDS:
        if name == "git":
            subcommand = _git_subcommand(rest)
        else:
            subcommand, wrapper_error = _docker_subcommand(rest)
            if wrapper_error is not None:
                return wrapper_error
        if subcommand is not None and subcommand.lower() in HEAVY_SUBCOMMANDS[name]:
            return f"{name} {subcommand} is not a lightweight status check; {_COMMAND_PROBE_HINT}"
    return None


def effective_probe_interval_s(kind: WaitKind, backoff_exp: int) -> int:
    """Return the probe delay for ``kind``; command waits back off exponentially."""
    if kind != "command":
        return WAIT_PROBE_INTERVAL_S
    exponent = min(max(0, backoff_exp), 4)
    delay = WAIT_PROBE_INTERVAL_S * (2**exponent)
    return min(delay, WAIT_COMMAND_MAX_BACKOFF_S)


def _clean_required_text(value: object, limit: int, field_name: str) -> object:
    """Strip NUL bytes from a required string and reject blanks/overflow."""
    if not isinstance(value, str):
        return value
    text = strip_nul_bytes(value)
    if not text.strip():
        raise ValueError(f"{field_name} must not be blank")
    if len(text) > limit:
        raise ValueError(f"{field_name} must be at most {limit} characters")
    return text


def _clean_optional_text(value: object, limit: int, field_name: str) -> object:
    """Strip NUL bytes from an optional string and reject blanks/overflow."""
    if value is None or not isinstance(value, str):
        return value
    return _clean_required_text(value, limit, field_name)


def _clean_optional_pattern(value: object, field_name: str) -> object:
    """Strip NUL bytes from an optional match pattern and bound its length."""
    if value is None or not isinstance(value, str):
        return value
    text = strip_nul_bytes(value)
    if not text.strip():
        raise ValueError(f"{field_name} must not be blank")
    if len(text) > 128:
        raise ValueError(f"{field_name} must be at most 128 characters")
    return text


def _clean_optional_path(value: object, field_name: str) -> object:
    """Reject blank paths and embedded NUL bytes."""
    if value is None or not isinstance(value, str):
        return value
    if "\0" in value:
        raise ValueError(f"{field_name} must not contain NUL bytes")
    if not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return value


class _BaseWaitSpec(BaseModel):
    """Fields shared by every wait kind; unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    host_id: str | None = None
    cwd: str | None = None
    cancel_gen: int = Field(default=0, ge=0)
    archive_rev: int = Field(default=0, ge=0)
    declared_pos: int | None = Field(default=None, ge=0)
    declared_running_since: str | None = Field(default=None, max_length=64)
    summary: str = Field(min_length=1, max_length=160)
    result_hint: str | None = Field(default=None, max_length=240)
    created_at: int = Field(default=0, ge=0)

    @field_validator("summary", mode="before")
    @classmethod
    def _strip_summary(cls, value: object) -> object:
        return _clean_required_text(value, 160, "summary")

    @field_validator("result_hint", mode="before")
    @classmethod
    def _strip_result_hint(cls, value: object) -> object:
        return _clean_optional_text(value, 240, "result_hint")

    @field_validator("declared_running_since", mode="before")
    @classmethod
    def _strip_declared_running_since(cls, value: object) -> object:
        return _clean_optional_text(value, 64, "declared_running_since")


class ProcessWaitSpec(_BaseWaitSpec):
    """Wait for one OS process, identified by pid plus start time, to exit."""

    kind: Literal["process"] = "process"
    pid: int = Field(ge=1)
    create_time: float
    exit_file: str | None = None
    fail_match: str | None = Field(default=None, max_length=128)
    deadline_at: int | None = Field(default=None, ge=0)

    @field_validator("create_time", mode="before")
    @classmethod
    def _check_create_time(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("create_time must be a positive finite number")
        if not math.isfinite(float(value)) or float(value) <= 0:
            raise ValueError("create_time must be a positive finite number")
        return value

    @field_validator("exit_file", mode="before")
    @classmethod
    def _check_exit_file(cls, value: object) -> object:
        return _clean_optional_path(value, "exit_file")

    @field_validator("fail_match", mode="before")
    @classmethod
    def _check_fail_match(cls, value: object) -> object:
        return _clean_optional_pattern(value, "fail_match")


class FileWaitSpec(_BaseWaitSpec):
    """Wait for a path to exist, disappear, or contain a match string."""

    kind: Literal["file"] = "file"
    path: str
    condition: Literal["exists", "absent", "contains"] = "exists"
    match: str | None = Field(default=None, max_length=128)
    fail_match: str | None = Field(default=None, max_length=128)
    deadline_at: int | None = Field(default=None, ge=0)

    @field_validator("path", mode="before")
    @classmethod
    def _check_path(cls, value: object) -> object:
        return _clean_optional_path(value, "path")

    @field_validator("match", mode="before")
    @classmethod
    def _check_match(cls, value: object) -> object:
        return _clean_optional_pattern(value, "match")

    @field_validator("fail_match", mode="before")
    @classmethod
    def _check_fail_match(cls, value: object) -> object:
        return _clean_optional_pattern(value, "fail_match")

    @model_validator(mode="after")
    def _check_condition_match(self) -> FileWaitSpec:
        if self.condition == "contains":
            if self.match is None:
                raise ValueError("match is required when condition is 'contains'")
        elif self.match is not None:
            raise ValueError("match is only allowed when condition is 'contains'")
        return self


class CommandWaitSpec(_BaseWaitSpec):
    """Wait for a lightweight status command to report completion."""

    kind: Literal["command"] = "command"
    argv: list[str]
    mode: Literal["exit_zero_done", "exit_nonzero_done"] = "exit_zero_done"
    waiting_codes: list[int] | None = Field(default=None, max_length=16)
    done_output: str | None = Field(default=None, max_length=128)
    waiting_output: str | None = Field(default=None, max_length=128)
    fail_output: str | None = Field(default=None, max_length=128)
    deadline_at: int | None = Field(default=None, ge=0)

    @field_validator("argv", mode="before")
    @classmethod
    def _check_argv(cls, value: object) -> object:
        if not isinstance(value, (list, tuple)):
            raise ValueError("argv must be a list of strings")
        error = validate_command_probe_argv(list(value))
        if error is not None:
            raise ValueError(error)
        return list(value)

    @field_validator("waiting_codes", mode="before")
    @classmethod
    def _check_waiting_codes(cls, value: object) -> object:
        if value is None or not isinstance(value, (list, tuple)):
            return value
        if any(isinstance(item, bool) or not isinstance(item, int) for item in value):
            raise ValueError("waiting_codes must contain integers")
        return list(value)

    @field_validator("done_output", "waiting_output", "fail_output", mode="before")
    @classmethod
    def _check_output_pattern(cls, value: object, info: ValidationInfo) -> object:
        return _clean_optional_pattern(value, str(info.field_name))


class ManualWaitSpec(_BaseWaitSpec):
    """Wait for a caller-chosen deadline; always needs an explicit deadline."""

    kind: Literal["manual"] = "manual"
    deadline_at: int = Field(ge=0)


WaitSpec = Annotated[
    ProcessWaitSpec | FileWaitSpec | CommandWaitSpec | ManualWaitSpec,
    Field(discriminator="kind"),
]

_WAIT_SPEC_ADAPTER: TypeAdapter[WaitSpec] = TypeAdapter(WaitSpec)


def validate_test_run(value: object) -> tuple[str, str]:
    """Accept exact, bounded reporter keys without normalizing either id."""
    if not isinstance(value, dict) or set(value) != {"environment", "id"}:
        raise ValueError("test_run requires environment and id")
    for key, limit in (("environment", 64), ("id", 128)):
        part = value[key]
        if (
            not isinstance(part, str)
            or not part.strip()
            or not part.isprintable()
            or len(part) > limit
            or "\\" in part
            or '"' in part
        ):
            raise ValueError(f"Invalid test_run {key}")
    return value["environment"], value["id"]


def parse_wait_spec(data: Any) -> WaitSpec:
    """Parse a wait spec dict into its discriminated model (raises on bad input)."""
    return _WAIT_SPEC_ADAPTER.validate_python(data)


def encode_wait_spec_labels(spec: WaitSpec) -> dict[str, str]:
    """Encode a spec into bounded labels, refusing payloads that need too many."""
    encoded = encode_json_labels(WAIT_SPEC_KEY, spec.model_dump(mode="json", exclude_none=True))
    if len(encoded) > 1:
        chunks = len(encoded) - 1
        if chunks > WAIT_SPEC_MAX_CHUNKS:
            raise ValueError(
                f"encoded wait spec needs {chunks} chunks; "
                f"at most {WAIT_SPEC_MAX_CHUNKS} are allowed"
            )
        if any(len(value) > LABEL_VALUE_MAX_LEN for value in encoded.values()):
            raise ValueError("encoded wait spec chunk exceeds its storage limit")
    return encoded


def decode_wait_spec(labels: Mapping[str, str]) -> WaitSpec | None:
    """Decode stored spec labels, returning ``None`` for anything malformed."""
    if WAIT_SPEC_KEY not in labels:
        return None
    try:
        record = json.loads(labels[WAIT_SPEC_KEY])
    except (TypeError, ValueError):
        return None
    if isinstance(record, dict) and "chunks" in record:
        count = record["chunks"]
        if type(count) is not int or not 1 <= count <= WAIT_SPEC_MAX_CHUNKS:
            return None
    payload = decode_json_labels(labels, WAIT_SPEC_KEY)
    if payload is None:
        return None
    try:
        return parse_wait_spec(payload)
    except (TypeError, ValueError, ValidationError):
        return None


@dataclass(frozen=True)
class WaitMeta:
    """Non-executable display record: what a wait is, never how to run it."""

    id: str
    kind: WaitKind
    summary: str
    result_hint: str | None = None
    deadline_at: int | None = None
    created_at: int = 0


def _encode_meta_record(
    meta_id: str,
    kind: WaitKind,
    summary: str,
    result_hint: str | None,
    deadline_at: int | None,
    created_at: int,
) -> str:
    payload: dict[str, Any] = {"id": meta_id, "k": kind, "s": summary}
    if result_hint is not None:
        payload["h"] = result_hint
    if deadline_at is not None:
        payload["dl"] = deadline_at
    payload["c"] = created_at
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def encode_wait_meta(spec_or_meta: WaitSpec | WaitMeta) -> str:
    """Encode a compact, non-executable display record within one label value."""
    if isinstance(spec_or_meta, WaitMeta):
        meta = spec_or_meta
    else:
        meta = WaitMeta(
            id=spec_or_meta.id,
            kind=spec_or_meta.kind,
            summary=spec_or_meta.summary,
            result_hint=spec_or_meta.result_hint,
            deadline_at=spec_or_meta.deadline_at,
            created_at=spec_or_meta.created_at,
        )
    summary = strip_nul_bytes(meta.summary)
    hint = None if meta.result_hint is None else strip_nul_bytes(meta.result_hint)
    raw = _encode_meta_record(meta.id, meta.kind, summary, hint, meta.deadline_at, meta.created_at)
    while len(raw) > LABEL_VALUE_MAX_LEN and len(summary) > _META_MIN_SUMMARY_LEN:
        summary = summary[:-1]
        raw = _encode_meta_record(
            meta.id, meta.kind, summary, hint, meta.deadline_at, meta.created_at
        )
    while len(raw) > LABEL_VALUE_MAX_LEN and hint:
        hint = hint[:-1] or None
        raw = _encode_meta_record(
            meta.id, meta.kind, summary, hint, meta.deadline_at, meta.created_at
        )
    if len(raw) > LABEL_VALUE_MAX_LEN:
        raise ValueError("encoded wait metadata exceeds its storage limit")
    return raw


def decode_wait_meta(labels_or_raw: Mapping[str, str] | str) -> WaitMeta | None:
    """Decode a display record from labels or a raw value; ``None`` if invalid."""
    raw = labels_or_raw if isinstance(labels_or_raw, str) else labels_or_raw.get(WAIT_META_KEY, "")
    if not raw or len(raw) > LABEL_VALUE_MAX_LEN:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    meta_id = value.get("id")
    kind = value.get("k")
    summary = value.get("s")
    if not isinstance(meta_id, str) or not 1 <= len(meta_id) <= 64:
        return None
    if not isinstance(kind, str) or kind not in _WAIT_KINDS:
        return None
    if not isinstance(summary, str) or not 1 <= len(summary) <= 160:
        return None
    hint = value.get("h")
    if hint is not None and (not isinstance(hint, str) or not 1 <= len(hint) <= 240):
        return None
    deadline_at = value.get("dl")
    if deadline_at is not None and (type(deadline_at) is not int or deadline_at < 0):
        return None
    created_at = value.get("c", 0)
    if type(created_at) is not int or created_at < 0:
        return None
    return WaitMeta(
        id=meta_id,
        kind=cast(WaitKind, kind),
        summary=summary,
        result_hint=hint,
        deadline_at=deadline_at,
        created_at=created_at,
    )


@dataclass
class WaitState:
    """Last observed state of a wait, safe to store in a single label value."""

    id: str
    status: WaitStatus = "waiting"
    checked_at: int = 0
    since: int = 0
    detail: str = ""
    error_count: int = 0
    noticed_count: int = 0
    noticed_signal: str | None = None
    settled_pos: int | None = None
    backoff_exp: int = 0


def _encode_state_record(state: WaitState, detail: str) -> str:
    payload: dict[str, Any] = {"id": state.id, "s": state.status, "d": detail}
    if state.checked_at:
        payload["at"] = state.checked_at
    if state.since:
        payload["since"] = state.since
    if state.error_count:
        payload["e"] = state.error_count
    if state.noticed_count:
        payload["n"] = state.noticed_count
    if state.noticed_signal is not None:
        payload["ns"] = state.noticed_signal
    if state.settled_pos is not None:
        payload["sp"] = state.settled_pos
    if state.backoff_exp:
        payload["bk"] = state.backoff_exp
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def encode_wait_state(state: WaitState) -> str:
    """Encode a wait state within one label value, shrinking its detail first."""
    if not 1 <= len(state.id) <= 64 or not state.id.strip():
        raise ValueError("wait state id must be 1 to 64 characters and not blank")
    if state.status not in _WAIT_STATUSES:
        raise ValueError(f"unknown wait status: {state.status!r}")
    detail = strip_nul_bytes(state.detail)
    raw = _encode_state_record(state, detail)
    while len(raw) > LABEL_VALUE_MAX_LEN and detail:
        detail = detail[:-1]
        raw = _encode_state_record(state, detail)
    if len(raw) > LABEL_VALUE_MAX_LEN:
        raise ValueError("encoded wait state exceeds its storage limit")
    return raw


def decode_wait_state(labels_or_raw: Mapping[str, str] | str) -> WaitState | None:
    """Decode a stored wait state from labels or a raw value; ``None`` if invalid."""
    raw = (
        labels_or_raw if isinstance(labels_or_raw, str) else labels_or_raw.get(WAIT_STATE_KEY, "")
    )
    if not raw or len(raw) > LABEL_VALUE_MAX_LEN:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    state_id = value.get("id")
    status = value.get("s")
    detail = value.get("d", "")
    if not isinstance(state_id, str) or not 1 <= len(state_id) <= 64:
        return None
    if not isinstance(status, str) or status not in _WAIT_STATUSES:
        return None
    if not isinstance(detail, str):
        return None
    counters: dict[str, int] = {}
    for key in ("at", "since", "e", "n"):
        item = value.get(key, 0)
        if type(item) is not int or item < 0:
            return None
        counters[key] = item
    noticed_signal = value.get("ns")
    if noticed_signal is not None and not isinstance(noticed_signal, str):
        return None
    settled_pos = value.get("sp")
    if settled_pos is not None and (type(settled_pos) is not int or settled_pos < 0):
        return None
    backoff_exp = value.get("bk", 0)
    if type(backoff_exp) is not int or not 0 <= backoff_exp <= 4:
        return None
    return WaitState(
        id=state_id,
        status=cast(WaitStatus, status),
        checked_at=counters["at"],
        since=counters["since"],
        detail=strip_nul_bytes(detail),
        error_count=counters["e"],
        noticed_count=counters["n"],
        noticed_signal=noticed_signal,
        settled_pos=settled_pos,
        backoff_exp=backoff_exp,
    )
