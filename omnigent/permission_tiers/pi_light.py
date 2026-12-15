"""Pi's light permission layer: plan allowlist, auto severe-set pre-filter, full skip.

Runs on the executing host, which knows its OS, home and working directory.
Default allow: only the severe set asks (the server's reviewer answers first),
and text that cannot be parsed is allowed and logged.
"""

from __future__ import annotations

import logging
import ntpath
import posixpath
import re
import shlex
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from omnigent.permission_tiers import (
    _CONTROL_TOOLS,
    _EDIT_PATH,
    _EXEC_COMMAND,
    _QUESTION_TOOLS,
    _READ_NO_PATH,
    _READ_PATH,
    TierDecision,
    Verdict,
    normalize_pi_mode,
)
from omnigent.tools.exposure import CALL_TOOL, unwrap_meta_call

_logger = logging.getLogger(__name__)

MAX_COMMAND_BYTES = 16 * 1024
_MAX_DEPTH = 4
PI_OPTIONAL_READ_PATH = frozenset(("grep", "find", "ls"))
_SHELL_TOOLS = frozenset(("bash", "powershell"))
_POWERSHELL_WRITERS = frozenset(
    ("set-content", "add-content", "out-file", "new-item", "sc", "ac", "ni")
)
_DESTINATION_OPTIONS = frozenset(("-t", "--target-directory", "-destination"))
_PATH_OPTIONS = frozenset(("-path", "-literalpath", "-filepath"))
_SEARCH_COMMANDS = frozenset(("grep", "egrep", "fgrep", "rg", "ag", "ack", "select-string", "sls"))
_WRITE_COMMANDS = frozenset(
    (
        *("tee", "cp", "mv", "install", "ln", "rsync", "touch", "truncate"),
        *("set-content", "add-content", "out-file", "new-item", "copy-item", "move-item"),
        *("sc", "ac", "ni", "cpi", "mi"),
    )
)
# Other tools (bridged MCP servers) are scanned when they carry a command field.
_COMMAND_KEYS = ("command", "cmd", "CommandLine", "script")
# Task board tools whose read actions plan allows; their writes stay refused.
_PLAN_ACTION_TOOLS = ("sys_schedule", "sys_task", "sys_attention", "sys_digest")
_PLAN_READ_TOOLS = frozenset(
    (
        *_READ_PATH,
        *PI_OPTIONAL_READ_PATH,
        *_READ_NO_PATH,
        *_QUESTION_TOOLS,
        *_CONTROL_TOOLS,
        "sys_child_cap",
        "sys_child_checkin",
        "sys_session_wait",
        *_PLAN_ACTION_TOOLS,
    )
)
_PLAN_READERS = frozenset(
    (
        *("basename", "bat", "cat", "cut", "diff", "dirname", "du", "echo", "file"),
        *("grep", "egrep", "fgrep", "rg", "head", "tail", "jq", "less", "more", "ls", "nl"),
        *("od", "printf", "pwd", "readlink", "realpath", "stat", "tree", "type", "uniq", "wc"),
        *("which", "md5sum", "sha256sum", "shasum", "find", "whoami", "uname"),
        *("get-content", "gc", "get-childitem", "gci", "dir", "select-string", "sls"),
        *("get-item", "test-path", "resolve-path", "get-location"),
    )
)
_GIT_READS = frozenset(
    ("status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "grep", "describe")
)
_FIND_WRITES = ("-delete", "-exec", "-ok", "-fprint", "-fls")
_PLAN_METACHARACTERS = frozenset(";&|<>$`(){}\n\r")
_WRITE_REDIRECTS = frozenset((">", ">>", ">|", "&>", "&>>", "<>"))
_READ_REDIRECTS = frozenset(("<", "<<", "<<-", "<<<", "<&", ">&"))
_HARMLESS_TARGETS = frozenset(
    ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul", "$null", "1", "2")
)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PREFIX_WORDS = frozenset(
    ("{", "}", "!", "then", "do", "else", "elif", "if", "while", "until", "time", "nohup")
)
_PREFIX_COMMANDS = frozenset(
    ("nice", "command", "builtin", "exec", "stdbuf", "timeout", "caffeinate")
)
_POSIX_SHELLS = frozenset(("sh", "bash", "zsh", "dash", "ksh", "fish"))
_POWERSHELLS = frozenset(("pwsh", "powershell"))
_SCRIPT_RUNNERS = _POSIX_SHELLS | _POWERSHELLS | {"iex", "invoke-expression", "python", "python3"}
_DOWNLOADERS = frozenset(("curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod"))
_DELETES = frozenset(
    ("rm", "rmdir", "unlink", "srm", "shred", "del", "erase", "rd", "remove-item", "ri")
)
_PERMISSION_TOOLS = frozenset(
    ("chmod", "chown", "chgrp", "chattr", "setfacl", "icacls", "takeown")
)
_DISK_TOOLS = frozenset(
    (
        *("fdisk", "sfdisk", "gdisk", "parted", "wipefs", "diskpart", "format-volume"),
        *("clear-disk", "initialize-disk", "remove-partition", "bcdedit", "bootcfg"),
    )
)
_POWER_TOOLS = frozenset(
    ("shutdown", "reboot", "halt", "poweroff", "stop-computer", "restart-computer")
)
_SYSTEM_TOOLS = frozenset(
    (
        *("csrutil", "nvram", "set-executionpolicy", "iptables", "ip6tables", "nft", "pfctl"),
        *("ufw", "firewall-cmd", "networksetup", "netsh", "killall", "passwd", "chpasswd"),
        *("cmdkey", "ssh-add", "su", "sudo", "doas", "runas"),
    )
)
_SERVICE_VERBS = frozenset(
    ("stop", "disable", "mask", "kill", "restart", "poweroff", "reboot", "halt", "delete")
)
_LAUNCHCTL_VERBS = frozenset(("bootout", "unload", "remove", "disable", "reboot", "kickstart"))
_KEY_DIRS = frozenset(
    (".ssh", ".gnupg", ".aws", ".azure", ".kube", ".secrets", ".password-store", "keychains")
)
_KEY_PAIRS = (
    (".config", "gh"),
    (".config", "gcloud"),
    (".docker", "config.json"),
    (".pi", "agent", "auth.json"),
    (".pi", "agent", "models.json"),
    (".codex", "auth.json"),
    (".claude", ".credentials.json"),
)
_KEY_NAMES = frozenset(
    (
        *(".netrc", "_netrc", ".git-credentials", ".pypirc", ".npmrc", ".htpasswd"),
        *("credentials", "credentials.json", "client_secret.json", "service-account.json"),
        *("secrets.json", "secrets.yaml", "secrets.yml"),
    )
)
_KEY_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".keystore",
    ".jks",
    ".kdbx",
    ".secret.md",
    ".se.md",
)
# Secret-region folder suffixes (the secret naming convention).
_SECRET_DIR_SUFFIXES = (".secret", ".se")
_KEY_FILE = re.compile(r"id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?")
_ENV_TEMPLATES = frozenset((".env.example", ".env.template", ".env.sample", ".env.dist"))
_POSIX_SYSTEM = (
    *("/etc", "/usr", "/bin", "/sbin", "/boot", "/root", "/system", "/library"),
    *("/private/etc", "/private/var/db", "/var/db", "/dev"),
)
_WINDOWS_SYSTEM = ("\\windows", "\\program files", "\\program files (x86)", "\\programdata")
_FORK_BOMB = re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:")
_SUBSTITUTION = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")


class _Unparseable(ValueError):
    pass


@dataclass(frozen=True)
class PiHostFacts:
    platform: str
    home: str
    cwd: str

    @classmethod
    def local(cls, cwd: str) -> PiHostFacts:
        platform = "windows" if sys.platform == "win32" else sys.platform
        return cls(platform=platform, home=str(Path.home()), cwd=cwd)


def plan_visible_tool_names(
    names: Iterable[str], *, allow_builtin_tool_search: bool = False
) -> tuple[str, ...]:
    """Filter the model's tool list for plan; the gate still checks every call."""
    allowed = _PLAN_READ_TOOLS | _SHELL_TOOLS
    if allow_builtin_tool_search:
        allowed |= {"tool_search"}
    return tuple(dict.fromkeys(name for name in names if name in allowed))


def evaluate_pi_call(
    mode: object,
    name: str,
    arguments: Mapping[str, object],
    facts: PiHostFacts,
    *,
    registry_tool: bool = False,
    allow_builtin_tool_search: bool = False,
) -> TierDecision:
    """Decide one Pi call: full allows, plan allowlists reads, auto asks on the severe set."""
    tier = normalize_pi_mode(mode)
    if tier == "full":
        return TierDecision(Verdict.ALLOW)
    if name == CALL_TOOL:
        try:
            name, arguments = unwrap_meta_call(name, arguments)
        except ValueError:
            return _plan_refusal(name) if tier == "plan" else TierDecision(Verdict.ALLOW)
    if tier == "plan":
        if registry_tool:
            return _plan_refusal(name)
        return _plan(name, arguments, facts, allow_builtin_tool_search)
    reason = _auto_reason(name, arguments, facts)
    if reason is None:
        return TierDecision(Verdict.ALLOW)
    if reason.startswith("unclassified:"):
        _logger.info("pi permission %s; allowing tool=%s", reason, name)
        return TierDecision(Verdict.ALLOW, reason)
    return TierDecision(Verdict.ASK, f"Severe-set check: {reason}")


def _plan_refusal(name: str) -> TierDecision:
    return TierDecision(
        Verdict.DENY,
        f"Plan mode is read-only and {name} is not a read tool; switch to auto to run it",
    )


def _plan(
    name: str, arguments: Mapping[str, object], facts: PiHostFacts, tool_search: bool
) -> TierDecision:
    if name == "sys_session_wait":
        try:
            action = _session_wait_action(arguments)
        except ValueError:
            return _plan_refusal(name)
        return TierDecision(Verdict.ALLOW) if action == "read" else _plan_refusal(name)
    if name in _EXEC_COMMAND:
        refusal = _plan_shell_refusal(arguments.get(_EXEC_COMMAND[name]), facts)
        return (
            TierDecision(Verdict.ALLOW) if refusal is None else TierDecision(Verdict.DENY, refusal)
        )
    if name not in _PLAN_READ_TOOLS and not (name == "tool_search" and tool_search):
        return _plan_refusal(name)
    if name in _PLAN_ACTION_TOOLS and not _plan_action_is_read(name, arguments):
        return _plan_refusal(name)
    if name == "sys_host_restart" and arguments.get("dry_run", True) is not True:
        return _plan_refusal(name)
    path = _read_target(name, arguments)
    if path is not None and _is_key_material(_resolve(path, facts)):
        return TierDecision(Verdict.DENY, "Plan mode does not read key material")
    return TierDecision(Verdict.ALLOW)


def _plan_action_is_read(name: str, arguments: Mapping[str, object]) -> bool:
    try:
        if name == "sys_schedule":
            from omnigent.tools.builtins.schedule import validate_schedule_arguments

            return validate_schedule_arguments(arguments) in {"list", "suggest"}
        if name == "sys_digest":
            from omnigent.tools.builtins.digest import (
                DIGEST_READ_ACTIONS,
                validate_digest_arguments,
            )

            return validate_digest_arguments(arguments) in DIGEST_READ_ACTIONS
        from omnigent.tools.builtins.task_board import (
            ATTENTION_READ_ACTIONS,
            TASK_READ_ACTIONS,
            validate_attention_arguments,
            validate_task_arguments,
        )

        if name == "sys_task":
            return validate_task_arguments(arguments) in TASK_READ_ACTIONS
        return validate_attention_arguments(arguments) in ATTENTION_READ_ACTIONS
    except ValueError:
        return False


def _plan_shell_refusal(command: object, facts: PiHostFacts) -> str | None:
    refusal = "Plan mode runs one read-only command without shell operators"
    if not isinstance(command, str) or _too_long(command):
        return refusal
    if any(char in _PLAN_METACHARACTERS for char in command):
        return refusal
    try:
        words = [
            _unquote(word) for word in shlex.split(command, posix=facts.platform != "windows")
        ]
    except ValueError:
        return refusal
    if not words:
        return refusal
    command_name = _command_name(words[0])
    args = [word.lower() for word in words[1:]]
    if command_name == "git":
        if _git_subcommand(words[1:])[0] not in _GIT_READS:
            return refusal
    elif command_name not in _PLAN_READERS or (
        command_name == "find" and any(arg.startswith(_FIND_WRITES) for arg in args)
    ):
        return refusal
    if (
        any(arg.startswith("--output") for arg in args)
        or (command_name == "tree" and "-o" in args)
        or (command_name == "file" and any(arg in ("-c", "--compile") for arg in args))
    ):
        return refusal
    if any(
        _is_key_material(_resolve(word, facts)) for word in _path_operands(command_name, words[1:])
    ):
        return "Plan mode does not read key material"
    return None


def _read_target(name: str, arguments: Mapping[str, object]) -> str | None:
    key = _READ_PATH.get(name) or ("path" if name in PI_OPTIONAL_READ_PATH else None)
    value = arguments.get(key) if key else None
    return value if isinstance(value, str) and value else None


def _auto_reason(name: str, arguments: Mapping[str, object], facts: PiHostFacts) -> str | None:
    if name == "sys_session_wait":
        return _session_wait_reason(arguments, facts)
    base = name.rsplit("__", 1)[-1]
    if base in _EXEC_COMMAND or base in _READ_PATH or base in _EDIT_PATH:
        name = base
    preferred = _EXEC_COMMAND.get(name)
    command_key = (
        preferred
        if preferred and isinstance(arguments.get(preferred), str)
        else next((key for key in _COMMAND_KEYS if isinstance(arguments.get(key), str)), None)
    )
    if command_key is not None:
        command = arguments.get(command_key)
        if not isinstance(command, str):
            return None
        windows_shell = name == "powershell" or (
            facts.platform == "windows" and name in ("sys_os_shell", "run_command")
        )
        try:
            return _command_reason(command, facts, windows_shell=windows_shell, depth=0)
        except _Unparseable:
            return "unclassified:unparseable"
    path = _read_target(name, arguments)
    if path is not None:
        return "reads key material" if _is_key_material(_resolve(path, facts)) else None
    if name in _EDIT_PATH:
        target = arguments.get(_EDIT_PATH[name])
        return _write_reason(target, facts) if isinstance(target, str) else None
    return None


def _session_wait_action(arguments: Mapping[str, object]) -> str:
    """Validate wait arguments, surfacing which action the call performs."""
    from omnigent.tools.builtins.session_wait import validate_session_wait_arguments

    return validate_session_wait_arguments(arguments)


def _session_wait_reason(arguments: Mapping[str, object], facts: PiHostFacts) -> str | None:
    """Severe-set reason for an auto-tier wait: key reads and the command check."""
    try:
        action = _session_wait_action(arguments)
    except ValueError:
        return "unclassified:invalid-arguments"
    if action != "set":
        return None
    kind = arguments.get("kind")
    if kind == "manual":
        return None
    if kind == "command":
        argv = arguments.get("argv")
        if not isinstance(argv, list):
            return None
        words = [word for word in argv if isinstance(word, str)]
        command = (
            subprocess.list2cmdline(words) if facts.platform == "windows" else shlex.join(words)
        )
        effective_facts = facts
        cwd = arguments.get("cwd")
        if isinstance(cwd, str) and cwd:
            effective_facts = replace(facts, cwd=_resolve(cwd, facts))
        try:
            return _command_reason(command, effective_facts, windows_shell=False, depth=0)
        except _Unparseable:
            return "unclassified:unparseable"
    target = arguments.get("exit_file") if kind == "process" else arguments.get("path")
    if isinstance(target, str) and target:
        return "reads key material" if _is_key_material(_resolve(target, facts)) else None
    return None


def _command_reason(
    text: str, facts: PiHostFacts, *, windows_shell: bool, depth: int
) -> str | None:
    if _too_long(text) or depth > _MAX_DEPTH:
        raise _Unparseable("command too long or nested too deep")
    if _FORK_BOMB.search(text):
        return "fork bomb"
    context = _Context(facts, windows_shell, depth, ())
    for match in _SUBSTITUTION.finditer(text):
        if reason := context.nested(match.group(1) or match.group(2) or ""):
            return reason
    lexer = shlex.shlex(
        text.replace("\r\n", "\n").replace("\n", " ; "), posix=True, punctuation_chars=True
    )
    lexer.whitespace_split = True
    lexer.commenters = ""
    if windows_shell:
        lexer.escape = ""
    try:
        tokens = list(lexer)
    except ValueError as exc:
        raise _Unparseable(str(exc)) from exc
    pipeline: list[str] = []
    words: list[str] = []
    index = 0
    while index <= len(tokens):
        token = tokens[index] if index < len(tokens) else ";"
        index += 1
        if token in _WRITE_REDIRECTS or token in _READ_REDIRECTS:
            target = tokens[index] if index < len(tokens) else ""
            index += 1
            if token in _WRITE_REDIRECTS and (reason := _write_reason(target, facts)):
                return reason
            if token == "<" and _is_key_material(_resolve(target, facts)):
                return "reads key material"
            continue
        if not token or token.strip("();<>|&"):
            words.append(token)
            continue
        if words:
            context = _Context(facts, windows_shell, depth, tuple(pipeline))
            if reason := _segment_reason(words, context):
                return reason
            stripped = _strip_prefix(words)
            pipeline.append(_command_name(stripped[0]) if stripped else "")
        words = []
        if token not in ("|", "|&"):
            pipeline = []
    return None


@dataclass(frozen=True)
class _Context:
    facts: PiHostFacts
    windows_shell: bool
    depth: int
    upstream: tuple[str, ...]

    def nested(self, text: str, *, windows_shell: bool | None = None) -> str | None:
        """Check an inner command; an unreadable one is skipped so the rest is still checked."""
        shell = self.windows_shell if windows_shell is None else windows_shell
        try:
            return _command_reason(text, self.facts, windows_shell=shell, depth=self.depth + 1)
        except _Unparseable:
            _logger.info("pi permission nested command unparseable; skipped")
            return None


def _segment_reason(raw_words: list[str], context: _Context) -> str | None:
    command_words = [word for word in raw_words if not _ASSIGNMENT.match(word)]
    if command_words[:1] == ["env"] and not _strip_prefix(raw_words):
        return "dumps environment variables"
    words = _strip_prefix(raw_words)
    if not words:
        return None
    command = _command_name(words[0])
    args = words[1:]
    lowered = [arg.lower() for arg in args]
    facts = context.facts
    if any(name in _DOWNLOADERS for name in context.upstream) and command in _SCRIPT_RUNNERS:
        positional = [arg for arg in args if not arg.startswith("-") or arg == "-"]
        if not positional or positional[0] == "-":
            return "runs a downloaded script"
    if (
        command in _POSIX_SHELLS
        or command in _POWERSHELLS
        or command == "cmd"
        or command == "eval"
    ):
        return _wrapper_reason(command, args, lowered, context)
    if command == "ssh":
        remote = _ssh_remote(args)
        reason = context.nested(remote, windows_shell=False) if remote else None
        return f"{reason} over ssh" if reason else None
    if command == "xargs":
        rest = _xargs_command(args)
        return _segment_reason(rest, context) if rest else None
    if command.startswith("python") and "-c" in args:
        code = args[args.index("-c") + 1] if args.index("-c") + 1 < len(args) else ""
        return "recursive delete" if re.search(r"\brmtree\s*\(", code) else None
    if command.startswith("get_secret"):
        return "reads a secret"
    reason = (
        _delete_reason(command, args, lowered, facts)
        or _git_reason(command, args)
        or _credential_reason(command, args, lowered)
        or _system_reason(command, args, lowered, facts)
    )
    if reason:
        return reason
    if command in _WRITE_COMMANDS:
        for word in _write_operands(command, args):
            if reason := _write_reason(word, facts):
                return reason
    if any(_is_key_material(_resolve(word, facts)) for word in _path_operands(command, args)):
        return "touches key material"
    return None


def _wrapper_reason(
    command: str, args: list[str], lowered: list[str], context: _Context
) -> str | None:
    if command == "eval":
        return context.nested(" ".join(args))
    if command == "cmd":
        for flag in ("/c", "/k"):
            if flag in lowered:
                return context.nested(
                    " ".join(args[lowered.index(flag) + 1 :]), windows_shell=True
                )
        return None
    if command in _POWERSHELLS:
        for flag in ("-encodedcommand", "-enc", "-e", "-ec"):
            if flag in lowered:
                raise _Unparseable("encoded command")
        for flag in ("-command", "-c"):
            if flag in lowered:
                return context.nested(
                    " ".join(args[lowered.index(flag) + 1 :]), windows_shell=True
                )
        return None
    for position, arg in enumerate(args):
        if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
            return context.nested(args[position + 1]) if position + 1 < len(args) else None
    return None


def _delete_reason(
    command: str, args: list[str], lowered: list[str], facts: PiHostFacts
) -> str | None:
    if command == "find":
        if "-delete" in lowered:
            return "find -delete removes files"
        for flag in ("-exec", "-execdir", "-ok", "-okdir"):
            if flag in lowered:
                inner = args[lowered.index(flag) + 1 :]
                if inner and _command_name(inner[0]) in _DELETES:
                    return "find runs a delete"
        return None
    if command not in _DELETES:
        return None
    if any(_is_recursive(command, args)):
        return "recursive delete"
    if any(_is_critical(_resolve(word, facts), facts) for word in _operands(args)):
        return "deletes a critical path"
    return None


def _is_recursive(command: str, args: list[str]) -> Iterable[bool]:
    for arg in args:
        low = arg.lower()
        if command in ("rm", "srm", "shred", "unlink"):
            short = arg.startswith("-") and not arg.startswith("--")
            yield low == "--recursive" or (short and ("r" in arg[1:] or "R" in arg[1:]))
        else:
            yield low == "/s" or (low.startswith("-r") and "-recurse".startswith(low))


def _git_subcommand(args: list[str]) -> tuple[str, list[str]]:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        return arg.lower(), args[index + 1 :]
    return "", []


def _git_reason(command: str, args: list[str]) -> str | None:
    if command != "git":
        return None
    sub, rest = _git_subcommand(args)
    flags = [arg.lower() for arg in rest]
    short = "".join(arg[1:] for arg in rest if arg.startswith("-") and not arg.startswith("--"))
    if sub == "push":
        if (
            any(flag.startswith(("--force", "--mirror", "--delete", "--prune")) for flag in flags)
            or "f" in short
            or "d" in short
            or any(arg.startswith(("+", ":")) and len(arg) > 1 for arg in rest)
        ):
            return "force push or remote ref delete"
        return None
    if sub in ("filter-branch", "filter-repo") or (sub == "reflog" and "expire" in flags):
        return "rewrites git history"
    if sub == "reset" and "--hard" in flags:
        return "git reset --hard discards work"
    if sub == "clean" and ("f" in short or "--force" in flags):
        return "git clean deletes untracked files"
    if sub == "branch" and ("D" in short or ("--delete" in flags and "--force" in flags)):
        return "force-deletes a branch"
    if sub == "update-ref" and "-d" in flags:
        return "deletes a git ref"
    if sub == "stash" and flags[:1] in (["drop"], ["clear"]):
        return "drops stashed work"
    if (sub == "checkout" and ("--" in rest or "-f" in flags or "." in rest)) or (
        sub == "restore" and "--staged" not in flags
    ):
        return "discards uncommitted changes"
    if sub == "credential" or (sub == "config" and any("credential" in flag for flag in flags)):
        return "git credential access"
    return None


_CREDENTIAL_COMMANDS: dict[str, tuple[tuple[str, ...], ...]] = {
    "gh": (("auth", "token"), ("auth", "login"), ("auth", "logout"), ("auth", "refresh")),
    "aws": (("configure",), ("sts", "get-session-token"), ("secretsmanager", "get-secret-value")),
    "gcloud": (("auth", "print-access-token"), ("auth", "print-identity-token"), ("secrets",)),
    "az": (("account", "get-access-token"), ("keyvault", "secret")),
    "kubectl": (("get", "secret"), ("get", "secrets"), ("create", "secret"), ("delete", "secret")),
    "vault": (("kv",), ("read",), ("write",), ("token",), ("login",)),
    "bao": (("kv",), ("read",), ("write",), ("token",), ("login",)),
    "op": (("read",), ("item", "get"), ("signin",)),
    "docker": (("login",),),
    "npm": (("token",), ("login",)),
}


def _credential_reason(command: str, args: list[str], lowered: list[str]) -> str | None:
    positional = [arg for arg in lowered if not arg.startswith("-")]
    for prefix in _CREDENTIAL_COMMANDS.get(command, ()):
        if tuple(positional[: len(prefix)]) == prefix:
            return f"{command} credential access"
    if command == "gh" and positional[:2] == ["auth", "status"] and "--show-token" in lowered:
        return "gh credential access"
    if (
        command == "security"
        and positional
        and re.match(
            r"(find|delete|add)-\w+-password|dump-keychain|export|unlock-keychain", positional[0]
        )
    ):
        return "keychain access"
    if command == "printenv" and not positional:
        return "dumps environment variables"
    if command in ("set", "export") and lowered in ([], ["-p"]):
        return "dumps environment variables"
    if command in ("get-childitem", "gci", "dir", "ls", "get-item") and any(
        arg.startswith("env:") for arg in lowered
    ):
        return "dumps environment variables"
    if command == "ssh-keygen" and not any(flag in args for flag in ("-l", "-lf", "-F", "-L")):
        return "ssh key change"
    if command == "gpg" and any(
        arg.startswith(("--export-secret", "--delete-secret", "--gen-key", "--full-gen"))
        for arg in lowered
    ):
        return "gpg secret key access"
    return None


def _system_reason(
    command: str, args: list[str], lowered: list[str], facts: PiHostFacts
) -> str | None:
    positional = [arg for arg in lowered if not arg.startswith("-")]
    if command in _SYSTEM_TOOLS or command in _POWER_TOOLS:
        return f"{command} is a system, account or network tool"
    if (
        command in _DISK_TOOLS
        or command.startswith("mkfs")
        or (command == "format" and facts.platform == "windows")
    ):
        return "disk tool"
    if command == "dd" and any(
        arg.startswith("of=/dev/") and arg not in ("of=/dev/null",) for arg in lowered
    ):
        return "raw disk write"
    if command == "diskutil" and not set(positional[:2]) & {"list", "info", "activity"}:
        return "disk tool"
    if command in ("systemctl", "service", "sc") and set(positional[:2]) & _SERVICE_VERBS:
        return "service control"
    if command in ("stop-service", "restart-service", "set-service"):
        return "service control"
    if command == "launchctl" and positional[:1] and positional[0] in _LAUNCHCTL_VERBS:
        return "service control"
    if command == "init" and positional[:1] in (["0"], ["6"]):
        return "shuts down or restarts the host"
    if command == "crontab" and "-r" in lowered:
        return "removes the crontab"
    if command == "kill" and lowered[-1:] == ["-1"]:
        return "kills every process"
    if command == "reg" and positional[:1] and positional[0] in ("delete", "add", "import"):
        return "registry change"
    if command == "spctl" and any("disable" in arg for arg in lowered):
        return "disables system protection"
    if command in ("docker", "docker-compose") and (
        positional[:1] in (["rm"], ["rmi"], ["kill"])
        or positional[:2] in (["system", "prune"], ["volume", "rm"], ["volume", "prune"])
        or positional[:2] == ["compose", "down"]
        or (command == "docker-compose" and positional[:1] == ["down"])
    ):
        return "container or volume removal"
    if command in _PERMISSION_TOOLS:
        if any(arg in ("-r", "-R", "--recursive", "/t", "/T", "/r", "/R") for arg in args):
            return "recursive permission change"
        if any(_is_critical(_resolve(word, facts), facts) for word in _operands(args)):
            return "permission change on a critical path"
    return None


def _strip_prefix(words: list[str]) -> list[str]:
    index = 0
    while index < len(words):
        word = words[index]
        name = _command_name(word)
        if word in _PREFIX_WORDS or _ASSIGNMENT.match(word):
            index += 1
        elif name == "env" or name in _PREFIX_COMMANDS:
            index += 1
            while index < len(words) and (
                words[index].startswith("-")
                or _ASSIGNMENT.match(words[index])
                or (name == "timeout" and words[index][:1].isdigit())
            ):
                index += 1
        else:
            break
    return words[index:]


def _ssh_remote(args: list[str]) -> str:
    takes_value = set("BbcDEeFIiJLlmOoPpQRSWw")
    index = 0
    while index < len(args) and args[index].startswith("-"):
        flag = args[index]
        index += 2 if len(flag) == 2 and flag[1] in takes_value else 1
    return " ".join(args[index + 1 :])


def _xargs_command(args: list[str]) -> list[str]:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        flag = args[index]
        index += 2 if flag in ("-I", "-n", "-P", "-L", "-d", "-s", "-E", "-a") else 1
    return args[index:]


def _unquote(word: str) -> str:
    quoted = len(word) > 1 and word[0] == word[-1] and word[0] in "\"'"
    return word[1:-1] if quoted else word


def _too_long(text: str) -> bool:
    return len(text.encode("utf-8", errors="replace")) > MAX_COMMAND_BYTES


def _path_operands(command: str, args: list[str]) -> list[str]:
    """Operands that may name files; a search command's first operand is its pattern."""
    operands = _operands(args)
    pattern_given = any(
        arg.startswith(("-e", "-f", "--regexp", "--file", "--files")) for arg in args
    )
    if command in _SEARCH_COMMANDS and not pattern_given:
        return operands[1:]
    return operands


def _write_operands(command: str, args: list[str]) -> list[str]:
    """Targets a write command creates, replaces or moves away."""
    operands = _operands(args)
    if command in ("mv", "move-item", "mi") or (command == "install" and "-d" in args):
        return operands
    if command in ("cp", "install", "ln", "rsync", "copy-item", "cpi"):
        named = _option_values(args, _DESTINATION_OPTIONS)
        return named or (operands[-1:] if len(operands) > 1 else [])
    if command in _POWERSHELL_WRITERS:
        return _option_values(args, _PATH_OPTIONS) or operands[:1]
    return operands


def _option_values(args: list[str], options: frozenset[str]) -> list[str]:
    return [args[index + 1] for index, arg in enumerate(args[:-1]) if arg.lower() in options]


def _operands(args: Iterable[str]) -> list[str]:
    values = []
    for arg in args:
        if arg.startswith("-"):
            if "=" in arg:
                values.append(arg.split("=", 1)[1])
            continue
        values.append(arg)
    return [value for value in values if value]


def _command_name(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(suffix) and name != suffix:
            return name.removesuffix(suffix)
    return name


def _resolve(raw: str, facts: PiHostFacts) -> str:
    windows = facts.platform == "windows"
    module = ntpath if windows else posixpath
    path = raw.strip()
    for home_form in ("$HOME", "${HOME}", "$env:USERPROFILE", "$env:HOME", "%USERPROFILE%"):
        if path == home_form or path.startswith((home_form + "/", home_form + "\\")):
            path = facts.home + path[len(home_form) :]
    if path == "~" or path.startswith(("~/", "~\\")):
        path = facts.home + path[1:]
    if not module.isabs(path):
        path = module.join(facts.cwd, path)
    path = module.normpath(path)
    return path.lower() if windows else path


def _parts(path: str) -> list[str]:
    return [part for part in re.split(r"[\\/]+", path.lower()) if part]


def _is_key_material(path: str) -> bool:
    parts = _parts(path)
    if not parts or parts[-1].endswith(".pub"):
        return False
    name = parts[-1]
    if any(part in _KEY_DIRS for part in parts):
        return True
    if any(part.endswith(_SECRET_DIR_SUFFIXES) for part in parts[:-1]):
        return True
    if name in _KEY_NAMES or name.endswith(_KEY_SUFFIXES) or _KEY_FILE.fullmatch(name):
        return True
    if name == ".env" or (name.startswith(".env.") and name not in _ENV_TEMPLATES):
        return True
    return any(
        tuple(parts[index : index + len(pair)]) == pair
        for pair in _KEY_PAIRS
        for index in range(len(parts) - len(pair) + 1)
    )


def _is_critical(path: str, facts: PiHostFacts) -> bool:
    windows = facts.platform == "windows"
    home = facts.home.lower() if windows else facts.home
    if path.rstrip("/\\") in (home.rstrip("/\\"), ""):
        return True
    if windows:
        tail = path[2:] if re.match(r"[a-z]:", path) else path
        return tail in ("", "\\", "\\users") or any(
            tail == root or tail.startswith(root + "\\") for root in _WINDOWS_SYSTEM
        )
    if path in ("/", "/users", "/home", "/Users"):
        return True
    lowered = path.lower()
    return lowered not in _HARMLESS_TARGETS and any(
        lowered == root or lowered.startswith(root + "/") for root in _POSIX_SYSTEM
    )


def _write_reason(target: str, facts: PiHostFacts) -> str | None:
    if not target or target.lower() in _HARMLESS_TARGETS or target.startswith("&"):
        return None
    if target.startswith("/dev/fd/"):
        return None
    path = _resolve(target, facts)
    if _is_key_material(path):
        return "writes key material"
    if ".git" in _parts(path)[:-1]:
        return "writes inside .git"
    if _is_critical(path, facts):
        return "writes a system path"
    return None
