"""The host load CLI reads only its local file and always emits schema 1."""

import errno
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.host.load_level import utc_iso
from omnigent.util.atomic_json import atomic_write_json


@pytest.mark.parametrize(
    "state",
    [
        "fresh",
        "transient-failure",
        "missing",
        "malformed",
        "warmup",
        "stale",
        "unknown",
        "bad-time",
        "bad-cores",
        "future",
        "bad-lines",
        "bad-level",
    ],
)
def test_host_load_contract(state: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    now = time.time()
    path = tmp_path / "run" / "host-load.json"
    payload = {
        "schema_version": 2,
        "schema": 2,
        "host_id": "host_a",
        "sampled_at": utc_iso(now),
        "reading_at": utc_iso(now),
        "cpu_count": 24,
        "cpu_pct": {"10s": 92.0, "60s": 88.5},
        "load1": 96.0,
        "load_equiv": 96.0,
        "estimate": False,
        "load_per_core": 4.0,
        "mem_pct": 50.0,
        "level_basis": "load",
        "level": "heavy_hold",
        "reason": "load",
        "since": utc_iso(now - 60),
        "lines": {"heavy": 4.0, "new_session": 5.0},
        "cpu_lines": {"heavy": 85.0, "new_session": 95.0},
        "lines_synced_at": None,
        "gpu": None,
        "user_idle_s": 5.0,
        "active_cpu_share": 50.0,
        "presence": {
            "state": "active",
            "since": utc_iso(now - 60),
            "reading_at": utc_iso(now),
            "signals": {
                "user_idle_s": 5.0,
                "display_required": False,
                "session_locked": False,
                "live_play": False,
                "live_play_reason": None,
            },
        },
        "memory_pressure": {
            "grade": "none",
            "source": "macos_kernel",
            "reading_at": utc_iso(now),
            "macos_level": 1,
            "psi_some_avg60": None,
            "psi_full_avg60": None,
            "commit_pct": None,
            "swapout_per_s": 0.0,
            "swap_used_pct": 12.5,
        },
        "path": str(path),
    }
    if state == "warmup":
        payload.update(
            reading_at=None, load1=None, load_equiv=None, load_per_core=None, level="unknown"
        )
    elif state == "transient-failure":
        payload.update(cpu_count=None, load1=None, load_equiv=None, load_per_core=None)
        payload["reading_at"] = utc_iso(now - 60)
    elif state == "stale":
        payload["reading_at"] = utc_iso(now - 200)
    elif state == "unknown":
        payload["level"] = "unknown"
    elif state == "bad-time":
        payload["sampled_at"] = "invalid"
    elif state == "bad-cores":
        payload["cpu_count"] = True
    elif state == "future":
        payload["reading_at"] = utc_iso(now + 60)
    elif state == "bad-lines":
        payload["lines"] = {"heavy": 5, "new_session": 4}
    elif state == "bad-level":
        payload["level"] = []
    if state not in {"missing", "malformed"}:
        atomic_write_json(path, payload)
    elif state == "malformed":
        path.parent.mkdir()
        path.write_text("{")
    result = CliRunner().invoke(cli, ["host", "load", "--json"])
    fresh = state in {"fresh", "transient-failure"}
    assert result.exit_code == (0 if fresh else 3), result.output
    decoded = json.loads(result.output)
    assert decoded.keys() == payload.keys()
    assert decoded["level"] == ("heavy_hold" if fresh else "unknown")
    assert decoded["path"] == str(path)
    if state == "fresh":
        assert decoded == payload


def test_host_load_text_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    result = CliRunner().invoke(cli, ["host", "load"])
    assert result.exit_code == 3
    assert "level: unknown" in result.output


@pytest.mark.parametrize(
    "args", [["host", "load", "--json"], ["host", "load"]], ids=["json", "text"]
)
@pytest.mark.parametrize(
    "exc",
    [
        BrokenPipeError("broken pipe"),
        OSError(errno.EINVAL, "Invalid argument"),
        OSError(errno.EPIPE, "Broken pipe"),
    ],
    ids=["broken-pipe", "einval", "epipe"],
)
def test_host_load_broken_stdout_exits_quietly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], exc: OSError
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))

    def fail_echo(*_args: object, **_kwargs: object) -> None:
        raise exc

    monkeypatch.setattr(click, "echo", fail_echo)
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.output == ""


def test_host_load_unrelated_oserror_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))

    def fail_echo(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EIO, "input/output error")

    monkeypatch.setattr(click, "echo", fail_echo)
    result = CliRunner().invoke(cli, ["host", "load", "--json"])
    assert isinstance(result.exception, OSError)
    assert result.exception.errno == errno.EIO


def _clean_subprocess_env(data_dir: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"OMNIGENT", "OMNIGENT_RUNNER_ID", "OMNIGENT_SESSION_ID"}
    }
    env["OMNIGENT_DATA_DIR"] = str(data_dir)
    env["OMNIGENT_NO_UPDATE_CHECK"] = "1"
    return env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX closed-pipe SIGPIPE/EPIPE probe")
def test_host_load_closed_pipe_exits_quietly_through_shutdown(tmp_path: Path) -> None:
    """Real closed stdout pipe exits 1 with empty stderr and no crash report."""
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from omnigent.cli import main; "
                "sys.argv = ['omnigent', 'host', 'load', '--json']; main()",
            ],
            stdin=subprocess.DEVNULL,
            stdout=write_fd,
            stderr=subprocess.PIPE,
            text=True,
            env=_clean_subprocess_env(tmp_path),
            timeout=30,
        )
    finally:
        os.close(write_fd)

    assert proc.returncode == 1
    assert proc.stderr == ""
    assert not list((tmp_path / "crashes").glob("crash-*.md"))


def test_host_load_windows_nul_eof_einval_exits_quietly_through_shutdown(
    tmp_path: Path,
) -> None:
    """Real main() + click.echo flush raising EINVAL under Windows NUL/EOF exits quietly."""
    marker = tmp_path / "browser-opened"
    script = textwrap.dedent(
        f"""
        import ctypes, errno, io, sys, types, webbrowser
        from pathlib import Path
        from omnigent.cli import main

        class _FailingRaw(io.RawIOBase):
            def writable(self) -> bool:
                return True

            def write(self, _b: object) -> int:
                raise OSError(errno.EINVAL, "Invalid argument")

        class _FakeNulStdin(io.StringIO):
            def isatty(self) -> bool:
                return True

            def fileno(self) -> int:
                return 0

        class _FakeNulStderr:
            def __init__(self, wrapped: object) -> None:
                self._wrapped = wrapped

            def isatty(self) -> bool:
                return True

            def fileno(self) -> int:
                return 2

            def __getattr__(self, name: str) -> object:
                return getattr(self._wrapped, name)

        class _FakeGetConsoleMode:
            argtypes: list[object] = []
            restype: object = None

            def __call__(self, _handle: ctypes.c_void_p, _mode_ptr: object) -> int:
                return 0

        sys.platform = "win32"
        sys.modules["msvcrt"] = types.SimpleNamespace(get_osfhandle=lambda fd: 100 + fd)
        ctypes.WinDLL = lambda *_a, **_k: types.SimpleNamespace(
            GetConsoleMode=_FakeGetConsoleMode()
        )
        webbrowser.open = lambda *_a, **_k: Path({str(marker)!r}).write_text("opened") or True
        sys.stdin = _FakeNulStdin("")
        sys.stderr = _FakeNulStderr(sys.stderr)
        sys.stdout = io.TextIOWrapper(io.BufferedWriter(_FailingRaw()), encoding="utf-8")
        sys.argv = ["omnigent", "host", "load", "--json"]
        main()
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=_clean_subprocess_env(tmp_path),
        timeout=30,
    )

    assert proc.returncode == 1
    assert proc.stderr == ""
    assert not marker.exists()
    assert not list((tmp_path / "crashes").glob("crash-*.md"))


def test_host_load_json_and_text_include_presence_and_active_cpu_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3: omnigent host load --json and text expose presence + active_cpu_share and expire."""
    from datetime import UTC, datetime

    from click.testing import CliRunner

    from omnigent.cli import cli

    now = 1_800_000_000.0
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("omnigent.cli.time.time", lambda: now)

    runner = CliRunner()
    # Missing file -> exit 3 with presence.state=unknown and active_cpu_share=None.
    missing = runner.invoke(cli, ["host", "load", "--json"])
    assert missing.exit_code == 3
    missing_payload = json.loads(missing.output)
    assert missing_payload["presence"]["state"] == "unknown"
    assert missing_payload["active_cpu_share"] is None

    # Fresh file with presence + active_cpu_share.
    load_path = tmp_path / "run" / "host-load.json"
    load_path.parent.mkdir(parents=True, exist_ok=True)
    iso_now = datetime.fromtimestamp(now, UTC).isoformat()
    iso_since = datetime.fromtimestamp(now - 120, UTC).isoformat()
    payload = {
        "schema_version": 2,
        "schema": 2,
        "host_id": "11111111111111111111111111111111",
        "sampled_at": iso_now,
        "reading_at": iso_now,
        "cpu_count": 24,
        "cpu_pct": {"10s": 25.0, "60s": 22.0},
        "load1": None,
        "load_equiv": None,
        "estimate": False,
        "load_per_core": None,
        "mem_pct": 45.0,
        "level_basis": "cpu",
        "level": "spare",
        "reason": None,
        "since": iso_since,
        "lines": {"heavy": 4.0, "new_session": 5.0},
        "cpu_lines": {"heavy": 85.0, "new_session": 95.0},
        "lines_synced_at": None,
        "gpu": None,
        "user_idle_s": 12.0,
        "active_cpu_share": 65.0,
        "presence": {
            "state": "active",
            "since": iso_since,
            "reading_at": iso_now,
            "signals": {
                "user_idle_s": 12.0,
                "display_required": False,
                "session_locked": False,
                "live_play": False,
                "live_play_reason": None,
            },
        },
        "path": str(load_path),
    }
    load_path.write_text(json.dumps(payload), encoding="utf-8")

    res_json = runner.invoke(cli, ["host", "load", "--json"])
    assert res_json.exit_code == 0
    parsed = json.loads(res_json.output)
    assert parsed["presence"]["state"] == "active"
    assert parsed["presence"]["since"] == iso_since
    assert parsed["active_cpu_share"] == 65.0

    res_text = runner.invoke(cli, ["host", "load"])
    assert res_text.exit_code == 0
    assert "presence: active" in res_text.output
    assert "65%" in res_text.output or "65.0%" in res_text.output

    # Stale presence.reading_at degrades presence.state to unknown even when level is fresh.
    payload["presence"]["reading_at"] = datetime.fromtimestamp(now - 300, UTC).isoformat()
    load_path.write_text(json.dumps(payload), encoding="utf-8")
    res_stale = runner.invoke(cli, ["host", "load", "--json"])
    assert res_stale.exit_code == 0
    assert json.loads(res_stale.output)["presence"]["state"] == "unknown"


def test_host_load_cli_gates_presence_on_file_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3: expired file (stale sampled_at) degrades nested presence even if reading_at is fresh."""
    from datetime import UTC, datetime

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    now = time.time()
    load_path = tmp_path / "run" / "host-load.json"
    load_path.parent.mkdir(parents=True, exist_ok=True)
    stale_iso = datetime.fromtimestamp(now - 300, UTC).isoformat()
    fresh_iso = datetime.fromtimestamp(now - 1, UTC).isoformat()
    payload = {
        "schema_version": 2,
        "schema": 2,
        "host_id": "11111111111111111111111111111111",
        "sampled_at": stale_iso,
        "reading_at": stale_iso,
        "cpu_count": 16,
        "cpu_pct": {"10s": 10.0, "60s": 10.0},
        "load1": None,
        "load_equiv": None,
        "estimate": False,
        "load_per_core": None,
        "mem_pct": 40.0,
        "level_basis": "cpu",
        "level": "spare",
        "reason": None,
        "since": stale_iso,
        "lines": {"heavy": 4.0, "new_session": 5.0},
        "cpu_lines": {"heavy": 85.0, "new_session": 95.0},
        "lines_synced_at": None,
        "gpu": None,
        "user_idle_s": 1.0,
        "active_cpu_share": 60.0,
        "presence": {
            "state": "active",
            "since": fresh_iso,
            "reading_at": fresh_iso,
            "signals": {
                "user_idle_s": 1.0,
                "display_required": False,
                "session_locked": False,
                "live_play": False,
                "live_play_reason": None,
            },
        },
        "path": str(load_path),
    }
    load_path.write_text(json.dumps(payload), encoding="utf-8")
    res = CliRunner().invoke(cli, ["host", "load", "--json"])
    assert res.exit_code == 3
    parsed = json.loads(res.output)
    assert parsed["presence"]["state"] == "unknown"
    assert parsed["active_cpu_share"] is None
