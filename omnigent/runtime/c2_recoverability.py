"""Mechanical host-side recoverability evidence and execution binding for C2 removals."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import os
import select
import shlex
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from omnigent.permission_tiers.pi_light import (
    _ENV_TEMPLATES,
    _SECRET_DIR_SUFFIXES,
    PiHostFacts,
    _delete_reason,
    _is_critical,
    _is_key_material,
    _parts,
)

CAP_C2_RECOVERABILITY = "c2_recoverability_v1"
CAP_C2_EXECUTION_BINDING = "c2_execution_binding_v1"
MAX_INSPECT_ENTRIES = 2000
MAX_HASH_BYTES = 64 * 1024 * 1024
MAX_SYMLINK_BYTES = 4096
DEFAULT_GIT_TIMEOUT_S = 5.0

VALID_C2_EVIDENCE_CATEGORIES = frozenset(
    {"local_git_commit", "verified_backup", "disposable_task_output"}
)
VALID_C2_UNVERIFIED_REASONS = frozenset(
    {
        "ambiguous_symlink",
        "attribute_mismatch",
        "backup_missing_or_mismatch",
        "blind",
        "compound_action",
        "empty_untracked_directory",
        "execution_binding_unavailable",
        "git_history_loss",
        "host_inspection_unavailable",
        "missing_git_object",
        "nested_repository",
        "outside_workspace",
        "protected_path",
        "scan_incomplete",
        "special_file",
        "target_missing",
        "uncommitted_or_modified",
        "unsupported_action",
        "unsupported_expansion",
        "unsupported_flags",
        "unsupported_target",
        "untracked_or_ignored_entries",
        "unverified_filter_or_external_payload",
    }
)
VALID_C2_MISMATCH_REASONS = VALID_C2_UNVERIFIED_REASONS | frozenset(
    {
        "binding_mismatch",
        "command_changed",
        "recovery_source_changed",
        "recovery_unverified",
        "target_changed",
        "workspace_changed",
    }
)

_RM_ALLOWED_FLAGS = frozenset(
    {"-f", "--force", "-r", "-R", "--recursive", "-d", "--dir", "-v", "--verbose", "-i", "-I"}
)
_RM_ALLOWED_SHORT = frozenset("frRdviI")
_RMDIR_ALLOWED_FLAGS = frozenset({"--ignore-fail-on-non-empty", "-v", "--verbose"})
_RMDIR_ALLOWED_SHORT = frozenset("v")
_SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh"})
_SHELL_EXEC_FLAGS = frozenset({"-c", "-lc"})
_REMOVAL_TOOLS = frozenset({"rm", "rmdir", "unlink"})
_BROAD_REMOVAL_TOOLS = frozenset(
    {"rm", "rmdir", "unlink", "srm", "shred", "del", "erase", "rd", "remove-item", "ri"}
)
_PROTECTED_DIRS = frozenset(
    {".secrets", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".password-store", "keychains"}
)
_PROTECTED_FILENAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        ".env.development",
        ".env.staging",
        ".netrc",
        "_netrc",
        ".git-credentials",
        ".pypirc",
        ".npmrc",
        "oauth_creds.json",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "secrets.toml",
        "auth.json",
        ".credentials.json",
    }
)
_UNQUOTED_FORBIDDEN_CHARS = frozenset(";&|()<>$`*?[~\n\r")
_DOUBLE_QUOTE_FORBIDDEN_CHARS = frozenset("$`")
_STRIPPED_GIT_ENV_KEYS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    }
)
_VALID_HEX64 = frozenset("0123456789abcdef")
_DARWIN_IGNORED_XATTRS = frozenset({b"com.apple.provenance"})
_DARWIN_XATTR_NOFOLLOW = 0x0001
_DARWIN_ACL_TYPE_EXTENDED = 0x00000100
_DARWIN_ACL_FIRST_ENTRY = 0
_darwin_libc: ctypes.CDLL | None = None
_darwin_libc_loaded = False


def _sha256_json(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _VALID_HEX64 for ch in value)


def _tool_basename(raw: str) -> str:
    return os.path.basename(raw.replace("\\", "/")).removesuffix(".exe").lower()


def _load_darwin_libc() -> ctypes.CDLL | None:
    global _darwin_libc, _darwin_libc_loaded
    if _darwin_libc_loaded:
        return _darwin_libc
    _darwin_libc_loaded = True
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.listxattr.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_size_t,
            ctypes.c_int,
        ]
        libc.listxattr.restype = ctypes.c_ssize_t
        libc.acl_get_link_np.argtypes = [ctypes.c_char_p, ctypes.c_int]
        libc.acl_get_link_np.restype = ctypes.c_void_p
        libc.acl_free.argtypes = [ctypes.c_void_p]
        libc.acl_free.restype = ctypes.c_int
        libc.acl_get_entry.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        libc.acl_get_entry.restype = ctypes.c_int
        _darwin_libc = libc
    except (OSError, AttributeError):
        _darwin_libc = None
    return _darwin_libc


def _read_process_umask() -> int | None:
    """Read the current POSIX process umask without mutating global state."""
    if os.name != "posix":
        return None
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
                for line in fh:
                    if line.startswith("Umask:"):
                        val = int(line.split(":", 1)[1].strip(), 8)
                        return val if 0 <= val <= 0o777 else None
        except (OSError, ValueError):
            return None
        return None
    try:
        proc = subprocess.run(
            ["/bin/sh", "-c", "umask"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    else:
        if proc.returncode != 0:
            return None
        try:
            raw_val = int(proc.stdout.decode("ascii").strip(), 8)
        except (UnicodeDecodeError, ValueError):
            return None
        else:
            return raw_val if 0 <= raw_val <= 0o777 else None


def _has_unrestorable_xattrs_or_acl(path: str) -> bool:
    """Fail closed when xattrs, ACLs, or platform inspection are unrestorable or unknown."""
    if hasattr(os, "listxattr"):
        try:
            names = os.listxattr(path, follow_symlinks=False)  # type: ignore[attr-defined]
        except OSError as exc:
            if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                return False
            return True
        return bool(names)
    if sys.platform == "darwin":
        libc = _load_darwin_libc()
        if libc is None:
            return True
        path_bytes = os.fsencode(path)
        ctypes.set_errno(0)
        size = libc.listxattr(path_bytes, None, 0, _DARWIN_XATTR_NOFOLLOW)
        if size < 0:
            err = ctypes.get_errno()
            if err not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                return True
        elif size > 0:
            buf = ctypes.create_string_buffer(size)
            ctypes.set_errno(0)
            read_size = libc.listxattr(path_bytes, buf, size, _DARWIN_XATTR_NOFOLLOW)
            if read_size < 0:
                return True
            raw_names = [name for name in buf.raw[:read_size].split(b"\x00") if name]
            if any(name not in _DARWIN_IGNORED_XATTRS for name in raw_names):
                return True
        ctypes.set_errno(0)
        acl = libc.acl_get_link_np(path_bytes, _DARWIN_ACL_TYPE_EXTENDED)
        if not acl:
            err = ctypes.get_errno()
            if err not in {errno.ENOENT, errno.ENOTSUP, errno.EOPNOTSUPP}:
                return True
            return False
        try:
            entry = ctypes.c_void_p()
            rc = libc.acl_get_entry(acl, _DARWIN_ACL_FIRST_ENTRY, ctypes.byref(entry))
            return rc == 0
        finally:
            libc.acl_free(acl)
    return True


def _expected_restored_git_gid(target_root: str) -> int | None:
    """Return the group id Git checkout assigns to newly created paths, or None if unknown."""
    if os.name != "posix" or not hasattr(os, "getegid"):
        return None
    try:
        parent_st = os.lstat(os.path.dirname(target_root))
    except OSError:
        return None
    if (parent_st.st_mode & 0o2000) != 0:
        return None
    if sys.platform == "darwin" or sys.platform.startswith(("freebsd", "openbsd", "netbsd")):
        return parent_st.st_gid
    if sys.platform.startswith("linux"):
        return os.getegid()
    return None


def _restorable_gids_for_target(target_root: str, current_uid: int | None) -> set[int] | None:
    """Return the group ids the host can restore without privilege, or None if unknown."""
    if current_uid is None or not hasattr(os, "getegid") or not hasattr(os, "getgroups"):
        return None
    git_gid = _expected_restored_git_gid(target_root)
    if git_gid is None:
        return None
    try:
        return {os.getegid(), *os.getgroups(), git_gid}
    except OSError:
        return None


def _check_basic_metadata(
    path: str,
    st: os.stat_result,
    current_uid: int | None,
    restorable_gids: set[int] | None,
    *,
    is_symlink: bool,
) -> str | None:
    if current_uid is None or st.st_uid != current_uid:
        return "attribute_mismatch"
    if restorable_gids is None:
        return "attribute_mismatch"
    if current_uid != 0 and st.st_gid not in restorable_gids:
        return "attribute_mismatch"
    if not is_symlink and (st.st_mode & 0o7000) != 0:
        return "attribute_mismatch"
    if getattr(st, "st_flags", 0) != 0:
        return "attribute_mismatch"
    if _has_unrestorable_xattrs_or_acl(path):
        return "attribute_mismatch"
    return None


@dataclass
class _ByteBudget:
    limit: int
    used: int = 0

    @property
    def remaining(self) -> int:
        return self.limit - self.used

    def charge(self, count: int) -> None:
        self.used += count


@dataclass(frozen=True)
class ParsedRemovalCommand:
    tool: str
    targets: tuple[str, ...]
    recursive: bool
    dir_ok: bool


@dataclass(frozen=True)
class C2ExecutionBinding:
    command_digest: str
    workspace_root_digest: str
    target_tree_digest: str
    recovery_source_digest: str
    evidence_categories: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_digest": self.command_digest,
            "workspace_root_digest": self.workspace_root_digest,
            "target_tree_digest": self.target_tree_digest,
            "recovery_source_digest": self.recovery_source_digest,
            "evidence_categories": list(self.evidence_categories),
        }

    @classmethod
    def from_dict(cls, raw: object) -> C2ExecutionBinding | None:
        if not isinstance(raw, Mapping):
            return None
        keys = {
            "command_digest",
            "workspace_root_digest",
            "target_tree_digest",
            "recovery_source_digest",
            "evidence_categories",
        }
        if set(raw.keys()) != keys:
            return None
        cats = raw.get("evidence_categories")
        if (
            not _is_hex64(raw.get("command_digest"))
            or not _is_hex64(raw.get("workspace_root_digest"))
            or not _is_hex64(raw.get("target_tree_digest"))
            or not _is_hex64(raw.get("recovery_source_digest"))
            or not isinstance(cats, list)
            or not cats
            or not all(
                isinstance(item, str) and item in VALID_C2_EVIDENCE_CATEGORIES for item in cats
            )
        ):
            return None
        return cls(
            command_digest=str(raw["command_digest"]),
            workspace_root_digest=str(raw["workspace_root_digest"]),
            target_tree_digest=str(raw["target_tree_digest"]),
            recovery_source_digest=str(raw["recovery_source_digest"]),
            evidence_categories=tuple(sorted(set(cats))),
        )


@dataclass(frozen=True)
class C2RecoverabilityReport:
    verdict: Literal["recoverable", "unverified"]
    evidence_categories: tuple[str, ...]
    unverified_reasons: tuple[str, ...]
    target_count: int
    inspected_entries: int
    binding: C2ExecutionBinding | None

    def __post_init__(self) -> None:
        filtered_cats = tuple(
            sorted(c for c in set(self.evidence_categories) if c in VALID_C2_EVIDENCE_CATEGORIES)
        )
        filtered_reasons = tuple(
            sorted(r for r in set(self.unverified_reasons) if r in VALID_C2_UNVERIFIED_REASONS)
        )
        if self.verdict == "unverified" and not filtered_reasons:
            filtered_reasons = ("host_inspection_unavailable",)
        object.__setattr__(self, "evidence_categories", filtered_cats)
        object.__setattr__(self, "unverified_reasons", filtered_reasons)

    def to_public_summary(self, *, parent_approve_allowed: bool | None = None) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "verdict": self.verdict,
            "evidence_categories": list(self.evidence_categories),
            "unverified_reasons": list(self.unverified_reasons),
            "target_count": self.target_count,
            "inspected_entries": self.inspected_entries,
            "has_execution_binding": self.binding is not None,
        }
        if parent_approve_allowed is not None:
            summary["parent_approve_allowed"] = parent_approve_allowed
        return summary


@dataclass(frozen=True)
class _InspectedEntry:
    abs_path: str
    rel_ws_path: str
    owner_root: str
    entry_type: Literal["file", "symlink"]
    st_mode: int
    st_uid: int
    st_gid: int
    st_dev: int
    st_ino: int
    digest: str
    link_target: str | None = None


@dataclass(frozen=True)
class _InspectedDir:
    abs_path: str
    rel_ws_path: str
    owner_root: str
    st_mode: int
    st_uid: int
    st_gid: int
    st_dev: int
    st_ino: int
    is_empty: bool


def _has_forbidden_shell_syntax(command: str) -> str | None:
    """Reject compound operators, expansions, globs, and tilde outside strict quotes."""
    quote = ""
    index = 0
    length = len(command)
    while index < length:
        ch = command[index]
        if quote == "'":
            if ch == "'":
                quote = ""
            index += 1
            continue
        if quote == '"':
            if ch == "\\" and index + 1 < length:
                if command[index + 1] in {"\n", "\r"}:
                    return "compound_action"
                index += 2
                continue
            if ch in _DOUBLE_QUOTE_FORBIDDEN_CHARS:
                return "unsupported_expansion"
            if ch == '"':
                quote = ""
            index += 1
            continue
        if ch == "\\" and index + 1 < length:
            if command[index + 1] in {"\n", "\r"}:
                return "compound_action"
            index += 2
            continue
        if ch in {"'", '"'}:
            quote = ch
        elif ch in {";", "&", "|", "\n", "\r"}:
            return "compound_action"
        elif ch in _UNQUOTED_FORBIDDEN_CHARS:
            return "unsupported_expansion"
        index += 1
    if quote:
        return "unsupported_expansion"
    return None


def _tokenize_simple(command: str) -> tuple[list[str] | None, str | None]:
    if not command or not command.strip():
        return None, "unsupported_action"
    if "\x00" in command:
        return None, "unsupported_action"
    syntax_err = _has_forbidden_shell_syntax(command)
    if syntax_err is not None:
        return None, syntax_err
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None, "unsupported_expansion"
    if not tokens:
        return None, "unsupported_action"
    return tokens, None


def _parse_tokens(
    tokens: Sequence[str], *, depth: int
) -> tuple[ParsedRemovalCommand | None, str | None]:
    if not tokens or any(not isinstance(tok, str) or "\x00" in tok for tok in tokens):
        return None, "unsupported_action"
    tool = _tool_basename(tokens[0])
    if tool in _SHELL_WRAPPERS:
        if depth >= 1 or len(tokens) != 3 or tokens[1] not in _SHELL_EXEC_FLAGS:
            return None, "compound_action"
        inner, err = _tokenize_simple(tokens[2])
        if err is not None or inner is None:
            return None, err or "unsupported_action"
        return _parse_tokens(inner, depth=depth + 1)
    if tool not in _REMOVAL_TOOLS:
        return None, "unsupported_action"

    recursive = False
    dir_ok = False
    parsing_flags = True
    targets: list[str] = []
    for arg in tokens[1:]:
        if parsing_flags and arg == "--":
            parsing_flags = False
            continue
        if parsing_flags and arg.startswith("-") and arg != "-":
            if tool == "rm":
                if arg.startswith("--"):
                    if arg not in _RM_ALLOWED_FLAGS:
                        return None, "unsupported_flags"
                    if arg == "--recursive":
                        recursive = True
                    elif arg == "--dir":
                        dir_ok = True
                else:
                    chars = arg[1:]
                    if not chars or any(ch not in _RM_ALLOWED_SHORT for ch in chars):
                        return None, "unsupported_flags"
                    if "r" in chars or "R" in chars:
                        recursive = True
                    if "d" in chars:
                        dir_ok = True
            elif tool == "rmdir":
                if arg.startswith("--"):
                    if arg not in _RMDIR_ALLOWED_FLAGS:
                        return None, "unsupported_flags"
                else:
                    chars = arg[1:]
                    if not chars or any(ch not in _RMDIR_ALLOWED_SHORT for ch in chars):
                        return None, "unsupported_flags"
                dir_ok = True
            else:
                return None, "unsupported_flags"
            continue
        if not arg or arg in {"-", ".", "..", "/"}:
            return None, "unsupported_target"
        targets.append(arg)

    if not targets:
        return None, "unsupported_target"
    if tool == "unlink" and len(targets) != 1:
        return None, "unsupported_flags"
    if tool == "rmdir":
        dir_ok = True
    return ParsedRemovalCommand(tool, tuple(targets), recursive, dir_ok), None


def parse_file_removal_command(
    command: str | None = None,
    command_argv: Sequence[str] | None = None,
) -> tuple[ParsedRemovalCommand | None, str | None]:
    """Parse one non-compound POSIX file removal command, preserving argv boundaries."""
    if command_argv is not None:
        if (
            not isinstance(command_argv, Sequence)
            or isinstance(command_argv, str | bytes)
            or not command_argv
            or not all(isinstance(tok, str) for tok in command_argv)
        ):
            return None, "unsupported_action"
        return _parse_tokens(command_argv, depth=0)
    if not isinstance(command, str):
        return None, "unsupported_action"
    tokens, err = _tokenize_simple(command)
    if err is not None or tokens is None:
        return None, err or "unsupported_action"
    return _parse_tokens(tokens, depth=0)


def extract_removal_command(params: Mapping[str, Any]) -> tuple[str | None, list[str] | None]:
    """Extract canonical command text and raw argv from approval card params."""
    raw_argv = params.get("command_argv")
    command_argv: list[str] | None = None
    if isinstance(raw_argv, list) and raw_argv and all(isinstance(tok, str) for tok in raw_argv):
        command_argv = list(raw_argv)
    tool_input = params.get("tool_input")
    approval = params.get("approval")
    command: str | None = None
    for candidate in (
        params.get("command"),
        tool_input.get("command") if isinstance(tool_input, Mapping) else None,
        tool_input.get("cmd") if isinstance(tool_input, Mapping) else None,
        tool_input.get("CommandLine") if isinstance(tool_input, Mapping) else None,
        approval.get("command") if isinstance(approval, Mapping) else None,
    ):
        if isinstance(candidate, str) and candidate.strip():
            command = candidate
            break
        if (
            command_argv is None
            and isinstance(candidate, list)
            and candidate
            and all(isinstance(tok, str) for tok in candidate)
        ):
            command_argv = list(candidate)
    if command is None and command_argv is not None:
        command = shlex.join(command_argv)
    return command, command_argv


def _looks_like_removal_text(command: str | None, command_argv: Sequence[str] | None) -> bool:
    parsed, _ = parse_file_removal_command(command, command_argv)
    if parsed is not None:
        return True
    text = command or (shlex.join(command_argv) if command_argv else "")
    if not text or not text.strip():
        return False
    facts = PiHostFacts(platform="posix", home="/opt/work/placeholder-home", cwd="/workspace")
    for raw_seg in (
        text.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("&&", "\n")
        .replace("||", "\n")
        .replace(";", "\n")
        .replace("|", "\n")
        .split("\n")
    ):
        chunk = raw_seg.strip()
        if not chunk:
            continue
        try:
            words = shlex.split(chunk, posix=True)
        except ValueError:
            words = chunk.split()
        if not words:
            continue
        name = _tool_basename(words[0])
        args = words[1:]
        lowered = [arg.lower() for arg in args]
        if name in _SHELL_WRAPPERS and len(args) >= 2 and args[0] in _SHELL_EXEC_FLAGS:
            if _looks_like_removal_text(" ".join(args[1:]), None):
                return True
        if name in _BROAD_REMOVAL_TOOLS:
            return True
        if _delete_reason(name, args, lowered, facts) is not None:
            return True
        if name == "git" and args and args[0] == "clean":
            return True
    return False


def is_file_removal_approval(params: Mapping[str, Any]) -> bool:
    """Return True only for C2 approval cards whose command involves file removal."""
    cls = params.get("approval_class")
    if not isinstance(cls, Mapping) or cls.get("code") != "C2":
        return False
    command, command_argv = extract_removal_command(params)
    return _looks_like_removal_text(command, command_argv)


def _is_protected_path(raw_path: str, facts: PiHostFacts) -> bool:
    if raw_path.startswith("~"):
        return True
    parts = _parts(raw_path)
    if not parts:
        return True
    name = parts[-1]
    if any(part in _PROTECTED_DIRS or part.endswith(_SECRET_DIR_SUFFIXES) for part in parts):
        return True
    if name in _PROTECTED_FILENAMES or name.endswith((".secret.md", ".se.md")):
        return True
    if ".secret" in name or ".se." in name:
        return True
    if any(
        part == ".env" or (part.startswith(".env.") and part not in _ENV_TEMPLATES)
        for part in parts
    ):
        return True
    if _is_key_material(raw_path):
        return True
    return _is_critical(os.path.normpath(raw_path), facts)


def _is_strictly_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root and path != root
    except ValueError:
        return False


def _is_within_or_equal(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _hash_regular_file(
    path: str, budget_or_remaining: int | _ByteBudget
) -> tuple[str | None, int, str | None]:
    budget = (
        budget_or_remaining
        if isinstance(budget_or_remaining, _ByteBudget)
        else _ByteBudget(budget_or_remaining)
    )
    if budget.remaining < 0:
        return None, 0, "scan_incomplete"
    hasher = hashlib.sha256()
    consumed = 0
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None, 0, "scan_incomplete"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, 0, "special_file"
        if st.st_size > budget.remaining:
            return None, 0, "scan_incomplete"
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            consumed += len(chunk)
            budget.charge(len(chunk))
            if budget.remaining < 0:
                return None, consumed, "scan_incomplete"
            hasher.update(chunk)
    except OSError:
        return None, consumed, "scan_incomplete"
    finally:
        os.close(fd)
    return hasher.hexdigest(), consumed, None


def _resolve_target_no_symlink_escape(
    raw_target: str, cwd_real: str, ws_real: str, facts: PiHostFacts
) -> tuple[str | None, str | None]:
    """Resolve one removal operand without traversing intermediate symlinks."""
    if raw_target.startswith("~"):
        return None, "protected_path"
    if _is_protected_path(raw_target, facts):
        return None, "protected_path"
    stripped = raw_target.rstrip("/")
    if not stripped:
        return None, "outside_workspace"
    had_trailing_slash = raw_target.endswith("/")
    joined = stripped if os.path.isabs(stripped) else os.path.join(cwd_real, stripped)
    # Check existing ancestor components below ws_real before collapsing '..'.
    if os.path.isabs(stripped):
        prefix = os.path.normpath(stripped)
        if not _is_strictly_within(prefix, ws_real):
            return None, "outside_workspace"
        rel_check = os.path.relpath(prefix, ws_real)
    else:
        cwd_rel = os.path.relpath(cwd_real, ws_real)
        raw_parts = [part for part in stripped.split("/") if part and part != "."]
        walk = ws_real if cwd_rel == "." else cwd_real
        for index, part in enumerate(raw_parts):
            if part == "..":
                walk = os.path.dirname(walk)
                if not _is_within_or_equal(walk, ws_real):
                    return None, "outside_workspace"
                continue
            walk = os.path.join(walk, part)
            if _is_protected_path(walk, facts):
                return None, "protected_path"
            try:
                st = os.lstat(walk)
            except FileNotFoundError:
                return None, "target_missing"
            except OSError:
                return None, "scan_incomplete"
            is_last = index == len(raw_parts) - 1
            if stat.S_ISLNK(st.st_mode) and (not is_last or had_trailing_slash):
                return None, "ambiguous_symlink"
        rel_check = os.path.relpath(walk, ws_real)
        joined = walk
    candidate = os.path.normpath(joined)
    if not _is_strictly_within(candidate, ws_real):
        return None, "outside_workspace"
    # Confirm every intermediate component below ws_real is a real non-symlink dir.
    current = ws_real
    parts = [part for part in rel_check.split(os.sep) if part and part != "."]
    if not parts:
        return None, "outside_workspace"
    for part in parts[:-1]:
        current = os.path.join(current, part)
        if _is_protected_path(current, facts):
            return None, "protected_path"
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return None, "target_missing"
        except OSError:
            return None, "scan_incomplete"
        if stat.S_ISLNK(st.st_mode):
            return None, "ambiguous_symlink"
        if not stat.S_ISDIR(st.st_mode):
            return None, "target_missing"
    final_path = os.path.join(current, parts[-1])
    if _is_protected_path(final_path, facts):
        return None, "protected_path"
    try:
        final_st = os.lstat(final_path)
    except FileNotFoundError:
        return None, "target_missing"
    except OSError:
        return None, "scan_incomplete"
    if had_trailing_slash and stat.S_ISLNK(final_st.st_mode):
        return None, "ambiguous_symlink"
    return final_path, None


def _validate_symlink(
    link_path: str, ws_real: str, facts: PiHostFacts
) -> tuple[str | None, str | None, str | None]:
    try:
        link_target = os.readlink(link_path)
    except OSError:
        return None, None, "ambiguous_symlink"
    if not link_target or os.path.isabs(link_target) or link_target.startswith("~"):
        return None, None, "ambiguous_symlink"
    if _is_protected_path(link_target, facts):
        return None, None, "protected_path"
    joined = os.path.normpath(os.path.join(os.path.dirname(link_path), link_target))
    if not _is_within_or_equal(joined, ws_real):
        return None, None, "ambiguous_symlink"
    if _is_protected_path(joined, facts):
        return None, None, "protected_path"
    try:
        os.lstat(joined)
        resolved = os.path.realpath(joined)
    except OSError:
        return None, None, "ambiguous_symlink"
    if not _is_within_or_equal(resolved, ws_real) or _is_protected_path(resolved, facts):
        return None, None, "ambiguous_symlink"
    digest = hashlib.sha256(os.fsencode(link_target)).hexdigest()
    return link_target, digest, None


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _STRIPPED_GIT_ENV_KEYS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["LC_ALL"] = "C"
    return env


def _run_git(
    repo_dir: str, args: Sequence[str], *, timeout_s: float
) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", "-C", repo_dir, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_s,
            check=False,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _read_git_blob_bounded(
    toplevel_real: str,
    blob_oid: str,
    budget_or_remaining: int | _ByteBudget,
    timeout_s: float,
    *,
    item_cap: int | None = None,
) -> tuple[bytes | None, int, str | None]:
    """Verify blob size before reading and stream within the aggregate budget."""
    budget = (
        budget_or_remaining
        if isinstance(budget_or_remaining, _ByteBudget)
        else _ByteBudget(budget_or_remaining)
    )
    effective_cap = budget.remaining if item_cap is None else min(item_cap, budget.remaining)
    if effective_cap < 0:
        return None, 0, "scan_incomplete"
    size_proc = _run_git(toplevel_real, ["cat-file", "-s", blob_oid], timeout_s=timeout_s)
    if size_proc is None or size_proc.returncode != 0:
        return None, 0, "missing_git_object"
    try:
        declared_size = int(size_proc.stdout.decode("ascii").strip())
    except (UnicodeDecodeError, ValueError):
        return None, 0, "missing_git_object"
    if declared_size < 0:
        return None, 0, "missing_git_object"
    if declared_size > effective_cap:
        return None, 0, "scan_incomplete"

    deadline = time.monotonic() + timeout_s
    try:
        proc = subprocess.Popen(
            ["git", "-C", toplevel_real, "cat-file", "blob", blob_oid],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_git_env(),
        )
    except OSError:
        return None, 0, "missing_git_object"
    chunks: list[bytes] = []
    consumed = 0
    aborted = False
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            wait_s = deadline - time.monotonic()
            if wait_s <= 0:
                aborted = True
                return None, consumed, "scan_incomplete"
            ready, _, _ = select.select([fd], [], [], min(wait_s, 0.25))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            consumed += len(chunk)
            budget.charge(len(chunk))
            if budget.remaining < 0 or (item_cap is not None and consumed > item_cap):
                aborted = True
                return None, consumed, "scan_incomplete"
            chunks.append(chunk)
        wait_s = max(0.0, deadline - time.monotonic())
        rc = proc.wait(timeout=wait_s)
    except (OSError, subprocess.SubprocessError):
        aborted = True
        return None, consumed, "missing_git_object"
    finally:
        if aborted and proc.poll() is None:
            proc.kill()
            with contextlib.suppress(subprocess.SubprocessError):
                proc.wait(timeout=1.0)
        if proc.stdout is not None:
            proc.stdout.close()
    if rc != 0:
        return None, consumed, "missing_git_object"
    return b"".join(chunks), consumed, None


def _hash_git_blob(
    toplevel_real: str,
    blob_oid: str,
    budget_or_remaining: int | _ByteBudget,
    timeout_s: float,
) -> tuple[str | None, int, str | None]:
    data, used, err = _read_git_blob_bounded(
        toplevel_real, blob_oid, budget_or_remaining, timeout_s
    )
    if err is not None or data is None:
        return None, used, err
    return hashlib.sha256(data).hexdigest(), used, None


def _check_verified_backup(
    target_path: str,
    target_entries: Sequence[_InspectedEntry],
    target_dirs: Sequence[_InspectedDir],
    backup_path: str,
    target_roots: Sequence[str],
    facts: PiHostFacts,
    current_uid: int | None,
    restorable_gids: set[int] | None,
    budget: _ByteBudget,
) -> tuple[
    dict[str, _InspectedEntry] | None,
    set[str] | None,
    list[tuple[str, str, str, str, int, int]] | None,
    str | None,
]:
    if not isinstance(backup_path, str) or not backup_path.strip():
        return None, None, None, "backup_missing_or_mismatch"
    if _is_protected_path(backup_path, facts):
        return None, None, None, "protected_path"
    try:
        backup_real = os.path.realpath(backup_path)
    except OSError:
        return None, None, None, "backup_missing_or_mismatch"
    if _is_protected_path(backup_real, facts):
        return None, None, None, "protected_path"
    if any(
        _is_within_or_equal(backup_real, root) or _is_within_or_equal(root, backup_real)
        for root in target_roots
    ):
        return None, None, None, "backup_missing_or_mismatch"
    try:
        backup_root_st = os.lstat(backup_real)
    except OSError:
        return None, None, None, "backup_missing_or_mismatch"

    matched: dict[str, _InspectedEntry] = {}
    matched_dirs: set[str] = set()
    records: list[tuple[str, str, str, str, int, int]] = []
    is_dir_backup = stat.S_ISDIR(backup_root_st.st_mode)

    for idir in target_dirs:
        if not is_dir_backup:
            return None, None, None, "backup_missing_or_mismatch"
        rel_dir = os.path.relpath(idir.abs_path, target_path)
        candidate_dir = backup_real if rel_dir == "." else os.path.join(backup_real, rel_dir)
        if _is_protected_path(candidate_dir, facts):
            return None, None, None, "protected_path"
        try:
            dst = os.lstat(candidate_dir)
        except OSError:
            return None, None, None, "backup_missing_or_mismatch"
        if not stat.S_ISDIR(dst.st_mode):
            return None, None, None, "backup_missing_or_mismatch"
        if (
            (dst.st_mode & 0o7777) != (idir.st_mode & 0o7777)
            or dst.st_uid != idir.st_uid
            or dst.st_gid != idir.st_gid
        ):
            return None, None, None, "attribute_mismatch"
        if (
            _check_basic_metadata(
                candidate_dir, dst, current_uid, restorable_gids, is_symlink=False
            )
            is not None
        ):
            return None, None, None, "attribute_mismatch"
        matched_dirs.add(idir.abs_path)
        records.append(
            (backup_real, rel_dir, "dir", oct(dst.st_mode & 0o7777), dst.st_uid, dst.st_gid)
        )

    for entry in target_entries:
        if entry.abs_path == target_path:
            if is_dir_backup:
                return None, None, None, "backup_missing_or_mismatch"
            candidate = backup_real
            rel_key = "."
        else:
            if not is_dir_backup:
                return None, None, None, "backup_missing_or_mismatch"
            rel_key = os.path.relpath(entry.abs_path, target_path)
            candidate = os.path.join(backup_real, rel_key)
        if _is_protected_path(candidate, facts):
            return None, None, None, "protected_path"
        try:
            bst = os.lstat(candidate)
        except OSError:
            return None, None, None, "backup_missing_or_mismatch"
        if entry.entry_type == "symlink":
            if not stat.S_ISLNK(bst.st_mode):
                return None, None, None, "backup_missing_or_mismatch"
            if bst.st_uid != entry.st_uid or bst.st_gid != entry.st_gid:
                return None, None, None, "attribute_mismatch"
            if (
                _check_basic_metadata(
                    candidate, bst, current_uid, restorable_gids, is_symlink=True
                )
                is not None
            ):
                return None, None, None, "attribute_mismatch"
            try:
                blink = os.readlink(candidate)
            except OSError:
                return None, None, None, "backup_missing_or_mismatch"
            if blink != entry.link_target:
                return None, None, None, "backup_missing_or_mismatch"
            b_digest = hashlib.sha256(os.fsencode(blink)).hexdigest()
        else:
            if not stat.S_ISREG(bst.st_mode):
                return None, None, None, "backup_missing_or_mismatch"
            if (
                (bst.st_mode & 0o7777) != (entry.st_mode & 0o7777)
                or bst.st_uid != entry.st_uid
                or bst.st_gid != entry.st_gid
            ):
                return None, None, None, "attribute_mismatch"
            if (
                _check_basic_metadata(
                    candidate, bst, current_uid, restorable_gids, is_symlink=False
                )
                is not None
            ):
                return None, None, None, "attribute_mismatch"
            b_digest, _used, err = _hash_regular_file(candidate, budget)
            if err is not None or b_digest is None or b_digest != entry.digest:
                return None, None, None, err or "backup_missing_or_mismatch"
        matched[entry.abs_path] = entry
        records.append((backup_real, rel_key, entry.entry_type, b_digest, bst.st_uid, bst.st_gid))
    return matched, matched_dirs, records, None


def inspect_c2_recoverability(
    *,
    workspace_root: str,
    cwd: str,
    command: str | None = None,
    command_argv: Sequence[str] | None = None,
    disposable_roots: Sequence[str] = (),
    verified_backups: Sequence[Mapping[str, Any]] = (),
    max_entries: int = MAX_INSPECT_ENTRIES,
    max_bytes_hashed: int = MAX_HASH_BYTES,
    git_timeout_s: float = DEFAULT_GIT_TIMEOUT_S,
) -> C2RecoverabilityReport:
    """Inspect exact host-side recoverability for one non-compound C2 file removal."""

    def unverified(
        reasons: Sequence[str], target_count: int = 0, inspected: int = 0
    ) -> C2RecoverabilityReport:
        return C2RecoverabilityReport(
            verdict="unverified",
            evidence_categories=(),
            unverified_reasons=tuple(sorted(set(reasons))),
            target_count=target_count,
            inspected_entries=inspected,
            binding=None,
        )

    parsed, parse_err = parse_file_removal_command(command, command_argv)
    if parse_err is not None or parsed is None:
        return unverified([parse_err or "unsupported_action"])

    if len(parsed.targets) > max_entries:
        return unverified(["scan_incomplete"], target_count=len(parsed.targets))

    if (
        not workspace_root
        or not cwd
        or not os.path.isdir(workspace_root)
        or not os.path.isdir(cwd)
    ):
        return unverified(["outside_workspace"], target_count=len(parsed.targets))
    ws_real = os.path.realpath(workspace_root)
    cwd_real = os.path.realpath(cwd)
    if not _is_within_or_equal(cwd_real, ws_real):
        return unverified(["outside_workspace"], target_count=len(parsed.targets))

    current_uid = os.geteuid() if hasattr(os, "geteuid") else None
    facts = PiHostFacts(platform="posix", home="/opt/work/omnigent-unused", cwd=cwd_real)
    # Never classify system roots by overriding facts.home to a real user's home.
    target_paths: list[str] = []
    reasons: set[str] = set()
    for raw_target in parsed.targets:
        resolved, err = _resolve_target_no_symlink_escape(raw_target, cwd_real, ws_real, facts)
        if err is not None or resolved is None:
            reasons.add(err or "outside_workspace")
        elif resolved not in target_paths:
            target_paths.append(resolved)
    if reasons:
        return unverified(tuple(reasons), target_count=len(parsed.targets))

    entries: list[_InspectedEntry] = []
    seen_paths: set[str] = set()
    inspected_dirs: list[_InspectedDir] = []
    seen_dirs: set[str] = set()
    empty_dirs: list[str] = []
    target_has_git: dict[str, bool] = dict.fromkeys(target_paths, False)
    expected_gid_by_root: dict[str, int | None] = {
        tp: _expected_restored_git_gid(tp) for tp in target_paths
    }
    restorable_gids_by_root: dict[str, set[int] | None] = {
        tp: _restorable_gids_for_target(tp, current_uid) for tp in target_paths
    }
    budget = _ByteBudget(max_bytes_hashed)
    entry_count = 0

    def walk_target(path: str, owner_root: str) -> None:
        nonlocal entry_count
        if _is_protected_path(path, facts):
            reasons.add("protected_path")
            return
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            reasons.add("target_missing")
            return
        except OSError:
            reasons.add("scan_incomplete")
            return
        restorable_gids = restorable_gids_by_root.get(owner_root)
        if stat.S_ISLNK(st.st_mode):
            if path in seen_paths:
                return
            entry_count += 1
            if entry_count > max_entries:
                reasons.add("scan_incomplete")
                return
            meta_err = _check_basic_metadata(
                path, st, current_uid, restorable_gids, is_symlink=True
            )
            if meta_err is not None:
                reasons.add(meta_err)
                return
            link_target, digest, err = _validate_symlink(path, ws_real, facts)
            if err is not None or digest is None:
                reasons.add(err or "ambiguous_symlink")
                return
            seen_paths.add(path)
            entries.append(
                _InspectedEntry(
                    abs_path=path,
                    rel_ws_path=os.path.relpath(path, ws_real).replace(os.sep, "/"),
                    owner_root=owner_root,
                    entry_type="symlink",
                    st_mode=st.st_mode,
                    st_uid=st.st_uid,
                    st_gid=st.st_gid,
                    st_dev=st.st_dev,
                    st_ino=st.st_ino,
                    digest=digest,
                    link_target=link_target,
                )
            )
            return
        if stat.S_ISREG(st.st_mode):
            if path in seen_paths:
                return
            entry_count += 1
            if entry_count > max_entries:
                reasons.add("scan_incomplete")
                return
            meta_err = _check_basic_metadata(
                path, st, current_uid, restorable_gids, is_symlink=False
            )
            if meta_err is not None:
                reasons.add(meta_err)
                return
            digest, _used, err = _hash_regular_file(path, budget)
            if err is not None or digest is None:
                reasons.add(err or "scan_incomplete")
                return
            seen_paths.add(path)
            entries.append(
                _InspectedEntry(
                    abs_path=path,
                    rel_ws_path=os.path.relpath(path, ws_real).replace(os.sep, "/"),
                    owner_root=owner_root,
                    entry_type="file",
                    st_mode=st.st_mode,
                    st_uid=st.st_uid,
                    st_gid=st.st_gid,
                    st_dev=st.st_dev,
                    st_ino=st.st_ino,
                    digest=digest,
                )
            )
            return
        if stat.S_ISDIR(st.st_mode):
            if path == owner_root and not parsed.recursive and not parsed.dir_ok:
                reasons.add("unsupported_action")
                return
            if path in seen_dirs:
                return
            entry_count += 1
            if entry_count > max_entries:
                reasons.add("scan_incomplete")
                return
            meta_err = _check_basic_metadata(
                path, st, current_uid, restorable_gids, is_symlink=False
            )
            if meta_err is not None:
                reasons.add(meta_err)
                return
            remaining_entries = max_entries - entry_count
            children: list[os.DirEntry[str]] = []
            try:
                with os.scandir(path) as it:
                    for item in it:
                        children.append(item)
                        if len(children) > remaining_entries:
                            reasons.add("scan_incomplete")
                            return
            except OSError:
                reasons.add("scan_incomplete")
                return
            children.sort(key=lambda item: item.name)
            seen_dirs.add(path)
            inspected_dirs.append(
                _InspectedDir(
                    abs_path=path,
                    rel_ws_path=os.path.relpath(path, ws_real).replace(os.sep, "/"),
                    owner_root=owner_root,
                    st_mode=st.st_mode,
                    st_uid=st.st_uid,
                    st_gid=st.st_gid,
                    st_dev=st.st_dev,
                    st_ino=st.st_ino,
                    is_empty=not children,
                )
            )
            if not children:
                empty_dirs.append(path)
                return
            if path == owner_root and not parsed.recursive and parsed.dir_ok:
                reasons.add("unsupported_action")
                return
            for child in children:
                if child.name == ".git":
                    target_has_git[owner_root] = True
                    reasons.add("nested_repository")
                    return
                walk_target(child.path, owner_root)
                if reasons:
                    return
            return
        reasons.add("special_file")

    for target_path in target_paths:
        if os.path.basename(target_path) == ".git":
            reasons.add("git_history_loss")
            break
        walk_target(target_path, target_path)
        if reasons:
            break

    # Detect git repository even when entries look disposable/backed up, so
    # deleting the enclosing repository's .git dir is always refused.
    git_info: tuple[str, str, str, str] | None = None
    probe = _run_git(
        ws_real,
        [
            "rev-parse",
            "--show-toplevel",
            "--git-dir",
            "--git-common-dir",
            "--verify",
            "HEAD^{commit}",
        ],
        timeout_s=git_timeout_s,
    )
    if probe is not None and probe.returncode == 0:
        lines = [
            line.decode("utf-8", errors="surrogateescape") for line in probe.stdout.splitlines()
        ]
        if len(lines) == 4:
            raw_top, raw_git_dir, raw_common_dir, commit_oid = lines
            toplevel_real = os.path.realpath(raw_top)
            git_dir_abs = (
                raw_git_dir if os.path.isabs(raw_git_dir) else os.path.join(ws_real, raw_git_dir)
            )
            common_abs = (
                raw_common_dir
                if os.path.isabs(raw_common_dir)
                else os.path.join(ws_real, raw_common_dir)
            )
            git_dir_real = os.path.realpath(git_dir_abs)
            common_real = os.path.realpath(common_abs)
            for target_path in target_paths:
                if (
                    _is_within_or_equal(git_dir_real, target_path)
                    or _is_within_or_equal(common_real, target_path)
                    or _is_within_or_equal(toplevel_real, target_path)
                ):
                    reasons.add("git_history_loss")
            if "nested_repository" in reasons and any(
                _is_within_or_equal(git_dir_real, target_path)
                or _is_within_or_equal(common_real, target_path)
                for target_path in target_paths
            ):
                reasons.discard("nested_repository")
                reasons.add("git_history_loss")
            type_check = _run_git(
                toplevel_real, ["cat-file", "-t", commit_oid], timeout_s=git_timeout_s
            )
            if (
                type_check is not None
                and type_check.returncode == 0
                and type_check.stdout.strip() == b"commit"
            ):
                git_info = (toplevel_real, git_dir_real, common_real, commit_oid)

    if reasons:
        return unverified(tuple(reasons), target_count=len(target_paths), inspected=entry_count)

    proven_paths: set[str] = set()
    proven_dirs: set[str] = set()
    categories: set[str] = set()
    disposable_records: list[str] = []
    backup_records: list[tuple[str, str, str, str, int, int]] = []
    git_records: list[tuple[str, str, str]] = []

    # 1. Host-declared disposable task output roots (never inferred by directory name).
    valid_disposable_roots: list[str] = []
    for raw_root in disposable_roots:
        if not isinstance(raw_root, str) or not raw_root.strip():
            continue
        if _is_protected_path(raw_root, facts) or not os.path.isdir(raw_root):
            continue
        root_real = os.path.realpath(raw_root)
        if _is_strictly_within(root_real, ws_real) and not _is_protected_path(root_real, facts):
            valid_disposable_roots.append(root_real)
    used_disposable_roots: set[str] = set()
    for entry in entries:
        for droot in valid_disposable_roots:
            if _is_within_or_equal(entry.abs_path, droot):
                proven_paths.add(entry.abs_path)
                used_disposable_roots.add(droot)
                categories.add("disposable_task_output")
                break
    for idir in inspected_dirs:
        for droot in valid_disposable_roots:
            if _is_within_or_equal(idir.abs_path, droot):
                proven_dirs.add(idir.abs_path)
                used_disposable_roots.add(droot)
                categories.add("disposable_task_output")
                break
    disposable_records = sorted(used_disposable_roots)

    # 2. Independently verified backups outside the affected removal set.
    entries_by_target: dict[str, list[_InspectedEntry]] = {}
    dirs_by_target: dict[str, list[_InspectedDir]] = {}
    for target_path in target_paths:
        entries_by_target[target_path] = [
            entry for entry in entries if _is_within_or_equal(entry.abs_path, target_path)
        ]
        dirs_by_target[target_path] = [
            idir for idir in inspected_dirs if _is_within_or_equal(idir.abs_path, target_path)
        ]
    for item in verified_backups:
        if not isinstance(item, Mapping):
            reasons.add("backup_missing_or_mismatch")
            continue
        raw_t = item.get("target_path")
        raw_b = item.get("backup_path")
        if not isinstance(raw_t, str) or not isinstance(raw_b, str):
            reasons.add("backup_missing_or_mismatch")
            continue
        resolved_t = os.path.realpath(raw_t)
        target_entries = entries_by_target.get(resolved_t)
        if target_entries is None:
            continue
        target_dirs = dirs_by_target.get(resolved_t, [])
        matched, matched_dirs, recs, b_err = _check_verified_backup(
            resolved_t,
            target_entries,
            target_dirs,
            raw_b,
            target_paths,
            facts,
            current_uid,
            restorable_gids_by_root.get(resolved_t),
            budget,
        )
        if b_err is not None or matched is None or matched_dirs is None or recs is None:
            reasons.add(b_err or "backup_missing_or_mismatch")
            continue
        proven_paths.update(matched.keys())
        proven_dirs.update(matched_dirs)
        categories.add("verified_backup")
        backup_records.extend(recs)

    # 3. Retained local Git commit (remote is NOT required).
    remaining_entries = [entry for entry in entries if entry.abs_path not in proven_paths]
    remaining_empty_dirs = [edir for edir in empty_dirs if edir not in proven_dirs]
    remaining_nonempty_dirs = [
        idir for idir in inspected_dirs if not idir.is_empty and idir.abs_path not in proven_dirs
    ]
    if remaining_empty_dirs:
        reasons.add("empty_untracked_directory")
    if remaining_entries or remaining_nonempty_dirs:
        if git_info is None:
            reasons.add("untracked_or_ignored_entries")
        else:
            toplevel_real, _git_dir_real, common_real, commit_oid = git_info
            umask = _read_process_umask()
            if umask is None:
                reasons.add("attribute_mismatch")
            shared_proc = _run_git(
                toplevel_real,
                ["config", "--get", "core.sharedRepository"],
                timeout_s=git_timeout_s,
            )
            if shared_proc is None or shared_proc.returncode not in {0, 1}:
                reasons.add("attribute_mismatch")
            elif shared_proc.returncode == 0:
                shared_val = shared_proc.stdout.decode("utf-8", errors="replace").strip().lower()
                if shared_val not in {"", "false", "0", "umask"}:
                    reasons.add("attribute_mismatch")
            expected_644 = (0o666 & ~umask) if umask is not None else -1
            expected_755 = (0o777 & ~umask) if umask is not None else -1
            expected_dir = (0o777 & ~umask) if umask is not None else -1

            rel_map: dict[str, _InspectedEntry] = {}
            for entry in remaining_entries:
                if not _is_strictly_within(entry.abs_path, toplevel_real):
                    reasons.add("untracked_or_ignored_entries")
                    continue
                rel = os.path.relpath(entry.abs_path, toplevel_real).replace(os.sep, "/")
                rel_map[rel] = entry
            if rel_map and "attribute_mismatch" not in reasons:
                rels = sorted(rel_map.keys())
                attr_proc = _run_git(
                    toplevel_real,
                    ["check-attr", "-z", "filter", "working-tree-encoding", "--", *rels],
                    timeout_s=git_timeout_s,
                )
                if attr_proc is None or attr_proc.returncode != 0:
                    reasons.add("unverified_filter_or_external_payload")
                else:
                    parts = [
                        p.decode("utf-8", errors="surrogateescape")
                        for p in attr_proc.stdout.split(b"\x00")
                    ]
                    for idx in range(0, len(parts) - 2, 3):
                        _ap, attr_name, attr_val = parts[idx], parts[idx + 1], parts[idx + 2]
                        if attr_name in {"filter", "working-tree-encoding"} and attr_val not in {
                            "unspecified",
                            "unset",
                        }:
                            reasons.add("unverified_filter_or_external_payload")
                            break
                tree_proc = _run_git(
                    toplevel_real,
                    ["ls-tree", "-z", commit_oid, "--", *rels],
                    timeout_s=git_timeout_s,
                )
                tree_entries: dict[str, tuple[str, str, str]] = {}
                if tree_proc is not None and tree_proc.returncode == 0:
                    for raw_rec in tree_proc.stdout.split(b"\x00"):
                        if not raw_rec:
                            continue
                        header, sep, raw_name = raw_rec.partition(b"\t")
                        if not sep:
                            continue
                        fields = header.decode("ascii", errors="replace").split()
                        if len(fields) == 3:
                            name = raw_name.decode("utf-8", errors="surrogateescape")
                            tree_entries[name] = (fields[0], fields[1], fields[2])
                missing_rels = [rel for rel in rels if rel not in tree_entries]
                if missing_rels:
                    idx_proc = _run_git(
                        toplevel_real,
                        ["ls-files", "--cached", "-z", "--", *missing_rels],
                        timeout_s=git_timeout_s,
                    )
                    staged = (
                        {
                            p.decode("utf-8", errors="surrogateescape")
                            for p in idx_proc.stdout.split(b"\x00")
                            if p
                        }
                        if idx_proc is not None and idx_proc.returncode == 0
                        else set()
                    )
                    for rel in missing_rels:
                        if rel in staged:
                            reasons.add("uncommitted_or_modified")
                        else:
                            reasons.add("untracked_or_ignored_entries")
                for rel in rels:
                    if rel not in tree_entries:
                        continue
                    mode, obj_type, obj_oid = tree_entries[rel]
                    entry = rel_map[rel]
                    if mode == "160000":
                        reasons.add("nested_repository")
                        continue
                    if obj_type != "blob":
                        reasons.add("unverified_filter_or_external_payload")
                        continue
                    expected_gid = expected_gid_by_root.get(entry.owner_root)
                    if expected_gid is None or entry.st_gid != expected_gid:
                        reasons.add("attribute_mismatch")
                        continue
                    if entry.entry_type == "symlink":
                        if mode != "120000":
                            reasons.add("uncommitted_or_modified")
                            continue
                        blob_data, _used, b_err = _read_git_blob_bounded(
                            toplevel_real,
                            obj_oid,
                            budget,
                            git_timeout_s,
                            item_cap=MAX_SYMLINK_BYTES,
                        )
                        if b_err is not None or blob_data is None:
                            reasons.add(b_err or "missing_git_object")
                            continue
                        if blob_data != os.fsencode(entry.link_target or ""):
                            reasons.add("uncommitted_or_modified")
                            continue
                    else:
                        if mode not in {"100644", "100755"}:
                            reasons.add("attribute_mismatch")
                            continue
                        expected_mode = expected_755 if mode == "100755" else expected_644
                        if (entry.st_mode & 0o7777) != expected_mode:
                            reasons.add("attribute_mismatch")
                            continue
                        blob_digest, _used, b_err = _hash_git_blob(
                            toplevel_real, obj_oid, budget, git_timeout_s
                        )
                        if b_err is not None:
                            reasons.add(b_err)
                            continue
                        if blob_digest != entry.digest:
                            reasons.add("uncommitted_or_modified")
                            continue
                    proven_paths.add(entry.abs_path)
                    git_records.append((rel, obj_oid, mode))
                    categories.add("local_git_commit")

            if "attribute_mismatch" not in reasons:
                for idir in remaining_nonempty_dirs:
                    if not _is_strictly_within(idir.abs_path, toplevel_real):
                        reasons.add("untracked_or_ignored_entries")
                        continue
                    expected_gid = expected_gid_by_root.get(idir.owner_root)
                    if expected_gid is None or idir.st_gid != expected_gid:
                        reasons.add("attribute_mismatch")
                        continue
                    if (idir.st_mode & 0o7777) != expected_dir:
                        reasons.add("attribute_mismatch")
                        continue
                    proven_dirs.add(idir.abs_path)

    if reasons or len(proven_paths) != len(entries) or len(proven_dirs) != len(inspected_dirs):
        if not reasons:
            reasons.add("untracked_or_ignored_entries")
        return unverified(tuple(reasons), target_count=len(target_paths), inspected=entry_count)

    canonical_cmd = _sha256_json(
        [list(command_argv) if command_argv is not None else None, command, cwd_real]
    )
    ws_digest = _sha256_json(ws_real)
    tree_rows = sorted(
        (
            entry.rel_ws_path,
            entry.entry_type,
            oct(entry.st_mode & 0o7777),
            entry.st_uid,
            entry.st_gid,
            entry.digest,
            entry.st_dev,
            entry.st_ino,
        )
        for entry in entries
    )
    dir_rows = sorted(
        (
            idir.rel_ws_path,
            "dir",
            oct(idir.st_mode & 0o7777),
            idir.st_uid,
            idir.st_gid,
            idir.st_dev,
            idir.st_ino,
            idir.is_empty,
        )
        for idir in inspected_dirs
    )
    target_tree_digest = _sha256_json({"entries": tree_rows, "dirs": dir_rows})
    recovery_payload: dict[str, Any] = {
        "disposable_roots": disposable_records,
        "backups": sorted(backup_records),
    }
    if git_info is not None and git_records:
        recovery_payload["git"] = {
            "common_dir": git_info[2],
            "commit_oid": git_info[3],
            "blobs": sorted(git_records),
        }
    binding = C2ExecutionBinding(
        command_digest=canonical_cmd,
        workspace_root_digest=ws_digest,
        target_tree_digest=target_tree_digest,
        recovery_source_digest=_sha256_json(recovery_payload),
        evidence_categories=tuple(sorted(categories)),
    )
    return C2RecoverabilityReport(
        verdict="recoverable",
        evidence_categories=binding.evidence_categories,
        unverified_reasons=(),
        target_count=len(target_paths),
        inspected_entries=entry_count,
        binding=binding,
    )


def verify_c2_execution_binding(
    *,
    expected_binding: C2ExecutionBinding,
    workspace_root: str,
    cwd: str,
    command: str | None = None,
    command_argv: Sequence[str] | None = None,
    disposable_roots: Sequence[str] = (),
    verified_backups: Sequence[Mapping[str, Any]] = (),
    max_entries: int = MAX_INSPECT_ENTRIES,
    max_bytes_hashed: int = MAX_HASH_BYTES,
    git_timeout_s: float = DEFAULT_GIT_TIMEOUT_S,
) -> tuple[C2RecoverabilityReport, bool, str | None]:
    """Re-inspect the live host and verify exact execution-time binding parity."""
    report = inspect_c2_recoverability(
        workspace_root=workspace_root,
        cwd=cwd,
        command=command,
        command_argv=command_argv,
        disposable_roots=disposable_roots,
        verified_backups=verified_backups,
        max_entries=max_entries,
        max_bytes_hashed=max_bytes_hashed,
        git_timeout_s=git_timeout_s,
    )
    if report.verdict != "recoverable" or report.binding is None:
        reason = (
            report.unverified_reasons[0] if report.unverified_reasons else "recovery_unverified"
        )
        return report, False, reason
    actual = report.binding
    if actual.command_digest != expected_binding.command_digest:
        return report, False, "command_changed"
    if actual.workspace_root_digest != expected_binding.workspace_root_digest:
        return report, False, "workspace_changed"
    if actual.target_tree_digest != expected_binding.target_tree_digest:
        return report, False, "target_changed"
    if actual.recovery_source_digest != expected_binding.recovery_source_digest:
        return report, False, "recovery_source_changed"
    return report, True, None


class SessionDisposableRegistry:
    """Bounded runner-owned registry of disposable directories created by each session."""

    def __init__(self, *, max_sessions: int = 256, max_roots_per_session: int = 64) -> None:
        self._max_sessions = max_sessions
        self._max_roots_per_session = max_roots_per_session
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, tuple[int, int]]] = {}

    def record_created_dir(self, session_id: str, workspace_root: str, raw_path: str) -> bool:
        if not session_id or not workspace_root or not raw_path:
            return False
        if not os.path.isdir(workspace_root):
            return False
        ws_real = os.path.realpath(workspace_root)
        facts = PiHostFacts(platform="posix", home="/opt/work/omnigent-unused", cwd=ws_real)
        candidate = raw_path if os.path.isabs(raw_path) else os.path.join(ws_real, raw_path)
        try:
            st = os.lstat(candidate)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            return False
        real_path = os.path.realpath(candidate)
        if not _is_strictly_within(real_path, ws_real) or _is_protected_path(real_path, facts):
            return False
        if os.name == "posix" and hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            return False
        with self._lock:
            roots = self._sessions.pop(session_id, None) or {}
            roots.pop(real_path, None)
            while len(roots) >= self._max_roots_per_session:
                oldest = next(iter(roots))
                roots.pop(oldest, None)
            roots[real_path] = (st.st_dev, st.st_ino)
            while len(self._sessions) >= self._max_sessions:
                oldest_sid = next(iter(self._sessions))
                self._sessions.pop(oldest_sid, None)
            self._sessions[session_id] = roots
        return True

    def verified_roots(self, session_id: str, workspace_root: str) -> list[str]:
        if not session_id or not workspace_root or not os.path.isdir(workspace_root):
            return []
        ws_real = os.path.realpath(workspace_root)
        facts = PiHostFacts(platform="posix", home="/opt/work/omnigent-unused", cwd=ws_real)
        with self._lock:
            recorded = self._sessions.get(session_id)
            if not recorded:
                return []
            snapshot = list(recorded.items())
        valid: list[str] = []
        stale: list[str] = []
        for path, (dev, ino) in snapshot:
            try:
                st = os.lstat(path)
            except OSError:
                stale.append(path)
                continue
            if (
                not stat.S_ISDIR(st.st_mode)
                or stat.S_ISLNK(st.st_mode)
                or (st.st_dev, st.st_ino) != (dev, ino)
                or not _is_strictly_within(os.path.realpath(path), ws_real)
                or _is_protected_path(path, facts)
            ):
                stale.append(path)
                continue
            valid.append(path)
        if stale:
            with self._lock:
                roots = self._sessions.get(session_id)
                if roots is not None:
                    for path in stale:
                        roots.pop(path, None)
                    if not roots:
                        self._sessions.pop(session_id, None)
        return valid

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)


session_disposable_registry = SessionDisposableRegistry()


def _is_clean_mktemp_dir_command(command: str) -> bool:
    if not command or any(ch in command for ch in (";", "&", "|", "\n", "\r", "`", "$")):
        return False
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return False
    if not tokens:
        return False
    head = _tool_basename(tokens[0])
    if head != "mktemp":
        return False
    has_d = False
    for tok in tokens[1:]:
        if tok == "--":
            break
        if tok in {"-d", "--directory"} or (
            tok.startswith("-") and not tok.startswith("--") and "d" in tok[1:]
        ):
            has_d = True
    return has_d


def observe_shell_created_disposable_dirs(
    session_id: str,
    workspace_root: str,
    cwd: str,
    command: str,
    stdout: str,
    exit_code: int,
    *,
    registry: SessionDisposableRegistry | None = None,
) -> list[str]:
    """Record a single directory created by a clean exit-0 ``mktemp -d`` call."""
    if exit_code != 0 or not _is_clean_mktemp_dir_command(command):
        return []
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        return []
    raw_dir = lines[0]
    if any(ch in raw_dir for ch in ("\x00", "\n", "\r")):
        return []
    candidate = raw_dir if os.path.isabs(raw_dir) else os.path.join(cwd, raw_dir)
    target_registry = registry if registry is not None else session_disposable_registry
    if target_registry.record_created_dir(session_id, workspace_root, candidate):
        return [os.path.realpath(candidate)]
    return []


__all__ = [
    "CAP_C2_EXECUTION_BINDING",
    "CAP_C2_RECOVERABILITY",
    "DEFAULT_GIT_TIMEOUT_S",
    "MAX_HASH_BYTES",
    "MAX_INSPECT_ENTRIES",
    "VALID_C2_EVIDENCE_CATEGORIES",
    "VALID_C2_MISMATCH_REASONS",
    "VALID_C2_UNVERIFIED_REASONS",
    "C2ExecutionBinding",
    "C2RecoverabilityReport",
    "ParsedRemovalCommand",
    "SessionDisposableRegistry",
    "extract_removal_command",
    "inspect_c2_recoverability",
    "is_file_removal_approval",
    "observe_shell_created_disposable_dirs",
    "parse_file_removal_command",
    "session_disposable_registry",
    "verify_c2_execution_binding",
]
