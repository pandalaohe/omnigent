"""Shared pytest configuration and fixtures for Omnigent tests."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from weakref import WeakKeyDictionary

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.engine import Connection

try:
    import resource as _resource  # POSIX-only; absent on Windows.
except ImportError:
    _resource = None  # type: ignore[assignment]

# An agent session's shell carries its host-launched runner's identity and log
# wiring (set by omnigent/host/connect.py `_build_runner_env` /
# `_spawn_runner_proc`); test servers would otherwise write into that session's
# real runner log and connect marker. Drop those inherited variables.
_INHERITED_RUNNER_ENV_PREFIX = "OMNIGENT_RUNNER_"
_INHERITED_RUNNER_ENV_NAMES = frozenset(
    {
        "OMNIGENT_PROCESS_LOG_FILE",
        "OMNIGENT_HARNESS_TMP_PARENT",
        "OMNIGENT_USER_ID",
        "OMNIGENT_HOST_ID",
        "OMNIGENT_HOST_NAME",
        "OMNIGENT_INFERENCE_CONFIG",
        "RUNNER_SERVER_URL",
    }
)
for _name in list(os.environ):
    if _name.startswith(_INHERITED_RUNNER_ENV_PREFIX) or _name in _INHERITED_RUNNER_ENV_NAMES:
        del os.environ[_name]

# Establish test data isolation before importing any Omnigent modules. This
# deliberately replaces ambient state; subprocesses inherit the safe override.
_TEST_OMNIGENT_DATA_DIR = Path(tempfile.mkdtemp(prefix="omnigent-pytest-")).resolve()
os.environ["OMNIGENT_DATA_DIR"] = str(_TEST_OMNIGENT_DATA_DIR)
# Servers and runners booted by tests otherwise sweep the developer's live
# harness root. Prefer /tmp for the AF_UNIX path-length limit; some sandboxes
# only allow the default temp dir.
try:
    _TEST_HARNESS_TMP_PARENT = Path(tempfile.mkdtemp(prefix="omni-h-", dir="/tmp"))
except OSError:
    _TEST_HARNESS_TMP_PARENT = Path(tempfile.mkdtemp(prefix="omni-h-"))
os.environ["OMNIGENT_HARNESS_TMP_PARENT"] = str(_TEST_HARNESS_TMP_PARENT)

# Tests and their subprocesses must not ship logs through the caller's sink.
# Sink tests configure their own credentials or sender explicitly.
for _test_env_name in tuple(os.environ):
    if _test_env_name.startswith("OMNIGENT_DEBUG_LOG_"):
        os.environ.pop(_test_env_name)

# Skip the synchronous api.litellm.ai/model_catalog HTTP fallback during
# tests. Hardened CI runners can't reach the public internet, so every
# workflow startup that misses litellm's local registry would otherwise
# block 5 s on the timeout. ``setdefault`` so a developer can opt
# back in by exporting the var with any other value when exercising the
# catalog code path explicitly.
os.environ.setdefault("OMNIGENT_DISABLE_CATALOG_LOOKUP", "1")

# Pin header mode for the whole suite. Header is the env-unset default,
# but a developer's shell often has OMNIGENT_AUTH_ENABLED=1 set (the
# multi-user opt-in they use to test the login flow locally) — and that
# enable switch would flip the env-unset default to accounts (or oidc, if
# the shell also exports OMNIGENT_OIDC_ISSUER), booting every server in
# multi-user mode and failing loud with "Missing required environment
# variable OMNIGENT_ACCOUNTS_COOKIE_SECRET" / "Authentication required"
# (401). An explicit AUTH_PROVIDER always wins over the enable switch, so
# pinning it here keeps tests deterministic regardless of the ambient
# shell. Accounts/OIDC-specific tests still opt in by monkeypatching the
# vars inside their own fixtures (tests/server/test_accounts.py,
# tests/server/test_oidc.py). Module-level setdefault rather than a fixture
# so subprocess-spawning tests (e2e shells out to `omnigent run`) inherit
# the pin via env.
os.environ.setdefault("OMNIGENT_AUTH_PROVIDER", "header")

# Mark the whole suite a single-user local runtime. Header mode now
# fails closed on a missing X-Forwarded-Email: a request
# without the header is rejected with 401 instead of resolving to the
# shared "local" identity. Test servers and the subprocesses they spawn
# have no proxy injecting the header and drive headerless traffic
# (runner-status polls, REPL turns, session CRUD), so they need the
# single-user fallback that the managed local-server spawn paths set in
# production. Pinned here (not per-fixture) so every spawned server
# inherits it via os.environ — the same chokepoint as the header pin
# above. Tests that specifically verify the strict (deployed
# multi-user) posture opt OUT by constructing
# UnifiedAuthProvider(source="header", local_single_user=False) or by
# monkeypatch.delenv-ing this var.
os.environ.setdefault("OMNIGENT_LOCAL_SINGLE_USER", "1")

from omnigent.db.utils import _engine_cache, _engine_lock, get_or_create_engine  # noqa: E402
from omnigent.runtime.filesystem_registry import GitFilesystemRegistry  # noqa: E402
from omnigent.testing.process_reaper import (  # noqa: E402
    ProcessScanUnavailable,
    sweep_dead_owner_dirs,
    write_owner_marker,
)
from tests import _model_pools  # noqa: E402

write_owner_marker(_TEST_OMNIGENT_DATA_DIR)


def _sweep_orphans_of_dead_runs() -> None:
    """Sweep data dirs owned by pytest runs that died without cleanup.

    pytest-timeout's ``os._exit`` and SIGKILL skip ``pytest_unconfigure``, so
    the data dir and spawned Omnigent processes of a previous run linger
    until the next run's sweep. A dir owned by a live run — another session,
    another worktree, or a sibling xdist worker, each of which owns its own
    dir — is kept because its owner pid is alive; only a provably dead owner
    makes a dir sweepable (see :func:`sweep_dead_owner_dirs`).

    Set ``OMNIGENT_TEST_ORPHAN_SWEEP=0`` to opt out while developing the
    sweep itself.
    """
    if os.environ.get("OMNIGENT_TEST_ORPHAN_SWEEP") == "0":
        return
    roots = [(Path(tempfile.gettempdir()), "omnigent-pytest-")]
    if os.name != "nt":
        # The bench root/prefix mirror BenchEnvironment._tmp in
        # dev/benchmarks/omnigent/environment.py; its /tmp root is POSIX-only
        # (on Windows ``Path("/tmp")`` is drive-less).
        roots.append((Path("/tmp"), "omni-bench-"))
    for root, prefix in roots:
        try:
            _swept, reaped, survivors = sweep_dead_owner_dirs(root, prefix)
        except ProcessScanUnavailable as error:
            # Best-effort sweep of *other* runs' leftovers; this run's own
            # teardown still reports the denial and fails.
            print(
                f"\norphan sweep skipped: {error}; orphan state UNVERIFIED",
                file=sys.stderr,
            )
            continue
        for cmdline in reaped:
            print(f"\nreaped orphan of a dead pytest run: {cmdline}", file=sys.stderr)
        for cmdline in survivors:
            print(f"\nUNREAPED orphan survived SIGKILL: {cmdline}", file=sys.stderr)


_sweep_orphans_of_dead_runs()

pytest_plugins = ["tests._token_usage"]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Translate ``@pytest.mark.llm_flaky`` into a rerunfailures ``flaky``
    marker; each rerun resolves to a different model via
    :mod:`tests._model_pools` rotation.
    """
    is_windows = os.name == "nt"
    skip_posix = pytest.mark.skip(reason="POSIX-only test; skipped on Windows")
    skip_windows = pytest.mark.skip(reason="Windows-only test; skipped on POSIX")
    for item in items:
        llm_flaky = item.get_closest_marker("llm_flaky")
        if llm_flaky is not None:
            # WARNING: never llm_flaky a heavy e2e test that can hit the
            # CI --timeout=180 cap: thread-timeout kill + loadscope +
            # rerun can crash the whole xdist shard.
            reruns = int(llm_flaky.kwargs.get("reruns", 2))
            delay = int(llm_flaky.kwargs.get("reruns_delay", 1))
            item.add_marker(pytest.mark.flaky(reruns=reruns, reruns_delay=delay))
        # Auto-skip platform-pinned tests on the wrong OS so the Linux suite
        # is unchanged and a Windows run doesn't choke on POSIX-only tests.
        if item.get_closest_marker("posix_only") is not None and is_windows:
            item.add_marker(skip_posix)
        if item.get_closest_marker("windows_only") is not None and not is_windows:
            item.add_marker(skip_windows)


# Per-worker progress log path; resolved from
# ``PYTEST_PROGRESS_LOG_DIR`` in :func:`pytest_configure`. ``None``
# when env var is unset (local dev).
_PROGRESS_LOG_PATH: str | None = None


def pytest_configure(config: pytest.Config) -> None:
    """Resolve the per-worker progress log path and run guardrails."""
    global _PROGRESS_LOG_PATH

    log_dir = os.environ.get("PYTEST_PROGRESS_LOG_DIR")
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        _PROGRESS_LOG_PATH = os.path.join(log_dir, f"progress-{worker}.log")

    _run_test_environment_guardrails(config)
    _install_browser_guard()


def _run_test_environment_guardrails(config: pytest.Config) -> None:
    """Enforce test-environment guardrails at session start.

    Hard-fail: :func:`check_test_environment` raises on anything that
    looks like a real (non-test) DB or a base URL aimed at a dev/prod host
    or port. Set ``OMNIGENT_DISABLE_TEST_GUARDRAILS=1`` to temporarily
    downgrade violations to warn-only for deliberate integration runs.
    """
    from omnigent.testing.guardrails import check_test_environment

    db_uri = os.environ.get("OMNIGENT_DATABASE_URI", "")
    base_url = config.getoption("--omnigent-server-url", default=None)
    check_test_environment(db_uri=db_uri, base_url=base_url, warn_only=False)


# Host browser-opener shims and the attempt log the autouse fixture reads;
# both set by :func:`_install_browser_guard`. The fixture remembers the log
# offset it already reported in `_BROWSER_GUARD_CHECKED`.
#: Hand-off filename read by ``infra/fork-ci-check.sh`` before it deletes its
#: run dir; keep the two spellings in sync.
_TEARDOWN_RETENTION_FILE = "omnigent-teardown-retention.json"
_BROWSER_GUARD_DIR: str | None = None
_BROWSER_GUARD_LOG: Path | None = None
_BROWSER_GUARD_CHECKED: int = 0


def _browser_guard_shim(name: str, tail: str, log_path: Path, url_exit: int) -> str:
    """Return a POSIX sh shim that records URL opens, then exits ``url_exit``.

    :param name: Shim name recorded as the first log field.
    :param tail: Shell commands for non-URL invocations.
    :param log_path: Absolute attempt-log path baked into the script.
    :param url_exit: Exit status used for URL arguments.
    :returns: The shim's shell source.
    """
    return (
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        "    http://*|https://*)\n"
        f'      printf \'%s\\t%s\\t%s\\n\' {name} "$*" "${{PYTEST_CURRENT_TEST}}"'
        f" >> {shlex.quote(str(log_path))}\n"
        f"      exit {url_exit}\n"
        "      ;;\n"
        "  esac\n"
        "done\n"
        f"{tail}"
    )


def _install_browser_guard() -> None:
    """Refuse and record host browser opens for the whole test session.

    Tests that drive the interactive REPL would otherwise pop a real browser
    window on the developer's machine. Shims on ``PATH`` (and ``$BROWSER``
    for in-process ``webbrowser`` calls) log the attempt and fail; the
    per-test fixture turns a logged attempt into a teardown error. A
    ``open`` invocation without a URL still reaches the real open(1).

    :returns: None.
    """
    global _BROWSER_GUARD_DIR, _BROWSER_GUARD_LOG

    guard_dir = Path(tempfile.mkdtemp(prefix="omni-browser-guard-"))
    log_path = guard_dir / "browser-open-attempts.log"
    _BROWSER_GUARD_DIR = str(guard_dir)
    _BROWSER_GUARD_LOG = log_path

    # browser-guard exits 0 so a failing $BROWSER can't make webbrowser fall
    # through to the real OS opener; open/xdg-open keep failing to catch PATH use.
    shims = {
        "open": ('if [ -x /usr/bin/open ]; then\n  exec /usr/bin/open "$@"\nfi\nexit 1\n', 1),
        "xdg-open": ("exit 1\n", 1),
        "browser-guard": ("exit 1\n", 0),
    }
    for name, (tail, url_exit) in shims.items():
        shim = guard_dir / name
        shim.write_text(_browser_guard_shim(name, tail, log_path, url_exit))
        shim.chmod(0o755)

    os.environ["PATH"] = os.pathsep.join([str(guard_dir), os.environ.get("PATH", "")])
    # Python's webbrowser consults $BROWSER before its platform opener table.
    os.environ["BROWSER"] = str(guard_dir / "browser-guard")


@pytest.fixture(autouse=True)
def _fail_on_host_browser_open() -> Generator[None, None, None]:
    """Fail the first test that finishes after a browser-open attempt.

    The guard shims append one line per attempt; lines since the offset last
    reported are attributed to a finished test as a teardown failure. An
    attempt not yet reported — including one made by a wider-scoped fixture's
    setup — fails the first test that finishes after it.

    :returns: None.
    """
    global _BROWSER_GUARD_CHECKED

    log_path = _BROWSER_GUARD_LOG
    yield
    if log_path is None or not log_path.exists():
        return
    with open(log_path, "rb") as log:
        log.seek(_BROWSER_GUARD_CHECKED)
        attempts = log.read().decode(errors="replace").splitlines()
        _BROWSER_GUARD_CHECKED = log.tell()
    if attempts:
        pytest.fail("test tried to open a browser on the host: " + "\n".join(attempts))


def _request_run_tmp_retention(retained: list[Path], error: BaseException) -> OSError | None:
    """Ask the run's temp-dir owner not to delete it after a denied teardown.

    ``infra/fork-ci-check.sh`` removes its own unique temporary run dir when
    pytest exits, which would also erase the retained data dir and the
    ``pytest-owner.json`` attribution marker. The hand-off is one JSON file in
    that run dir; the wrapper honors only a marker inside its own ``$tmp``, and
    also keeps that dir when the run failed with its data dir still present, so
    a failed write never turns into silent deletion. Best-effort: a failed
    write must not mask the original denial.

    :param retained: Paths the teardown refused to delete.
    :param error: The denial that stopped the process-table read.
    :returns: The write error when the hand-off could not be written, else
        ``None`` so the caller can report the fallback truthfully.
    """
    marker = Path(_TEST_OMNIGENT_DATA_DIR).parent / _TEARDOWN_RETENTION_FILE
    payload = {
        "schema": "omnigent.teardown-retention/1",
        "status": "unverified",
        "reason": str(error),
        "retained": [str(path) for path in retained],
    }
    try:
        marker.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as write_error:
        return write_error
    return None


def pytest_unconfigure(config: pytest.Config) -> None:
    """Clean up per-session resources.

    Reap before removing the data dir: tests spawn real detached Omnigent
    processes (host daemons, local servers, runner zygotes) that would
    otherwise outlive the session — squatting port 6767 and serving a
    deleted database. Reaping first also lets attribution use the live
    directory path while orphans still reference it.
    """
    from omnigent.testing.process_reaper import reap_leaked_omnigent_processes

    try:
        reaped, survivors = reap_leaked_omnigent_processes(_TEST_OMNIGENT_DATA_DIR)
    except ProcessScanUnavailable as error:
        # The OS refused the process-table read, so this run cannot tell
        # whether a detached server or runner is still using these paths.
        # Retain every path and the owner marker: deleting the data dir would
        # erase the only attribution record a later sweep can act on, and the
        # harness/browser dirs may still be in use. No deletion, no signal.
        retained = [Path(_TEST_OMNIGENT_DATA_DIR), Path(_TEST_HARNESS_TMP_PARENT)]
        if _BROWSER_GUARD_DIR is not None:
            retained.append(Path(_BROWSER_GUARD_DIR))
        retention_error = _request_run_tmp_retention(retained, error)
        print(f"\nprocess reap UNAVAILABLE: {error}", file=sys.stderr)
        for path in retained:
            print(f"\nretained: {path}", file=sys.stderr)
        if retention_error is not None:
            print(
                f"\nrun-tmp retention request FAILED: {retention_error}; "
                f"{Path(_TEST_OMNIGENT_DATA_DIR).parent} is kept only because the "
                "wrapper finds this run's data directory still present",
                file=sys.stderr,
            )
        print(
            "\nleak state UNVERIFIED: retained paths are evidence, no deletion "
            "or signal was attempted",
            file=sys.stderr,
        )
        raise
    for cmdline in reaped:
        print(f"\nreaped leaked omnigent process: {cmdline}", file=sys.stderr)
    for cmdline in survivors:
        print(f"\nUNREAPED omnigent process survived SIGKILL: {cmdline}", file=sys.stderr)
    shutil.rmtree(_TEST_OMNIGENT_DATA_DIR, ignore_errors=True)
    if _BROWSER_GUARD_DIR is not None:
        shutil.rmtree(_BROWSER_GUARD_DIR, ignore_errors=True)
    shutil.rmtree(_TEST_HARNESS_TMP_PARENT, ignore_errors=True)


# Per-worker progress logger: fsync'd START/END lines so a
# wedged worker leaves the last test on disk. END lines also carry
# peak RSS; `pytest_terminal_summary` prints the top tests by RSS
# delta to flag OOM-shaped hangs.


def _process_peak_rss_kb() -> int | None:
    """Peak RSS in KB. None on Windows. ru_maxrss is bytes on macOS."""
    if _resource is None:
        return None
    rss = _resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        rss //= 1024
    return int(rss)


_TEST_RSS_RECORDS: list[tuple[str, int]] = []

# Keep diagnostics independent of process-wide clock and file mocks in tests.
_PROGRESS_CLOCK = time.time
_PROGRESS_OPEN = open


def _progress_worker_id(worker: str) -> str:
    """Keep worker metadata to xdist's bounded local-worker identifiers."""
    if worker == "main":
        return worker
    if (
        worker.startswith("gw")
        and 2 < len(worker) <= 32
        and worker[2:].isascii()
        and worker[2:].isdigit()
    ):
        return worker
    return "unknown"


def _write_progress_event(
    event: str,
    nodeid: str,
    rss_kb: int | None = None,
    *,
    phase: str | None = None,
    error_present: bool | None = None,
) -> None:
    """Append ``<timestamp>\\t<event>\\t<nodeid>[\\t<rss_kb>]\\n`` and fsync."""
    if _PROGRESS_LOG_PATH is None:
        return
    line = f"{_PROGRESS_CLOCK():.3f}\t{event}\t{nodeid}"
    if rss_kb is not None:
        line += f"\t{rss_kb}"
    if phase is not None:
        worker = _progress_worker_id(os.environ.get("PYTEST_XDIST_WORKER", "main"))
        line += f"\tphase={phase}\tworker={worker}\tpid={os.getpid()}"
    if error_present is not None:
        line += f"\terror_present={int(error_present)}"
    line += "\n"
    with _PROGRESS_OPEN(_PROGRESS_LOG_PATH, "a") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


@contextlib.contextmanager
def _record_test_phase(nodeid: str, phase: str) -> Generator[None, None, None]:
    with contextlib.suppress(OSError):
        _write_progress_event("PHASE_START", nodeid, phase=phase)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            _write_progress_event("PHASE_END", nodeid, phase=phase)


@pytest.hookimpl(wrapper=True, tryfirst=True, specname="pytest_runtest_setup")
def pytest_runtest_setup_progress(item) -> Generator[None, None, None]:
    with _record_test_phase(item.nodeid, "setup"):
        yield


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item) -> Generator[None, None, None]:
    with _record_test_phase(item.nodeid, "call"):
        yield


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item) -> Generator[None, None, None]:
    with _record_test_phase(item.nodeid, "teardown"):
        yield


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error: object | None) -> None:
    # This callback has no OS exit status; never render its error object.
    worker = _progress_worker_id(node.gateway.id)
    with contextlib.suppress(OSError):
        _write_progress_event("WORKER_DOWN", worker, error_present=error is not None)


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int | None, str]) -> None:
    _write_progress_event("START", nodeid)


def pytest_runtest_logfinish(nodeid: str, location: tuple[str, int | None, str]) -> None:
    rss_kb = _process_peak_rss_kb()
    if rss_kb is not None:
        _TEST_RSS_RECORDS.append((nodeid, rss_kb))
    _write_progress_event("END", nodeid, rss_kb=rss_kb)
    # Clear so resolutions outside any test pass through unchanged.
    _model_pools.set_current_test(None)


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Stamp the model-pool context for this test attempt.

    Runs once per rerunfailures attempt (``item.execution_count`` is
    bumped before each), so reruns rotate to a different model.

    :param item: The test item about to run.
    """
    # execution_count is 1-based and absent without a flaky marker.
    attempt = getattr(item, "execution_count", 1) - 1
    _model_pools.set_current_test(
        item.nodeid,
        attempt=attempt,
        pinned=item.get_closest_marker("model_pinned") is not None,
    )


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter,
    exitstatus: int,
    config: pytest.Config,
) -> None:
    """Top tests by peak-RSS delta -- per worker."""
    if len(_TEST_RSS_RECORDS) < 2:
        return
    baseline = 0
    deltas: list[tuple[str, int, int]] = []
    for nodeid, rss_kb in _TEST_RSS_RECORDS:
        delta = rss_kb - baseline
        if delta > 0:
            deltas.append((nodeid, rss_kb, delta))
        baseline = rss_kb
    if not deltas:
        return
    deltas.sort(key=lambda row: row[2], reverse=True)
    terminalreporter.write_sep("=", "Top tests by peak-RSS delta")
    for nodeid, rss_kb, delta_kb in deltas[:20]:
        terminalreporter.write_line(
            f"+{delta_kb / 1024:7.1f} MB  (now {rss_kb / 1024:8.1f} MB)  {nodeid}"
        )


def pytest_addoption(parser):
    """Register CLI flags consumed across the suite.

    :param parser: the pytest option parser.
    """
    parser.addoption(
        "--integration",
        action="store_true",
        default=False,
        help="Run integration tests (requires real LLM credentials)",
    )
    parser.addoption(
        "--model",
        action="store",
        default="databricks-claude-sonnet-4-6",
        help="Model name for integration tests (default: databricks-claude-sonnet-4-6)",
    )
    parser.addoption(
        "--harness",
        action="store",
        default="databricks",
        help=(
            "Harness type: 'databricks', 'claude-sdk', 'open-responses', "
            "'openai-agents', or 'codex' (default: databricks)"
        ),
    )
    parser.addoption(
        "--profile",
        action="store",
        default="",
        help="Databricks config profile for integration tests",
    )
    parser.addoption(
        "--codex-native-binary",
        action="append",
        default=None,
        help="Codex executable for protocol checks; repeat to compare, PATH selects the CI pin",
    )
    parser.addoption(
        "--llm-api-key",
        action="store",
        default=None,
        help=(
            "LLM API key for integration / e2e tests. Required when running "
            "tests/e2e/ (those tests assert it's non-None via the live_server "
            "fixture); optional for tests/frontends/ integration tests "
            "(those skip gracefully when the key is absent)."
        ),
    )
    parser.addoption(
        "--omnigent-server-url",
        action="store",
        default=None,
        help=(
            "Base URL of an externally-managed `omnigent.cli server` to run "
            "e2e tests against, e.g. `http://localhost:8080`. When set, "
            "server-fixtures skip the spawn step and yield this URL. Useful "
            "for iterating on tests against a long-running dev server "
            "(server logs stay visible, breakpoints stick across runs). When "
            "unset, fixtures spawn a fresh subprocess as before. The fixture "
            "consumer is responsible for ensuring the external server is "
            "configured with the credentials/profile the test needs."
        ),
    )


@pytest.fixture(autouse=True)
def _no_workspace_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests off the network: the host's workspace probe answers "unknown".

    Any CLI path that starts or checks a host daemon on a server URL probes
    that server. Tests that need an answer patch the probe themselves.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(
        "omnigent.host.daemon_lifecycle.probe_workspace_id", lambda url, **_kwargs: None
    )


@pytest.fixture(autouse=True)
def _forget_space_grants() -> Generator[None, None, None]:
    """Forget the in-memory space grants after each test that used them.

    They are kept per database URI, and a shared test database keeps its URI while its
    tables are emptied between tests.
    """
    yield
    grant_store = sys.modules.get("tests.spaces.grant_store")
    if grant_store is not None:
        grant_store.reset_space_grants()


@pytest.fixture
def restore_recursion_limit() -> Generator[None, None, None]:
    """Undo CEL's process-wide recursion-limit change for tests that opt in."""
    limit = sys.getrecursionlimit()
    yield
    sys.setrecursionlimit(limit)


@pytest.fixture
def frozen_recurrence_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a slow runner from tripping the RRULE search's CPU-time limit.

    Searches then end only on the deterministic work budget. Tests of the time
    limit patch this clock themselves, which overrides the frozen one.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr("omnigent.server.scheduled._bounded_rrule.thread_time", lambda: 0.0)


@pytest.fixture(autouse=True)
def _reset_runner_catalog_cache() -> Generator[None, None, None]:
    """
    Clear smart routing's per-session runner-catalog cache after every test.

    The cache is process-global and keyed by session id, and the suite reuses
    a handful of fixed ids (``conv_123`` and friends) across unrelated tests —
    so one test's catalog would answer another test's fetch and its counting
    stub would never be called.

    :returns: None.
    """
    yield
    # sys.modules lookup, not an import: the spec lane blocks omnigent imports
    # inside some tests, and a lane that never touched smart_routing should not
    # pay for loading it in every teardown.
    module = sys.modules.get("omnigent.server.smart_routing")
    if module is not None:
        module._runner_catalog_cache.clear()


@pytest.fixture(autouse=True)
def _reset_databricks_auth_memory() -> None:
    """
    Start every test without shared Databricks token sources or remembered profiles.

    Both are meant to outlive a single client: the token sources are
    process-global and keyed by server URL, which tests reuse, and the
    remembered profiles live in the shared test data dir. Either would let one
    test's resolution answer another's. The reset runs before the test, not
    at teardown, where a test's ``Path.unlink`` patch can still be active.

    :returns: None.
    """
    chat = sys.modules.get("omnigent.chat")
    if chat is not None:
        chat._databricks_auth_cache.clear()
    executor = sys.modules.get("omnigent.inner.databricks_executor")
    if executor is not None:
        with contextlib.suppress(FileNotFoundError):
            os.remove(_TEST_OMNIGENT_DATA_DIR / executor._REMEMBERED_PROFILES_FILE)


@pytest.fixture(autouse=True)
def _forget_live_claude_discovery() -> Generator[None, None, None]:
    """
    Forget remembered live Claude model discoveries after every test.

    They are process-global and keyed by profile and workspace URL, which tests
    share, so one test's stubbed discovery would answer another test's resolve.

    :returns: None.
    """
    yield
    module = sys.modules.get("omnigent.harnesses.claude_native.main")
    if module is not None:
        module._live_claude_discovery.clear()


@pytest.fixture(autouse=True)
def _isolate_claude_native_state(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Redirect claude-native client-side persistent state to a tmp dir.

    The ``omnigent claude`` wrapper writes per-conversation
    launch state (the cwd a session was created in) under
    ``~/.omnigent/claude-native/<hash>/launch.json``. Any test
    that drives the wrapper -- directly or indirectly via test
    fakes that invoke its helpers -- would otherwise write to the
    developer's real ``~/.omnigent`` directory and pollute it
    across test runs.

    The state module honors :data:`OMNIGENT_CLAUDE_NATIVE_STATE_DIR`
    as a root override. ``autouse=True`` because the alternative
    (opt-in fixture per test) leaves us one missed test away from
    re-polluting the user's home; the override has no side effects
    on tests that don't touch claude-native state at all.

    Using ``tmp_path_factory.mktemp`` rather than the request-scoped
    ``tmp_path`` so the override fires before any other fixture or
    test body picks up the env -- ``tmp_path`` materializes lazily
    per test, and we want the redirect to be in effect from the
    moment the test session starts.

    :param tmp_path_factory: Pytest's session-scoped temp factory.
    :param monkeypatch: Pytest monkeypatch fixture; auto-restores
        the env var at teardown.
    :returns: None.
    """
    state_dir = tmp_path_factory.mktemp("claude-native-state")
    monkeypatch.setenv("OMNIGENT_CLAUDE_NATIVE_STATE_DIR", str(state_dir))


@pytest.fixture(autouse=True)
def _isolate_codex_native_state(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Redirect codex-native client-side persistent state to a tmp dir.

    The ``omnigent codex`` wrapper writes per-conversation launch
    state under ``~/.omnigent/codex-native/<hash>/launch.json``.
    Tests that drive the wrapper should never write to or read from
    the developer's real persistent resume state.

    The state module honors :data:`OMNIGENT_CODEX_NATIVE_STATE_DIR`
    as a root override. ``autouse=True`` keeps test isolation as the
    default even for indirect wrapper tests that do not explicitly
    request a Codex state fixture.

    :param tmp_path_factory: Pytest's session-scoped temp factory.
    :param monkeypatch: Pytest monkeypatch fixture; auto-restores
        the env var at teardown.
    :returns: None.
    """
    state_dir = tmp_path_factory.mktemp("codex-native-state")
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(state_dir))


@pytest.fixture(autouse=True)
def _no_configured_codex_app_server_command(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], tuple[str, ...]]:
    """
    Run Codex directly unless a test configures an app-server wrapper.

    The wrapper is read from the user's ``~/.omnigent/config.yaml``, so without
    this every native Codex session launch would depend on the machine.

    :param monkeypatch: Fixture used to stub the config read.
    :returns: The real config reader, for a test that exercises it.
    """
    from omnigent.harnesses.codex_native import app_server

    real = app_server._configured_app_server_command
    monkeypatch.setattr(app_server, "_configured_app_server_command", lambda: ())
    return real


@pytest.fixture()
def claude_managed_settings() -> None:
    """Opt back in to the host's real Claude Code managed-settings chain.

    Request this alongside a test that must read the machine's actual
    ``managed-settings.json``; :func:`_isolate_claude_managed_settings` then
    leaves the path list alone.

    :returns: None.
    """


@pytest.fixture(autouse=True)
def _isolate_claude_managed_settings(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the host's Claude Code managed settings out of ambient detection.

    ``omnigent.onboarding.ambient`` reads Claude Code's enterprise managed
    settings to detect a gateway the CLI authenticates itself. Those paths are
    **absolute and machine-global** (``/Library/Application Support/ClaudeCode/…``,
    ``/etc/claude-code/…``), so unlike ``~/.claude`` they are NOT redirected by
    a test's tmp ``$HOME`` — a developer's or CI runner's real enterprise install
    would otherwise add a phantom Claude credential to every detection assertion.
    ``claude_native`` resolves this same tuple at call time, so neutralizing it
    here covers its Smart-Routing gateway check and managed model overrides too.
    MDM plist discovery is isolated as well, so containment tests never inspect
    the host's real managed credentials.

    ``autouse=True`` because the alternative leaves us one missed test away from
    host-dependent failures that reproduce only on configured machines. Tests
    that exercise the detection pass an explicit ``paths=`` argument (the readers
    take one) or request :func:`claude_managed_settings`.

    :param request: Pytest request, inspected for the opt-in fixture.
    :param monkeypatch: Pytest monkeypatch fixture; restores the tuple at
        teardown.
    :returns: None.
    """
    if "claude_managed_settings" in request.fixturenames:
        return
    monkeypatch.setattr("omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())
    monkeypatch.setattr(
        "omnigent.inner.claude_model_access._claude_managed_preferences_paths", lambda: ()
    )


@pytest.fixture()
def pi_host_mcp_servers() -> None:
    """Opt back in to adding the host's MCP inventory to managed Pi agent dirs.

    :returns: None.
    """


@pytest.fixture(autouse=True)
def _isolate_pi_host_mcp_servers(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the machine's Claude, Codex, and Cursor MCP servers out of managed Pi dirs.

    Every managed Pi launch reads the host MCP inventory from the real ``$HOME``,
    so without this a developer's configured servers would change which
    ``mcp.json`` a test sees. Tests of that behavior request
    :func:`pi_host_mcp_servers` and point the inventory at a temporary home.

    :param request: Pytest request, inspected for the opt-in fixture.
    :param monkeypatch: Pytest monkeypatch fixture; restores the reader at teardown.
    :returns: None.
    """
    if "pi_host_mcp_servers" in request.fixturenames:
        return
    monkeypatch.setattr("omnigent.inner.pi_mcp._host_mcp_servers", list)


@pytest.fixture()
def untracked_cache_start() -> None:
    """Opt back in to the real :meth:`GitFilesystemRegistry.start`.

    Request this alongside the tests that exercise the optimization
    worker itself; :func:`_stub_untracked_cache_start` then leaves the
    method alone.

    :returns: None.
    """


@pytest.fixture(autouse=True)
def _stub_untracked_cache_start(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the git untracked-cache worker out of unrelated tests.

    :meth:`GitFilesystemRegistry.start` spawns a daemon thread that shells
    out to git. It lands at an unpredictable moment, so a test that swaps
    the process-global ``subprocess.run`` can record the worker's argv as
    one of its own calls and fail on an assertion about a wholly unrelated
    command. Stubbing the method by default removes the race for every
    such test; the worker's own tests request ``untracked_cache_start``.

    :param request: Pytest request, inspected for the opt-in fixture.
    :param monkeypatch: Pytest monkeypatch fixture; restores the method
        at teardown.
    :returns: None.
    """
    if "untracked_cache_start" in request.fixturenames:
        return
    monkeypatch.setattr(GitFilesystemRegistry, "start", lambda self: None)


@pytest.fixture(autouse=True)
def _isolate_origin_identity(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep debug-log workspace attribution off the network and out of later tests.

    Host startup and CLI server resolution probe a workspace-hosted server once
    when nothing records its workspace id. Unstubbed, that probe would consume a
    response a test scripted into a patched ``httpx.get`` (or hit the real host),
    and the published env would carry into later tests. The probe's own tests
    request ``origin_identity_probe``.

    :param request: Pytest request, inspected for the opt-in fixture.
    :param monkeypatch: Pytest monkeypatch fixture; restores the env and probe
        at teardown.
    :returns: None.
    """
    from omnigent import debug_logging

    monkeypatch.delenv(debug_logging.ORIGIN_WORKSPACE_ID_ENV_VAR, raising=False)
    monkeypatch.setattr(debug_logging, "_probed_workspace_ids", {})
    if "origin_identity_probe" in request.fixturenames:
        return
    monkeypatch.setattr(debug_logging, "_probe_workspace_id", lambda api_base: None)


@pytest.fixture(autouse=True)
def _isolate_databricks_org_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register the org pin with monkeypatch so direct os.environ writes are undone."""
    from omnigent.cli_auth import PINNED_DATABRICKS_ORG_ENV_VAR

    monkeypatch.setenv(PINNED_DATABRICKS_ORG_ENV_VAR, "")
    monkeypatch.delenv(PINNED_DATABRICKS_ORG_ENV_VAR)


@pytest.fixture(autouse=True)
def _restore_process_globals() -> Generator[None, None, None]:
    """Restore process-wide recursion limit, logger level, and OpenAI env vars after each test."""
    import logging

    from omnigent.runtime import telemetry as runtime_telemetry

    recursion_limit = sys.getrecursionlimit()
    omnigent_logger = logging.getLogger("omnigent")
    omnigent_logger_level = omnigent_logger.level
    server_telemetry_enabled = runtime_telemetry._server_telemetry_enabled
    openai_env = {k: os.environ.get(k) for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL")}
    try:
        yield
    finally:
        if sys.getrecursionlimit() != recursion_limit:
            sys.setrecursionlimit(recursion_limit)
        if omnigent_logger.level != omnigent_logger_level:
            omnigent_logger.setLevel(omnigent_logger_level)
        runtime_telemetry._server_telemetry_enabled = server_telemetry_enabled
        for key, value in openai_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture
def origin_identity_probe() -> None:
    """Opt in to the real workspace-id probe (see ``_isolate_origin_identity``)."""


@pytest.fixture(scope="session", autouse=True)
def cleanup_snapshot_failures(pytestconfig: pytest.Config) -> Generator[None, None, None]:
    """Give every xdist worker its own snapshot-failures directory.

    The pytest-playwright-visual-snapshot plugin ships a session-scoped
    autouse fixture of this same name that ``rmtree``s then ``mkdir``s a
    single static path (``playwright_visual_snapshot_failures_path``) at
    session start. That fixture runs in *every* pytest session — including
    the non-visual unit shards — and under ``-n`` all workers target the one
    path: the rmtree/mkdir sequence is non-atomic, so one worker's
    ``mkdir(exist_ok=True)`` re-raises ``FileExistsError`` when another
    worker deletes the dir in the window between them, and that fixture error
    cascades to every test on the worker. This override (a conftest fixture
    shadows the plugin fixture of the same name for the whole ``tests/`` tree)
    keys the leaf off ``PYTEST_XDIST_WORKER`` so no two workers ever touch the
    same directory — the race is gone by construction, with no retries or
    sleeps. The shared parent is only ever created (never deleted), so the
    plugin's delete-then-create-the-same-dir window cannot recur.

    Without xdist (the serial ``ui-snapshot.yml`` visual gate) the worker id
    is unset and the base path is used unchanged, so the committed snapshot
    layout and the CI artifact upload are unaffected.
    """
    import shutil

    from pytest_playwright_visual_snapshot.plugin import SnapshotPaths, _get_option

    root_dir = Path(pytestconfig.rootdir)  # type: ignore[arg-type]

    SnapshotPaths.snapshots_path = Path(
        _get_option(pytestconfig, "playwright_visual_snapshots_path", cast=str)
        or (root_dir / "__snapshots__")
    )

    base_failures_path = Path(
        _get_option(pytestconfig, "playwright_visual_snapshot_failures_path", cast=str)
        or (root_dir / "snapshot_failures")
    )
    # Per-worker leaf under xdist; the base path itself when run serially
    # (master process / no xdist), keeping non-xdist output identical.
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    failures_path = base_failures_path / worker if worker else base_failures_path
    SnapshotPaths.failures_path = failures_path

    # Only this worker's own leaf is ever removed, so the rmtree/mkdir pair is
    # uncontended; parents=True only creates the shared parent, never deletes it.
    shutil.rmtree(failures_path, ignore_errors=True)
    failures_path.mkdir(parents=True, exist_ok=True)

    yield


# Modules that cache one store per database URL; each has ``clear_store_cache``.
_DATABASE_STORE_CACHE_MODULES = (
    "omnigent.server.session_pull_requests",
    "omnigent.server.session_journal",
    "omnigent.server.workflows",
    "omnigent.stores.user_settings_store",
)


def _clear_cached_database_stores(
    database_uri: str, *, predicate: Callable[[object], bool] | None = None
) -> None:
    """Release store references before the test database's engine is disposed."""
    for name in _DATABASE_STORE_CACHE_MODULES:
        module = sys.modules.get(name)
        if module is not None:
            module.clear_store_cache(database_uri, predicate=predicate)


def _cached_database_uris() -> set[str]:
    """Return every database URL that the engine cache or a store cache still holds.

    A test that calls ``clear_engine_cache()`` empties only the engine cache, so the
    store caches can still hold an engine that the engine cache no longer lists.
    """
    with _engine_lock:
        database_uris = set(_engine_cache)
    for name in _DATABASE_STORE_CACHE_MODULES:
        module = sys.modules.get(name)
        if module is None:
            continue
        database_uris.update(module.cached_database_urls())
    return database_uris


_relative_sqlite_paths: WeakKeyDictionary[Engine, Path] = WeakKeyDictionary()
_relative_sqlite_paths_lock = threading.Lock()


@event.listens_for(Engine, "engine_connect")
def _record_relative_sqlite_path(connection: Connection) -> None:
    """Remember the opened file when a test uses a relative SQLite URL."""
    engine = connection.engine
    database = engine.url.database
    if (
        engine.dialect.name != "sqlite"
        or not database
        or database == ":memory:"
        or Path(database).is_absolute()
    ):
        return
    with _relative_sqlite_paths_lock:
        if engine in _relative_sqlite_paths:
            return
        # The driver knows the file's absolute path even if the test has changed directory.
        with contextlib.closing(connection.connection.cursor()) as cursor:
            cursor.execute("PRAGMA database_list")
            for _, name, filename in cursor.fetchall():
                if name == "main" and filename:
                    _relative_sqlite_paths[engine] = Path(filename).resolve()


def _release_test_databases(test_dir: Path) -> None:
    """Close the cached engines and stores for SQLite files inside ``test_dir``.

    The engine cache and the store caches are module-level and keyed by database
    URL, so without this they keep every database a test opened until the worker
    exits. Each engine's compiled-statement cache also holds a copy of the schema
    from its migration run, so a long run builds up millions of live objects, and
    every full garbage collection then pauses the worker for seconds.

    :param test_dir: The test's own ``tmp_path``; no other test uses files in it.
    """
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    root = test_dir.resolve()
    with _relative_sqlite_paths_lock:
        relative_paths = dict(_relative_sqlite_paths)

    def in_test_dir(database_uri: str, engines: list[Engine]) -> bool:
        try:
            url = make_url(database_uri)
        except ArgumentError:
            return False
        database = url.database
        if url.get_backend_name() != "sqlite" or not database or database == ":memory:":
            return False
        if Path(database).is_absolute():
            return Path(database).resolve().is_relative_to(root)
        matching_engines = [engine for engine in engines if engine.url == url]
        if matching_engines:
            return all(
                (path := relative_paths.get(engine)) is not None and path.is_relative_to(root)
                for engine in matching_engines
            )
        paths = {path for engine, path in relative_paths.items() if engine.url == url}
        if len(paths) > 1:
            return False
        path = next(iter(paths), Path(database).resolve())
        return path.is_relative_to(root)

    def store_engines(store: object) -> list[Engine]:
        candidates = [getattr(store, "engine", None), getattr(store, "_engine", None)]
        for name in ("_session", "_label_session"):
            candidates.append(getattr(getattr(store, name, None), "engine", None))
        return [engine for engine in candidates if isinstance(engine, Engine)]

    for database_uri in sorted(_cached_database_uris()):
        _clear_cached_database_stores(
            database_uri,
            predicate=lambda store, uri=database_uri: in_test_dir(uri, store_engines(store)),
        )
        with _engine_lock:
            engine = _engine_cache.get(database_uri)
            if engine is None or not in_test_dir(database_uri, [engine]):
                continue
            _engine_cache.pop(database_uri)
        engine.dispose()


@pytest.hookimpl(wrapper=True, specname="pytest_runtest_teardown")
def pytest_runtest_teardown_release_databases(item: pytest.Item) -> Generator[None, None, None]:
    """After a test's fixtures are torn down, release the databases in its ``tmp_path``.

    The ``db_uri`` fixture releases its own database. This also covers tests that
    open a database file in ``tmp_path`` directly, for example by building an app.
    """
    try:
        return (yield)
    finally:
        test_dir = (getattr(item, "funcargs", None) or {}).get("tmp_path")
        if isinstance(test_dir, Path):
            _release_test_databases(test_dir)


@pytest.fixture(scope="session")
def _worker_db_uri() -> Generator[str, None, None]:
    """
    Session-scoped database URI — one DB per xdist worker, migrated once.

    When ``OMNIGENT_TEST_DB_URI`` is set, creates one database per worker
    (``omnigent_test_w0``, ``omnigent_test_w1``, …), runs Alembic migrations
    exactly once per worker session, then tears the database down at the end.
    This avoids migrating hundreds of times — one migration run per worker
    instead of one per test.

    For SQLite nothing is created here; ``db_uri`` handles per-test files.
    """
    import re

    import sqlalchemy as _sa

    base_uri = os.environ.get("OMNIGENT_TEST_DB_URI", "")
    if not base_uri:
        yield ""
        return

    worker = os.environ.get("PYTEST_XDIST_WORKER", "w0")
    db_name = f"omnigent_test_{worker}"
    uri = re.sub(r"/[^/]*(\?.*)?$", f"/{db_name}", base_uri)

    root_engine = _sa.create_engine(base_uri, isolation_level="AUTOCOMMIT")
    dialect = root_engine.dialect.name
    with root_engine.connect() as conn:
        if dialect == "mysql":
            conn.execute(
                _sa.text(
                    f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            )
        elif dialect == "cockroachdb":
            conn.execute(_sa.text(f'DROP DATABASE IF EXISTS "{db_name}" CASCADE'))
            conn.execute(_sa.text(f'CREATE DATABASE "{db_name}"'))
        else:
            conn.execute(_sa.text(f'DROP DATABASE IF EXISTS "{db_name}"'))
            conn.execute(_sa.text(f'CREATE DATABASE "{db_name}"'))
    root_engine.dispose()

    engine = get_or_create_engine(uri)
    yield uri

    _clear_cached_database_stores(uri)
    with _engine_lock:
        _engine_cache.pop(uri, None)
    engine.dispose()

    root_engine2 = _sa.create_engine(base_uri, isolation_level="AUTOCOMMIT")
    with root_engine2.connect() as conn:
        if dialect == "mysql":
            conn.execute(_sa.text(f"DROP DATABASE IF EXISTS `{db_name}`"))
        elif dialect == "cockroachdb":
            conn.execute(_sa.text(f'DROP DATABASE IF EXISTS "{db_name}" CASCADE'))
        else:
            conn.execute(_sa.text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
    root_engine2.dispose()


@pytest.fixture(scope="session")
def _sqlite_db_template() -> Path | None:
    """Suites may supply a migrated SQLite snapshot; the default runs migrations."""
    return None


@pytest.fixture()
def db_uri(
    tmp_path: Path, _worker_db_uri: str, _sqlite_db_template: Path | None
) -> Generator[str, None, None]:
    """
    Per-test database URI.

    * **SQLite** (default): fresh file per test, optionally copied from
      a suite's migrated template. Engines and data remain fully isolated.
    * **Postgres / MySQL / CockroachDB** (``OMNIGENT_TEST_DB_URI`` set):
      reuses the session-scoped worker database and clears all non-alembic
      tables between tests so each test starts clean without re-migrating.
    """
    import sqlalchemy as _sa

    if not _worker_db_uri:
        # SQLite: per-test file.
        db_path = tmp_path / "test.db"
        if _sqlite_db_template is not None:
            shutil.copyfile(_sqlite_db_template, db_path)
        uri = f"sqlite:///{db_path}"
        engine = get_or_create_engine(uri)
        yield uri
        _clear_cached_database_stores(uri)
        with _engine_lock:
            _engine_cache.pop(uri, None)
        engine.dispose()
        return

    engine = get_or_create_engine(_worker_db_uri)
    dialect = engine.dialect.name
    tables = [t for t in _sa.inspect(engine).get_table_names() if t != "alembic_version"]
    # No FK constraints exist (dropped in p1a2b3c4d5e6) so no need to toggle
    # FOREIGN_KEY_CHECKS — one less round-trip per test on MySQL.
    if dialect == "cockroachdb":
        from sqlalchemy.orm import Session

        from omnigent.db.utils import make_named_managed_session_maker, run_write_transaction

        def clear_tables(session: Session) -> None:
            # DELETE avoids schema changes; replay all deletes if the transaction aborts.
            for table in tables:
                session.execute(_sa.text(f'DELETE FROM "{table}"'))

        session_maker = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.test_database", reuse_shared_reads=False
        )
        run_write_transaction(session_maker, "clear_tables", clear_tables)
    else:
        with engine.begin() as conn:
            for table in tables:
                q = f"`{table}`" if dialect == "mysql" else f'"{table}"'
                conn.execute(_sa.text(f"TRUNCATE TABLE {q}"))
    yield _worker_db_uri


@pytest.fixture()
def lowered_idle_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Lower the terminal-idle thresholds so watcher tests don't burn
    ten real seconds per assertion.

    Mirrors :class:`tests.inner.test_terminal.TestTerminalIdleNotifications.setUp`
    from the legacy class-based suite. Defaults marker substrings
    to empty so tests that don't exercise the marker track see
    pure diff semantics regardless of the production list — tests
    that DO exercise markers can override locally with another
    ``monkeypatch.setattr``.

    Shared between ``tests/inner/test_terminal.py`` (threaded /
    asyncio watcher mechanics) and
    ``tests/tools/builtins/test_sys_terminal.py`` (AP-side
    ``notify_when_idle`` end-to-end). Promoted to root conftest
    rather than duplicated per file so the threshold values stay
    in lockstep — a future tuning change touches one location.

    :param monkeypatch: Pytest's monkeypatch fixture; auto-restores
        the original constants at teardown.
    """
    from omnigent.inner import terminal as terminal_module

    monkeypatch.setattr(terminal_module, "_IDLE_THRESHOLD_SECONDS", 0.4)
    monkeypatch.setattr(terminal_module, "_IDLE_POLL_INTERVAL_SECONDS", 0.1)
    monkeypatch.setattr(terminal_module, "_IDLE_MARKER_SUBSTRINGS", [])
    monkeypatch.setattr(terminal_module, "_IDLE_MARKER_THRESHOLD_SECONDS", 0.4)
