"""Provider-neutral usage limits read by asking each CLI for its own usage.

Claude answers ``get_usage``, Codex answers ``account/rateLimits/read``, and
Antigravity reports ``/usage``. Each CLI uses its own login, so Omnigent never
reads a token or the Keychain. Readings are reduced to an allowlist of
windows before they leave this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import shutil
import signal
import sys
import tempfile
import time
from asyncio import create_subprocess_exec, timeout
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from omnigent._platform import IS_WINDOWS
from omnigent.inner._proc import kill_tree, remember_process_group, spawn_kwargs

_LOGGER = logging.getLogger(__name__)

CLAUDE_PROBE_SECONDS = 30.0
CODEX_PROBE_SECONDS = 15.0
CACHE_SECONDS = 300.0
FAILURE_BACKOFF_SECONDS = 300.0
# After an answer the CLI may exit on its own; then its process group is killed.
_EXIT_GRACE_SECONDS = 5.0
_REAP_SECONDS = 1.0
MODEL_WINDOWS_MAX = 8
LABEL_MAX_CHARS = 64
# Initialize responses list commands and models; allow lines far above 64 KiB.
_STREAM_LIMIT_BYTES = 16 * 1024 * 1024
_SESSION_MINUTES = 5 * 60
_WEEK_MINUTES = 7 * 24 * 60
_MONTH_MINUTES = 30 * 24 * 60

# No tools, MCP servers, hooks, settings files, slash commands or saved session.
CLAUDE_PROBE_ARGS = (
    "--output-format",
    "stream-json",
    "--input-format",
    "stream-json",
    "--verbose",
    "--tools",
    "",
    "--strict-mcp-config",
    "--mcp-config",
    '{"mcpServers":{}}',
    "--settings",
    '{"disableAllHooks":true}',
    "--setting-sources",
    "",
    "--disable-slash-commands",
    "--no-session-persistence",
)
CODEX_PROBE_ARGS = ("-s", "read-only", "-a", "never", "app-server")

Provider = Literal["claude", "codex"]
WindowKind = Literal["session", "weekly", "weekly_model", "monthly"]
_AG_BUCKETS = {"gemini": "gemini", "3p": "claude-gpt"}
_AG_WINDOWS: dict[str, tuple[WindowKind, str, int]] = {
    "5h": ("session", "5h", _SESSION_MINUTES),
    "weekly": ("weekly", "7d", _WEEK_MINUTES),
}
_AG_COUNTERS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)
_AG_SIGN_IN = (
    b"please sign in",
    b"authentication required",
    b"not authenticated",
    b"sign in to view",
)
_AG_USAGE_TEMP_PREFIX = "omnigent-ag-usage-"
_STALE_AG_USAGE_SECONDS = 3600.0
_SCRATCH_CLEANUP_ATTEMPTS = 5
_SCRATCH_CLEANUP_DELAY_S = 0.2
# The supervisor inherits the captured pipes. Its control pipe keeps the process
# group rooted while a descendant holds either output pipe open.
_AG_SUPERVISOR = """
import os, subprocess, sys
status_file = os.environ.pop("_AG_STATUS_FILE", None)
if sys.stdin.buffer.read(1) != b'1':
    sys.exit(1)
try:
    code = subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
except OSError:
    code = 127
if status_file:
    try:
        tmp = f"{status_file}.tmp"
        with open(tmp, "w", encoding="ascii") as fh:
            fh.write(str(code))
        os.replace(tmp, status_file)
    except OSError:
        code = 1
os.close(1)
os.close(2)
sys.stdin.buffer.read()
sys.exit(code)
"""


def _unique_ag_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ProbeError("parse_error")
    return fields


class UsageWindow(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: WindowKind
    label: str = Field(min_length=1, max_length=LABEL_MAX_CHARS)
    percent_used: float = Field(ge=0, le=100, allow_inf_nan=False)
    resets_at: datetime | None = None
    window_minutes: int | None = Field(default=None, gt=0)


class AccountUsage(BaseModel):
    """One account's usage snapshot; never carries identity or credentials.

    ``stale`` is the last successful reading after a later probe failed.
    ``observed_at`` is when that reading was taken.
    """

    model_config = ConfigDict(strict=True, extra="forbid")

    provider: Provider | Literal["antigravity"]
    account: str
    status: Literal["available", "stale", "unavailable"] = "unavailable"
    windows: list[UsageWindow] = Field(default_factory=list)
    observed_at: datetime | None = None


class ProbeError(Exception):
    """The CLI could not report usage; the message never carries CLI output."""


def _percent(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return min(100.0, max(0.0, float(value)))


def _iso_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _epoch_time(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _label(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    label = value.strip()
    if not label or len(label) > LABEL_MAX_CHARS or not label.isprintable():
        return None
    return label


def _snapshot(
    provider: Provider, account: str, windows: list[UsageWindow], observed_at: datetime
) -> AccountUsage:
    if not windows:
        return AccountUsage(provider=provider, account=account)
    return AccountUsage(
        provider=provider,
        account=account,
        status="available",
        windows=windows,
        observed_at=observed_at,
    )


def normalize_claude_usage(account: str, response: object, observed_at: datetime) -> AccountUsage:
    """Reduce a Claude ``get_usage`` response; percentages are already 0-100."""
    if not isinstance(response, dict) or response.get("rate_limits_available") is not True:
        return AccountUsage(provider="claude", account=account)
    limits = response.get("rate_limits")
    if not isinstance(limits, dict):
        return AccountUsage(provider="claude", account=account)
    windows: list[UsageWindow] = []
    for key, kind, label, minutes in (
        ("five_hour", "session", "5-hour", _SESSION_MINUTES),
        ("seven_day", "weekly", "Weekly", _WEEK_MINUTES),
    ):
        window = limits.get(key)
        used = _percent(window.get("utilization")) if isinstance(window, dict) else None
        if isinstance(window, dict) and used is not None:
            windows.append(
                UsageWindow(
                    kind=kind,
                    label=label,
                    percent_used=used,
                    resets_at=_iso_time(window.get("resets_at")),
                    window_minutes=minutes,
                )
            )
    scoped = limits.get("model_scoped")
    for entry in scoped if isinstance(scoped, list) else []:
        if sum(w.kind == "weekly_model" for w in windows) >= MODEL_WINDOWS_MAX:
            break
        if not isinstance(entry, dict):
            continue
        label = _label(entry.get("display_name"))
        used = _percent(entry.get("utilization"))
        if label is not None and used is not None:
            windows.append(
                UsageWindow(
                    kind="weekly_model",
                    label=label,
                    percent_used=used,
                    resets_at=_iso_time(entry.get("resets_at")),
                    window_minutes=_WEEK_MINUTES,
                )
            )
    return _snapshot("claude", account, windows, observed_at)


def _codex_kind(minutes: int) -> WindowKind:
    if minutes >= _MONTH_MINUTES:
        return "monthly"
    return "weekly" if minutes >= _WEEK_MINUTES else "session"


def _codex_label(kind: WindowKind, minutes: int) -> str:
    if kind == "session":
        return "5-hour" if minutes == _SESSION_MINUTES else "Session"
    return "Weekly" if kind == "weekly" else "Monthly"


def normalize_codex_rate_limits(
    account: str, result: object, observed_at: datetime
) -> AccountUsage:
    """Reduce an ``account/rateLimits/read`` result.

    ``primary`` and ``secondary`` are positions, not durations: some plans
    report a weekly ``primary``, so windows are classified by their length.
    """
    snapshot = None
    if isinstance(result, dict):
        by_limit = result.get("rateLimitsByLimitId")
        snapshot = by_limit.get("codex") if isinstance(by_limit, dict) else None
        if snapshot is None:
            snapshot = result.get("rateLimits")
    # Model-specific buckets are not the account's main allowance.
    if not isinstance(snapshot, dict) or snapshot.get("limitId") not in (None, "codex"):
        return AccountUsage(provider="codex", account=account)
    windows: list[UsageWindow] = []
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if not isinstance(window, dict) or (used := _percent(window.get("usedPercent"))) is None:
            continue
        minutes = window.get("windowDurationMins")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
            continue
        kind = _codex_kind(minutes)
        windows.append(
            UsageWindow(
                kind=kind,
                label=_codex_label(kind, minutes),
                percent_used=used,
                resets_at=_epoch_time(window.get("resetsAt")),
                window_minutes=minutes,
            )
        )
    individual = snapshot.get("individualLimit")
    remaining = (
        _percent(individual.get("remainingPercent")) if isinstance(individual, dict) else None
    )
    if isinstance(individual, dict) and remaining is not None:
        windows.append(
            UsageWindow(
                kind="monthly",
                label="Monthly credit limit",
                percent_used=100.0 - remaining,
                resets_at=_epoch_time(individual.get("resetsAt")),
            )
        )
    return _snapshot("codex", account, windows, observed_at)


async def _read_message(
    stdout: asyncio.StreamReader, matches: Callable[[dict[str, object]], bool]
) -> dict[str, object]:
    while True:
        line = await stdout.readline()
        if not line:
            raise ProbeError("CLI exited before answering")
        with contextlib.suppress(ValueError):
            message = json.loads(line)
            if isinstance(message, dict) and matches(message):
                return message


async def _write_line(proc: asyncio.subprocess.Process, message: dict[str, object]) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(message).encode() + b"\n")
    await proc.stdin.drain()


async def _stop(proc: asyncio.subprocess.Process, *, graceful: bool, deadline: float) -> None:
    """After an answer, let the CLI exit on closed stdin; then kill its process group.

    Helpers the CLI started can hold stdout open after it exits, so no wait
    here depends on the pipes closing.
    """
    if proc.stdin is not None and not proc.stdin.is_closing():
        proc.stdin.close()
    if graceful:
        # ``returncode`` is set when the CLI exits, even while helpers hold its pipes.
        loop = asyncio.get_running_loop()
        exit_deadline = min(deadline, loop.time() + _EXIT_GRACE_SECONDS)
        while proc.returncode is None:
            remaining = exit_deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.05, remaining))
    # The probe leads its own session, so its pid is also its process group id.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=_REAP_SECONDS)


async def _spawn(command: str, args: tuple[str, ...], env: Mapping[str, str], cwd: str):
    return await asyncio.create_subprocess_exec(
        command,
        *args,
        cwd=cwd,
        env=dict(env),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=_STREAM_LIMIT_BYTES,
        start_new_session=True,
    )


async def _claude_control(
    proc: asyncio.subprocess.Process, request_id: str, request: dict[str, object]
) -> object:
    await _write_line(
        proc, {"type": "control_request", "request_id": request_id, "request": request}
    )
    assert proc.stdout is not None
    message = await _read_message(
        proc.stdout,
        lambda m: (
            m.get("type") == "control_response"
            and isinstance(m.get("response"), dict)
            and m["response"].get("request_id") == request_id
        ),
    )
    response = message["response"]
    assert isinstance(response, dict)
    if response.get("subtype") != "success":
        raise ProbeError(f"{request['subtype']} failed")
    return response.get("response")


def claude_probe_environment(config_dir: str | None) -> dict[str, str]:
    """Return the environment that selects one Claude login and no extras."""
    env = os.environ.copy()
    if config_dir is None:
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = config_dir
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        env.pop("CLAUDE_SECURESTORAGE_CONFIG_DIR", None)
    # With this kill-switch the CLI only replays its own usage cache, which can be missing or old.
    env.pop("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", None)
    env.update(
        ENABLE_CLAUDEAI_MCP_SERVERS="false",
        CLAUDE_CODE_AUTO_CONNECT_IDE="0",
        CLAUDE_CODE_IDE_SKIP_AUTO_INSTALL="1",
    )
    return env


async def probe_claude(account: str, config_dir: str | None, command: str | None) -> AccountUsage:
    """Ask the Claude CLI for one login's usage without sending a prompt."""
    if command is None:
        raise ProbeError("claude not found")
    deadline = asyncio.get_running_loop().time() + CLAUDE_PROBE_SECONDS
    with tempfile.TemporaryDirectory(prefix="omnigent-usage-") as cwd:
        proc = await _spawn(command, CLAUDE_PROBE_ARGS, claude_probe_environment(config_dir), cwd)
        answered = False
        try:
            async with asyncio.timeout_at(deadline):
                await _claude_control(proc, "usage_init", {"subtype": "initialize", "hooks": None})
                observed_at = datetime.now(UTC)
                response = await _claude_control(
                    proc, "usage_read", {"subtype": "get_usage", "skip_behaviors": True}
                )
            answered = True
        finally:
            await _stop(proc, graceful=answered, deadline=deadline)
    return normalize_claude_usage(account, response, observed_at)


async def _codex_request(
    proc: asyncio.subprocess.Process, request_id: int, method: str, params: object
) -> object:
    await _write_line(proc, {"id": request_id, "method": method, "params": params})
    assert proc.stdout is not None
    message = await _read_message(
        proc.stdout, lambda m: m.get("id") == request_id and "method" not in m
    )
    if "error" in message:
        raise ProbeError(f"{method} failed")
    return message.get("result")


async def probe_codex(account: str, codex_home: str | None, command: str | None) -> AccountUsage:
    """Ask ``codex app-server`` for one home's rate limits."""
    if command is None:
        raise ProbeError("codex not found")
    deadline = asyncio.get_running_loop().time() + CODEX_PROBE_SECONDS
    env = os.environ.copy()
    if codex_home is not None:
        env["CODEX_HOME"] = codex_home
    with tempfile.TemporaryDirectory(prefix="omnigent-usage-") as cwd:
        proc = await _spawn(command, CODEX_PROBE_ARGS, env, cwd)
        answered = False
        try:
            async with asyncio.timeout_at(deadline):
                await _codex_request(
                    proc,
                    1,
                    "initialize",
                    {"clientInfo": {"name": "omnigent", "version": "0.1"}},
                )
                await _write_line(proc, {"method": "initialized"})
                observed_at = datetime.now(UTC)
                result = await _codex_request(proc, 2, "account/rateLimits/read", None)
            answered = True
        finally:
            await _stop(proc, graceful=answered, deadline=deadline)
    return normalize_codex_rate_limits(account, result, observed_at)


def normalize_antigravity_usage(raw: bytes, observed_at: datetime) -> list[AccountUsage]:
    """Allow only the four official windows from a successful zero-token quota command."""
    try:
        response = json.loads(raw, object_pairs_hook=_unique_ag_fields)
    except (ValueError, RecursionError):
        raise ProbeError("parse_error") from None
    if not isinstance(response, dict) or response.get("status") != "SUCCESS":
        raise ProbeError("parse_error")
    meter = response.get("usage")
    turns = response.get("num_turns")
    if (
        type(turns) is not int
        or not isinstance(meter, dict)
        or not all(k in meter for k in _AG_COUNTERS)
    ):
        raise ProbeError("parse_error")
    if turns != 0 or any(
        type(value) is not int or value != 0
        for name, value in meter.items()
        if name.endswith("_tokens")
    ):
        raise ProbeError("nonzero_tokens")
    command = response.get("command")
    if (
        response.get("conversation_id") != ""
        or not isinstance(command, dict)
        or command.get("name") != "usage"
    ):
        raise ProbeError("parse_error")
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise ProbeError("parse_error")
    windows: dict[str, list[UsageWindow]] = {account: [] for account in _AG_BUCKETS.values()}
    seen: set[str] = set()
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            raise ProbeError("parse_error")
        for bucket in group["buckets"]:
            window_id = bucket.get("id") if isinstance(bucket, dict) else None
            if not isinstance(window_id, str):
                raise ProbeError("parse_error")
            prefix, _, raw_window = window_id.partition("-")
            if prefix not in _AG_BUCKETS or raw_window not in _AG_WINDOWS:
                continue
            kind, label, minutes = _AG_WINDOWS[raw_window]
            if window_id in seen or bucket.get("window") != raw_window:
                raise ProbeError("parse_error")
            seen.add(window_id)
            if bucket.get("disabled") is True:
                continue
            fraction = bucket.get("remaining_fraction")
            if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                raise ProbeError("parse_error")
            raw_reset = bucket.get("reset_time")
            reset = _iso_time(raw_reset)
            if reset is None and (raw_reset is not None or fraction != 1):
                raise ProbeError("parse_error")
            if reset is not None and reset.year < 2000:
                if fraction != 1:
                    continue
                reset = None
            windows[_AG_BUCKETS[prefix]].append(
                UsageWindow(
                    kind=kind,
                    label=label,
                    percent_used=round((1.0 - fraction) * 100, 4),
                    resets_at=reset,
                    window_minutes=minutes,
                )
            )
    return [
        AccountUsage(
            provider="antigravity",
            account=account,
            status="available",
            windows=reading,
            observed_at=observed_at,
        )
        for account, reading in windows.items()
    ]


def antigravity_usage_command() -> str | None:
    """Use the vendor install location, independent of session routing on PATH."""
    if IS_WINDOWS:
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        binary = local / "agy" / "bin" / "agy.exe"
    else:
        binary = Path.home() / ".local" / "bin" / "agy"
    return str(binary) if binary.is_file() else None


def _antigravity_usage_environment(scratch: Path) -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "AGY_LLM_GATEWAY_URL",
    ):
        env.pop(name, None)
    if IS_WINDOWS:
        opener_names = ("rundll32.cmd", "explorer.cmd")
        script = "@exit /b 1\n"
    else:
        opener_names = (
            "open",
            "xdg-open",
            "x-www-browser",
            "www-browser",
            "sensible-browser",
            "gnome-open",
            "kde-open",
            "wslview",
        )
        script = "#!/bin/sh\nexit 1\n"
    for name in opener_names:
        shim = scratch / name
        shim.write_text(script, encoding="ascii")
        shim.chmod(0o700)
    path_key = (
        next((key for key in env if key.upper() == "PATH"), "PATH") if IS_WINDOWS else "PATH"
    )
    env[path_key] = os.pathsep.join((str(scratch), env.get(path_key, os.defpath)))
    env.update(
        NO_BROWSER="1", BROWSER=str(scratch / opener_names[0]), AGY_CLI_DISABLE_AUTO_UPDATE="true"
    )
    return env


def _sweep_stale_ag_usage_dirs(base: Path | None = None, *, now: float | None = None) -> None:
    """Remove abandoned Antigravity probe dirs older than an hour, never other paths."""
    root = Path(tempfile.gettempdir()) if base is None else base
    cutoff = (time.time() if now is None else now) - _STALE_AG_USAGE_SECONDS
    try:
        with os.scandir(root) as iterator:
            entries = list(iterator)
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(_AG_USAGE_TEMP_PREFIX):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                continue
        except OSError:
            continue
        with contextlib.suppress(OSError):
            shutil.rmtree(Path(entry.path))


async def _cleanup_ag_usage_scratch(
    path: Path, *, remove: Callable[[Path], None] | None = None
) -> None:
    """Delete one probe scratch dir, retrying while a killed process releases handles."""
    remover = shutil.rmtree if remove is None else remove
    for attempt in range(_SCRATCH_CLEANUP_ATTEMPTS):
        try:
            remover(path)
        except FileNotFoundError:
            return
        except OSError:
            if attempt + 1 >= _SCRATCH_CLEANUP_ATTEMPTS:
                _LOGGER.warning(
                    "Antigravity usage scratch directory was not removed after retries"
                )
                return
            await asyncio.sleep(_SCRATCH_CLEANUP_DELAY_S)
        else:
            return


async def probe_antigravity(
    command: str | None, *, timeout_s: float = 20.0, max_output_bytes: int = 262_144
) -> list[AccountUsage]:
    """Use the local login and keep the CLI output and private log inside this probe."""
    if command is None:
        raise ProbeError("unsupported")

    stdout, stderr = bytearray(), bytearray()

    async def read_capped(stream: asyncio.StreamReader, destination: bytearray) -> None:
        while chunk := await stream.read(min(max_output_bytes + 1, 65536)):
            if len(stdout) + len(stderr) + len(chunk) > max_output_bytes:
                raise ProbeError("parse_error")
            destination.extend(chunk)

    def signed_out() -> bool:
        output = (stdout + stderr).lower()
        return any(marker in output for marker in _AG_SIGN_IN)

    returncode: int | None = None
    scratch: Path | None = None
    try:
        _sweep_stale_ag_usage_dirs()
        scratch = Path(tempfile.mkdtemp(prefix=_AG_USAGE_TEMP_PREFIX))
        env = _antigravity_usage_environment(scratch)
        status_file = scratch / "supervisor.code"
        if not IS_WINDOWS:
            env["_AG_STATUS_FILE"] = str(status_file)
        async with timeout(timeout_s):
            proc = await create_subprocess_exec(
                sys.executable,
                "-I",
                "-c",
                _AG_SUPERVISOR,
                command,
                "--log-file",
                str(scratch / "usage.log"),
                "--print",
                "/usage",
                "--output-format",
                "json",
                cwd=str(scratch),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **spawn_kwargs(),
            )
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            job = None
            readers = (
                asyncio.create_task(read_capped(proc.stdout, stdout)),
                asyncio.create_task(read_capped(proc.stderr, stderr)),
            )
            try:
                if IS_WINDOWS:
                    from omnigent.inner.windows_jobobject_sandbox import (
                        create_kill_on_close_job,
                    )

                    job = create_kill_on_close_job(proc.pid)
                    if job is None:
                        raise ProbeError("unsupported")
                else:
                    remember_process_group(proc)
                proc.stdin.write(b"1")
                await proc.stdin.drain()
                await asyncio.gather(*readers)
                if IS_WINDOWS:
                    proc.stdin.close()
                    await proc.wait()
                    returncode = proc.returncode
                elif status_file.is_file():
                    with contextlib.suppress(ValueError):
                        returncode = int(status_file.read_text(encoding="ascii").strip())
            finally:
                # Signal the verified group or close the job synchronously before any await
                # in finally so a second cancellation cannot skip process cleanup.
                deadline = time.monotonic() + _REAP_SECONDS
                if job is not None:
                    job.close()
                elif IS_WINDOWS:
                    if proc.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                    proc.stdin.close()
                else:
                    if proc.returncode is None:
                        with contextlib.suppress(ProcessLookupError, PermissionError):
                            if os.getpgid(proc.pid) == proc.pid:
                                os.killpg(proc.pid, signal.SIGKILL)
                    proc.stdin.close()
                for reader in readers:
                    reader.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
                if job is not None or IS_WINDOWS:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(proc.wait(), timeout=_REAP_SECONDS)
                else:
                    remaining = max(0.0, deadline - time.monotonic())
                    with contextlib.suppress(TimeoutError, PermissionError):
                        await asyncio.wait_for(
                            asyncio.to_thread(kill_tree, proc), timeout=remaining
                        )
                    remaining = max(0.0, deadline - time.monotonic())
                    if proc.returncode is None:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(proc.wait(), timeout=remaining)
    except TimeoutError:
        # Some CLI versions print the sign-in prompt and wait despite closed stdin.
        raise ProbeError("signed_out" if signed_out() else "timeout") from None
    except (OSError, NotImplementedError):
        raise ProbeError("unsupported") from None
    finally:
        if scratch is not None:
            await _cleanup_ag_usage_scratch(scratch)
    if returncode == 0:
        try:
            return normalize_antigravity_usage(bytes(stdout), datetime.now(UTC))
        except ProbeError as exc:
            if str(exc) == "nonzero_tokens":
                raise
    failure = (stdout + stderr).lower()
    if signed_out():
        raise ProbeError("signed_out")
    if returncode == 127 or any(
        marker in failure for marker in (b"unknown flag", b"unknown option", b"unknown command")
    ):
        raise ProbeError("unsupported")
    raise ProbeError("parse_error")


@dataclass
class _Slot:
    reading: AccountUsage | None = None
    last_good: AccountUsage | None = None
    checked: float | None = None
    task: asyncio.Task[AccountUsage] | None = None


class UsageCache:
    """Reuse each account's reading for five minutes, and back off after failure.

    Concurrent readers of one account share a single in-flight probe. A failed
    probe serves the last good reading as ``stale`` until the back-off ends.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._slots: dict[tuple[str, ...], _Slot] = {}

    async def read(
        self,
        key: tuple[str, ...],
        unavailable: AccountUsage,
        probe: Callable[[], Awaitable[AccountUsage]],
    ) -> AccountUsage:
        slot = self._slots.setdefault(key, _Slot())
        if slot.reading is not None and slot.checked is not None:
            hold = CACHE_SECONDS if slot.reading.status == "available" else FAILURE_BACKOFF_SECONDS
            if self._clock() - slot.checked < hold:
                return slot.reading
        if slot.task is None:
            slot.task = asyncio.ensure_future(self._refresh(slot, unavailable, probe))
        # A caller that gives up must not cancel the probe other callers share.
        return await asyncio.shield(slot.task)

    async def _refresh(
        self,
        slot: _Slot,
        unavailable: AccountUsage,
        probe: Callable[[], Awaitable[AccountUsage]],
    ) -> AccountUsage:
        try:
            reading = await probe()
        # Malformed answers raise KeyError/TypeError; none may break the host reply.
        except (OSError, TimeoutError, ProbeError, ValueError, KeyError, TypeError):
            reading = unavailable
        finally:
            slot.task = None
        if reading.status == "available":
            slot.last_good = reading
        elif slot.last_good is not None:
            reading = slot.last_good.model_copy(update={"status": "stale"})
        slot.reading = reading
        slot.checked = self._clock()
        return reading


_CACHE = UsageCache()


async def read_usage_limits(
    providers: tuple[Provider, ...] = ("claude", "codex"), cache: UsageCache | None = None
) -> list[AccountUsage]:
    """Read this host's Claude and Codex logins in parallel."""
    cache = cache or _CACHE
    reads: list[Awaitable[AccountUsage]] = []
    if "claude" in providers:
        claude = shutil.which("claude")
        folder = os.environ.get("CLAUDE_CONFIG_DIR") or None
        reads.append(
            cache.read(
                ("claude", "default", folder or ""),
                AccountUsage(provider="claude", account="default"),
                lambda: probe_claude("default", folder, claude),
            )
        )
    if "codex" in providers:
        codex = shutil.which("codex")
        home = os.environ.get("CODEX_HOME") or None
        reads.append(
            cache.read(
                ("codex", "default", home or ""),
                AccountUsage(provider="codex", account="default"),
                lambda: probe_codex("default", home, codex),
            )
        )
    return list(await asyncio.gather(*reads))


def main() -> None:
    """Print this host's sanitized readings, for checking accounts by hand."""
    readings = asyncio.run(read_usage_limits())
    print(json.dumps([reading.model_dump(mode="json") for reading in readings], indent=2))


if __name__ == "__main__":
    main()
