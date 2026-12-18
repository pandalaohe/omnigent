"""Synthetic key envelopes and process boundaries; no host enrollment or real keys."""

from __future__ import annotations

import base64
import importlib
import json
import shutil
import struct
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from omnigent.host import admin_terminal
from omnigent.host.connect import HostProcess, _build_runner_env
from omnigent.host.frames import CAP_TERMINAL_ELEVATED
from omnigent.host.identity import HostIdentity, load_elevated_terminals_method
from omnigent.inner.datamodel import TerminalEnvSpec
from omnigent.terminals import elevation
from omnigent.terminals.conpty import windows_terminal_environment
from omnigent.terminals.windows_ssh import (
    SSH_ENV_UNSET,
    TOKEN_PROBE,
    EnrollmentMarker,
    classify_default_shell,
    enrollment_marker_path,
    openssh_key_armor,
    read_enrollment_marker,
    read_openssh_default_shell,
    validate_encrypted_key,
    windows_ssh_launcher,
)


def _string(value: bytes) -> bytes:
    return struct.pack(">I", len(value)) + value


def _envelope(*, cipher=b"aes256-ctr", kdf=b"bcrypt", rounds=64, count=1, trailing=b""):
    public = _string(b"ssh-ed25519") + _string(b"x" * 32)
    options = _string(b"s" * 16) + struct.pack(">I", rounds)
    body = (
        b"openssh-key-v1\0"
        + _string(cipher)
        + _string(kdf)
        + _string(options)
        + struct.pack(">I", count)
        + _string(public)
        + _string(b"e" * 144)
        + trailing
    )
    begin, end = openssh_key_armor()
    key = begin + b"\n" + base64.b64encode(body) + b"\n" + end + b"\n"
    return key, "ssh-ed25519 " + base64.b64encode(public).decode("ascii")


@pytest.fixture
def enrolled(tmp_path, monkeypatch):
    monkeypatch.setattr(elevation, "IS_WINDOWS", True)
    monkeypatch.setattr(elevation, "IS_POSIX", False)
    for name, path in {
        "SYSTEMROOT": tmp_path / "Windows",
        "PROGRAMDATA": tmp_path / "ProgramData",
        "USERPROFILE": tmp_path / "User Name",
        "OMNIGENT_CONFIG_HOME": tmp_path / "config",
    }.items():
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("USERNAME", "Admin")
    powershell = tmp_path / "Program Files" / "PowerShell" / "pwsh.exe"
    powershell.parent.mkdir(parents=True)
    powershell.touch()
    which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *args, **kwargs: (
            str(powershell) if name == "pwsh" else which(name, *args, **kwargs)
        ),
    )
    launcher = windows_ssh_launcher()
    for path in (launcher.ssh, launcher.key, launcher.host_key):
        path.parent.mkdir(parents=True, exist_ok=True)
    launcher.ssh.touch()
    key, public = _envelope()
    launcher.key.write_bytes(key)
    launcher.key.with_suffix(".pub").write_text(public)
    launcher.host_key.write_text(public)
    return launcher


@pytest.mark.parametrize(
    "change",
    [
        {"cipher": b"none"},
        {"kdf": b"none"},
        {"rounds": 63},
        {"count": 2},
        {"cipher": b"unknown"},
        {"trailing": b"garbage"},
    ],
)
def test_invalid_encryption_metadata_is_rejected(change):
    key, public = _envelope(**change)
    with pytest.raises(ValueError, match="encrypted Ed25519"):
        validate_encrypted_key(key, public)


@pytest.mark.parametrize("kind", ["truncated", "bad-base64", "mismatched-public", "oversized"])
def test_malformed_or_mismatched_enrollment_is_rejected(kind):
    key, public = _envelope()
    if kind == "truncated":
        key = key[:100]
    elif kind == "bad-base64":
        key = key.replace(b"b3Bl", b"!!!!")
    elif kind == "mismatched-public":
        public = (
            "ssh-ed25519 "
            + base64.b64encode(_string(b"ssh-ed25519") + _string(b"y" * 32)).decode()
        )
    else:
        key += b" " * 16384
    with pytest.raises(ValueError):
        validate_encrypted_key(key, public)


@pytest.mark.parametrize("purpose", [None, "host_terminals"])
def test_windows_opt_in_uses_pinned_launcher_and_drops_replaced_key(
    enrolled, monkeypatch, tmp_path, purpose
):
    config = tmp_path / "config.yaml"
    config.write_text("host:\n  elevated_terminals: windows_ssh\n")
    host = HostProcess(
        HostIdentity("a" * 32, "host"),
        "http://localhost",
        config_path=config,
        interactive_shells=["pwsh"],
    )
    assert load_elevated_terminals_method(config) == "windows_ssh"
    assert CAP_TERMINAL_ELEVATED in host._terminal_capabilities()
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    kwargs = {
        "server_url": "http://server",
        "runner_id": "runner",
        "binding_token": "synthetic-token",
        "workspace": "/opt/work/project",
        "parent_pid": 1,
        "elevated_terminals": "windows_ssh",
        "purpose": purpose,
    }
    assert _build_runner_env({}, **kwargs)[elevation.ELEVATED_TERMINALS_ENV] == "windows_ssh"
    spec = elevation.elevated_terminal_spec(
        TerminalEnvSpec(command="untrusted", args=["untrusted"], env={"SSH_ASKPASS": "untrusted"}),
        method="windows_ssh",
    )
    assert spec.command == str(enrolled.ssh)
    assert spec.args[-1] == f'"{enrolled.powershell}" -NoLogo -NoProfile'
    assert spec.env == {} and set(SSH_ENV_UNSET) <= set(spec.env_unset)
    assert "StrictHostKeyChecking=yes" in spec.args and "IdentityAgent=none" in spec.args
    assert f'UserKnownHostsFile="{(enrolled.key.parent / "known_hosts").as_posix()}"' in spec.args
    assert "-F" in spec.args and spec.args[spec.args.index("-F") + 1] == "NUL"
    assert (enrolled.key.parent / "known_hosts").read_text().startswith("127.0.0.1 ssh-ed25519 ")
    enriched = windows_terminal_environment(
        {name.lower(): "registry" for name in SSH_ENV_UNSET},
        dict.fromkeys(SSH_ENV_UNSET, "runner"),
        spec.env,
        spec.env_unset,
        {},
    )
    assert not set(SSH_ENV_UNSET) & enriched.keys()
    enrolled.key.write_bytes(_envelope(cipher=b"none")[0])
    assert CAP_TERMINAL_ELEVATED not in host._terminal_capabilities()
    assert load_elevated_terminals_method(config) is None
    assert elevation.ELEVATED_TERMINALS_ENV not in _build_runner_env({}, **kwargs)
    with pytest.raises(ValueError, match="not enabled"):
        elevation.elevated_terminal_spec(TerminalEnvSpec(), method="windows_ssh")


@pytest.mark.parametrize("missing", ["ssh", "key", "host_key", "powershell"])
def test_missing_launcher_component_disables_capability(enrolled, missing):
    Path(getattr(enrolled, missing)).unlink()
    assert not elevation.elevated_method_supported("windows_ssh")


def test_probe_runs_inside_the_same_selected_powershell(enrolled):
    runtime, probe = enrolled.argv(), enrolled.argv(probe=True)
    assert probe[:-1] == runtime[:-1]
    remote, encoded = probe[-1].split(" -EncodedCommand ")
    assert remote == runtime[-1]
    assert base64.b64decode(encoded).decode("utf-16-le") == TOKEN_PROBE
    assert "whoami /groups" in TOKEN_PROBE
    with pytest.raises(ValueError, match="missing"):
        replace(enrolled, powershell=str(enrolled.key.parent / "missing.exe")).argv(probe=True)


def _process_boundary(
    monkeypatch,
    enrolled,
    *,
    encrypted=True,
    token_ok=True,
    wrong_key_rejected=True,
    service_failures=None,
    locked_result_action=None,
    on_action=None,
):
    calls = []
    locked_result = None

    if locked_result_action is not None:
        unlink = Path.unlink

        def unlink_result(path, *args, **kwargs):
            if path == locked_result:
                raise PermissionError("synthetic locked result file")
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink_result)

    def run(argv, **kwargs):
        nonlocal locked_result
        calls.append((argv, kwargs))
        code, output = 0, b""
        if "-Action" in argv:
            action = argv[argv.index("-Action") + 1]
            if on_action is not None:
                on_action(action, argv)
            if action == locked_result_action:
                locked_result = Path(argv[argv.index("-ResultPath") + 1])
            failure = (service_failures or {}).get(action)
            if failure is not None:
                code = 1
                if failure and "-ResultPath" in argv:
                    receipt = Path(argv[argv.index("-ResultPath") + 1])
                    assert receipt.read_text(encoding="ascii") == receipt.name
                    receipt.write_text(failure, encoding="utf-8")
        elif Path(argv[0]).name == "ssh-keygen.exe" and "-a" in argv:
            key, public = _envelope(cipher=b"aes256-ctr" if encrypted else b"none")
            enrolled.key.write_bytes(key)
            enrolled.key.with_suffix(".pub").write_text(public)
        elif Path(argv[0]).name == "ssh.exe":
            if "BatchMode=yes" in argv:
                code = 255 if wrong_key_rejected else 0
            else:
                code = 0 if token_ok else 1
                output = b"OMNIGENT_ADMIN_TOKEN_OK\r\n" if token_ok else b""
        return subprocess.CompletedProcess(argv, code, stdout=output)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        admin_terminal, "registered_user_environment", lambda: {"sSh_AuTh_SoCk": "registry"}
    )
    return calls


@pytest.mark.parametrize("failure", [None, "unencrypted", "token", "wrong-key", "service"])
def test_install_enables_config_only_after_all_checks(enrolled, monkeypatch, failure):
    from omnigent.cli import cli
    from omnigent.host.identity import host_config_path

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    enrolled.key.unlink()
    enrolled.key.with_suffix(".pub").unlink()
    calls = _process_boundary(
        monkeypatch,
        enrolled,
        encrypted=failure != "unencrypted",
        token_ok=failure != "token",
        wrong_key_rejected=failure != "wrong-key",
        service_failures={"Install": ""} if failure == "service" else None,
    )
    result = CliRunner().invoke(cli, ["host", "admin-terminal", "install"], input="y\n")
    assert result.exit_code == (0 if failure is None else 1), result.output
    config = yaml.safe_load(host_config_path().read_text()) if host_config_path().exists() else {}
    assert config.get("host", {}).get("elevated_terminals") == (
        "windows_ssh" if failure is None else None
    )
    actions = [argv[argv.index("-Action") + 1] for argv, _ in calls if "-Action" in argv]
    assert actions == (
        ["Preflight"]
        if failure == "unencrypted"
        else ["Preflight", "Install"] + (["Remove"] if failure else [])
    )
    if failure == "unencrypted":
        assert enrolled.key.exists()
    for argv, kwargs in calls:
        if "-Action" in argv:
            assert argv[argv.index("-ExecutionPolicy") + 1] == "Bypass"
            receipt = Path(argv[argv.index("-ResultPath") + 1])
            assert receipt.parent == enrolled.key.parents[2]
            assert not receipt.exists()
        if Path(argv[0]).name == "ssh.exe":
            assert kwargs["env"].keys().isdisjoint(SSH_ENV_UNSET)
            assert argv[-1].startswith(
                f'"{enrolled.powershell}" -NoLogo -NoProfile -EncodedCommand '
            )


@pytest.mark.parametrize(
    ("install_failure", "remove_failure", "expected"),
    [
        ("sshd -t: 設定錯誤", None, "Install failed at sshd -t: 設定錯誤"),
        ("", None, "PowerShell exit 1). No diagnostic was returned."),
        (
            "listener check: listener absent",
            "file cleanup: directory is in use",
            "Install failed at listener check: listener absent",
        ),
    ],
)
def test_install_cli_reports_service_failure(
    enrolled, monkeypatch, install_failure, remove_failure, expected
):
    from omnigent.cli import cli

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    enrolled.key.unlink()
    enrolled.key.with_suffix(".pub").unlink()
    failures = {"Install": install_failure}
    if remove_failure is not None:
        failures["Remove"] = remove_failure
    calls = _process_boundary(monkeypatch, enrolled, service_failures=failures)

    result = CliRunner().invoke(cli, ["host", "admin-terminal", "install"], input="y\n")

    assert result.exit_code == 1, result.output
    assert expected in result.output
    if remove_failure is not None:
        assert "Automatic cleanup incomplete" in result.output
        assert remove_failure in result.output
    receipts = [
        Path(argv[argv.index("-ResultPath") + 1]) for argv, _ in calls if "-Action" in argv
    ]
    assert len(set(receipts)) == 3
    assert all(not receipt.exists() for receipt in receipts)


@pytest.mark.parametrize(
    ("action", "stage", "diagnostic"),
    [
        ("install", "Preflight", "Existing sshd service; refusing to take ownership."),
        ("remove", "CheckOwned", "Omnigent enrollment marker is missing; refusing removal."),
    ],
)
def test_admin_terminal_failure_omits_stale_host_hint(
    enrolled, monkeypatch, capsys, action, stage, diagnostic
):
    from omnigent import cli as cli_module

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    monkeypatch.setattr(cli_module.click, "confirm", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(cli_module, "_load_global_config", dict)
    monkeypatch.setattr(cli_module, "_maybe_fast_backfill_install_ledger", lambda argv: None)
    monkeypatch.setattr("omnigent.cli_diagnostics.setup_cli_logging", lambda argv: None)
    monkeypatch.setattr(sys, "argv", ["omnigent", "host", "admin-terminal", action])
    calls = _process_boundary(monkeypatch, enrolled, service_failures={stage: diagnostic})

    with pytest.raises(SystemExit) as raised:
        cli_module.main()

    assert raised.value.code == 1
    error = capsys.readouterr().err
    assert f"Windows admin-terminal {stage} failed at {diagnostic}" in error
    assert "omnigent stop" not in error
    assert "stale host processes" not in error
    assert [argv[argv.index("-Action") + 1] for argv, _ in calls] == [stage]


def test_preflight_names_leftovers_and_gates_recovery_on_ownership():
    script = Path(admin_terminal.__file__).with_name("windows_admin_terminal.ps1").read_text()
    resolve_mode = script.split("function Resolve-InstallMode {", 1)[1].split(
        "function Read-StreamAllBytes", 1
    )[0]
    default_shell = script.split("function Assert-SupportedDefaultShell", 1)[1].split(
        "function Resolve-InstallMode {", 1
    )[0]
    attachable = script.split("function Assert-Attachable", 1)[1].split(
        "function Assert-Owned {", 1
    )[0]

    assert "Existing Omnigent enrollment marker at $marker" in resolve_mode
    assert (
        resolve_mode.index("try { Assert-Owned | Out-Null } catch { throw")
        < resolve_mode.index("omni host admin-terminal remove")
        < resolve_mode.index("if ($service) {\n        return 'attached'\n    }")
    )
    assert "Existing ProgramData\\ssh entries without an sshd service" in resolve_mode
    assert "remove or move $sshDirectory" in resolve_mode
    assert "install and start sshd" in resolve_mode
    assert "Existing OpenSSH DefaultShell '$shell' is not cmd.exe" in default_shell
    assert "An existing sshd service is present (status: $($service.Status))" in attachable
    assert "Start-Service sshd" in attachable
    assert "Remove-WindowsCapability -Online -Name $capability" in attachable
    assert "$capability = 'OpenSSH.Server~~~~0.0.1.0'" in script
    assert "restart Windows if asked" in attachable


def test_check_owned_distinguishes_marker_refusals():
    script = Path(admin_terminal.__file__).with_name("windows_admin_terminal.ps1").read_text()
    check_owned = script.split("function Assert-Owned {", 1)[1].split("function Protect-File", 1)[
        0
    ]

    assert "Omnigent enrollment marker is missing; refusing removal." in check_owned
    assert "Omnigent enrollment marker at $marker is not readable" in check_owned
    assert "Omnigent enrollment marker is not valid JSON; refusing removal." in check_owned
    assert "Enrollment marker kind is invalid; refusing removal." in check_owned
    assert "Enrollment marker id is missing or invalid" in check_owned
    assert "Enrollment marker mode is invalid; refusing removal." in check_owned
    assert "Enrollment marker port is invalid; refusing removal." in check_owned
    assert (
        "Enrollment marker leading_separator_length is invalid; refusing removal." in check_owned
    )
    assert "Fresh enrollment marker contains unexpected fields" in check_owned
    assert "Attached enrollment marker contains unexpected fields" in check_owned
    assert "Enrollment marker id does not match this installation" in check_owned
    assert "$trimmedMarker.StartsWith('{') -and $trimmedMarker.EndsWith('}')" in check_owned
    assert "[System.Management.Automation.PSCustomObject]" in check_owned
    assert r"-cnotmatch '\A[a-f0-9]{32}\z'" in check_owned
    assert "-notmatch '^[a-f0-9]{32}$'" not in script
    assert r"-cnotmatch '\A[a-f0-9]{32}\z'" in script.split("if ($Action -eq 'Install') {", 1)[1]


def test_install_preserves_service_diagnostic_with_locked_result(enrolled, monkeypatch):
    from omnigent.cli import cli

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    enrolled.key.unlink()
    enrolled.key.with_suffix(".pub").unlink()
    calls = _process_boundary(
        monkeypatch,
        enrolled,
        service_failures={"Install": "sshd -t: invalid configuration"},
        locked_result_action="Install",
    )

    result = CliRunner().invoke(cli, ["host", "admin-terminal", "install"], input="y\n")

    assert result.exit_code == 1
    assert "Install failed at sshd -t: invalid configuration" in result.output
    assert [argv[argv.index("-Action") + 1] for argv, _ in calls if "-Action" in argv] == [
        "Preflight",
        "Install",
        "Remove",
    ]
    assert not enrolled.key.exists() and not enrolled.key.with_suffix(".pub").exists()


def test_remove_cleans_local_keys_with_locked_result(enrolled, monkeypatch):
    from omnigent.cli import cli

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    known_hosts = enrolled.key.parent / "known_hosts"
    known_hosts.touch()
    calls = _process_boundary(monkeypatch, enrolled, locked_result_action="Remove")

    result = CliRunner().invoke(cli, ["host", "admin-terminal", "remove"], input="y\n")

    assert result.exit_code == 0, result.output
    assert [argv[argv.index("-Action") + 1] for argv, _ in calls] == ["CheckOwned", "Remove"]
    assert not enrolled.key.exists()
    assert not enrolled.key.with_suffix(".pub").exists()
    assert not known_hosts.exists()


@pytest.mark.parametrize("operation", ["install", "remove"])
def test_config_write_failure_cannot_prevent_service_cleanup(enrolled, monkeypatch, operation):
    from omnigent.cli import cli
    from omnigent.host.identity import host_config_path

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    if operation == "install":
        enrolled.key.unlink()
        enrolled.key.with_suffix(".pub").unlink()
    config = host_config_path()
    config.parent.mkdir(parents=True)
    config.write_text("host:\n  name: kept\n")
    replace_file = admin_terminal.os.replace

    def unwritable_config(source, destination):
        if Path(destination) == config:
            raise PermissionError("synthetic config write failure")
        return replace_file(source, destination)

    monkeypatch.setattr(admin_terminal.os, "replace", unwritable_config)
    calls = _process_boundary(monkeypatch, enrolled)
    result = CliRunner().invoke(cli, ["host", "admin-terminal", operation], input="y\n")
    assert result.exit_code == 1
    assert [argv[argv.index("-Action") + 1] for argv, _ in calls if "-Action" in argv] == (
        ["Preflight", "Install", "Remove"] if operation == "install" else ["CheckOwned", "Remove"]
    )
    assert not enrolled.key.exists()
    assert yaml.safe_load(config.read_text()) == {"host": {"name": "kept"}}
    assert "host configuration" in result.output


@pytest.mark.parametrize("text", ["host: null\n", "host: [\n"])
def test_invalid_config_is_rejected_before_enrollment(enrolled, monkeypatch, text):
    from omnigent.cli import cli
    from omnigent.host.identity import host_config_path

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    enrolled.key.unlink()
    enrolled.key.with_suffix(".pub").unlink()
    config = host_config_path()
    config.parent.mkdir(parents=True)
    config.write_text(text)
    calls = _process_boundary(monkeypatch, enrolled)
    result = CliRunner().invoke(cli, ["host", "admin-terminal", "install"], input="y\n")
    assert result.exit_code == 1
    assert not calls and not enrolled.key.exists()
    assert config.read_text() == text


def test_remove_clears_config_and_only_enrolled_files(enrolled, monkeypatch):
    from omnigent.cli import cli
    from omnigent.host.identity import host_config_path

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    config = host_config_path()
    config.parent.mkdir(parents=True)
    config.write_text(
        "server: http://example.invalid\nhost:\n  name: kept\n  elevated_terminals: windows_ssh\n"
    )
    unrelated = enrolled.key.parent / "keep.txt"
    unrelated.write_text("keep")
    calls = _process_boundary(monkeypatch, enrolled)
    result = CliRunner().invoke(cli, ["host", "admin-terminal", "remove"], input="y\n")
    assert result.exit_code == 0, result.output
    assert yaml.safe_load(config.read_text()) == {
        "server": "http://example.invalid",
        "host": {"name": "kept"},
    }
    assert not enrolled.key.exists() and unrelated.read_text() == "keep"
    assert [argv[argv.index("-Action") + 1] for argv, _ in calls] == ["CheckOwned", "Remove"]


@pytest.mark.parametrize("action", ["install", "remove"])
def test_cli_refusal_does_not_run_any_host_command(enrolled, monkeypatch, action):
    from omnigent.cli import cli

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    calls = _process_boundary(monkeypatch, enrolled)
    result = CliRunner().invoke(cli, ["host", "admin-terminal", action], input="n\n")
    assert result.exit_code == 1 and not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["exit", "idle"])
async def test_windows_admin_registry_launch_input_and_cleanup(enrolled, monkeypatch, ending):
    from omnigent.inner import terminal
    from omnigent.terminals import TerminalRegistry, conpty
    from tests._helpers.polling import poll_until_async
    from tests.terminals.test_conpty import _Process

    process = _Process()
    spawned = []

    def spawn(argv, cwd, env, cols, rows):
        spawned.append((argv, env))
        return process

    monkeypatch.setattr(terminal, "IS_WINDOWS", True)
    monkeypatch.setattr(conpty.PseudoConsoleProcess, "spawn", spawn)
    monkeypatch.setattr(
        conpty,
        "registered_user_environment",
        lambda: {name.swapcase(): "registry" for name in SSH_ENV_UNSET},
    )
    for name in SSH_ENV_UNSET:
        monkeypatch.setenv(name, "runner")
    monkeypatch.setenv(elevation.ELEVATED_TERMINALS_ENV, "windows_ssh")
    registry = TerminalRegistry()
    instance = await registry.launch("session", "shell", "admin", TerminalEnvSpec(), elevated=True)
    try:
        assert instance.elevated and not instance.agent_access and instance.backend == "conpty"
        argv, env = spawned[0]
        assert argv[0] == str(enrolled.ssh) and argv[-1].endswith(" -NoLogo -NoProfile")
        assert set(env).isdisjoint(SSH_ENV_UNSET)
        process.output.put(b"Enter passphrase for key: ")
        await poll_until_async(lambda: b"passphrase" in instance._output.snapshot())
        await instance.send(keys="C-c")
        assert process.writes == [b"\x03"]
        registry.set_agent_access("session", "shell", "admin", instance.instance_id, True)
        if ending == "exit":
            process.code = 255
            process.exited.set()
        else:
            instance.last_input_at = time.monotonic() - 901
            instance.resize(90, 25)
            process.output.put(b"output cannot renew the input idle deadline")
        await poll_until_async(
            lambda: registry.get("session", "shell", "admin") is None, timeout_s=4
        )
        assert not instance.running and not instance.agent_access and process.closed
    finally:
        await registry.close("session", "shell", "admin")


@pytest.mark.parametrize(
    ("default_shell", "command_option", "expected"),
    [
        (None, None, "cmd"),
        ("", "", "cmd"),
        (r"C:\Windows\System32\cmd.exe", None, "cmd"),
        (r"C:\WINDOWS\system32\CMD.EXE", "/c", "cmd"),
        (r"C:\Program Files\PowerShell\7\pwsh.exe", None, "powershell"),
        (r"C:\Program Files\PowerShell\7\pwsh.exe", "-c", "powershell"),
        (
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "-Command",
            "powershell",
        ),
    ],
)
def test_classify_default_shell_accepts_cmd_and_powershell_variants(
    default_shell, command_option, expected
):
    assert classify_default_shell(default_shell, command_option) == expected


@pytest.mark.parametrize(
    ("default_shell", "command_option", "match"),
    [
        (r"C:\Program Files\Git\bin\bash.exe", None, "Unsupported OpenSSH DefaultShell"),
        (r"C:\Program Files\PowerShell\7\pwsh.exe", "/c", "DefaultShellCommandOption"),
        (r"C:\Windows\System32\cmd.exe", "-c", "DefaultShellCommandOption"),
    ],
)
def test_classify_default_shell_refuses_unsupported_values_with_fix(
    default_shell, command_option, match
):
    with pytest.raises(ValueError, match=match) as raised:
        classify_default_shell(default_shell, command_option)
    assert r"HKLM\SOFTWARE\OpenSSH" in str(raised.value)


def test_read_openssh_default_shell_reads_registry_and_handles_missing(enrolled, monkeypatch):
    real_import = importlib.import_module

    def stub_winreg(provider):
        def import_hook(name, *args, **kwargs):
            if name == "winreg":
                return provider()
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(importlib, "import_module", import_hook)

    stub_winreg(lambda: (_ for _ in ()).throw(ImportError("no winreg")))
    assert read_openssh_default_shell() == (None, None)

    class _FakeKey:
        def __init__(self, values):
            self._values = values

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    fake_values = {
        "DefaultShell": r" C:\Program Files\PowerShell\7\pwsh.exe ",
        "DefaultShellCommandOption": "-Command",
    }

    def query_value(key, name):
        if name not in key._values:
            raise FileNotFoundError(name)
        return key._values[name], 1

    fake_winreg = SimpleNamespace(
        HKEY_LOCAL_MACHINE=object(),
        KEY_READ=1,
        KEY_WOW64_64KEY=2,
        OpenKey=lambda *_args: _FakeKey(fake_values),
        QueryValueEx=query_value,
    )
    stub_winreg(lambda: fake_winreg)
    assert read_openssh_default_shell() == (
        r"C:\Program Files\PowerShell\7\pwsh.exe",
        "-Command",
    )

    missing_key_winreg = SimpleNamespace(
        HKEY_LOCAL_MACHINE=object(),
        KEY_READ=1,
        KEY_WOW64_64KEY=2,
        OpenKey=lambda *_args: (_ for _ in ()).throw(FileNotFoundError("no key")),
        QueryValueEx=query_value,
    )
    stub_winreg(lambda: missing_key_winreg)
    assert read_openssh_default_shell() == (None, None)

    denied_winreg = SimpleNamespace(
        HKEY_LOCAL_MACHINE=object(),
        KEY_READ=1,
        KEY_WOW64_64KEY=2,
        OpenKey=lambda *_args: (_ for _ in ()).throw(PermissionError("denied")),
        QueryValueEx=query_value,
    )
    stub_winreg(lambda: denied_winreg)
    with pytest.raises(PermissionError):
        read_openssh_default_shell()
    with pytest.raises(ValueError, match="denied"):
        windows_ssh_launcher().validate()
    assert not elevation.elevated_method_supported("windows_ssh")

    bad_registry = SimpleNamespace(
        HKEY_LOCAL_MACHINE=object(),
        KEY_READ=1,
        KEY_WOW64_64KEY=2,
        OpenKey=lambda *_args: _FakeKey({"DefaultShell": "   ", "DefaultShellCommandOption": 1}),
        QueryValueEx=query_value,
    )
    stub_winreg(lambda: bad_registry)
    with pytest.raises(ValueError, match="DefaultShell"):
        read_openssh_default_shell()
    with pytest.raises(ValueError, match="DefaultShell"):
        windows_ssh_launcher().validate()
    assert not elevation.elevated_method_supported("windows_ssh")


def test_launcher_remote_command_quotes_per_default_shell_and_rejects_unsafe(enrolled, tmp_path):
    cmd_launcher = replace(enrolled, default_shell=r"C:\Windows\System32\cmd.exe")
    assert cmd_launcher.remote_command() == f'"{enrolled.powershell}" -NoLogo -NoProfile'
    with pytest.raises(ValueError, match=r"cmd\.exe"):
        bad_cmd = tmp_path / "pwsh&calc.exe"
        bad_cmd.touch()
        replace(cmd_launcher, powershell=str(bad_cmd)).validate()

    quoted_pwsh = tmp_path / "User's Apps" / "pwsh&7.exe"
    quoted_pwsh.parent.mkdir(parents=True)
    quoted_pwsh.touch()
    ps_launcher = replace(
        enrolled,
        powershell=str(quoted_pwsh),
        default_shell=r"C:\Program Files\PowerShell\7\pwsh.exe",
    )
    runtime = ps_launcher.argv()
    probe = ps_launcher.argv(probe=True)
    escaped = str(quoted_pwsh).replace("'", "''")
    assert runtime[-1] == f"\"& '{escaped}' -NoLogo -NoProfile\""
    assert probe[:-1] == runtime[:-1]
    assert probe[-1].startswith(f"\"& '{escaped}' -NoLogo -NoProfile -EncodedCommand ")
    assert probe[-1].endswith('"')
    encoded = probe[-1].rsplit(" -EncodedCommand ", 1)[1].rstrip('"')
    assert base64.b64decode(encoded).decode("utf-16-le") == TOKEN_PROBE

    bad_ps = tmp_path / "pwsh\u2019bad.exe"
    bad_ps.touch()
    with pytest.raises(ValueError, match="PowerShell"):
        replace(ps_launcher, powershell=str(bad_ps)).validate()

    unsupported = replace(enrolled, default_shell=r"C:\Program Files\Git\bin\bash.exe")
    with pytest.raises(ValueError, match="Unsupported OpenSSH DefaultShell"):
        unsupported.argv()


def test_read_enrollment_marker_and_attached_port_handling(enrolled, monkeypatch):
    marker_path = enrollment_marker_path()
    assert read_enrollment_marker() is None

    marker_path.parent.mkdir(parents=True, exist_ok=True)
    enrollment_id = "a" * 32
    marker_path.write_text(
        json.dumps({"kind": "omnigent-admin-terminal-v1", "id": enrollment_id}),
        encoding="ascii",
    )
    assert read_enrollment_marker() == EnrollmentMarker(id=enrollment_id, mode="fresh", port=22)

    marker_path.write_text(
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": enrollment_id,
                "mode": "attached",
                "port": 2222,
                "leading_separator_length": 0,
            }
        ),
        encoding="ascii",
    )
    assert read_enrollment_marker() == EnrollmentMarker(
        id=enrollment_id, mode="attached", port=2222, leading_separator_length=0
    )
    monkeypatch.setattr(
        "omnigent.terminals.windows_ssh.read_openssh_default_shell",
        lambda: (r"C:\Program Files\PowerShell\7\pwsh.exe", None),
    )
    launcher = windows_ssh_launcher()
    argv = launcher.argv()
    assert launcher.port == 2222
    assert argv[argv.index("-p") + 1] == "2222"
    assert (
        (enrolled.key.parent / "known_hosts")
        .read_text()
        .startswith("[127.0.0.1]:2222 ssh-ed25519 ")
    )
    assert argv[-1].startswith("\"& '")

    for bad in (
        "{not-json",
        "[]",
        json.dumps({"kind": "wrong", "id": enrollment_id}),
        json.dumps({"kind": "omnigent-admin-terminal-v1", "id": "bad"}),
        json.dumps(
            {"kind": "omnigent-admin-terminal-v1", "id": enrollment_id, "mode": "attached"}
        ),
        json.dumps({"kind": "omnigent-admin-terminal-v1", "id": enrollment_id, "port": 22}),
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": enrollment_id,
                "mode": "other",
                "port": 2222,
                "leading_separator_length": 0,
            }
        ),
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": enrollment_id,
                "mode": "attached",
                "leading_separator_length": 0,
            }
        ),
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": enrollment_id,
                "mode": "attached",
                "port": True,
                "leading_separator_length": 0,
            }
        ),
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": enrollment_id,
                "mode": "attached",
                "port": 70000,
                "leading_separator_length": 0,
            }
        ),
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": enrollment_id,
                "mode": "attached",
                "port": 2222,
                "leading_separator_length": False,
            }
        ),
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": enrollment_id,
                "mode": "attached",
                "port": 2222,
                "leading_separator_length": 3,
            }
        ),
        json.dumps([{"kind": "omnigent-admin-terminal-v1", "id": enrollment_id}]),
        json.dumps({"kind": "omnigent-admin-terminal-v1", "id": "A" * 32}),
        json.dumps({"kind": "omnigent-admin-terminal-v1", "id": enrollment_id + "\n"}),
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": enrollment_id,
                "mode": "attached",
                "port": 2222,
                "leading_separator_length": 0,
                "extra": 1,
            }
        ),
    ):
        marker_path.write_text(bad, encoding="ascii")
        with pytest.raises(ValueError):
            read_enrollment_marker()

    assert not elevation.elevated_method_supported("windows_ssh")
    assert admin_terminal.installed_enrollment_mode() is None
    with pytest.raises(ValueError, match="not enabled"):
        elevation.elevated_terminal_spec(TerminalEnvSpec(), method="windows_ssh")


def test_attach_install_reloads_port_and_default_shell_for_probe(enrolled, monkeypatch):
    from omnigent.cli import cli
    from omnigent.host.identity import host_config_path

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    enrolled.key.unlink()
    enrolled.key.with_suffix(".pub").unlink()
    monkeypatch.setattr(
        "omnigent.terminals.windows_ssh.read_openssh_default_shell",
        lambda: (r"C:\Program Files\PowerShell\7\pwsh.exe", None),
    )

    def write_attached_marker(action, argv):
        if action != "Install":
            return
        enrollment_id = argv[argv.index("-EnrollmentId") + 1]
        marker = enrollment_marker_path()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps(
                {
                    "kind": "omnigent-admin-terminal-attached-v1",
                    "id": enrollment_id,
                    "mode": "attached",
                    "port": 2222,
                    "leading_separator_length": 0,
                }
            ),
            encoding="ascii",
        )

    calls = _process_boundary(monkeypatch, enrolled, on_action=write_attached_marker)
    result = CliRunner().invoke(cli, ["host", "admin-terminal", "install"], input="y\n")
    assert result.exit_code == 0, result.output
    config = yaml.safe_load(host_config_path().read_text())
    assert config["host"]["elevated_terminals"] == "windows_ssh"
    ssh_calls = [argv for argv, _ in calls if Path(argv[0]).name == "ssh.exe"]
    assert len(ssh_calls) == 2
    for ssh_argv in ssh_calls:
        assert ssh_argv[ssh_argv.index("-p") + 1] == "2222"
        assert ssh_argv[-1].startswith(f"\"& '{enrolled.powershell}' -NoLogo -NoProfile ")


@pytest.mark.parametrize(
    "stage_detail",
    [
        "elevation: The operation was canceled by the user.",
        "attach preflight: Existing sshd config has PubkeyAuthentication 'no' (must be 'yes').",
        "attach preflight: Enrollment tag 'omnigent-admin-terminal:aaaa' already exists",
        "preflight: Existing ProgramData\\ssh entries without an sshd service",
    ],
)
def test_elevated_preflight_failure_skips_service_remove_and_cleans_local_keys(
    enrolled, monkeypatch, stage_detail
):
    from omnigent.cli import cli
    from omnigent.host.identity import host_config_path

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    enrolled.key.unlink()
    enrolled.key.with_suffix(".pub").unlink()
    config = host_config_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("host:\n  name: kept\n  elevated_terminals: custom\n")
    known_hosts = enrolled.key.parent / "known_hosts"
    known_hosts.write_text("prior-known-host\n")
    calls = _process_boundary(monkeypatch, enrolled, service_failures={"Install": stage_detail})

    result = CliRunner().invoke(cli, ["host", "admin-terminal", "install"], input="y\n")

    assert result.exit_code == 1
    assert stage_detail in result.output
    actions = [argv[argv.index("-Action") + 1] for argv, _ in calls if "-Action" in argv]
    assert actions == ["Preflight", "Install"]
    assert not enrolled.key.exists() and not enrolled.key.with_suffix(".pub").exists()
    assert known_hosts.read_text() == "prior-known-host\n"
    assert yaml.safe_load(config.read_text()) == {
        "host": {"name": "kept", "elevated_terminals": "custom"}
    }


def test_attach_probe_failure_rolls_back_via_remove_with_enrollment_id(enrolled, monkeypatch):
    from omnigent.cli import cli

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    enrolled.key.unlink()
    enrolled.key.with_suffix(".pub").unlink()
    known_hosts = enrolled.key.parent / "known_hosts"
    known_hosts.write_text("prior-known-host\n")
    calls = _process_boundary(monkeypatch, enrolled, token_ok=False)

    result = CliRunner().invoke(cli, ["host", "admin-terminal", "install"], input="y\n")

    assert result.exit_code == 1
    action_calls = [
        (argv[argv.index("-Action") + 1], argv[argv.index("-EnrollmentId") + 1])
        for argv, _ in calls
        if "-Action" in argv
    ]
    assert [action for action, _ in action_calls] == ["Preflight", "Install", "Remove"]
    assert action_calls[1][1] == action_calls[2][1] and len(action_calls[1][1]) == 32
    assert not enrolled.key.exists() and not enrolled.key.with_suffix(".pub").exists()
    assert known_hosts.read_text() == "prior-known-host\n"


def test_failed_rollback_remove_still_cleans_local_keys(enrolled, monkeypatch):
    from omnigent.cli import cli

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    enrolled.key.unlink()
    enrolled.key.with_suffix(".pub").unlink()
    _process_boundary(
        monkeypatch,
        enrolled,
        service_failures={"Install": "authorized keys: locked", "Remove": "removal denied"},
    )

    result = CliRunner().invoke(cli, ["host", "admin-terminal", "install"], input="y\n")

    assert result.exit_code == 1
    assert (
        "Automatic cleanup incomplete for SSH service (Windows admin-terminal Remove failed"
        in result.output
    )
    assert not enrolled.key.exists() and not enrolled.key.with_suffix(".pub").exists()


def test_cli_remove_in_attached_mode_uses_non_destructive_copy(enrolled, monkeypatch):
    from omnigent.cli import cli

    monkeypatch.setattr("omnigent._platform.IS_WINDOWS", True)
    marker = enrollment_marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "kind": "omnigent-admin-terminal-attached-v1",
                "id": "b" * 32,
                "mode": "attached",
                "port": 2222,
                "leading_separator_length": 0,
            }
        ),
        encoding="ascii",
    )
    calls = _process_boundary(monkeypatch, enrolled)

    declined = CliRunner().invoke(cli, ["host", "admin-terminal", "remove"], input="n\n")
    assert declined.exit_code == 1
    assert "existing OpenSSH service will not be modified" in declined.output
    assert calls == []

    accepted = CliRunner().invoke(cli, ["host", "admin-terminal", "remove"], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert "existing OpenSSH service left untouched" in accepted.output
    assert "require a reboot" not in accepted.output
    assert [argv[argv.index("-Action") + 1] for argv, _ in calls] == ["CheckOwned", "Remove"]


def test_ps1_attach_checks_refusal_messages_and_elevation_gate():
    script = Path(admin_terminal.__file__).with_name("windows_admin_terminal.ps1").read_text()
    spec_fn = script.split("function Get-SshdServiceSpec", 1)[1].split(
        "function Assert-SupportedDefaultShell", 1
    )[0]
    attachable = script.split("function Assert-Attachable", 1)[1].split(
        "function Assert-Owned {", 1
    )[0]
    dump_fn = script.split("function Invoke-SshdDumpConfig", 1)[1].split(
        "function ConvertFrom-SshdConfigDump", 1
    )[0]
    acl_fn = script.split("function Assert-AdminKeysAcl", 1)[1].split(
        "function Assert-Attachable", 1
    )[0]
    preflight_dispatch = script.split("if ($Action -eq 'Preflight') {", 1)[1].split(
        "if ($Action -eq 'CheckOwned') {", 1
    )[0]

    assert "unsupported argument" in spec_fn
    assert "Resolve-SshdServiceConfigPath" in spec_fn
    assert "relative -f config path" in spec_fn
    assert "IsPathFullyQualified" not in spec_fn
    assert r"^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+)" in spec_fn
    assert "invalid -f argument" in spec_fn
    assert "-T -f $ConfigPath -C $context" in dump_fn
    assert "lport=$LocalPort" in dump_fn
    assert "return $stdoutLines" in dump_fn and "return ,$stdoutLines" not in dump_fn
    assert "Get-Acl -LiteralPath $Path" in acl_fn
    assert "Set-Acl" not in acl_fn
    assert "'S-1-5-18'" in acl_fn and "'S-1-5-32-544'" in acl_fn
    assert "S-1-5-80-" not in acl_fn
    assert "icacls" in acl_fn

    assert "PubkeyAuthentication" in attachable and "Restart-Service sshd" in attachable
    assert "AuthenticationMethods" in attachable and "'publickey'" in attachable
    assert "__programdata__/ssh/administrators_authorized_keys" in attachable
    assert "__programdata__/ssh/ssh_host_ed25519_key" in attachable
    assert "127\\.0\\.0\\.1:(\\d+)" in attachable and "0\\.0\\.0\\.0:(\\d+)" in attachable
    assert "does not exist; attach mode only appends" in attachable
    assert "UTF-16 encoded" in attachable
    assert "Assert-Attachable -RunSshdConfigCheck:(Test-IsAdministrator)" in preflight_dispatch


def test_ps1_attach_install_and_remove_preserve_existing_ssh_setup():
    script = Path(admin_terminal.__file__).with_name("windows_admin_terminal.ps1").read_text()
    write_marker_fn = script.split("function Write-EnrollmentMarker", 1)[1].split(
        "function Add-AttachedAuthorizedKey", 1
    )[0]
    add_fn = script.split("function Add-AttachedAuthorizedKey", 1)[1].split(
        "function Remove-AttachedAuthorizedKey", 1
    )[0]
    remove_fn = script.split("function Remove-AttachedAuthorizedKey", 1)[1].split(
        "function Write-Failure", 1
    )[0]
    install_body = script.split("if ($Action -eq 'Install') {", 1)[1].split(
        "$step = 'ownership check'", 1
    )[0]
    attach_install = install_body.split("if ($mode -ceq 'attached') {", 1)[1].split(
        "exit 0\n        }", 1
    )[0]
    attach_remove = script.split("$step = 'ownership check'", 1)[1].split(
        "$step = 'service removal'", 1
    )[0]

    assert "Remove-Item -LiteralPath $marker -Force" in write_marker_fn
    assert 'from="127.0.0.1",no-port-forwarding,no-agent-forwarding,no-X11-forwarding ' in add_fn
    assert "CreateNew" not in add_fn and "Protect-File" not in add_fn
    assert "Assert-AdminKeysAcl $Path" in add_fn
    assert "[scriptblock]$BeforeWrite = $null" in add_fn
    assert (
        add_fn.index("refusing duplicate entry.")
        < add_fn.index("& $BeforeWrite")
        < add_fn.index("$file.Write(")
    )
    assert "Assert-AdminKeysAcl $Path" in remove_fn
    assert "$matchesFound.Count -gt 1" in remove_fn

    assert "Add-AttachedAuthorizedKey" in attach_install
    assert "-BeforeWrite" in attach_install
    assert attach_install.index("Add-AttachedAuthorizedKey") < attach_install.index(
        "Write-EnrollmentMarker -Mode 'attached' -Port $attachPort"
    )
    assert "$script:step = 'authorized keys'" in attach_install
    assert "omnigent-admin-terminal-attached-v1" in script
    for forbidden in (
        "Add-WindowsCapability",
        "Set-Content -LiteralPath $configPath",
        "ssh-keygen.exe",
        "Remove-NetFirewallRule",
        "Set-Service sshd",
        "Start-Service sshd",
    ):
        assert forbidden not in attach_install

    assert "Remove-AttachedAuthorizedKey" in attach_remove
    assert "omnigent-admin-terminal-attached-v1" in attach_remove
    assert "Remove-Item" not in remove_fn


_PS_RUNTIME = shutil.which("pwsh") or shutil.which("powershell")


@pytest.mark.skipif(_PS_RUNTIME is None, reason="requires PowerShell runtime")
def test_ps1_native_parser_and_attached_key_byte_roundtrip(tmp_path):
    assert _PS_RUNTIME is not None
    ps1_path = Path(admin_terminal.__file__).with_name("windows_admin_terminal.ps1")
    ps1_text = ps1_path.read_text(encoding="utf-8")
    defs = ps1_text[
        ps1_text.index("function Test-IsAdministrator") : ps1_text.index("$step = $Action")
    ]
    eid = "c" * 32
    pub = "ssh-ed25519 " + base64.b64encode(b"x" * 32).decode("ascii")
    expected_line = (
        'from="127.0.0.1",no-port-forwarding,no-agent-forwarding,no-X11-forwarding '
        f"{pub} omnigent-admin-terminal:{eid}"
    )
    fresh_marker_json = json.dumps({"kind": "omnigent-admin-terminal-v1", "id": eid})
    attached_marker_json = json.dumps(
        {
            "kind": "omnigent-admin-terminal-attached-v1",
            "id": eid,
            "mode": "attached",
            "port": 2222,
            "leading_separator_length": 1,
        }
    )
    harness = tmp_path / "harness.ps1"
    harness.write_text(
        "\n".join(
            [
                "param([string]$ScriptPath, [string]$DefsPath, [string]$WorkDir)",
                "$ErrorActionPreference = 'Stop'",
                "$env:ProgramData = $WorkDir",
                "$sshDirectory = Join-Path $WorkDir 'ssh'",
                "$marker = Join-Path $WorkDir 'marker'",
                "$EnrollmentId = ''",
                "$capability = 'OpenSSH.Server~~~~0.0.1.0'",
                "$systemSsh = Join-Path $WorkDir 'OpenSSH'",
                "$hostKeyNames = @('ssh_host_ed25519_key')",
                "$utf8NoBom = [Text.UTF8Encoding]::new($false)",
                "$p = [System.Management.Automation.Language.Parser]",
                "$toks = $null; $errs = $null",
                "[void]$p::ParseFile($ScriptPath, [ref]$toks, [ref]$errs)",
                "if ($errs.Count -ne 0) { throw $errs[0].Message }",
                ". $DefsPath",
                "function Assert-AdminKeysAcl([string]$Path) {}",
                "$d = @(",
                "  'port 2222',",
                "  'pubkeyauthentication yes',",
                "  'listenaddress 127.0.0.1:2222',",
                "  'listenaddress 0.0.0.0:2222',",
                "  'hostkey __PROGRAMDATA__/ssh/ssh_host_ed25519_key'",
                ")",
                "$parsed = ConvertFrom-SshdConfigDump $d",
                "if ($parsed.Single['pubkeyauthentication'] -ne 'yes') { throw 'parse single' }",
                "if ($parsed.ListenAddresses.Count -ne 2) { throw 'parse listen' }",
                "if ($parsed.HostKeys.Count -ne 1) { throw 'parse hostkey' }",
                "$defCfg = 'C:\\ProgramData\\ssh\\sshd_config'",
                "$customCfg = 'C:\\custom\\sshd_config'",
                "$cfgOk1 = Resolve-SshdServiceConfigPath `",
                '  -PathName "sshd.exe -f $customCfg" `',
                "  -Tokens @('sshd.exe', '-f', $customCfg) -DefaultConfigPath $defCfg",
                "if ($cfgOk1 -cne $customCfg) { throw 'cfgOk1' }",
                "$cfgOk2 = Resolve-SshdServiceConfigPath `",
                '  -PathName "sshd.exe -f$customCfg" `',
                "  -Tokens @('sshd.exe', \"-f$customCfg\") -DefaultConfigPath $defCfg",
                "if ($cfgOk2 -cne $customCfg) { throw 'cfgOk2' }",
                "foreach ($badTokens in @(",
                "  @('sshd.exe', '-f', 'sshd_config'),",
                "  @('sshd.exe', '-f', '.\\sshd_config'),",
                "  @('sshd.exe', '-fsshd_config'),",
                "  @('sshd.exe', '-f', '\\sshd_config'),",
                "  @('sshd.exe', '-f', 'C:sshd_config'),",
                "  @('sshd.exe', '-f   '),",
                "  @('sshd.exe', '-p', '2222')",
                ")) {",
                "  $threwCfg = $false",
                "  try {",
                "    [void](Resolve-SshdServiceConfigPath `",
                "      -PathName ($badTokens -join ' ') `",
                "      -Tokens $badTokens -DefaultConfigPath $defCfg)",
                "  } catch { $threwCfg = $true }",
                "  if (-not $threwCfg) {",
                "    throw \"expected service arg refusal: $($badTokens -join ' ')\"",
                "  }",
                "}",
                "foreach ($badMarker in @(",
                f'  \'[{{"kind":"omnigent-admin-terminal-v1","id":"{eid}"}}]\',',
                f'  \'{{"kind":"omnigent-admin-terminal-v1","id":"{eid.upper()}"}}\',',
                f'  \'{{"kind":"omnigent-admin-terminal-v1","id":"{eid}\\n"}}\'',
                ")) {",
                "  [IO.File]::WriteAllText($marker, $badMarker, $utf8NoBom)",
                "  $threwMarker = $false",
                "  try { [void](Assert-Owned) } catch { $threwMarker = $true }",
                '  if (-not $threwMarker) { throw "expected marker refusal: $badMarker" }',
                "}",
                f"[IO.File]::WriteAllText($marker, '{fresh_marker_json}', $utf8NoBom)",
                "if ((Assert-Owned).id -cne '" + eid + "') { throw 'fresh marker valid' }",
                f"[IO.File]::WriteAllText($marker, '{attached_marker_json}', $utf8NoBom)",
                "if ((Assert-Owned).mode -cne 'attached') { throw 'attached marker valid' }",
                "$missing = Join-Path $WorkDir 'missing_keys'",
                "$threw = $false",
                f"try {{ Add-AttachedAuthorizedKey -Path $missing -PublicBlob '{pub}' "
                + f"-EnrollmentId '{eid}' }} catch {{ $threw = $true }}",
                "if (-not $threw) { throw 'expected missing-file refusal' }",
                "foreach ($c in @(",
                "  @{ N='empty'; B=''; S=0; Eol=\"`n\" },",
                '  @{ N=\'lf\'; B="ssh-ed25519 AAA a`n"; S=0; Eol="`n" },',
                '  @{ N=\'cr\'; B="ssh-ed25519 AAA a`r"; S=1; Eol="`n" },',
                '  @{ N=\'crlf\'; B="ssh-ed25519 AAA a`r`nssh-ed25519 BBB b"; S=2; Eol="`r`n" }',
                ")) {",
                "  $fp = Join-Path $WorkDir $c.N",
                "  $raw = [byte[]][Text.Encoding]::ASCII.GetBytes($c.B)",
                "  [IO.File]::WriteAllBytes($fp, $raw)",
                f"  $s = Add-AttachedAuthorizedKey -Path $fp -PublicBlob '{pub}' "
                + f"-EnrollmentId '{eid}'",
                '  if ($s -ne $c.S) { throw "Bad sep $s" }',
                "  $midText = [IO.File]::ReadAllText($fp, $utf8NoBom)",
                f"  $expectedTail = '{expected_line}' + $c.Eol",
                "  $okTail = $midText.EndsWith($expectedTail, [StringComparison]::Ordinal)",
                "  if (-not $okTail) { throw 'bad appended line' }",
                "  Remove-AttachedAuthorizedKey -Path $fp "
                + f"-EnrollmentId '{eid}' -LeadingSeparatorLength $s",
                "  $after = [Convert]::ToBase64String([IO.File]::ReadAllBytes($fp))",
                "  if ($after -cne [Convert]::ToBase64String($raw)) { throw 'byte drift' }",
                "}",
                "$dupOne = Join-Path $WorkDir 'dup_one'",
                f'$dupOneText = "ssh-ed25519 AAA k1 omnigent-admin-terminal:{eid}`n"',
                "[IO.File]::WriteAllText($dupOne, $dupOneText, $utf8NoBom)",
                "$dupErr = ''",
                "try {",
                f"  [void](Add-AttachedAuthorizedKey -Path $dupOne -PublicBlob '{pub}' `",
                f"    -EnrollmentId '{eid}' -BeforeWrite {{ throw 'marker must not run' }})",
                "} catch { $dupErr = $_.Exception.Message }",
                "if ($dupErr -notmatch 'already exists') {",
                '  throw "unexpected dupOne error: $dupErr"',
                "}",
                "if ([IO.File]::ReadAllText($dupOne) -cne $dupOneText) { throw 'dupOne mutated' }",
                "$dup = Join-Path $WorkDir 'dup'",
                f'$dupText = "ssh-ed25519 AAA k1 omnigent-admin-terminal:{eid}`n'
                + f'ssh-ed25519 BBB k2 omnigent-admin-terminal:{eid}`n"',
                "[IO.File]::WriteAllText($dup, $dupText, $utf8NoBom)",
                "$threwDup = $false",
                f"try {{ Remove-AttachedAuthorizedKey -Path $dup -EnrollmentId '{eid}' "
                + "-LeadingSeparatorLength 0 } catch { $threwDup = $true }",
                "if (-not $threwDup) { throw 'expected dup refusal' }",
                "if ([IO.File]::ReadAllText($dup) -cne $dupText) { throw 'dup mutated' }",
            ]
        ),
        encoding="utf-8",
    )
    defs_file = tmp_path / "defs.ps1"
    defs_file.write_text(defs, encoding="utf-8")
    proc = subprocess.run(
        [
            _PS_RUNTIME,
            "-NonInteractive",
            "-NoLogo",
            "-NoProfile",
            "-File",
            str(harness),
            "-ScriptPath",
            str(ps1_path),
            "-DefsPath",
            str(defs_file),
            "-WorkDir",
            str(tmp_path),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
