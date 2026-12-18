"""Pinned loopback SSH launcher for the explicitly enrolled Windows host."""

from __future__ import annotations

import base64
import binascii
import importlib
import json
import os
import re
import shutil
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

SSH_ENV_UNSET = ["SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "SSH_AUTH_SOCK", "SSH_AGENT_PID"]
_MAGIC = b"openssh-key-v1\0"
_OPENSSH_LABEL = b"OPENSSH PRIVATE KEY"
_KEY_ERROR = "admin key must be encrypted Ed25519 with bcrypt rounds >= 64; recreate it"
TOKEN_PROBE = (
    "$groups = whoami /groups /fo csv /nh; "
    "$principal = [Security.Principal.WindowsPrincipal]::new("
    "[Security.Principal.WindowsIdentity]::GetCurrent()); "
    "if ($LASTEXITCODE -ne 0 -or "
    "-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) "
    "-or -not ($groups -match 'S-1-16-12288')) { exit 1 }; "
    "Write-Output 'OMNIGENT_ADMIN_TOKEN_OK'"
)


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.offset = 0

    def number(self) -> int:
        if len(self.data) - self.offset < 4:
            raise ValueError(_KEY_ERROR)
        value = struct.unpack_from(">I", self.data, self.offset)[0]
        self.offset += 4
        return value

    def string(self) -> bytes:
        length = self.number()
        end = self.offset + length
        if end > len(self.data):
            raise ValueError(_KEY_ERROR)
        value = self.data[self.offset : end]
        self.offset = end
        return value

    def done(self) -> None:
        if self.offset != len(self.data):
            raise ValueError(_KEY_ERROR)


def ed25519_public_blob(text: str) -> bytes:
    """Validate the public-key shape without interpreting comments or options."""
    try:
        fields = text.strip().split()
        if len(fields) < 2 or fields[0] != "ssh-ed25519":
            raise ValueError(_KEY_ERROR)
        blob = base64.b64decode(fields[1], validate=True)
        reader = _Reader(blob)
        if reader.string() != b"ssh-ed25519" or len(reader.string()) != 32:
            raise ValueError(_KEY_ERROR)
        reader.done()
        return blob
    except (binascii.Error, UnicodeError) as exc:
        raise ValueError(_KEY_ERROR) from exc


def openssh_key_armor() -> tuple[bytes, bytes]:
    """Return the OpenSSH envelope boundaries without carrying an armored key."""
    return b"-----BEGIN " + _OPENSSH_LABEL + b"-----", b"-----END " + _OPENSSH_LABEL + b"-----"


def validate_encrypted_key(key: bytes, public_key: str) -> None:
    """Check PROTOCOL.key encryption metadata; never decrypt or return key bytes."""
    try:
        lines = key.strip().splitlines()
        begin, end = openssh_key_armor()
        if len(key) > 16384 or len(lines) < 3 or lines[0] != begin or lines[-1] != end:
            raise ValueError(_KEY_ERROR)
        decoded = base64.b64decode(b"".join(lines[1:-1]), validate=True)
        if not decoded.startswith(_MAGIC):
            raise ValueError(_KEY_ERROR)
        reader = _Reader(decoded[len(_MAGIC) :])
        cipher, kdf, options = reader.string(), reader.string(), reader.string()
        # ssh-keygen's default and its AES alternatives have 16-byte blocks.
        if (
            cipher
            not in {
                b"aes128-ctr",
                b"aes192-ctr",
                b"aes256-ctr",
                b"aes128-cbc",
                b"aes192-cbc",
                b"aes256-cbc",
            }
            or kdf != b"bcrypt"
        ):
            raise ValueError(_KEY_ERROR)
        bcrypt = _Reader(options)
        salt, rounds = bcrypt.string(), bcrypt.number()
        bcrypt.done()
        if len(salt) != 16 or rounds < 64 or reader.number() != 1:
            raise ValueError(_KEY_ERROR)
        if reader.string() != ed25519_public_blob(public_key):
            raise ValueError(_KEY_ERROR)
        encrypted = reader.string()
        reader.done()
        if len(encrypted) < 144 or len(encrypted) % 16:
            raise ValueError(_KEY_ERROR)
    except (binascii.Error, UnicodeError, struct.error) as exc:
        raise ValueError(_KEY_ERROR) from exc


_FRESH_MARKER_KIND = "omnigent-admin-terminal-v1"
_ATTACHED_MARKER_KIND = "omnigent-admin-terminal-attached-v1"


@dataclass(frozen=True)
class EnrollmentMarker:
    id: str
    mode: Literal["fresh", "attached"] = "fresh"
    port: int = 22
    leading_separator_length: int = 0


def enrollment_marker_path() -> Path:
    """Return the Windows enrollment marker location."""
    return (
        Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
        / "Omnigent"
        / "admin-terminal-installed"
    )


def read_enrollment_marker(path: Path | None = None) -> EnrollmentMarker | None:
    """Read and validate the Windows enrollment marker, or return None if absent."""
    resolved = path if path is not None else enrollment_marker_path()
    try:
        raw = resolved.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Omnigent enrollment marker at {resolved} is not readable") from exc
    try:
        record = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Omnigent enrollment marker is not valid JSON") from exc
    if not isinstance(record, dict):
        raise ValueError("Omnigent enrollment marker must be a JSON object")
    enrollment_id = record.get("id")
    if not isinstance(enrollment_id, str) or not re.fullmatch(r"[a-f0-9]{32}", enrollment_id):
        raise ValueError("Enrollment marker id is missing or invalid")
    kind = record.get("kind")
    if kind == _FRESH_MARKER_KIND:
        if set(record.keys()) != {"kind", "id"}:
            raise ValueError("Fresh enrollment marker contains unexpected fields")
        return EnrollmentMarker(id=enrollment_id, mode="fresh", port=22)
    if kind == _ATTACHED_MARKER_KIND:
        if record.get("mode") != "attached":
            raise ValueError("Enrollment marker mode is invalid")
        port = record.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("Enrollment marker port is invalid")
        leading_sep = record.get("leading_separator_length")
        if (
            isinstance(leading_sep, bool)
            or not isinstance(leading_sep, int)
            or leading_sep not in (0, 1, 2)
        ):
            raise ValueError("Enrollment marker leading_separator_length is invalid")
        if set(record.keys()) != {"kind", "id", "mode", "port", "leading_separator_length"}:
            raise ValueError("Attached enrollment marker contains unexpected fields")
        return EnrollmentMarker(
            id=enrollment_id,
            mode="attached",
            port=port,
            leading_separator_length=leading_sep,
        )
    raise ValueError("Enrollment marker kind is invalid")


def read_openssh_default_shell() -> tuple[str | None, str | None]:
    """Read HKLM\\SOFTWARE\\OpenSSH DefaultShell and DefaultShellCommandOption on Windows."""
    try:
        winreg = importlib.import_module("winreg")
    except ImportError:
        return None, None
    access = getattr(winreg, "KEY_READ", 0x20019) | getattr(winreg, "KEY_WOW64_64KEY", 0x0100)
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OpenSSH", 0, access)
    except FileNotFoundError:
        return None, None
    with key:
        values: list[str | None] = []
        for value_name in ("DefaultShell", "DefaultShellCommandOption"):
            try:
                raw, _reg_type = winreg.QueryValueEx(key, value_name)
            except FileNotFoundError:
                values.append(None)
            else:
                if not isinstance(raw, str) or not raw.strip():
                    raise ValueError(
                        f"Invalid HKLM\\SOFTWARE\\OpenSSH\\{value_name} registry value; "
                        "expected a non-empty string."
                    )
                values.append(raw.strip())
        return values[0], values[1]


def classify_default_shell(
    default_shell: str | None, command_option: str | None = None
) -> Literal["cmd", "powershell"]:
    """Classify the OpenSSH DefaultShell into cmd or powershell quoting semantics."""
    shell = (default_shell or "").strip()
    basename = shell.replace("\\", "/").rsplit("/", 1)[-1].lower() if shell else ""
    option = (command_option or "").strip()
    if not shell or basename == "cmd.exe":
        if option and option.lower() != "/c":
            raise ValueError(
                f"Unsupported OpenSSH DefaultShellCommandOption {option!r} for cmd.exe; "
                r"remove DefaultShellCommandOption or set it to '/c' under HKLM\SOFTWARE\OpenSSH."
            )
        return "cmd"
    if basename in {"pwsh.exe", "powershell.exe"}:
        if option and option.lower() not in {"-c", "-command"}:
            raise ValueError(
                f"Unsupported OpenSSH DefaultShellCommandOption {option!r} for {basename}; "
                "remove DefaultShellCommandOption or set it to '-c' or '-Command' under "
                r"HKLM\SOFTWARE\OpenSSH."
            )
        return "powershell"
    raise ValueError(
        f"Unsupported OpenSSH DefaultShell {shell!r}; set "
        r"HKLM\SOFTWARE\OpenSSH\DefaultShell to cmd.exe, powershell.exe, or pwsh.exe "
        "(or remove DefaultShell to use cmd.exe)."
    )


@dataclass(frozen=True)
class WindowsSshLauncher:
    ssh: Path
    key: Path
    host_key: Path
    powershell: str
    username: str
    port: int = 22
    default_shell: str | None = None
    default_shell_command_option: str | None = None
    marker_error: str | None = None
    shell_error: str | None = None

    def validate(self) -> None:
        if self.marker_error is not None:
            raise ValueError(self.marker_error)
        if self.shell_error is not None:
            raise ValueError(self.shell_error)
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1 <= self.port <= 65535
        ):
            raise ValueError("invalid admin SSH port")
        shell_kind = classify_default_shell(self.default_shell, self.default_shell_command_option)
        if not self.ssh.is_file():
            raise ValueError("Windows OpenSSH client is missing")
        if not Path(self.powershell).is_file():
            raise ValueError("admin PowerShell executable is missing")
        if shell_kind == "cmd":
            if re.search(r'["%!^&|<>\r\n\x00]', self.powershell):
                raise ValueError("admin PowerShell path cannot be safely quoted for cmd.exe")
        elif re.search(r'["\r\n\x00\u2018\u2019\u201a\u201b]', self.powershell):
            raise ValueError("admin PowerShell path cannot be safely quoted for PowerShell")
        if not re.fullmatch(r"[\w .-]+", self.username) or self.username.startswith("-"):
            raise ValueError("invalid local Windows admin username")
        try:
            if self.key.stat().st_size > 16384:
                raise ValueError(_KEY_ERROR)
            validate_encrypted_key(self.key.read_bytes(), self.key.with_suffix(".pub").read_text())
            ed25519_public_blob(self.host_key.read_text())
        except OSError as exc:
            raise ValueError("admin SSH enrollment files are missing or unreadable") from exc

    def remote_command(self, *, probe: bool = False) -> str:
        """Format the remote PowerShell command for the OpenSSH server's DefaultShell."""
        if self.shell_error is not None:
            raise ValueError(self.shell_error)
        shell_kind = classify_default_shell(self.default_shell, self.default_shell_command_option)
        suffix = " -NoLogo -NoProfile"
        if probe:
            encoded = base64.b64encode(TOKEN_PROBE.encode("utf-16-le")).decode("ascii")
            suffix += " -EncodedCommand " + encoded
        if shell_kind == "powershell":
            escaped = self.powershell.replace("'", "''")
            return f"\"& '{escaped}'{suffix}\""
        return f'"{self.powershell}"{suffix}'

    def argv(self, *, probe: bool = False) -> list[str]:
        self.validate()
        blob = ed25519_public_blob(self.host_key.read_text())
        known_hosts = self.key.parent / "known_hosts"
        known_host = "127.0.0.1" if self.port == 22 else f"[127.0.0.1]:{self.port}"
        fd, name = tempfile.mkstemp(dir=self.key.parent, prefix=".known-hosts-")
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(
                    f"{known_host} ssh-ed25519 " + base64.b64encode(blob).decode("ascii") + "\n"
                )
            os.replace(name, known_hosts)
        finally:
            Path(name).unlink(missing_ok=True)
        option_path = known_hosts.as_posix().replace("%", "%%")
        args = [
            str(self.ssh),
            "-F",
            "NUL",
            "-i",
            str(self.key),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "PreferredAuthentications=publickey",
            "-o",
            f'UserKnownHostsFile="{option_path}"',
            "-o",
            "GlobalKnownHostsFile=NUL",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "LogLevel=ERROR",
            "-o",
            "NumberOfPasswordPrompts=3",
            "-o",
            "ConnectTimeout=10",
            "-tt",
        ]
        if self.port != 22:
            args.extend(["-p", str(self.port)])
        args.extend(["-l", self.username.lower(), "127.0.0.1", self.remote_command(probe=probe)])
        return args


def windows_ssh_launcher() -> WindowsSshLauncher:
    """Resolve the host's launcher afresh so replacement enrollment fails closed."""
    system = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "OpenSSH"
    key = (
        Path(os.environ.get("USERPROFILE", str(Path.home())))
        / ".omnigent"
        / "admin-terminal"
        / "id_ed25519"
    )
    host_key = (
        Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "ssh" / "ssh_host_ed25519_key.pub"
    )
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if powershell is None:
        raise ValueError("admin terminals require PowerShell")
    port = 22
    marker_error: str | None = None
    try:
        marker = read_enrollment_marker()
    except (OSError, ValueError) as exc:
        marker_error = str(exc)
    else:
        if marker is not None:
            port = marker.port
    default_shell: str | None = None
    command_option: str | None = None
    shell_error: str | None = None
    try:
        default_shell, command_option = read_openssh_default_shell()
    except (OSError, ValueError) as exc:
        shell_error = str(exc)
    return WindowsSshLauncher(
        system / "ssh.exe",
        key,
        host_key,
        powershell,
        os.environ.get("USERNAME", ""),
        port=port,
        default_shell=default_shell,
        default_shell_command_option=command_option,
        marker_error=marker_error,
        shell_error=shell_error,
    )
