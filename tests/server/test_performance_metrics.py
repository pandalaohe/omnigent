"""Tests for server performance metrics tracking."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, Request
from opentelemetry.util.types import Attributes
from starlette.types import Scope

from omnigent.process_logging import DEFAULT_LOG_DATEFMT, DEFAULT_LOG_PREFIX_FORMAT
from omnigent.server.performance_metrics import (
    RequestDurationAccessFormatter,
    ServerMachineSampler,
    ServerMachineSnapshot,
    ServerMetricsOtelPublisher,
    ServerMetricsSnapshot,
    ServerPerformanceMetrics,
    SystemLoadAverage,
    parse_proc_meminfo,
    parse_proc_stat_cpu,
    parse_proc_vmstat_swapout,
    publish_server_metrics_periodically,
    redact_artifact_token,
    set_request_duration_for_access_log,
    set_request_id_for_access_log,
    set_request_session_id_for_access_log,
    set_request_user_agent_for_access_log,
)


def _default_load_average() -> SystemLoadAverage:
    """
    Return the default fake load average used by metrics tests.

    :returns: One-, five-, and fifteen-minute load averages.
    """
    return SystemLoadAverage(
        one_minute=1.0,
        five_minutes=2.0,
        fifteen_minutes=3.0,
    )


@dataclass
class _FakeMetricInputs:
    """
    Deterministic metric input source for unit tests.

    :param wall: Monotonic wall time in seconds.
    :param cpu: Process CPU time in seconds.
    :param rss: Resident memory in bytes.
    :param load: One-, five-, and fifteen-minute load average values.
    """

    wall: float = 0.0
    cpu: float = 0.0
    rss: int = 128 * 1024 * 1024
    load: SystemLoadAverage = field(default_factory=_default_load_average)

    def clock(self) -> float:
        """
        Return the current fake wall time.

        :returns: Monotonic wall time in seconds.
        """
        return self.wall

    def process_time(self) -> float:
        """
        Return the current fake process CPU time.

        :returns: Process CPU time in seconds.
        """
        return self.cpu

    def rss_bytes(self) -> int:
        """
        Return fake resident memory usage.

        :returns: Resident memory in bytes.
        """
        return self.rss

    def load_average(self) -> SystemLoadAverage:
        """
        Return fake system load averages.

        :returns: One-, five-, and fifteen-minute load averages.
        """
        return self.load


@dataclass(frozen=True)
class _MetricRecord:
    """
    Recorded metric value from a fake OpenTelemetry instrument.

    :param amount: Numeric metric value.
    :param attributes: Metric attributes recorded with the value.
    """

    amount: int | float
    attributes: Attributes


@dataclass
class _FakeCounter:
    """
    Fake OpenTelemetry counter that records ``add`` calls.

    :param name: Instrument name, e.g.
        ``"omnigent.server.http.requests.started"``.
    :param records: Values added to the counter.
    """

    name: str
    records: list[_MetricRecord] = field(default_factory=list)

    def add(self, amount: int | float, attributes: Attributes = None) -> None:
        """
        Record a counter delta.

        :param amount: Counter delta.
        :param attributes: Optional metric attributes.
        """
        self.records.append(_MetricRecord(amount=amount, attributes=attributes))


@dataclass
class _FakeGauge:
    """
    Fake OpenTelemetry gauge that records ``set`` calls.

    :param name: Instrument name, e.g.
        ``"omnigent.server.http.requests.in_flight"``.
    :param records: Values set on the gauge.
    """

    name: str
    records: list[_MetricRecord] = field(default_factory=list)

    def set(self, amount: int | float, attributes: Attributes = None) -> None:
        """
        Record a gauge value.

        :param amount: Gauge value.
        :param attributes: Optional metric attributes.
        """
        self.records.append(_MetricRecord(amount=amount, attributes=attributes))


@dataclass
class _FakeHistogram:
    """
    Fake OpenTelemetry histogram that records ``record`` calls.

    :param name: Instrument name, e.g.
        ``"omnigent.server.http.request.duration"``.
    :param records: Values recorded in the histogram.
    """

    name: str
    records: list[_MetricRecord] = field(default_factory=list)

    def record(self, amount: int | float, attributes: Attributes = None) -> None:
        """
        Record a histogram sample.

        :param amount: Histogram sample value.
        :param attributes: Optional metric attributes.
        """
        self.records.append(_MetricRecord(amount=amount, attributes=attributes))


@dataclass
class _FakeMeter:
    """
    Fake OpenTelemetry meter that creates recording instruments.

    :param counters: Counters created by metric name.
    :param gauges: Gauges created by metric name.
    :param histograms: Histograms created by metric name.
    """

    counters: dict[str, _FakeCounter] = field(default_factory=dict)
    gauges: dict[str, _FakeGauge] = field(default_factory=dict)
    histograms: dict[str, _FakeHistogram] = field(default_factory=dict)

    def create_counter(
        self,
        name: str,
        unit: str = "",
        description: str = "",
    ) -> _FakeCounter:
        """
        Create and record a fake counter.

        :param name: Metric name.
        :param unit: Metric unit.
        :param description: Metric description.
        :returns: Fake counter instrument.
        """
        counter = _FakeCounter(name)
        self.counters[name] = counter
        return counter

    def create_gauge(
        self,
        name: str,
        unit: str = "",
        description: str = "",
    ) -> _FakeGauge:
        """
        Create and record a fake gauge.

        :param name: Metric name.
        :param unit: Metric unit.
        :param description: Metric description.
        :returns: Fake gauge instrument.
        """
        gauge = _FakeGauge(name)
        self.gauges[name] = gauge
        return gauge

    def create_histogram(
        self,
        name: str,
        unit: str = "",
        description: str = "",
    ) -> _FakeHistogram:
        """
        Create and record a fake histogram.

        :param name: Metric name.
        :param unit: Metric unit.
        :param description: Metric description.
        :returns: Fake histogram instrument.
        """
        histogram = _FakeHistogram(name)
        self.histograms[name] = histogram
        return histogram


def _fake_metrics(inputs: _FakeMetricInputs) -> ServerPerformanceMetrics:
    """
    Build a metrics tracker wired to fake inputs.

    :param inputs: Fake input source for clocks and process metrics.
    :returns: Metrics tracker using deterministic input functions.
    """
    return ServerPerformanceMetrics(
        clock=inputs.clock,
        process_time_fn=inputs.process_time,
        rss_bytes_fn=inputs.rss_bytes,
        load_avg_fn=inputs.load_average,
    )


def _websocket_scope(path: str) -> Scope:
    """
    Build a minimal ASGI WebSocket scope for metrics tests.

    :param path: WebSocket path, e.g.
        ``"/v1/runners/metrics-runner/tunnel"``.
    :returns: ASGI WebSocket scope accepted by FastAPI.
    """
    return {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
    }


def test_snapshot_reports_rolling_request_windows_and_process_metrics() -> None:
    """
    Rolling counters include request starts and processing time.

    A request started at t=0 falls out of the 30s window at t=31,
    while requests at t=5 and t=25 remain. Completed request timings
    are averaged by completion time, so only the t=25 completion is in
    the 10s processing window at t=31.
    """
    inputs = _FakeMetricInputs()
    metrics = _fake_metrics(inputs)

    started_at = metrics.request_started()
    inputs.wall = 0.1
    metrics.request_finished(started_at=started_at)
    inputs.wall = 5.0
    started_at = metrics.request_started()
    inputs.wall = 5.4
    metrics.request_finished(started_at=started_at, failed=True)
    inputs.wall = 25.0
    started_at = metrics.request_started()
    inputs.wall = 25.5
    metrics.request_finished(started_at=started_at)

    inputs.wall = 31.0
    inputs.cpu = 2.5
    snapshot = metrics.snapshot()

    assert snapshot.in_flight == 0
    assert snapshot.total_started == 3
    assert snapshot.total_completed == 3
    assert snapshot.total_failed == 1
    assert snapshot.requests_last_1s == 0
    assert snapshot.requests_last_10s == 1
    assert snapshot.requests_last_30s == 2
    assert snapshot.active_websockets == 0
    assert snapshot.request_processing_avg_ms == pytest.approx((0.1 + 0.4 + 0.5) / 3 * 1000.0)
    assert snapshot.request_processing_max_ms == pytest.approx(500.0)
    assert snapshot.request_processing_avg_1s_ms == 0.0
    assert snapshot.request_processing_avg_10s_ms == pytest.approx(500.0)
    assert snapshot.request_processing_avg_30s_ms == pytest.approx((0.4 + 0.5) / 2 * 1000.0)
    assert snapshot.process_cpu_percent == pytest.approx(2.5 / 31.0 * 100.0)
    assert snapshot.load_average_1m == 1.0
    assert snapshot.load_average_5m == 2.0
    assert snapshot.load_average_15m == 3.0
    assert snapshot.rss_bytes == 128 * 1024 * 1024
    assert snapshot.rss_mib == 128.0


@pytest.mark.parametrize(
    ("delays_s", "p95_ms"),
    [
        # One outlier in a minute of prompt heartbeats stays out of the tail.
        ([0.002] * 59 + [0.46], 2.0),
        ([0.002] * 50 + [0.3] * 10, 300.0),
        ([0.002] * 50 + [1.2] * 10, 1200.0),
    ],
)
def test_loop_delay_window_keeps_the_last_minute(delays_s: list[float], p95_ms: float) -> None:
    """p95 and max come from the last 60 s of heartbeat delays; older ones drop out."""
    from omnigent.server.system_status import server_responsiveness

    inputs = _FakeMetricInputs()
    metrics = _fake_metrics(inputs)
    assert server_responsiveness(metrics.snapshot())["loop_delay_max_ms"] is None
    metrics.record_loop_delay(9.0)  # falls out of the window below
    inputs.wall = 30.0
    for delay in delays_s:
        inputs.wall += 1.0
        metrics.record_loop_delay(delay)
    snapshot = metrics.snapshot()
    assert snapshot.loop_delay_max_ms == pytest.approx(max(delays_s) * 1000.0)
    assert snapshot.loop_delay_p95_ms == pytest.approx(p95_ms)
    assert "verdict" not in server_responsiveness(snapshot)


def test_snapshot_tracks_active_websocket_connections() -> None:
    """
    Active WebSocket counters increment, decrement, and never underflow.

    If accepted WebSocket lifecycle tracking regresses, the exact
    snapshot assertions below catch both missing increments and
    double-decrement underflow.
    """
    metrics = _fake_metrics(_FakeMetricInputs())

    metrics.websocket_connected()
    metrics.websocket_connected()
    assert metrics.snapshot().active_websockets == 2

    metrics.websocket_disconnected()
    assert metrics.snapshot().active_websockets == 1

    metrics.websocket_disconnected()
    metrics.websocket_disconnected()
    assert metrics.snapshot().active_websockets == 0


def test_request_duration_access_formatter_appends_individual_duration() -> None:
    """
    Uvicorn access logs include individual request processing duration.

    A regression that drops the millisecond suffix from the Uvicorn access
    formatter would recreate the operator problem where access logs
    show that a request happened but not how long it spent in the
    server.
    """
    formatter = RequestDurationAccessFormatter(
        fmt='%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "10.125.55.247:0",
            "GET",
            "/health?session_ids=conv_one%2Cconv_two",
            "1.1",
            200,
        ),
        exc_info=None,
    )

    set_request_duration_for_access_log(0.12345)
    try:
        assert formatter.format(record) == (
            'INFO:     10.125.55.247:0 - "GET '
            '/health?session_ids=conv_one%2Cconv_two HTTP/1.1" '
            "200 OK 123.5ms"
        )
        assert formatter.format(record) == (
            'INFO:     10.125.55.247:0 - "GET '
            '/health?session_ids=conv_one%2Cconv_two HTTP/1.1" '
            "200 OK"
        )
    finally:
        set_request_duration_for_access_log(None)


def test_request_duration_access_formatter_redacts_artifact_token() -> None:
    """
    The artifact capability token never reaches the access log.

    The token in an artifact URL is the credential; a logged copy could be
    replayed, so the access formatter must replace that path segment.
    """
    formatter = RequestDurationAccessFormatter(
        fmt='%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "192.0.2.10:0",
            "GET",
            "/v1/artifacts/a1.x.y/index.html",
            "1.1",
            200,
        ),
        exc_info=None,
    )

    try:
        output = formatter.format(record)
    finally:
        set_request_duration_for_access_log(None)

    assert "/v1/artifacts/<redacted>/index.html" in output
    assert "a1.x.y" not in output


@pytest.mark.parametrize(
    "text",
    [
        "/omni/v1/artifacts/a1.x.y/index.html",
        "/v1/artifacts/a1.x.y/index.html?cachebust=1",
    ],
)
def test_redact_artifact_token_handles_prefix_and_query(text: str) -> None:
    """Redaction works under a base-path prefix and before a query string."""
    redacted = redact_artifact_token(text)

    assert "a1.x.y" not in redacted
    assert "/v1/artifacts/<redacted>/index.html" in redacted


def test_request_duration_access_formatter_colors_standard_level_name() -> None:
    """Terminal access logs color the standard display columns."""
    formatter = RequestDurationAccessFormatter(
        fmt=DEFAULT_LOG_PREFIX_FORMAT + '"%(request_line)s" %(status_code)s',
        datefmt=DEFAULT_LOG_DATEFMT,
        use_colors=True,
    )
    record = _make_access_record()

    output = formatter.format(record)

    assert re.match(
        r"\x1b\[32mINFO \x1b\[0m \d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} "
        r"\x1b\[34muvicorn\.access\s+\x1b\[0m "
        r"\x1b\[35m-\s+\x1b\[0m \| "
        r'"\x1b\[1mGET /v1/sessions/conv_abc/events HTTP/1\.1\x1b\[0m" '
        r"\x1b\[32m200 OK\x1b\[0m",
        output,
    )
    assert record.levelname == "INFO"


def _make_access_record() -> logging.LogRecord:
    """
    Build a minimal Uvicorn-style access log record.

    :returns: A ``LogRecord`` matching the shape Uvicorn's access
        logger emits.
    """
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "192.0.2.10:0",
            "GET",
            "/v1/sessions/conv_abc/events",
            "1.1",
            200,
        ),
        exc_info=None,
    )


def _make_formatter() -> RequestDurationAccessFormatter:
    """
    Create a formatter with colours disabled for deterministic assertions.

    :returns: Configured ``RequestDurationAccessFormatter``.
    """
    return RequestDurationAccessFormatter(
        fmt='%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )


def test_access_formatter_includes_request_id() -> None:
    """Request ID appears in the access log when set."""
    formatter = _make_formatter()
    record = _make_access_record()

    set_request_id_for_access_log("aabbccdd11223344")
    try:
        output = formatter.format(record)
        assert "rid=aabbccdd11223344" in output
    finally:
        set_request_id_for_access_log(None)


def test_access_formatter_includes_user_agent() -> None:
    """User-Agent header appears quoted in the access log when set."""
    formatter = _make_formatter()
    record = _make_access_record()

    set_request_user_agent_for_access_log("python-httpx/0.27")
    try:
        output = formatter.format(record)
        assert 'ua="python-httpx/0.27"' in output
    finally:
        set_request_user_agent_for_access_log(None)


def test_access_formatter_truncates_long_user_agent() -> None:
    """User-Agent values longer than 80 characters are truncated."""
    formatter = _make_formatter()
    record = _make_access_record()

    long_ua = "A" * 120
    set_request_user_agent_for_access_log(long_ua)
    try:
        output = formatter.format(record)
        assert f'ua="{"A" * 80}"' in output
        assert "A" * 81 not in output
    finally:
        set_request_user_agent_for_access_log(None)


def test_access_formatter_sanitizes_user_agent_control_chars() -> None:
    """A crafted User-Agent cannot inject newlines or terminal escapes."""
    formatter = _make_formatter()
    record = _make_access_record()

    # CRLF log-forging attempt plus an ANSI escape sequence.
    set_request_user_agent_for_access_log(
        'evil\r\n10.0.0.1 - "GET /admin" 200\x1b[2J',
    )
    try:
        output = formatter.format(record)
        # The whole access line stays on one physical line.
        assert "\n" not in output
        assert "\r" not in output
        assert "\x1b" not in output
        # Sanitized field is present with control chars replaced by '?'.
        assert "ua=" in output
    finally:
        set_request_user_agent_for_access_log(None)


def test_access_formatter_sanitizes_quote_in_user_agent() -> None:
    """An embedded double quote cannot break out of the quoted ua field."""
    formatter = _make_formatter()
    record = _make_access_record()

    set_request_user_agent_for_access_log('foo" bar')
    try:
        output = formatter.format(record)
        # Exactly one opening and one closing quote around the field.
        assert 'ua="foo? bar"' in output
    finally:
        set_request_user_agent_for_access_log(None)


def test_access_formatter_sanitizes_session_id_control_chars() -> None:
    """Control chars surviving URL parsing are stripped from the sid field."""
    formatter = _make_formatter()
    record = _make_access_record()

    # \x1b (ANSI ESC) survives Starlette's URL path parsing; ensure it
    # cannot reach the log line unescaped.
    set_request_session_id_for_access_log("conv_abc\x1b[31m")
    try:
        output = formatter.format(record)
        assert "\x1b" not in output
        assert "sid=conv_abc?[31m" in output
    finally:
        set_request_session_id_for_access_log(None)


def test_access_formatter_includes_session_id() -> None:
    """Session ID appears in the access log when set."""
    formatter = _make_formatter()
    record = _make_access_record()

    set_request_session_id_for_access_log("conv_abc")
    try:
        output = formatter.format(record)
        assert "sid=conv_abc" in output
    finally:
        set_request_session_id_for_access_log(None)


def test_access_formatter_includes_all_fields() -> None:
    """All enrichment fields appear together in the expected order."""
    formatter = _make_formatter()
    record = _make_access_record()

    set_request_duration_for_access_log(0.005)
    set_request_id_for_access_log("deadbeef")
    set_request_user_agent_for_access_log("curl/8.0")
    set_request_session_id_for_access_log("conv_xyz")
    try:
        output = formatter.format(record)
        assert "5.0ms" in output
        assert "rid=deadbeef" in output
        assert 'ua="curl/8.0"' in output
        assert "sid=conv_xyz" in output
        # Verify ordering: duration before rid before ua before sid.
        dur_pos = output.index("5.0ms")
        rid_pos = output.index("rid=")
        ua_pos = output.index("ua=")
        sid_pos = output.index("sid=")
        assert dur_pos < rid_pos < ua_pos < sid_pos
    finally:
        set_request_duration_for_access_log(None)
        set_request_id_for_access_log(None)
        set_request_user_agent_for_access_log(None)
        set_request_session_id_for_access_log(None)


def test_access_formatter_clears_context_after_format() -> None:
    """Context variables are cleared after formatting so they don't leak."""
    formatter = _make_formatter()
    record = _make_access_record()

    set_request_id_for_access_log("first_req")
    set_request_user_agent_for_access_log("test-agent/1.0")
    set_request_session_id_for_access_log("conv_123")

    first = formatter.format(record)
    assert "rid=first_req" in first
    assert 'ua="test-agent/1.0"' in first
    assert "sid=conv_123" in first

    second = formatter.format(record)
    assert "rid=" not in second
    assert "ua=" not in second
    assert "sid=" not in second


def test_access_formatter_omits_absent_fields() -> None:
    """Fields not set via context variables are omitted, not blank."""
    formatter = _make_formatter()
    record = _make_access_record()

    set_request_id_for_access_log("only_rid")
    try:
        output = formatter.format(record)
        assert "rid=only_rid" in output
        assert "ua=" not in output
        assert "sid=" not in output
    finally:
        set_request_id_for_access_log(None)


@pytest.mark.asyncio
async def test_middleware_sets_request_id_header_and_access_log_context(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The metrics middleware sets X-Request-Id on responses and populates
    access log context variables for request ID, User-Agent, and
    session ID.
    """
    from omnigent.server import app as server_app

    captured_ids: list[str | None] = []
    captured_uas: list[str | None] = []
    captured_sids: list[str | None] = []

    _original_set_rid = set_request_id_for_access_log
    _original_set_ua = set_request_user_agent_for_access_log
    _original_set_sid = set_request_session_id_for_access_log

    def spy_rid(v: str | None) -> None:
        captured_ids.append(v)
        _original_set_rid(v)

    def spy_ua(v: str | None) -> None:
        captured_uas.append(v)
        _original_set_ua(v)

    def spy_sid(v: str | None) -> None:
        captured_sids.append(v)
        _original_set_sid(v)

    monkeypatch.setattr(server_app, "set_request_id_for_access_log", spy_rid)
    monkeypatch.setattr(server_app, "set_request_user_agent_for_access_log", spy_ua)
    monkeypatch.setattr(server_app, "set_request_session_id_for_access_log", spy_sid)

    resp = await client.get("/health")

    assert resp.status_code == 200
    assert "x-request-id" in resp.headers
    assert len(resp.headers["x-request-id"]) == 32  # uuid4 hex

    assert len(captured_ids) == 1
    assert captured_ids[0] == resp.headers["x-request-id"]

    assert len(captured_uas) == 1
    assert captured_uas[0] is not None  # httpx sends a User-Agent

    assert len(captured_sids) == 1
    assert captured_sids[0] is None  # /health has no session ID


@pytest.mark.asyncio
async def test_middleware_extracts_session_id_from_path(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The middleware extracts the session ID from session-scoped URL paths.
    """
    from omnigent.server import app as server_app

    captured_sids: list[str | None] = []
    _original = set_request_session_id_for_access_log

    def spy_sid(v: str | None) -> None:
        captured_sids.append(v)
        _original(v)

    monkeypatch.setattr(server_app, "set_request_session_id_for_access_log", spy_sid)

    # This will 404 but the middleware still runs and extracts the ID.
    await client.get("/v1/sessions/conv_test123/events")

    assert len(captured_sids) == 1
    assert captured_sids[0] == "conv_test123"


def test_otel_publisher_emits_snapshot_values_and_counter_deltas() -> None:
    """
    The OTEL publisher exports every snapshot metric value.

    Counter assertions prove cumulative snapshot totals are converted
    to deltas; gauge assertions prove the same operational fields as
    the periodic log line are emitted.
    """
    meter = _FakeMeter()
    publisher = ServerMetricsOtelPublisher(meter=meter)
    first = ServerMetricsSnapshot(
        in_flight=2,
        total_started=9,
        total_completed=7,
        total_failed=1,
        requests_last_1s=3,
        requests_last_10s=5,
        requests_last_30s=8,
        active_websockets=4,
        request_processing_avg_ms=123.45,
        request_processing_max_ms=987.65,
        request_processing_avg_1s_ms=111.11,
        request_processing_avg_10s_ms=222.22,
        request_processing_avg_30s_ms=333.33,
        process_cpu_percent=12.34,
        load_average_1m=1.25,
        load_average_5m=2.5,
        load_average_15m=3.75,
        rss_bytes=64 * 1024 * 1024,
    )
    second = ServerMetricsSnapshot(
        in_flight=1,
        total_started=11,
        total_completed=10,
        total_failed=1,
        requests_last_1s=2,
        requests_last_10s=4,
        requests_last_30s=6,
        active_websockets=3,
        request_processing_avg_ms=222.0,
        request_processing_max_ms=999.0,
        request_processing_avg_1s_ms=100.0,
        request_processing_avg_10s_ms=200.0,
        request_processing_avg_30s_ms=300.0,
        process_cpu_percent=50.0,
        load_average_1m=None,
        load_average_5m=None,
        load_average_15m=None,
        rss_bytes=32 * 1024 * 1024,
    )

    publisher.publish(first)
    publisher.publish(second)

    assert [
        record.amount for record in meter.counters["omnigent.server.http.requests.started"].records
    ] == [9, 2]
    assert [
        record.amount
        for record in meter.counters["omnigent.server.http.requests.completed"].records
    ] == [7, 3]
    assert [
        record.amount for record in meter.counters["omnigent.server.http.requests.failed"].records
    ] == [1]
    assert meter.gauges["omnigent.server.http.requests.in_flight"].records[-1].amount == 1
    assert meter.gauges["omnigent.server.http.requests.last_1s"].records[-1].amount == 2
    assert meter.gauges["omnigent.server.http.requests.last_10s"].records[-1].amount == 4
    assert meter.gauges["omnigent.server.http.requests.last_30s"].records[-1].amount == 6
    assert meter.gauges["omnigent.server.websocket.connections.active"].records[-1].amount == 3
    assert meter.gauges["omnigent.server.http.request.processing.avg"].records[-1].amount == 222.0
    assert meter.gauges["omnigent.server.process.cpu.percent"].records[-1].amount == 50.0
    assert meter.gauges["omnigent.server.system.load_average.1m"].records[-1].amount == 1.25
    assert meter.gauges["omnigent.server.process.memory.rss"].records[-1].amount == (
        32 * 1024 * 1024
    )


def test_otel_publisher_records_request_duration_histogram() -> None:
    """
    Request durations are exported as individual OTEL histogram samples.
    """
    meter = _FakeMeter()
    publisher = ServerMetricsOtelPublisher(meter=meter)

    publisher.record_request_duration(
        duration_seconds=0.125,
        failed=True,
        method="POST",
        route="/v1/sessions/{session_id}",
        status_code=500,
    )

    records = meter.histograms["omnigent.server.http.request.duration"].records
    assert records == [
        _MetricRecord(
            amount=0.125,
            attributes={
                "failed": True,
                "http.request.method": "POST",
                "http.route": "/v1/sessions/{session_id}",
                "http.response.status_code": 500,
            },
        ),
    ]


@pytest.mark.asyncio
async def test_publish_server_metrics_periodically_exports_until_cancelled() -> None:
    """
    The periodic publisher emits metric snapshots through OTEL.

    The test waits for concrete fake OTEL records, so it fails if the
    publisher stops snapshotting or forgets to publish counter/gauge
    values. Cancelling the task then verifies shutdown does not hang.
    """
    inputs = _FakeMetricInputs()
    metrics = _fake_metrics(inputs)
    metrics.request_started()
    meter = _FakeMeter()
    publisher = ServerMetricsOtelPublisher(meter=meter)
    task = asyncio.create_task(
        publish_server_metrics_periodically(
            metrics,
            otel_publisher=publisher,
            interval_seconds=0.01,
        )
    )

    async def wait_for_started_counter() -> None:
        """
        Wait until the fake OTEL started counter receives a record.
        """
        while not meter.counters["omnigent.server.http.requests.started"].records:
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(wait_for_started_counter(), timeout=1.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert [
        record.amount for record in meter.counters["omnigent.server.http.requests.started"].records
    ] == [1]
    assert meter.gauges["omnigent.server.http.requests.in_flight"].records[-1].amount == 1


@pytest.mark.asyncio
async def test_create_app_metrics_middleware_counts_http_requests(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``create_app`` wires metrics middleware into real HTTP handling.

    Driving ``GET /health`` through the test ASGI client exercises the
    same middleware path production requests use, then checks the
    app-owned tracker rather than a test-local stand-in.
    """
    from omnigent.server import app as server_app

    before = app.state.server_metrics.snapshot()

    access_log_durations: list[float | None] = []

    def spy_set_request_duration_for_access_log(
        duration_seconds: float | None,
    ) -> None:
        """
        Capture the duration handed from middleware to access logging.

        :param duration_seconds: Request processing duration in
            seconds, or ``None`` when cleared.
        """
        access_log_durations.append(duration_seconds)

    monkeypatch.setattr(
        server_app,
        "set_request_duration_for_access_log",
        spy_set_request_duration_for_access_log,
    )

    resp = await client.get(
        "/health",
        # Valid bare-hex ids: session_ids bind to Uuid16, so a non-uuid would
        # now 404 the batch (InvalidUuidError) instead of returning 200-empty.
        params={
            "session_ids": "dbb8b733fdfaca2c150b42317d3829f6,f8fb0016d56510e7e6b3ee8618d78415"
        },
    )

    after = app.state.server_metrics.snapshot()
    assert resp.status_code == 200
    assert after.total_started == before.total_started + 1
    assert after.total_completed == before.total_completed + 1
    assert after.total_failed == before.total_failed
    assert after.in_flight == 0
    assert after.active_websockets == before.active_websockets
    assert after.requests_last_1s >= 1
    assert after.requests_last_10s >= 1
    assert after.requests_last_30s >= 1
    assert after.request_processing_avg_ms >= 0.0
    assert after.request_processing_max_ms >= 0.0
    assert after.request_processing_avg_1s_ms >= 0.0
    assert after.request_processing_avg_10s_ms >= 0.0
    assert after.request_processing_avg_30s_ms >= 0.0
    assert len(access_log_durations) == 1
    assert access_log_durations[0] is not None
    assert access_log_durations[0] >= 0.0


def test_request_route_template_for_metrics_uses_sentinel_for_unmatched_routes() -> None:
    """
    Unmatched routes do not use the raw URL path as a metric label.

    A request scope with no matched Starlette route catches the
    cardinality regression where scanner paths or probe IDs leak into the
    ``http.route`` OTEL attribute.
    """
    from omnigent.server.app import request_route_template_for_metrics

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/scanner/probe/conv_1234567890abcdef",
        "headers": [],
        "query_string": b"",
    }

    assert request_route_template_for_metrics(Request(scope)) == "<unmatched>"


@pytest.mark.asyncio
async def test_create_app_websocket_metrics_count_accepted_connections(
    app: FastAPI,
) -> None:
    """
    ``create_app`` wires metrics middleware into real WebSocket handling.

    The runner tunnel route accepts before waiting for its hello frame,
    which lets the test observe the active counter while the accepted
    WebSocket remains open.
    """
    before = app.state.server_metrics.snapshot()
    communicator = ApplicationCommunicator(
        app,
        _websocket_scope("/v1/runners/metrics-runner/tunnel"),
    )

    try:
        await communicator.send_input({"type": "websocket.connect"})
        accepted = await communicator.receive_output(timeout=1.0)
        assert accepted["type"] == "websocket.accept"

        during = app.state.server_metrics.snapshot()
        assert during.active_websockets == before.active_websockets + 1
    finally:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait(timeout=1.0)

    after = app.state.server_metrics.snapshot()
    assert after.active_websockets == before.active_websockets


def test_parse_proc_stat_cpu_subtracts_guest_and_counts_iowait_as_idle() -> None:
    """Linux /proc/stat parser yields (busy, total) excluding guest double-counting."""
    # user=100, nice=20, sys=30, idle=800, iowait=50, irq=5, softirq=5, steal=10, guest=10, gnice=5
    # total = 1035 - 15 = 1020 (guest/guest_nice inside user/nice); busy = 1020 - 850 = 170
    text = "cpu  100 20 30 800 50 5 5 10 10 5\ncpu0 50 10 15 400 25 2 2 5 5 2\n"
    assert parse_proc_stat_cpu(text) == (170.0, 1020.0)
    assert parse_proc_stat_cpu("intr 1 2 3\n") is None
    assert parse_proc_stat_cpu("cpu  10 20\n") is None


def test_parse_proc_meminfo_and_vmstat() -> None:
    """Linux /proc/meminfo and /proc/vmstat parsers extract bytes accurately."""
    meminfo = (
        "MemTotal:       32768000 kB\n"
        "MemFree:         2000000 kB\n"
        "MemAvailable:   10240000 kB\n"
        "SwapTotal:       4194304 kB\n"
        "SwapFree:        1048576 kB\n"
    )
    mem_total, mem_available, swap_total, swap_used = parse_proc_meminfo(meminfo)
    assert mem_total == 32768000 * 1024
    assert mem_available == 10240000 * 1024
    assert swap_total == 4194304 * 1024
    assert swap_used == (4194304 - 1048576) * 1024
    assert parse_proc_meminfo("") == (None, None, None, None)

    assert parse_proc_vmstat_swapout("pgpgin 100\npswpout 250\n", page_size=4096) == 250 * 4096
    assert parse_proc_vmstat_swapout("pgpgin 100\n", page_size=4096) is None


def test_server_machine_sampler_reads_linux_proc_deltas_swap_rate_and_psi(tmp_path: Path) -> None:
    """Machine sampler computes CPU deltas, available/swap bytes, swap-out rate, and PSI grade."""
    proc = tmp_path / "proc"
    proc.mkdir()
    stat = proc / "stat"
    meminfo = proc / "meminfo"
    vmstat = proc / "vmstat"
    psi = proc / "pressure_memory"

    stat.write_text("cpu  100 0 50 850 0 0 0 0 0 0\n", encoding="ascii")
    meminfo.write_text(
        "MemTotal: 1000 kB\nMemAvailable: 250 kB\nSwapTotal: 500 kB\nSwapFree: 100 kB\n",
        encoding="ascii",
    )
    vmstat.write_text("pswpout 100\n", encoding="ascii")
    psi.write_text(
        "some avg10=1.00 avg60=12.50 avg300=2.00 total=100\n"
        "full avg10=0.00 avg60=1.20 avg300=0.50 total=10\n",
        encoding="ascii",
    )

    wall = [1_700_000_000.0]
    mono = [100.0]
    sampler = ServerMachineSampler(
        platform_name="linux",
        proc_stat_path=stat,
        proc_meminfo_path=meminfo,
        proc_vmstat_path=vmstat,
        proc_psi_path=psi,
        page_size=4096,
        wall_clock=lambda: wall[0],
    )
    first = sampler.sample(mono[0])
    assert first.cpu_pct is None  # first tick establishes baseline
    assert first.mem_total == 1000 * 1024
    assert first.mem_available == 250 * 1024
    assert first.swap_total == 500 * 1024
    assert first.swap_used == 400 * 1024
    assert first.swapout_per_s is None
    assert first.memory_pressure is not None
    assert first.memory_pressure["grade"] == "warn"
    assert first.memory_pressure["source"] == "linux_psi"
    assert first.memory_pressure["psi_some_avg60"] == 12.5

    # Advance 10 s: +300 busy, +700 idle (30 % CPU), +10 pages out, PSI full >= 10 -> critical
    mono[0] += 10.0
    wall[0] += 10.0
    stat.write_text("cpu  300 0 150 1550 0 0 0 0 0 0\n", encoding="ascii")
    vmstat.write_text("pswpout 110\n", encoding="ascii")
    psi.write_text(
        "some avg10=5.00 avg60=15.00 avg300=5.00 total=200\n"
        "full avg10=2.00 avg60=11.00 avg300=2.00 total=50\n",
        encoding="ascii",
    )
    second = sampler.sample(mono[0])
    assert second.cpu_pct == 30.0
    assert second.swapout_per_s == round(10 * 4096 / 10.0, 1)
    assert second.memory_pressure is not None
    assert second.memory_pressure["grade"] == "critical"


def test_server_machine_cpu_one_minute_uses_counter_deltas_and_requires_coverage(
    tmp_path: Path,
) -> None:
    stat = tmp_path / "stat"
    sampler = ServerMachineSampler(
        platform_name="linux",
        proc_stat_path=stat,
        proc_meminfo_path=tmp_path / "meminfo",
        proc_vmstat_path=tmp_path / "vmstat",
        proc_psi_path=tmp_path / "pressure",
        page_size=4096,
    )

    def sample(at: float, busy: int, total: int) -> ServerMachineSnapshot:
        stat.write_text(f"cpu {busy} 0 0 {total - busy} 0\n", encoding="ascii")
        return sampler.sample(at)

    assert sample(0, 0, 0).cpu_pct_60s is None
    assert sample(20, 200, 200).cpu_pct_60s is None
    assert sample(50, 200, 500).cpu_pct_60s is None
    window = sample(70, 200, 700)
    # At t=10, 100 of the first 200 busy ticks have elapsed. The next 60 seconds
    # therefore contain 100 busy ticks out of 600, even though the last sample is idle.
    assert window.cpu_pct == 0.0
    assert window.cpu_pct_60s == 16.67

    reset = sample(85, 10, 20)
    assert reset.cpu_pct is None
    assert reset.cpu_pct_60s is None
    assert sample(115, 160, 320).cpu_pct_60s is None
    assert sample(145, 310, 620).cpu_pct_60s == 50.0
    assert sample(225, 310, 1420).cpu_pct_60s is None


def test_server_machine_sampler_handles_missing_proc_files_gracefully(tmp_path: Path) -> None:
    """Missing Linux proc files degrade individual fields without raising."""
    sampler = ServerMachineSampler(
        platform_name="linux",
        proc_stat_path=tmp_path / "missing-stat",
        proc_meminfo_path=tmp_path / "missing-meminfo",
        proc_vmstat_path=tmp_path / "missing-vmstat",
        proc_psi_path=tmp_path / "missing-psi",
        wall_clock=lambda: 1_700_000_000.0,
    )
    snap = sampler.sample(10.0)
    assert isinstance(snap, ServerMachineSnapshot)
    assert snap.cpu_pct is None
    assert snap.mem_available is None
    assert snap.mem_total is None
    assert snap.swap_used is None
    assert snap.swap_total is None
    assert snap.swapout_per_s is None
    assert snap.memory_pressure is not None
    assert snap.memory_pressure["grade"] == "unknown"


def test_server_performance_metrics_attaches_machine_snapshot() -> None:
    """ServerPerformanceMetrics.snapshot() includes machine telemetry when provided."""
    inputs = _FakeMetricInputs()
    fake_machine = ServerMachineSnapshot(
        cpu_pct=42.5,
        mem_available=8 * 1024**3,
        mem_total=32 * 1024**3,
        swap_used=512 * 1024**2,
        swap_total=4 * 1024**3,
        swapout_per_s=1024.0,
        memory_pressure={"grade": "none", "source": "linux_psi"},
        sampled_at="2026-12-11T00:00:00+00:00",
    )
    metrics = ServerPerformanceMetrics(
        clock=inputs.clock,
        process_time_fn=inputs.process_time,
        rss_bytes_fn=inputs.rss_bytes,
        load_avg_fn=inputs.load_average,
        machine_sampler=lambda _now_mono: fake_machine,
    )
    snap = metrics.snapshot()
    assert snap.machine == fake_machine


def test_server_machine_sampler_keeps_ram_when_psutil_swap_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A swap read failure on the psutil path still preserves RAM metrics."""
    from types import SimpleNamespace

    import psutil

    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=32 * 1024**3, available=10 * 1024**3),
    )

    def fail_swap():
        raise OSError("swap unavailable")

    monkeypatch.setattr(psutil, "swap_memory", fail_swap)
    sampler = ServerMachineSampler(
        platform_name="darwin",
        wall_clock=lambda: 1_700_000_000.0,
    )
    snap = sampler.sample(10.0)
    assert snap.mem_total == 32 * 1024**3
    assert snap.mem_available == 10 * 1024**3
    assert snap.swap_total is None
    assert snap.swap_used is None
    assert snap.swapout_per_s is None
