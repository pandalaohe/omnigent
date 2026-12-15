"""Wait spec, display metadata, and state label codec tests."""

import json

import pytest
from pydantic import ValidationError

from omnigent.child_checkin import CHECKIN_LABEL_PREFIX
from omnigent.session_wait import (
    TERMINAL_WAIT_STATUSES,
    WAIT_LABEL_PREFIX,
    WAIT_META_KEY,
    WAIT_SPEC_KEY,
    WAIT_SPEC_MAX_CHUNKS,
    WAIT_STATE_KEY,
    CommandWaitSpec,
    FileWaitSpec,
    ManualWaitSpec,
    ProcessWaitSpec,
    WaitMeta,
    WaitState,
    decode_wait_meta,
    decode_wait_spec,
    decode_wait_state,
    effective_probe_interval_s,
    encode_wait_meta,
    encode_wait_spec_labels,
    encode_wait_state,
    parse_wait_spec,
    sanitize_wait_probe_detail,
    validate_command_probe_argv,
)


def _base(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "id": "wait-1",
        "session_id": "session-1",
        "summary": "waiting for the build",
    }
    data.update(overrides)
    return data


def test_wait_label_prefix_extends_checkin_prefix() -> None:
    assert f"{CHECKIN_LABEL_PREFIX}wait." == WAIT_LABEL_PREFIX
    assert f"{CHECKIN_LABEL_PREFIX}wait.spec" == WAIT_SPEC_KEY
    assert f"{CHECKIN_LABEL_PREFIX}wait.meta" == WAIT_META_KEY
    assert f"{CHECKIN_LABEL_PREFIX}wait.state" == WAIT_STATE_KEY


def test_terminal_statuses_exclude_waiting() -> None:
    assert frozenset({"ended", "failed", "overdue"}) == TERMINAL_WAIT_STATUSES
    assert "waiting" not in TERMINAL_WAIT_STATUSES


def test_process_spec_round_trip() -> None:
    spec = ProcessWaitSpec(
        **_base(
            host_id="host-1",
            cwd="/opt/work/project",
            pid=4321,
            create_time=1700000000.5,
            exit_file="/opt/work/project/build.exit",
            fail_match="failed",
            deadline_at=1700003600,
            created_at=1700000000,
        )
    )
    decoded = decode_wait_spec(encode_wait_spec_labels(spec))
    assert decoded == spec
    assert isinstance(decoded, ProcessWaitSpec)


def test_file_spec_round_trip() -> None:
    spec = FileWaitSpec(
        **_base(
            path="/opt/work/project/report.md",
            condition="contains",
            match="status: done",
            fail_match="status: error",
        )
    )
    decoded = decode_wait_spec(encode_wait_spec_labels(spec))
    assert decoded == spec
    assert isinstance(decoded, FileWaitSpec)


def test_command_spec_round_trip() -> None:
    spec = CommandWaitSpec(
        **_base(
            argv=["docker", "inspect", "--format", "{{.State.Status}}", "worker"],
            mode="exit_nonzero_done",
            waiting_codes=[0, 3],
            done_output="done",
            waiting_output="running",
            fail_output="failed",
        )
    )
    decoded = decode_wait_spec(encode_wait_spec_labels(spec))
    assert decoded == spec
    assert isinstance(decoded, CommandWaitSpec)


def test_manual_spec_round_trip() -> None:
    spec = ManualWaitSpec(**_base(deadline_at=1700003600))
    decoded = decode_wait_spec(encode_wait_spec_labels(spec))
    assert decoded == spec
    assert isinstance(decoded, ManualWaitSpec)


def test_specs_forbid_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        FileWaitSpec(**_base(path="/opt/work/project/a.txt", unexpected=True))
    with pytest.raises(ValidationError):
        ManualWaitSpec(**_base(deadline_at=1, model_extra_note="x"))


@pytest.mark.parametrize("kind", ["url", "socket", "webhook", ""])
def test_specs_reject_unknown_kinds(kind: str) -> None:
    with pytest.raises(ValidationError):
        parse_wait_spec(_base(kind=kind))


@pytest.mark.parametrize(
    "create_time", [0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True]
)
def test_process_spec_rejects_bad_create_time(create_time: object) -> None:
    with pytest.raises(ValidationError):
        ProcessWaitSpec(**_base(pid=4321, create_time=create_time))


def test_process_spec_accepts_positive_create_time() -> None:
    spec = ProcessWaitSpec(**_base(pid=1, create_time=1.25))
    assert spec.create_time == 1.25


def test_manual_spec_requires_deadline() -> None:
    with pytest.raises(ValidationError):
        ManualWaitSpec(**_base())
    with pytest.raises(ValidationError):
        parse_wait_spec(_base(kind="manual"))


def test_contains_condition_requires_match() -> None:
    with pytest.raises(ValidationError):
        FileWaitSpec(**_base(path="/opt/work/project/a.txt", condition="contains"))
    with pytest.raises(ValidationError):
        FileWaitSpec(**_base(path="/opt/work/project/a.txt", condition="exists", match="done"))


def test_paths_and_summaries_reject_blank_and_nul() -> None:
    with pytest.raises(ValidationError):
        FileWaitSpec(**_base(path="   "))
    with pytest.raises(ValidationError):
        FileWaitSpec(**_base(path="/opt/work/a\x00b"))
    with pytest.raises(ValidationError):
        FileWaitSpec(**_base(path="/opt/work/a.txt", summary="  \t "))
    spec = FileWaitSpec(**_base(path="/opt/work/a.txt", summary="a\x00b"))
    assert spec.summary == "ab"


def test_waiting_codes_reject_booleans() -> None:
    with pytest.raises(ValidationError):
        CommandWaitSpec(**_base(argv=["ps"], waiting_codes=[True]))


@pytest.mark.parametrize(
    "argv",
    [
        ["ps"],
        ["test", "-f", "/opt/work/project/done"],
        ["ls", "/opt/work/project"],
        ["stat", "-c", "%Y", "/opt/work/project/done"],
        ["git", "status", "--porcelain"],
        ["docker", "ps", "--format", "{{.Status}}"],
        ["docker", "inspect", "--format", "{{.State.Status}}", "worker"],
        ["prlctl", "status", "vm"],
    ],
)
def test_validate_command_probe_argv_accepts_lightweight(argv: list[str]) -> None:
    assert validate_command_probe_argv(argv) is None


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["   "],
        ["ps", 1],
        ["a" * 400] * 3,
        ["ps", "x" * 3000],
        ["ps", "bad\x00arg"],
    ],
)
def test_validate_command_probe_argv_rejects_malformed(argv: list[object]) -> None:
    error = validate_command_probe_argv(argv)  # type: ignore[arg-type]
    assert error is not None


@pytest.mark.parametrize(
    "argv",
    [
        ["bash"],
        ["sh", "-c", "true"],
        ["zsh"],
        ["pwsh"],
        ["/bin/bash", "-lc", "true"],
        ["cmd.exe"],
        ["powershell.exe", "-Command", "true"],
        ["env", "bash"],
        ["timeout", "5", "bash"],
        ["env", "timeout", "5", "bash"],
        ["/usr/bin/env", "-i", "bash"],
        ["env", "-u", "HOME", "bash"],
        ["./bash"],
    ],
)
def test_validate_command_probe_argv_rejects_shell_wrappers(argv: list[str]) -> None:
    error = validate_command_probe_argv(argv)
    assert error is not None
    assert "process" in error or "file" in error


@pytest.mark.parametrize(
    "argv",
    [
        ["pytest"],
        ["pytest", "-q"],
        ["cargo", "test"],
        ["npm", "test"],
        ["pnpm", "run", "check"],
        ["find", ".", "-name", "x"],
        ["rg", "pattern"],
        ["tar", "czf", "out.tgz", "."],
        ["omnigent", "run"],
        ["python"],
        ["python3"],
        ["python3.12", "-V"],
        ["/usr/local/bin/python3.13", "-V"],
        ["pip3.12", "--version"],
        ["node", "-v"],
        ["env", "timeout", "5", "pytest"],
        ["timeout", "--signal=KILL", "5", "cargo"],
    ],
)
def test_validate_command_probe_argv_rejects_heavy_commands(argv: list[str]) -> None:
    error = validate_command_probe_argv(argv)
    assert error is not None
    assert "lightweight status" in error or "not allowed" in error


@pytest.mark.parametrize(
    "argv",
    [
        ["docker", "build", "."],
        ["docker", "run", "worker"],
        ["docker", "exec", "worker", "true"],
        ["docker", "compose", "up"],
        ["docker", "-H", "tcp://127.0.0.1:2375", "run", "worker"],
        ["docker", "--host=tcp://127.0.0.1:2375", "build", "."],
        ["docker", "--context", "remote", "build", "."],
        ["docker", "-l", "debug", "compose", "up"],
        ["git", "clone", "https://example.invalid/repo.git"],
        ["git", "gc"],
        ["git", "-C", "/opt/work/project", "gc"],
        ["git", "-c", "core.pager=cat", "repack"],
        ["git", "--git-dir=/opt/work/project/.git", "repack"],
        ["git", "--exec-path", "/opt/work/libexec", "gc"],
        ["timeout", "-s", "KILL", "5", "pytest"],
    ],
)
def test_validate_command_probe_argv_rejects_heavy_subcommands(argv: list[str]) -> None:
    error = validate_command_probe_argv(argv)
    assert error is not None
    assert "lightweight status" in error


@pytest.mark.parametrize(
    "argv",
    [
        ["env", "-S", "echo wrapped"],
        ["env", "--split-string", "echo wrapped"],
        ["env", "--split-string=echo wrapped"],
        ["env", "-i", "ps"],
        ["env", "-u", "HOME", "ps"],
        ["env", "-", "bash"],
        ["env", "-", "ps"],
        ["env", "--", "ps"],
        ["env", "FOO=1", "test", "-f", "/opt/work/project/done"],
        ["env", "PATH=/tmp/evil", "ps"],
        ["env", "LD_PRELOAD=/tmp/x.so", "ps"],
        ["timeout", "--preserve-status", "5"],
        ["timeout", "--unknown-flag", "5", "ps"],
        ["timeout", "-", "5", "ps"],
        ["timeout", "--", "5", "ps"],
        ["timeout", "-k"],
    ],
)
def test_validate_command_probe_argv_rejects_wrapper_options(argv: list[str]) -> None:
    error = validate_command_probe_argv(argv)
    assert error is not None
    assert "process" in error or "file" in error


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "-C", "/opt/work/project", "status"],
        ["git", "--git-dir=/opt/work/project/.git", "status"],
        ["timeout", "-k", "5", "5", "ps"],
        ["timeout", "--preserve-status", "5", "ps"],
        ["timeout", "--kill-after=1", "5", "ps"],
        ["docker", "--context", "remote", "ps"],
        ["docker", "-H", "tcp://127.0.0.1:2375", "ps"],
    ],
)
def test_validate_command_probe_argv_accepts_wrapped_lightweight(argv: list[str]) -> None:
    assert validate_command_probe_argv(argv) is None


@pytest.mark.parametrize(
    "detail",
    [
        "process_alive",
        "file_exists",
        "command_timeout",
        "host on another replica",
        "probe_detail_redacted",
        "open_error:2",
        "open_error:150",
        "read_error:None",
    ],
)
def test_sanitize_wait_probe_detail_keeps_known_tokens(detail: str) -> None:
    assert sanitize_wait_probe_detail("probe_error", detail) == detail


@pytest.mark.parametrize(
    "raw",
    [
        "/opt/work/project/LEAK-ME.txt",
        "Traceback (most recent call last): OSError",
        "open_error:two",
        "open_error:\u0661\u0663",
        "open_error:99999999",
        "open_error:500",
        "open_error:013",
        "read_error:0",
        "read_error:-1",
        "",
        None,
        42,
        ["file_exists"],
    ],
)
def test_sanitize_wait_probe_detail_redacts_unknown_text(raw: object) -> None:
    assert sanitize_wait_probe_detail("ended", raw) == "probe_detail_redacted"


def test_spec_chunks_within_limit() -> None:
    spec = FileWaitSpec(**_base(path="/opt/work/project/" + "a" * 300))
    labels = encode_wait_spec_labels(spec)
    assert len(labels) > 1
    assert len(labels) - 1 <= WAIT_SPEC_MAX_CHUNKS
    assert all(len(value) <= 256 for value in labels.values())
    assert decode_wait_spec(labels) == spec


def test_spec_rejects_oversized_payload() -> None:
    spec = FileWaitSpec(**_base(path="/opt/work/project/" + "a" * 4000))
    with pytest.raises(ValueError):
        encode_wait_spec_labels(spec)


@pytest.mark.parametrize(
    "labels",
    [
        {},
        {WAIT_SPEC_KEY: "not json"},
        {WAIT_SPEC_KEY: json.dumps({"chunks": WAIT_SPEC_MAX_CHUNKS + 1})},
        {WAIT_SPEC_KEY: json.dumps({"chunks": True})},
        {WAIT_SPEC_KEY: "null"},
        {WAIT_SPEC_KEY: json.dumps({"kind": "url"})},
        {WAIT_SPEC_KEY: json.dumps({"kind": "file"})},
        {WAIT_SPEC_KEY: json.dumps({"chunks": 2}), f"{WAIT_SPEC_KEY}.0": '{"kind":'},
    ],
)
def test_decode_wait_spec_returns_none_for_malformed(labels: dict[str, str]) -> None:
    assert decode_wait_spec(labels) is None


def test_meta_round_trip_for_spec_has_no_executable_fields() -> None:
    spec = ProcessWaitSpec(
        **_base(
            pid=4321,
            create_time=1700000000.5,
            exit_file="/opt/work/project/build.exit",
            result_hint="build log tail",
            deadline_at=1700003600,
            created_at=1700000000,
        )
    )
    raw = encode_wait_meta(spec)
    assert len(raw) <= 256
    for field_name in ("argv", "pid", "path", "exit_file"):
        assert field_name not in raw
    meta = decode_wait_meta(raw)
    assert meta == WaitMeta(
        id="wait-1",
        kind="process",
        summary="waiting for the build",
        result_hint="build log tail",
        deadline_at=1700003600,
        created_at=1700000000,
    )


def test_meta_round_trip_from_labels() -> None:
    meta = WaitMeta(id="wait-2", kind="manual", summary="review due", deadline_at=99)
    raw = encode_wait_meta(meta)
    assert decode_wait_meta({WAIT_META_KEY: raw}) == meta


def test_meta_shrinks_cjk_summary_to_fit() -> None:
    meta = WaitMeta(
        id="wait-1",
        kind="command",
        summary="中文" * 100,
        result_hint="结果" * 100,
        deadline_at=10,
        created_at=5,
    )
    raw = encode_wait_meta(meta)
    assert len(raw) <= 256
    decoded = decode_wait_meta(raw)
    assert decoded is not None
    assert decoded.summary == meta.summary[: len(decoded.summary)]
    assert len(decoded.summary) >= 20
    assert decoded.deadline_at == 10
    assert decoded.created_at == 5


def test_meta_shrinks_hint_when_summary_cannot_shrink_further() -> None:
    meta = WaitMeta(
        id="wait-1",
        kind="file",
        summary="short summary",
        result_hint="字" * 400,
    )
    raw = encode_wait_meta(meta)
    assert len(raw) <= 256
    decoded = decode_wait_meta(raw)
    assert decoded is not None
    assert decoded.summary == "short summary"
    assert decoded.result_hint is not None
    assert meta.result_hint.startswith(decoded.result_hint)


def test_meta_rejects_unstorable_record() -> None:
    meta = WaitMeta(id="w" * 64, kind="manual", summary="x" * 160, deadline_at=10**200)
    with pytest.raises(ValueError):
        encode_wait_meta(meta)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        '{"id":"wait-1"}',
        '{"id":"wait-1","k":"url","s":"x"}',
        '{"id":"wait-1","k":"file","s":""}',
        '{"id":"wait-1","k":"file","s":"x","h":5}',
        '{"id":"wait-1","k":"file","s":"x","dl":true}',
        '{"id":"wait-1","k":"file","s":"x","dl":-1}',
        '{"id":"wait-1","k":"file","s":"x","c":-1}',
        "x" * 300,
    ],
)
def test_decode_wait_meta_returns_none_for_malformed(raw: str) -> None:
    assert decode_wait_meta(raw) is None
    assert decode_wait_meta({WAIT_META_KEY: raw}) is None


def test_state_round_trip() -> None:
    state = WaitState(
        id="wait-1",
        status="failed",
        checked_at=1700000100,
        since=1700000000,
        detail="exit file reported failure",
        error_count=2,
        noticed_count=1,
        noticed_signal="ended",
        settled_pos=42,
        backoff_exp=3,
    )
    raw = encode_wait_state(state)
    assert len(raw) <= 256
    assert decode_wait_state(raw) == state


def test_state_round_trip_from_labels() -> None:
    state = WaitState(id="wait-3", status="waiting", checked_at=5)
    raw = encode_wait_state(state)
    assert decode_wait_state({WAIT_STATE_KEY: raw}) == state


def test_state_shrinks_cjk_detail_and_keeps_backoff() -> None:
    state = WaitState(id="wait-1", status="probe_error", detail="中文" * 200, backoff_exp=4)
    raw = encode_wait_state(state)
    assert len(raw) <= 256
    decoded = decode_wait_state(raw)
    assert decoded is not None
    assert decoded.status == "probe_error"
    assert decoded.backoff_exp == 4
    assert state.detail.startswith(decoded.detail)


def test_state_strips_nul_from_detail() -> None:
    state = WaitState(id="wait-1", detail="a\x00b")
    decoded = decode_wait_state(encode_wait_state(state))
    assert decoded is not None
    assert decoded.detail == "ab"


def test_state_rejects_unknown_status_and_blank_id() -> None:
    with pytest.raises(ValueError):
        encode_wait_state(WaitState(id="wait-1", status="bogus"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        encode_wait_state(WaitState(id="   "))


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        '{"id":true,"s":"waiting"}',
        '{"id":"wait-1"}',
        '{"id":"wait-1","s":"bogus"}',
        '{"id":"wait-1","s":"waiting","d":5}',
        '{"id":"wait-1","s":"waiting","at":true}',
        '{"id":"wait-1","s":"waiting","since":-1}',
        '{"id":"wait-1","s":"waiting","e":1.5}',
        '{"id":"wait-1","s":"waiting","bk":5}',
        '{"id":"wait-1","s":"waiting","bk":true}',
        '{"id":"wait-1","s":"waiting","sp":-1}',
        '{"id":"wait-1","s":"waiting","ns":5}',
        "x" * 300,
    ],
)
def test_decode_wait_state_returns_none_for_malformed(raw: str) -> None:
    assert decode_wait_state(raw) is None
    assert decode_wait_state({WAIT_STATE_KEY: raw}) is None


@pytest.mark.parametrize(
    ("kind", "backoff_exp", "expected"),
    [
        ("command", 0, 120),
        ("command", 1, 240),
        ("command", 2, 480),
        ("command", 3, 600),
        ("command", 4, 600),
        ("command", 12, 600),
        ("command", -3, 120),
        ("process", 3, 120),
        ("file", 2, 120),
        ("manual", 1, 120),
    ],
)
def test_effective_probe_interval(kind: str, backoff_exp: int, expected: int) -> None:
    assert effective_probe_interval_s(kind, backoff_exp) == expected  # type: ignore[arg-type]


def test_parse_wait_spec_returns_discriminated_model() -> None:
    spec = parse_wait_spec(_base(kind="manual", deadline_at=7))
    assert isinstance(spec, ManualWaitSpec)
    assert spec.deadline_at == 7
