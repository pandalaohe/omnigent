"""Tests for refusing host-stopping CLI commands inside their own host process tree."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import cast

import pytest
from click.testing import CliRunner

from omnigent import cli as cli_module
from omnigent.cli import cli
from omnigent.cli_diagnostics import suppresses_recovery_hint
from omnigent.host import service
from omnigent.host import windows_upgrade_launch as win_launch
from omnigent.host.daemon_lifecycle import HostDaemonRecord
from omnigent.host.local_server import LocalServerInfo
from omnigent.update_check import _InstalledWheelInfo


class _FakeProcess:
    def __init__(self, pid: int, args: list[str] | None = None, *, created: float = 100.0) -> None:
        self.pid = pid
        self._args = args or []
        self._created = created

    def cmdline(self) -> list[str]:
        return list(self._args)

    def create_time(self) -> float:
        return self._created


def _wheel_info() -> _InstalledWheelInfo:
    return _InstalledWheelInfo(
        install_time_epoch=0.0,
        installer="uv",
        vcs_url=None,
        commit_sha=None,
        is_editable=False,
        package_version="0.1.0",
        detected_installer="uv",
    )


def _git_info() -> _InstalledWheelInfo:
    return _InstalledWheelInfo(
        install_time_epoch=0.0,
        installer="uv",
        vcs_url="git+https://example.test/omnigent.git@local/host-custom",
        commit_sha="a" * 40,
        is_editable=False,
        package_version="0.1.0",
        detected_installer="uv",
        extras=("all",),
    )


def _clear_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("OMNIGENT", "OMNIGENT_RUNNER_ID", "OMNIGENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)


def _stub_upgrade_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.metadata

    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "0.1.0")
    monkeypatch.setattr("omnigent.update_check._find_repo_root", lambda: None)
    monkeypatch.setattr("omnigent.update_check._read_installed_wheel_info", _wheel_info)
    monkeypatch.setattr(
        "omnigent.update_check._uv_tool_receipt_path", lambda: Path("/dev/null/uv-receipt.toml")
    )
    monkeypatch.setattr("omnigent.update_check.fetch_latest_version", lambda **_: "0.2.0")
    monkeypatch.setattr(
        "omnigent.cli.local_server_status",
        lambda: LocalServerInfo(running=False, pid=None, port=None, url=None),
    )


@pytest.mark.parametrize("force", [False, True])
def test_macos_launchd_ancestor_refuses_upgrade_before_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    """Descending from the launchd host job refuses ``omni up`` even with ``--force``."""
    _clear_session_env(monkeypatch)
    _stub_upgrade_checks(monkeypatch)
    monkeypatch.setattr(cli_module, "IS_WINDOWS", False)
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    installed = service.HostService(
        "launchd", tmp_path / "ai.omnigent.host.plist", service.LAUNCHD_LABEL, tmp_path / "svc.log"
    )
    installed.path.write_bytes(
        service._launchd_payload(
            installed,
            command=[
                "/opt/omnigent/bin/python",
                "-P",
                "-m",
                "omnigent.host.service_entry",
                "--local",
            ],
            environment={"PATH": "/usr/bin"},
        )
    )
    monkeypatch.setattr(service, "_service_for_current_platform", lambda: installed)
    monkeypatch.setattr(service, "launchd_service_launcher_prefix", list)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [
            _FakeProcess(500, ["omni", "up"]),
            _FakeProcess(400, ["zsh"]),
            _FakeProcess(300, ["/opt/omnigent/bin/python", "-m", "omnigent.runner._zygote"]),
            _FakeProcess(200, ["/opt/omnigent/bin/python", "-m", "omnigent.host.service_entry"]),
            _FakeProcess(100, ["/opt/Applications/JobLauncher"]),
        ],
    )
    monkeypatch.setattr(
        service,
        "_run_best_effort",
        lambda args: subprocess.CompletedProcess(
            args, 0, f"-\t0\tcom.example.other\n100\t0\t{service.LAUNCHD_LABEL}\n", ""
        ),
    )
    monkeypatch.setattr(cli_module, "_list_daemon_records", list)

    def _must_not_stop(*_args: object, **_kwargs: object) -> None:
        pytest.fail("guard must refuse before draining or stopping anything")

    monkeypatch.setattr(cli_module, "_drain_and_stop_local_server", _must_not_stop)
    monkeypatch.setattr(service, "stop_user_host_service", _must_not_stop)
    monkeypatch.setattr("omnigent.update_check._run_upgrade_command", _must_not_stop)

    args = ["up", "--force"] if force else ["up"]
    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 1, result.output
    assert "inside the Omnigent host process tree" in result.output
    assert "macOS Terminal" in result.output
    with pytest.raises(cli_module.click.ClickException) as raised:
        with cli_module._upgrade_host_service(force=force):
            pass
    assert suppresses_recovery_hint(raised.value)


@pytest.mark.parametrize("signal_kind", ["cgroup", "mainpid"])
@pytest.mark.parametrize("force", [False, True])
def test_linux_systemd_refuses_upgrade_before_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signal_kind: str, force: bool
) -> None:
    """Systemd cgroup membership or MainPID ancestry refuses ``omni up`` even with ``--force``."""
    _clear_session_env(monkeypatch)
    _stub_upgrade_checks(monkeypatch)
    monkeypatch.setattr(cli_module, "IS_WINDOWS", False)
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    installed = service.HostService(
        "systemd_user", tmp_path / service.SYSTEMD_UNIT, service.SYSTEMD_UNIT
    )
    installed.path.write_bytes(
        service._systemd_unit(
            command=[
                "/opt/omnigent/bin/python",
                "-P",
                "-m",
                "omnigent.host.service_entry",
                "--local",
            ],
            environment={"PATH": "/usr/bin"},
        )
    )
    monkeypatch.setattr(service, "_service_for_current_platform", lambda: installed)
    monkeypatch.setattr(cli_module, "_list_daemon_records", list)

    if signal_kind == "cgroup":
        cgroup_file = tmp_path / "cgroup"
        cgroup_file.write_text(
            f"0::/user.slice/user-1000.slice/user@1000.service/app.slice/{service.SYSTEMD_UNIT}\n",
            encoding="utf-8",
        )
        original_cgroup = service._in_systemd_unit_cgroup
        monkeypatch.setattr(
            service,
            "_in_systemd_unit_cgroup",
            lambda unit: original_cgroup(unit, cgroup_path=cgroup_file),
        )
        # Empty ancestors proves cgroup catches reparented children (e.g. tmux).
        monkeypatch.setattr(service, "_current_process_ancestors", lambda: [_FakeProcess(500)])
        monkeypatch.setattr(
            service,
            "_run_best_effort",
            lambda args: subprocess.CompletedProcess(args, 0, "0\n", ""),
        )
    else:
        monkeypatch.setattr(service, "_in_systemd_unit_cgroup", lambda _unit: False)
        monkeypatch.setattr(
            service,
            "_current_process_ancestors",
            lambda: [_FakeProcess(500), _FakeProcess(321)],
        )
        monkeypatch.setattr(
            service,
            "_run_best_effort",
            lambda args: subprocess.CompletedProcess(args, 0, "321\n", ""),
        )

    def _must_not_stop(*_args: object, **_kwargs: object) -> None:
        pytest.fail("guard must refuse before draining or stopping anything")

    monkeypatch.setattr(cli_module, "_drain_and_stop_local_server", _must_not_stop)
    monkeypatch.setattr(service, "stop_user_host_service", _must_not_stop)
    monkeypatch.setattr("omnigent.update_check._run_upgrade_command", _must_not_stop)

    result = CliRunner().invoke(cli, ["up", "--force"] if force else ["up"])

    assert result.exit_code == 1, result.output
    assert "plain terminal outside Omnigent" in result.output


def test_plain_terminal_upgrade_proceeds_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain terminal outside the launchd job proceeds to drain and stop normally."""
    _clear_session_env(monkeypatch)
    monkeypatch.setattr(cli_module, "IS_WINDOWS", False)
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    installed = service.HostService(
        "launchd", tmp_path / "ai.omnigent.host.plist", service.LAUNCHD_LABEL, tmp_path / "svc.log"
    )
    installed.path.write_bytes(
        service._launchd_payload(
            installed,
            command=[
                "/opt/omnigent/bin/python",
                "-P",
                "-m",
                "omnigent.host.service_entry",
                "--local",
            ],
            environment={"PATH": "/usr/bin"},
        )
    )
    monkeypatch.setattr(service, "_service_for_current_platform", lambda: installed)
    monkeypatch.setattr(service, "launchd_service_launcher_prefix", list)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [_FakeProcess(900), _FakeProcess(800), _FakeProcess(700)],
    )
    monkeypatch.setattr(
        service,
        "_run_best_effort",
        lambda args: subprocess.CompletedProcess(
            args, 0, f"100\t0\t{service.LAUNCHD_LABEL}\n", ""
        ),
    )
    monkeypatch.setattr(cli_module, "_list_daemon_records", list)
    monkeypatch.setattr(cli_module, "_find_daemon_record", lambda _target: None)
    events: list[str] = []
    monkeypatch.setattr(
        cli_module, "_drain_and_stop_local_server", lambda **_: events.append("drain")
    )
    monkeypatch.setattr(service, "stop_user_host_service", lambda _svc: events.append("stop"))
    monkeypatch.setattr(
        cli_module.subprocess,
        "run",
        lambda argv, **_: events.append("refresh") or subprocess.CompletedProcess(argv, 0),
    )

    with cli_module._upgrade_host_service(force=True):
        events.append("install")

    assert events == ["drain", "stop", "install", "refresh"]


@pytest.mark.parametrize("trigger", ["env", "service-entry", "zygote", "daemon-record"])
@pytest.mark.parametrize("force", [False, True])
def test_windows_vcs_launch_refuses_inside_host_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str, force: bool
) -> None:
    """Windows VCS ``omni up`` refuses inside the host tree regardless of env or ``--force``."""
    _clear_session_env(monkeypatch)
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    monkeypatch.setattr(win_launch, "data_dir", lambda: tmp_path)
    monkeypatch.setattr("omnigent.host.local_server._read_local_server_pid_file", lambda: None)
    records: list[HostDaemonRecord] = []
    ancestors: list[_FakeProcess] = [_FakeProcess(900, ["omni.exe", "up"])]
    if trigger == "env":
        monkeypatch.setenv("OMNIGENT", "1")
    elif trigger == "service-entry":
        ancestors.append(
            _FakeProcess(
                200,
                [
                    "/opt/tools/omnigent/Scripts/pythonw.exe",
                    "-P",
                    "-m",
                    "omnigent.host.service_entry",
                ],
            )
        )
    elif trigger == "zygote":
        ancestors.append(
            _FakeProcess(
                300,
                ["/opt/tools/omnigent/Scripts/python.exe", "-P", "-m", "omnigent.runner._zygote"],
            )
        )
    elif trigger == "daemon-record":
        ancestors.append(_FakeProcess(250, ["/opt/python/python.exe"], created=100.0))
        records.append(
            HostDaemonRecord(
                pid=250,
                target="https://example.test",
                mode="server",
                server_url="https://example.test",
                log_path=None,
                started_at=100,
            )
        )
    monkeypatch.setattr(service, "_current_process_ancestors", lambda: ancestors)
    monkeypatch.setattr("omnigent.host.daemon_lifecycle.read_daemon_records", lambda **_: records)
    monkeypatch.setattr("omnigent.host.daemon_lifecycle.pid_is_recorded_daemon", lambda _r: True)
    monkeypatch.setattr(
        win_launch.windows_upgrade,
        "resolve_uv_executable",
        lambda: pytest.fail("must refuse before resolving uv or touching lock/server"),
    )

    with pytest.raises(RuntimeError, match="plain PowerShell window outside Omnigent"):
        win_launch.launch(_git_info(), "b" * 40, extras=(), force=force, dry_run=False)


@pytest.mark.parametrize("force", [False, True])
def test_windows_non_vcs_upgrade_refuses_inside_host_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    """Windows non-VCS ``_upgrade_host_service`` refuses before drain/stop/start."""
    _clear_session_env(monkeypatch)
    monkeypatch.setattr(cli_module, "IS_WINDOWS", True)
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    win_service = service.HostService("windows_task", tmp_path / "task.xml", "\\Omnigent Host")
    monkeypatch.setattr(service, "installed_user_host_service", lambda: (win_service, None))
    monkeypatch.setattr(cli_module, "_list_daemon_records", list)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [
            _FakeProcess(900, ["omni.exe", "up"]),
            _FakeProcess(
                200,
                [
                    "/opt/tools/omnigent/Scripts/python.exe",
                    "-P",
                    "-m",
                    "omnigent.host.service_entry",
                ],
            ),
        ],
    )
    monkeypatch.setattr(
        cli_module,
        "_upgrade_windows_host_service",
        lambda *_, **__: pytest.fail("must refuse before entering Windows service teardown"),
    )

    with pytest.raises(
        cli_module.click.ClickException, match="plain PowerShell window outside Omnigent"
    ):
        with cli_module._upgrade_host_service(force=force):
            pass


@pytest.mark.parametrize("force", [False, True])
def test_stop_refuses_when_descendant_of_recorded_daemon(
    monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    """``omnigent stop`` refuses before signalling any daemon or local server."""
    _clear_session_env(monkeypatch)
    daemon = HostDaemonRecord(
        pid=222,
        target="https://example.test",
        mode="server",
        server_url="https://example.test",
        log_path=None,
        started_at=int(time.time()) - 10,
    )
    monkeypatch.setattr(cli_module, "_list_daemon_records", lambda: [daemon])
    monkeypatch.setattr("omnigent.host.daemon_lifecycle.pid_is_recorded_daemon", lambda _r: True)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [_FakeProcess(500), _FakeProcess(222)],
    )
    monkeypatch.setattr(
        cli_module, "_terminate_daemon", lambda *_, **__: pytest.fail("must not terminate daemon")
    )
    monkeypatch.setattr(
        cli_module,
        "stop_local_omnigent_server",
        lambda *_, **__: pytest.fail("must not stop local server"),
    )

    result = CliRunner().invoke(cli, ["stop", "--force"] if force else ["stop"])

    assert result.exit_code == 1, result.output
    assert "inside the Omnigent host process tree" in result.output


def test_stop_ignores_recycled_stale_daemon_pid_in_ancestors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale daemon record whose PID was recycled by an ancestor is not falsely refused."""
    _clear_session_env(monkeypatch)
    stale = HostDaemonRecord(
        pid=222,
        target="https://example.test",
        mode="server",
        server_url="https://example.test",
        log_path=None,
        started_at=100,
    )
    monkeypatch.setattr(cli_module, "_list_daemon_records", lambda: [stale])
    monkeypatch.setattr("omnigent.host.daemon_lifecycle.pid_is_recorded_daemon", lambda _r: False)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [_FakeProcess(500), _FakeProcess(222, created=5000.0)],
    )
    monkeypatch.setattr(cli_module, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(cli_module, "stop_local_omnigent_server", lambda: None)
    monkeypatch.setattr(cli_module, "stop_untracked_local_server", lambda: None)
    monkeypatch.setattr("omnigent.host.local_server._read_local_server_pid_file", lambda: None)
    terminated: list[int] = []
    monkeypatch.setattr(cli_module, "_record_daemon_stop_requested", lambda *_, **__: None)
    monkeypatch.setattr(
        cli_module,
        "_terminate_daemon",
        lambda record, **_: terminated.append(record.pid) or cli_module._STOP_DROPPED_STALE,
    )

    result = CliRunner().invoke(cli, ["stop"])

    assert result.exit_code == 0, result.output
    assert terminated == [222]


def test_stop_refuses_when_descendant_of_local_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """``omnigent stop`` refuses when the local background server PID is an ancestor."""
    _clear_session_env(monkeypatch)
    monkeypatch.setattr(cli_module, "_list_daemon_records", list)
    monkeypatch.setattr(
        "omnigent.host.local_server._read_local_server_pid_file", lambda: (333, 6767)
    )
    monkeypatch.setattr("omnigent.host.local_server._pid_alive", lambda pid: pid == 333)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [_FakeProcess(500), _FakeProcess(333)],
    )
    monkeypatch.setattr(
        cli_module,
        "stop_local_omnigent_server",
        lambda: pytest.fail("must not stop local server"),
    )

    result = CliRunner().invoke(cli, ["stop", "--force"])

    assert result.exit_code == 1, result.output
    assert "inside the Omnigent host process tree" in result.output


def test_host_stop_refuses_own_daemon_but_allows_stopping_sibling_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``host stop`` refuses stopping our ancestor daemon, yet still stops a different daemon."""
    monkeypatch.setenv("OMNIGENT", "1")
    own = HostDaemonRecord(
        pid=200,
        target="https://own.example.test",
        mode="server",
        server_url="https://own.example.test",
        log_path=None,
        started_at=100,
    )
    other = HostDaemonRecord(
        pid=300,
        target="https://other.example.test",
        mode="server",
        server_url="https://other.example.test",
        log_path=None,
        started_at=100,
    )
    monkeypatch.setattr(cli_module, "_list_daemon_records", lambda: [own, other])
    monkeypatch.setattr(cli_module, "_pid_is_recorded_daemon", lambda _r: True)
    monkeypatch.setattr("omnigent.host.daemon_lifecycle.pid_is_recorded_daemon", lambda _r: True)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [_FakeProcess(500), _FakeProcess(200)],
    )
    stopped: list[int] = []
    monkeypatch.setattr(cli_module, "_record_daemon_stop_requested", lambda *_, **__: None)
    monkeypatch.setattr(
        cli_module,
        "_terminate_daemon",
        lambda record, **_: stopped.append(record.pid) or cli_module._STOP_TERMINATED,
    )

    monkeypatch.setattr(cli_module, "_selected_daemon_records", lambda **_: [own])
    own_result = CliRunner().invoke(cli, ["host", "stop", "--force", "--daemon-only"])
    assert own_result.exit_code == 1, own_result.output
    assert "inside the Omnigent host process tree" in own_result.output
    assert stopped == []

    monkeypatch.setattr(cli_module, "_selected_daemon_records", lambda **_: [other])
    other_result = CliRunner().invoke(cli, ["host", "stop", "--force", "--daemon-only"])
    assert other_result.exit_code == 0, other_result.output
    assert stopped == [300]


def test_host_disable_and_server_stop_refuse_inside_host_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``host disable`` and ``server stop`` refuse before stopping the host they descend from."""
    _clear_session_env(monkeypatch)
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    installed = service.HostService(
        "launchd", tmp_path / "ai.omnigent.host.plist", service.LAUNCHD_LABEL, tmp_path / "svc.log"
    )
    monkeypatch.setattr(service, "installed_user_host_service", lambda: (installed, None))
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [_FakeProcess(500), _FakeProcess(100)],
    )
    monkeypatch.setattr(
        service,
        "_run_best_effort",
        lambda args: subprocess.CompletedProcess(
            args, 0, f"100\t0\t{service.LAUNCHD_LABEL}\n", ""
        ),
    )
    monkeypatch.setattr(cli_module, "_list_daemon_records", list)
    monkeypatch.setattr(
        service,
        "disable_user_host_service",
        lambda: pytest.fail("must not disable host service"),
    )

    disable_result = CliRunner().invoke(cli, ["host", "disable"])
    assert disable_result.exit_code == 1, disable_result.output
    assert "inside the Omnigent host process tree" in disable_result.output

    local_daemon = HostDaemonRecord(
        pid=100,
        target="local",
        mode="local",
        server_url=None,
        log_path=None,
        started_at=100,
    )
    monkeypatch.setattr(cli_module, "_find_daemon_record", lambda _target: local_daemon)
    monkeypatch.setattr("omnigent.host.daemon_lifecycle.pid_is_recorded_daemon", lambda _r: True)
    monkeypatch.setattr(
        cli_module,
        "_stop_local_server_and_daemon",
        lambda **_: pytest.fail("must not stop local server"),
    )

    server_stop_result = CliRunner().invoke(cli, ["server", "stop", "--force"])
    assert server_stop_result.exit_code == 1, server_stop_result.output
    assert "inside the Omnigent host process tree" in server_stop_result.output


def test_windows_uninstall_refuses_inside_host_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows ``uninstall --yes`` refuses before calling ``disable_user_host_service``."""
    _clear_session_env(monkeypatch)
    monkeypatch.setattr(cli_module, "IS_WINDOWS", True)
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    win_service = service.HostService("windows_task", tmp_path / "task.xml", "\\Omnigent Host")
    monkeypatch.setattr(service, "installed_user_host_service", lambda: (win_service, None))
    monkeypatch.setattr(cli_module, "_list_daemon_records", list)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [
            _FakeProcess(500, ["omni.exe", "uninstall", "--yes"]),
            _FakeProcess(
                100,
                ["/opt/tools/omnigent/Scripts/pythonw.exe", "-m", "omnigent.host.service_entry"],
            ),
        ],
    )
    monkeypatch.setattr(
        service,
        "disable_user_host_service",
        lambda: pytest.fail("must not disable host service"),
    )

    result = CliRunner().invoke(cli, ["uninstall", "--yes"])

    assert result.exit_code == 1, result.output
    assert "plain PowerShell window outside Omnigent" in result.output


def test_host_enable_refuses_when_replacing_own_host_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``host enable --force`` refuses when the installed host service is an ancestor."""
    _clear_session_env(monkeypatch)
    monkeypatch.setattr(cli_module, "IS_WINDOWS", False)
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    installed = service.HostService(
        "launchd", tmp_path / "ai.omnigent.host.plist", service.LAUNCHD_LABEL, tmp_path / "svc.log"
    )
    monkeypatch.setattr(service, "validate_user_host_service", lambda *_, **__: None)
    monkeypatch.setattr(service, "installed_user_host_service", lambda: (installed, None))
    monkeypatch.setattr(cli_module, "_build_host_daemon_env", lambda **_: {"PATH": "/usr/bin"})
    monkeypatch.setattr(cli_module, "_find_daemon_record", lambda _target: None)
    monkeypatch.setattr(cli_module, "_list_daemon_records", list)
    monkeypatch.setattr(
        service,
        "_current_process_ancestors",
        lambda: [_FakeProcess(500), _FakeProcess(100)],
    )
    monkeypatch.setattr(
        service,
        "_run_best_effort",
        lambda args: subprocess.CompletedProcess(
            args, 0, f"100\t0\t{service.LAUNCHD_LABEL}\n", ""
        ),
    )
    monkeypatch.setattr(
        service,
        "enable_user_host_service",
        lambda *_, **__: pytest.fail("must not re-enable/bootout host service"),
    )

    result = CliRunner().invoke(cli, ["host", "enable", "--server", "", "--force"])

    assert result.exit_code == 1, result.output
    assert "inside the Omnigent host process tree" in result.output


def test_windows_launch_helper_checks_env_without_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """Detached-session env marker still refuses immediately on Windows VCS launch."""
    _clear_session_env(monkeypatch)
    monkeypatch.setenv("OMNIGENT_SESSION_ID", "conv_test")
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    monkeypatch.setattr(service, "_current_process_ancestors", list)
    monkeypatch.setattr("omnigent.host.daemon_lifecycle.read_daemon_records", lambda **_: [])
    monkeypatch.setattr("omnigent.host.local_server._read_local_server_pid_file", lambda: None)

    with pytest.raises(RuntimeError, match="outside Omnigent"):
        win_launch.launch(
            cast(_InstalledWheelInfo, None), "b" * 40, extras=(), force=True, dry_run=False
        )
