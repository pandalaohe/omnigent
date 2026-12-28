"""Account preference for offering eligible child decisions to an authorized parent."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from weakref import WeakValueDictionary

from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import OmnigentError
from omnigent.server.approval_card_policy import (
    APPROVAL_CARD_MODE_LABEL_KEY,
    APPROVAL_CLASSES,
    DELEGABLE_PROJECT_GOVERNANCE_TOOLS,
    ApprovalCardPolicy,
    ApprovalClass,
    ProjectApprovalPolicyOverride,
    classify_approval_class,
    validate_approval_policy_write,
)
from omnigent.server.standing_approval import StandingApprovalService
from omnigent.server.user_preferences_store import (
    APPROVAL_TIMEOUT_NAMESPACE,
    DEFAULT_DECLINE_CONTINUATION_GUIDANCE,
    DEFAULT_PARENT_OFFER_GUIDANCE,
    PARENT_APPROVAL_GUIDANCE_MAX_CHARS,
    PARENT_HIGH_RISK_CATEGORIES,
)
from omnigent.stores.conversation_store import PROJECT_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store import ConversationStore

logger = logging.getLogger(__name__)
ParentApprovalLevel = Literal["hidden", "advice", "approve"]
_ALL_CLASSES: tuple[ApprovalClass, ...] = APPROVAL_CLASSES
_LEGACY_CLASSES: tuple[ApprovalClass, ...] = ("C1", "C2", "C3")
_LEVEL_RANK: dict[ParentApprovalLevel, int] = {"hidden": 0, "advice": 1, "approve": 2}
HIGH_RISK_CATEGORY_TO_CLASS: dict[str, ApprovalClass] = {
    "destructive_ops": "C2",
    "external_actions": "C3",
    "secrets_credentials": "C4",
    "governance_controls": "C5",
}
CLASS_TO_HIGH_RISK_CATEGORY: dict[ApprovalClass, str] = {
    cls: cat for cat, cls in HIGH_RISK_CATEGORY_TO_CLASS.items()
}
_C4_SCOPE_ALLOWED_KEYS = frozenset({"purpose", "recipient_class", "effect"})
V2_FAIL_CLOSED_REASONS: frozenset[str] = frozenset(
    {"project_restricted", "routing_off", "inactive", "v2_unavailable"}
)
_V2_SEVERE_ARES_RULE_IDS: tuple[str, ...] = (
    "priv-escalation",
    "system-tamper",
    "persistence",
    "shutdown",
    "chmod-dangerous",
    "kernel-module",
)
_READ_ERRORS = (
    ValueError,
    TypeError,
    AttributeError,
    LookupError,
    SQLAlchemyError,
    OmnigentError,
    RuntimeError,
    OSError,
)
_UNWRAPPABLE_PREFIX_HEADS: frozenset[str] = frozenset(
    {"env", "command", "exec", "time", "nohup", "builtin", "setsid", "nice", "timeout", "stdbuf"}
)
_OPAQUE_EXEC_WRAPPERS: frozenset[str] = frozenset(
    {
        "busybox",
        "ionice",
        "watch",
        "flock",
        "unshare",
        "parallel",
        "taskset",
        "numactl",
        "chrt",
        "sg",
        "screen",
        "tmux",
        "script",
    }
)
_SEVERE_SHELL_HEADS = frozenset(
    {
        "sudo",
        "doas",
        "su",
        "runuser",
        "chroot",
        "nsenter",
        "systemd-run",
        "runas",
        "fdisk",
        "diskutil",
        "shutdown",
        "reboot",
        "launchctl",
        "systemctl",
    }
)
_locks: WorkspaceScopedCache[str, asyncio.Lock] = WorkspaceScopedCache(WeakValueDictionary)


def preference_lock(owner: str) -> asyncio.Lock:
    """Order local issuance and exercise with a preference change, never with a card wait."""
    return _locks.setdefault(owner, asyncio.Lock())


def default_levels_from_policy(
    policy: ApprovalCardPolicy,
) -> dict[ApprovalClass, ParentApprovalLevel]:
    """Derive baseline per-class parent levels from approval_timeout without promoting C4/C5."""
    levels: dict[ApprovalClass, ParentApprovalLevel] = {}
    for cls in _ALL_CLASSES:
        degree = policy.effective_class_rule(cls).degree
        if degree == "blind":
            levels[cls] = "hidden"
        elif degree == "auto" and cls not in {"C4", "C5"}:
            levels[cls] = "approve"
        else:
            levels[cls] = "advice"
    return levels


def resolved_account_levels(
    policy: ApprovalCardPolicy, document: Mapping[str, Any]
) -> dict[ApprovalClass, ParentApprovalLevel]:
    """Return explicit v2 levels when saved, otherwise derive safe baseline from policy."""
    raw_levels = document.get("levels")
    if isinstance(raw_levels, Mapping) and set(raw_levels.keys()) == set(_ALL_CLASSES):
        resolved: dict[ApprovalClass, ParentApprovalLevel] = {}
        for cls in _ALL_CLASSES:
            value = raw_levels[cls]
            if value not in _LEVEL_RANK:
                return default_levels_from_policy(policy)
            resolved[cls] = value
        return resolved
    return default_levels_from_policy(policy)


def is_level_expansion(
    previous: Mapping[ApprovalClass, ParentApprovalLevel],
    updated: Mapping[ApprovalClass, ParentApprovalLevel],
) -> bool:
    """Return True iff any class rises in parent visibility or approval authority."""
    return any(_LEVEL_RANK[updated[cls]] > _LEVEL_RANK[previous[cls]] for cls in _ALL_CLASSES)


def narrowed_classes(
    previous: Mapping[ApprovalClass, ParentApprovalLevel],
    updated: Mapping[ApprovalClass, ParentApprovalLevel],
) -> tuple[ApprovalClass, ...]:
    """Return classes whose parent visibility or authority strictly decreased."""
    return tuple(
        cls for cls in _ALL_CLASSES if _LEVEL_RANK[updated[cls]] < _LEVEL_RANK[previous[cls]]
    )


def resolved_high_risk_categories(document: Mapping[str, Any]) -> list[str]:
    """Return active high-risk override categories, preserving explicit empty ``[]``."""
    raw = document.get("high_risk_categories")
    if isinstance(raw, list):
        selected = {item for item in raw if isinstance(item, str)}
        return [cat for cat in PARENT_HIGH_RISK_CATEGORIES if cat in selected]
    if isinstance(document.get("levels"), Mapping):
        # Legacy v2 records saved before this field existed keep their explicit matrix.
        return []
    return list(PARENT_HIGH_RISK_CATEGORIES)


def is_high_risk_expansion(
    previous: list[str] | tuple[str, ...], updated: list[str] | tuple[str, ...]
) -> bool:
    """Return True iff unchecking a high-risk category expands parent review authority."""
    return bool(set(previous) - set(updated))


def added_high_risk_classes(
    previous: list[str] | tuple[str, ...], updated: list[str] | tuple[str, ...]
) -> tuple[ApprovalClass, ...]:
    """Return classes newly clamped by checking a high-risk category."""
    added = set(updated) - set(previous)
    return tuple(
        HIGH_RISK_CATEGORY_TO_CLASS[cat] for cat in PARENT_HIGH_RISK_CATEGORIES if cat in added
    )


def _min_level(a: ParentApprovalLevel, b: ParentApprovalLevel) -> ParentApprovalLevel:
    return a if _LEVEL_RANK[a] <= _LEVEL_RANK[b] else b


def _normalize_abs_path(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return None
    posix = text.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", posix):
        drive = posix[:2].lower()
        rest = posixpath.normpath("/" + posix[2:])
        return f"{drive}{rest}"
    if not posix.startswith("/"):
        return None
    return posixpath.normpath(posix)


def _cwd_within_workspace(cwd: object, workspace: object) -> bool:
    """Return True iff cwd is an absolute path equal to or strictly inside workspace."""
    if not isinstance(cwd, str) or not isinstance(workspace, str):
        return False
    norm_cwd = _normalize_abs_path(cwd)
    norm_ws = _normalize_abs_path(workspace)
    if norm_cwd is None or norm_ws is None:
        return False
    if norm_ws.endswith("/"):
        return norm_cwd.startswith(norm_ws)
    return norm_cwd == norm_ws or norm_cwd.startswith(norm_ws + "/")


def _has_raw_secret_or_unstructured_c4(params: Mapping[str, Any]) -> bool:
    """Allow C4 approval delegation only for value-free structured connector scopes."""
    from omnigent.runtime.pending_elicitations import redact_for_c4_text

    scope = params.get("c4_scope")
    if not isinstance(scope, Mapping) or set(scope.keys()) != _C4_SCOPE_ALLOWED_KEYS:
        return True
    if not all(
        isinstance(scope[k], str) and scope[k].strip() and redact_for_c4_text(scope[k]) == scope[k]
        for k in _C4_SCOPE_ALLOWED_KEYS
    ):
        return True
    for key in ("command", "command_argv", "tool_input", "file_edit"):
        if params.get(key) is not None:
            return True
    for key in ("content_preview", "message"):
        val = params.get(key)
        if isinstance(val, str) and val and redact_for_c4_text(val) != val:
            return True
    return False


@functools.lru_cache(maxsize=1)
def _v2_severe_ares_patterns() -> tuple[re.Pattern[str], ...]:
    rules_path = Path(__file__).resolve().parents[1] / "permission_tiers" / "ares_rules.json"
    doc = json.loads(rules_path.read_text(encoding="utf-8"))
    by_id = {entry["id"]: entry for entry in doc["rules"]}
    return tuple(
        re.compile(
            by_id[rule_id]["pattern"],
            re.IGNORECASE if by_id[rule_id].get("ignore_case") else 0,
        )
        for rule_id in _V2_SEVERE_ARES_RULE_IDS
    )


def _unwrap_extra_exec_wrappers(tokens: list[Any]) -> list[Any]:
    """Skip builtin, nice, timeout, stdbuf, and setsid prefixes before checking command head."""
    index = 0
    while index < len(tokens):
        raw = tokens[index].text.replace("\\", "/")
        head = raw.rsplit("/", 1)[-1].removesuffix(".exe").casefold()
        if head in {"builtin", "setsid"}:
            index += 1
            while index < len(tokens) and tokens[index].text.startswith("-"):
                opt = tokens[index].text
                index += 1
                if opt == "--":
                    break
            continue
        if head == "nice":
            index += 1
            while index < len(tokens) and tokens[index].text.startswith("-"):
                opt = tokens[index].text
                index += 1
                if opt == "--":
                    break
                if opt in {"-n", "--adjustment"} and index < len(tokens):
                    index += 1
            continue
        if head == "timeout":
            index += 1
            while index < len(tokens) and tokens[index].text.startswith("-"):
                opt = tokens[index].text
                index += 1
                if opt == "--":
                    break
                if opt in {"-s", "--signal", "-k", "--kill-after"} and index < len(tokens):
                    index += 1
            if index < len(tokens):
                index += 1  # duration operand
            continue
        if head == "stdbuf":
            index += 1
            while index < len(tokens) and tokens[index].text.startswith("-"):
                opt = tokens[index].text
                index += 1
                if opt == "--":
                    break
                if opt in {"-i", "-o", "-e", "--input", "--output", "--error"} and index < len(
                    tokens
                ):
                    index += 1
            continue
        break
    return tokens[index:]


_DELEGATION_TEE_STD_STREAM_TARGETS: frozenset[str] = frozenset({"/dev/stdout", "/dev/stderr"})


def _tee_hits_severe_floor(arg_tokens: list[Any], args: list[str], approvals: Any) -> bool:
    """
    Allow literal stdout/stderr duplication for tee at delegation layer
    without lowering /dev guards.
    """
    if approvals._write_has_unknown_target("tee", arg_tokens):
        return True
    forced, targets = approvals._write_target_paths("tee", args)
    if forced:
        return True
    for target in targets:
        if target in _DELEGATION_TEE_STD_STREAM_TARGETS:
            continue
        if approvals._critical_target(target):
            return True
    return False


def _v2_statement_hits_severe_floor(
    raw_tokens: list[Any],
    write_redirects: list[Any],
    piped: bool,
    embedded: list[str],
    pending_sources: list[str],
    pending_stmts: list[tuple[list[Any], list[Any], bool, bool]],
    approvals: Any,
) -> bool:
    if any(approvals._redirect_target_is_critical(tok) for tok in write_redirects):
        return True
    tokens = raw_tokens
    for _ in range(8):
        before = (len(tokens), tokens[0].text if tokens else "")
        tokens = approvals._unwrap_auto_prefixes(tokens, embedded)
        tokens = _unwrap_extra_exec_wrappers(tokens)
        if not tokens:
            return False
        cur_head = (
            tokens[0].text.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe").casefold()
        )
        if cur_head not in _UNWRAPPABLE_PREFIX_HEADS:
            break
        if (len(tokens), tokens[0].text) == before:
            break
    if not tokens:
        return False
    if tokens[0].unknown_expansion:
        return True
    head = tokens[0].text.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe").casefold()
    arg_tokens = tokens[1:]
    args = [tok.text for tok in arg_tokens]
    if head in _UNWRAPPABLE_PREFIX_HEADS:
        if (
            head == "command"
            and any(
                a.startswith("-") and a != "--" and ("v" in a[1:] or "V" in a[1:]) for a in args
            )
            and not any(tok.unknown_expansion for tok in arg_tokens)
        ):
            return False
        return True
    if head in _OPAQUE_EXEC_WRAPPERS:
        return True
    if head in _SEVERE_SHELL_HEADS or head.startswith("mkfs"):
        return True
    if head in approvals._AUTO_PIPE_SHELLS:
        if piped and approvals._is_pipe_to_shell_stdin(head, arg_tokens):
            return True
        is_encoded, inner = approvals._unwrap_nested_shell_for_auto(head, arg_tokens)
        if is_encoded:
            return True
        if inner:
            if any(tok.unknown_expansion for tok in arg_tokens):
                return True
            embedded.append(inner)
    if head == "ssh":
        try:
            ssh_cmds, unclassifiable = approvals._ssh_extract_commands(arg_tokens)
        except Exception:  # noqa: BLE001
            return True
        if unclassifiable:
            return True
        pending_sources.extend(ssh_cmds)
    elif head == "docker" and args and args[0] == "exec":
        payload = approvals._docker_exec_payload(arg_tokens[1:])
        if payload:
            pending_stmts.append((payload, [], False, True))
    if head == "find" and approvals._scan_find_for_auto(
        arg_tokens, pending_stmts, [], remote=False, strict=True
    ):
        return True
    if head == "xargs" and approvals._scan_xargs_for_auto(
        arg_tokens, pending_stmts, [], remote=False, strict=True
    ):
        return True
    if head in {"start-process", "saps"} and approvals._start_process_user_only(args):
        return True
    if head in {
        "set-executionpolicy",
        "set-acl",
        "invoke-command",
        "icm",
        "iex",
        "invoke-expression",
        "eval",
    }:
        return True
    if head in approvals._POWERSHELL_REGISTRY_CMDLETS and approvals._powershell_registry_user_only(
        args
    ):
        return True
    if head == "rm":
        if approvals._write_has_unknown_target("rm", arg_tokens) or approvals._write_user_only(
            "rm", args, False
        ):
            return True
    elif head == "tee":
        if _tee_hits_severe_floor(arg_tokens, args, approvals):
            return True
    elif head in {"cp", "mv", "install", "ln", "dd", "truncate", "chmod", "chown"}:
        if approvals._write_has_unknown_target(head, arg_tokens) or approvals._write_user_only(
            head, args, False
        ):
            return True
    return False


def _shell_hits_severe_floor(command: str) -> bool:
    """Reject privilege escalation, host/disk tools, and critical-path writes even under v2."""
    from omnigent.server import child_approvals as approvals

    if not isinstance(command, str) or not command.strip():
        return True
    severe_patterns = _v2_severe_ares_patterns()
    pending_sources: list[str] = [command]
    pending_stmts: list[tuple[list[Any], list[Any], bool, bool]] = []
    scanned = 0
    while (pending_sources or pending_stmts) and scanned < 32:
        embedded: list[str] = []
        if pending_sources:
            source = pending_sources.pop()
            scanned += 1
            try:
                segments = approvals._split_floor_segments(source)
                for raw_seg, _seg_piped in segments:
                    approvals._windows_preserve_split(raw_seg)
            except ValueError:
                return True
            if any(pattern.search(source) for pattern in severe_patterns):
                return True
            for raw_tokens, write_redirects, piped in approvals._scan_lenient_statements(
                source, embedded
            ):
                if _v2_statement_hits_severe_floor(
                    raw_tokens,
                    write_redirects,
                    piped,
                    embedded,
                    pending_sources,
                    pending_stmts,
                    approvals,
                ):
                    return True
            pending_sources.extend(embedded)
        else:
            raw_tokens, write_redirects, piped, _remote = pending_stmts.pop()
            scanned += 1
            if _v2_statement_hits_severe_floor(
                raw_tokens,
                write_redirects,
                piped,
                embedded,
                pending_sources,
                pending_stmts,
                approvals,
            ):
                return True
            pending_sources.extend(embedded)
    return bool(pending_sources or pending_stmts)


def _project_id_for(conv: Conversation) -> str | None:
    return conv.project_id or (conv.labels.get(PROJECT_LABEL_KEY) if conv.labels else None)


def _c5_delegable_in_project(
    child: Conversation, root: Conversation, params: Mapping[str, Any]
) -> bool:
    """Permit C5 delegation only for project-scoped scheduling tools in the same project."""
    tool = params.get("tool_name")
    if not isinstance(tool, str) or not tool:
        return False
    stripped = tool.removeprefix("mcp__omnigent__")
    if stripped not in DELEGABLE_PROJECT_GOVERNANCE_TOOLS:
        return False
    child_project = _project_id_for(child)
    root_project = _project_id_for(root)
    if not child_project or not root_project or root_project != child_project:
        return False
    return True


def _strict_policy_from_prefs(
    preferences: SqlAlchemyUserPreferencesStore, owner: str
) -> tuple[ApprovalCardPolicy, dict[str, Any]]:
    envelope = preferences.get(owner)
    raw = {} if envelope is None else envelope["settings"].get(APPROVAL_TIMEOUT_NAMESPACE, {})
    if not isinstance(raw, Mapping):
        raise ValueError("Invalid approval preferences")
    saved = raw.get("policy", {})
    policy = ApprovalCardPolicy.model_validate(validate_approval_policy_write(saved))
    return policy, saved if isinstance(saved, dict) else {}


_INSTRUCTIONS_CLOSE_RE = re.compile(r"(?i)</\s*instructions\s*>")


def format_guidance_instructions_block(custom_or_none: str | None, *, default: str) -> str:
    """Wrap sanitized editable guidance inside ``<instructions>``, or omit if empty."""
    effective = default if custom_or_none is None else custom_or_none
    if not effective or not effective.strip():
        return ""
    from omnigent.runtime import pending_elicitations

    safe = pending_elicitations.redact_for_c4_text(effective.strip())
    if not safe:
        return ""
    escaped = _INSTRUCTIONS_CLOSE_RE.sub("</ instructions>", safe)
    return f"\n<instructions>\n{escaped}\n</instructions>"


def format_guidance_instructions_inline(custom_or_none: str | None, *, default: str) -> str:
    """Wrap sanitized guidance in single-line ``<instructions>...</instructions>``."""
    effective = default if custom_or_none is None else custom_or_none
    if not effective or not effective.strip():
        return ""
    from omnigent.runtime import pending_elicitations

    safe = pending_elicitations.redact_for_c4_text(effective.strip())
    if not safe:
        return ""
    escaped = _INSTRUCTIONS_CLOSE_RE.sub("</ instructions>", safe)
    single_line = " ".join(line.strip() for line in escaped.splitlines() if line.strip())
    return f"<instructions>{single_line}</instructions>" if single_line else ""


def read_effective_parent_guidance(
    prefs_store: SqlAlchemyUserPreferencesStore | None,
    owner: str | None,
) -> tuple[str | None, str | None]:
    """Read ``(offer_guidance, decline_guidance)``; fail safe to server defaults."""
    if (
        prefs_store is None
        or not owner
        or not hasattr(prefs_store, "get_parent_approval_preference")
    ):
        return None, None
    try:
        doc = prefs_store.get_parent_approval_preference(owner)
    except _READ_ERRORS:
        logger.warning("Could not read parent approval guidance; using defaults")
        return None, None
    offer = doc.get("offer_guidance")
    decline = doc.get("decline_guidance")
    return (
        offer if isinstance(offer, str) or offer is None else None,
        decline if isinstance(decline, str) or decline is None else None,
    )


def preference_snapshot(
    preferences: SqlAlchemyUserPreferencesStore, owner: str, document: Mapping[str, Any]
) -> dict[str, Any]:
    """Preview the account ceiling. Project, session and grant checks happen per offer."""
    has_explicit_levels = isinstance(document.get("levels"), Mapping)
    has_explicit_high_risk = isinstance(document.get("high_risk_categories"), list)
    high_risk = resolved_high_risk_categories(document)
    result: dict[str, Any] = {
        "version": 2,
        "enabled": bool(document["enabled"]),
        "has_explicit_levels": has_explicit_levels,
        "has_explicit_high_risk_categories": has_explicit_high_risk,
        "high_risk_categories": high_risk,
        "available_high_risk_categories": list(PARENT_HIGH_RISK_CATEGORIES),
        "revision": document["revision"],
        "offer_guidance": document.get("offer_guidance"),
        "decline_guidance": document.get("decline_guidance"),
        "default_offer_guidance": DEFAULT_PARENT_OFFER_GUIDANCE,
        "default_decline_guidance": DEFAULT_DECLINE_CONTINUATION_GUIDANCE,
        "guidance_max_chars": PARENT_APPROVAL_GUIDANCE_MAX_CHARS,
    }
    try:
        # Legacy timeout readers accept malformed namespaces as defaults. Only
        # an absent namespace can establish the default for additional offers.
        policy, saved = _strict_policy_from_prefs(preferences, owner)
        levels = resolved_account_levels(policy, document)
        high_risk_set = set(high_risk)
        if not policy.mother_first_for_children:
            eligible: list[str] = []
            constraint = "routing_off"
        elif has_explicit_levels:
            eligible = [
                code
                for code in _ALL_CLASSES
                if levels[code] == "approve"
                and CLASS_TO_HIGH_RISK_CATEGORY.get(code) not in high_risk_set
            ]
            constraint = "none" if len(eligible) == len(_ALL_CLASSES) else "restricted"
        else:
            explicit = saved.get("classes", {}) if policy.mode == "advanced" else {}
            eligible = [
                code
                for code in _LEGACY_CLASSES
                if (
                    policy.classes[code].degree == "auto"
                    or (
                        code not in explicit
                        and policy.classes[code].degree == "advise"
                        and policy.advice_source != "off"
                    )
                )
                and (
                    not has_explicit_high_risk
                    or CLASS_TO_HIGH_RISK_CATEGORY.get(code) not in high_risk_set
                )
            ]
            constraint = "none" if len(eligible) == len(_LEGACY_CLASSES) else "restricted"
    except _READ_ERRORS:
        logger.warning("Cannot verify account approval preferences")
        return {
            **result,
            "levels": dict.fromkeys(_ALL_CLASSES, "hidden"),
            "eligible_classes": [],
            "constraint": "unavailable",
        }
    return {
        **result,
        "levels": levels,
        "eligible_classes": eligible,
        "constraint": constraint,
    }


@dataclass(frozen=True)
class Delegation:
    """Server-side evidence for an additional or v2 delegated offer."""

    owner: str
    revision: str
    session_id: str
    elicitation_id: str
    root_id: str
    scope: str
    approval_class: ApprovalClass = "C1"
    explicit_v2: bool = False


@dataclass(frozen=True)
class OwnerOfferEntry:
    """Tracks every active parent offer for immediate class-scoped revocation."""

    owner: str
    revision: str
    session_id: str
    elicitation_id: str
    root_id: str
    approval_class: ApprovalClass


_offers: WorkspaceScopedCache[str, Delegation] = WorkspaceScopedCache()
_by_revision: WorkspaceScopedCache[tuple[str, str], set[str]] = WorkspaceScopedCache()
_tracked_offers: WorkspaceScopedCache[str, OwnerOfferEntry] = WorkspaceScopedCache()
_by_owner_class: WorkspaceScopedCache[tuple[str, ApprovalClass], set[str]] = WorkspaceScopedCache()


def bind(offer_id: str, delegation: Delegation) -> None:
    _offers[offer_id] = delegation
    _by_revision.setdefault((delegation.owner, delegation.revision), set()).add(offer_id)
    track_owner_offer(
        offer_id,
        delegation.owner,
        delegation.revision,
        delegation.session_id,
        delegation.elicitation_id,
        delegation.root_id,
        delegation.approval_class,
    )


def track_owner_offer(
    offer_id: str,
    owner: str,
    revision: str,
    session_id: str,
    elicitation_id: str,
    root_id: str,
    approval_class: ApprovalClass,
) -> None:
    old = _tracked_offers.pop(offer_id, None)
    if old is not None:
        old_key = (old.owner, old.approval_class)
        old_ids = _by_owner_class.get(old_key)
        if old_ids is not None:
            old_ids.discard(offer_id)
            if not old_ids:
                _by_owner_class.pop(old_key, None)
    entry = OwnerOfferEntry(
        owner=owner,
        revision=revision,
        session_id=session_id,
        elicitation_id=elicitation_id,
        root_id=root_id,
        approval_class=approval_class,
    )
    _tracked_offers[offer_id] = entry
    _by_owner_class.setdefault((owner, approval_class), set()).add(offer_id)


def lookup(offer_id: str) -> Delegation | None:
    return _offers.get(offer_id)


def forget(offer_id: str) -> None:
    delegation = _offers.pop(offer_id, None)
    if delegation is not None:
        key = (delegation.owner, delegation.revision)
        ids = _by_revision.get(key)
        if ids is not None:
            ids.discard(offer_id)
            if not ids:
                _by_revision.pop(key, None)
    tracked = _tracked_offers.pop(offer_id, None)
    if tracked is not None:
        ckey = (tracked.owner, tracked.approval_class)
        cids = _by_owner_class.get(ckey)
        if cids is not None:
            cids.discard(offer_id)
            if not cids:
                _by_owner_class.pop(ckey, None)


async def withdraw_parent_offers(
    conversation_store: ConversationStore,
    owner: str,
    previous_revision: str,
    *,
    classes: set[ApprovalClass] | None = None,
    hidden_classes: set[ApprovalClass] | None = None,
) -> None:
    """Release pending offers narrowed by a legacy toggle or v2 per-class update."""
    from omnigent.server.child_approvals import _hide_offer_to_blind, _return_to_user

    if classes is None:
        for offer_id in tuple(_by_revision.get((owner, previous_revision), set())):
            offer = lookup(offer_id)
            if offer is not None:
                await _return_to_user(
                    offer.session_id, offer.elicitation_id, offer_id, conversation_store
                )
        return

    hidden_set = hidden_classes or set()
    for code in classes:
        for offer_id in tuple(_by_owner_class.get((owner, code), set())):
            tracked = _tracked_offers.get(offer_id)
            if tracked is None:
                continue
            if code in hidden_set:
                await _hide_offer_to_blind(
                    tracked.session_id, tracked.elicitation_id, offer_id, conversation_store
                )
            else:
                await _return_to_user(
                    tracked.session_id, tracked.elicitation_id, offer_id, conversation_store
                )


def _project_override(
    state: Any, owner: str, project_id: str
) -> tuple[bool, ProjectApprovalPolicyOverride | None]:
    project = state.project_store.get(project_id, user_id=owner)
    if project is None:
        return False, None
    raw = project.config.get("orchestration", {}).get("approval_policy")
    if raw is None:
        return True, None
    return True, ProjectApprovalPolicyOverride.model_validate(raw)


def _project_allows(state: Any, owner: str, project_id: str, code: ApprovalClass) -> bool:
    exists, override = _project_override(state, owner, project_id)
    if not exists:
        return False
    if override is None or override.follow_account:
        return True
    rule = (override.classes or {}).get(code)
    return (
        override.mother_first_for_children is not False
        and override.mode != "simple"
        and (rule is None or rule.degree == "auto")
    )


def resolve_effective_parent_level(
    child: Conversation,
    root: Conversation,
    code: ApprovalClass,
    store: ConversationStore,
    state: Any,
) -> tuple[ParentApprovalLevel | None, str]:
    """Intersect explicit v2 account levels with routing, project, and session restrictions."""
    from omnigent.server import decline_guidance as guidance

    if state is None or state.user_preferences_store is None:
        return None, "unavailable"
    saw_v2 = False
    account_level: ParentApprovalLevel | None = None
    try:
        prefs = state.user_preferences_store
        if not hasattr(prefs, "get_parent_approval_preference"):
            return None, "unavailable"
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.routes._sessions.common import get_server_auth_provider

        auth_provider = get_server_auth_provider()
        if auth_provider is None:
            owner: str | None = RESERVED_USER_LOCAL
        else:
            from omnigent.server.routes.sessions.routes_peer import effective_owner_id

            owner = effective_owner_id(child, store, getattr(state, "permission_store", None))
        if not owner:
            return None, "unavailable"
        document = prefs.get_parent_approval_preference(owner)
        if not isinstance(document.get("levels"), Mapping):
            if isinstance(document.get("high_risk_categories"), list):
                high_risk_cat = CLASS_TO_HIGH_RISK_CATEGORY.get(code)
                if high_risk_cat is not None and high_risk_cat in set(
                    resolved_high_risk_categories(document)
                ):
                    live_owner, decision = guidance._live_policy(child, code, store, state)
                    if (
                        live_owner == owner
                        and decision is not None
                        and decision.degree == "auto"
                        and guidance._active(child)
                        and guidance._active(root)
                    ):
                        policy, _ = _strict_policy_from_prefs(prefs, owner)
                        if policy.mother_first_for_children:
                            return "advice", "high_risk_override"
            return None, "legacy_v1"
        saw_v2 = True
        account_level = document["levels"][code]
        live_owner, decision = guidance._live_policy(child, code, store, state)
        if not live_owner or live_owner != owner or decision is None:
            return ("hidden" if account_level == "hidden" else None), "v2_unavailable"
        policy, _ = _strict_policy_from_prefs(prefs, owner)
        if not policy.mother_first_for_children:
            return ("hidden" if account_level == "hidden" else None), "routing_off"
        level: ParentApprovalLevel = account_level
        reason = "account_level"
        if not guidance._active(child) or not guidance._active(root):
            return ("hidden" if account_level == "hidden" else None), "inactive"
        for conv in (child, root):
            mode = conv.labels.get(APPROVAL_CARD_MODE_LABEL_KEY, "inherit")
            if mode == "blind_all":
                level = "hidden"
                reason = "session_restricted"
            elif mode == "advise_only":
                clamped = _min_level(level, "advice")
                if clamped != level:
                    reason = "session_restricted"
                level = clamped
        projects = (_project_id_for(child), _project_id_for(root))
        for pid in set(projects):
            if not pid:
                continue
            exists, override = _project_override(state, owner, pid)
            if not exists:
                return ("hidden" if level == "hidden" else None), "project_restricted"
            if override is None or override.follow_account:
                continue
            if override.mother_first_for_children is False:
                return ("hidden" if level == "hidden" else None), "project_restricted"
            if override.mode == "simple":
                if code == "C4" and not override.c4_redacted_advice:
                    level = "hidden"
                    reason = "project_restricted"
                elif code in {"C2", "C3", "C4", "C5"}:
                    clamped = _min_level(level, "advice")
                    if clamped != level:
                        reason = "project_restricted"
                    level = clamped
                continue
            rule = (override.classes or {}).get(code)
            if rule is not None:
                if rule.degree == "blind":
                    level = "hidden"
                    reason = "project_restricted"
                elif rule.degree == "advise":
                    clamped = _min_level(level, "advice")
                    if clamped != level:
                        reason = "project_restricted"
                    level = clamped
        active_high_risk = set(resolved_high_risk_categories(document))
        high_risk_cat = CLASS_TO_HIGH_RISK_CATEGORY.get(code)
        if level == "approve" and high_risk_cat is not None and high_risk_cat in active_high_risk:
            level = "advice"
            reason = "high_risk_override"
        return level, reason
    except _READ_ERRORS:
        logger.warning("Effective parent approval level could not be verified")
        if saw_v2 and account_level == "hidden":
            return "hidden", "v2_unavailable"
        return None, "v2_unavailable" if saw_v2 else "unavailable"


def _has_live_waiter(child_id: str, elicitation_id: str, fingerprint: str) -> bool:
    from omnigent.server._elicitation_registry import (
        _harness_elicitation_owners,
        _harness_elicitation_registry,
        _harness_parked_elicitations,
    )

    future = _harness_elicitation_registry.get(elicitation_id)
    parked = _harness_parked_elicitations.get(elicitation_id)
    return (
        _harness_elicitation_owners.get(elicitation_id) == child_id
        and future is not None
        and not future.done()
        and parked is not None
        and parked.session_id == child_id
        and parked.request_fingerprint == fingerprint
        and not parked.resolved_elsewhere.is_set()
    )


def _has_live_detached_card(
    store: ConversationStore, child_id: str, elicitation_id: str, fingerprint: str
) -> bool:
    from omnigent.server.routes._sessions.orchestration import (
        _harness_elicitation_request_fingerprint,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    card = store.get_detached_card(elicitation_id)
    if card is None or card.session_id != child_id or card.state != "pending":
        return False
    return (
        _harness_elicitation_request_fingerprint(
            ElicitationRequestParams.model_validate(card.params)
        )
        == fingerprint
    )


def _has_live_policy_waiter(child_id: str, elicitation_id: str) -> bool:
    from omnigent.server.routes._sessions.orchestration import _pending_policy_ask_writes

    pending = _pending_policy_ask_writes.get(elicitation_id)
    return (
        pending is not None
        and pending.mcp_approval is not None
        and pending.mcp_call_identity is not None
        and pending.mcp_call_identity[0] == child_id
    )


_RUNNER_RELAYED_SOURCES = frozenset(
    {
        ("acp_permission", "acp_permission"),
        ("tool_call", "claude_sdk_permission"),
        ("tool_call", "codex_sdk_permission"),
        ("tool_call", "qwen_sdk_permission"),
        ("tool_call", "goose_sdk_permission"),
        ("tool_call", "copilot_sdk_permission"),
        ("tool_call", "cursor_sdk_permission"),
    }
)


def _is_live_runner_relayed_source(
    child: Conversation, params: Mapping[str, Any], store: ConversationStore
) -> bool:
    from omnigent.server import child_approvals as approvals

    source = (params.get("phase"), params.get("policy_name"))
    return (
        source in _RUNNER_RELAYED_SOURCES
        and bool(child.runner_id)
        and approvals._holder_is_live(child, store)
    )


def eligible(
    child: Conversation,
    root: Conversation,
    elicitation_id: str,
    params: Mapping[str, Any],
    store: ConversationStore,
    *,
    settled_scope: str | None = None,
) -> Delegation | None:
    """Verify legacy opt-in or explicit v2 per-class parent approval delegation."""
    from omnigent.runtime.c2_recoverability import is_file_removal_approval
    from omnigent.server import child_approvals as approvals
    from omnigent.server import decline_guidance as guidance
    from omnigent.server.routes._sessions.orchestration import (
        _get_relay_auto_rotation_app_state,
        _harness_elicitation_request_fingerprint,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    cls = params.get("approval_class")
    if (
        not isinstance(cls, Mapping)
        or cls.get("code") not in _ALL_CLASSES
        or params.get("approval_blind") is True
        or params.get("grant_root")
        or child.id == root.id
        or child.root_conversation_id != root.id
        or not child.parent_conversation_id
    ):
        return None
    code_raw = cls.get("code")
    try:
        state = _get_relay_auto_rotation_app_state(store)
        if state is None or state.user_preferences_store is None:
            return None
        code = classify_approval_class(params)
        if code is None or code != code_raw:
            return None
        owner, decision = guidance._live_policy(child, code, store, state)
        if (
            not owner
            or decision is None
            or not guidance._active(child)
            or not guidance._active(root)
        ):
            return None
        prefs = state.user_preferences_store
        document = prefs.get_parent_approval_preference(owner)
        explicit_v2 = isinstance(document.get("levels"), Mapping)
        fingerprint = _harness_elicitation_request_fingerprint(
            ElicitationRequestParams.model_validate(params)
        )
        if explicit_v2:
            eff_level, _reason = resolve_effective_parent_level(child, root, code, store, state)
            if eff_level != "approve":
                return None
            if settled_scope is None and not (
                _has_live_waiter(child.id, elicitation_id, fingerprint)
                or _has_live_detached_card(store, child.id, elicitation_id, fingerprint)
                or _has_live_policy_waiter(child.id, elicitation_id)
                or _is_live_runner_relayed_source(child, params, store)
            ):
                return None
            service = StandingApprovalService(store)
            grant = service.preview_resolve(root)
            if (
                service.root(child).id != root.id
                or approvals.APPROVAL_KIND not in grant["kinds"]
                or grant["exceptions"]
                or not approvals._active_root(root)
                or not approvals._holder_is_live(root, store)
            ):
                return None
            if code == "C5":
                if not _c5_delegable_in_project(child, root, params):
                    return None
            elif approvals.classify_card(params) != "answer":
                return None
            if code == "C4" and _has_raw_secret_or_unstructured_c4(params):
                return None
            if params.get("phase") == "acp_permission":
                allow_once = params.get("acp_allow_once")
                if not isinstance(allow_once, str) or not allow_once.strip():
                    return None
                if params.get("requestedSchema"):
                    schema = params.get("requestedSchema")
                    props = schema.get("properties") if isinstance(schema, Mapping) else None
                    answer_schema = props.get("answer") if isinstance(props, Mapping) else None
                    choices = (
                        answer_schema.get("enum") if isinstance(answer_schema, Mapping) else None
                    )
                    if not isinstance(choices, list) or allow_once not in choices:
                        return None
            if approvals._is_truncated_shell_command(params):
                return None
            workspace = child.worktree or child.workspace
            if not workspace:
                return None
            raw_cwd = params.get("cwd")
            if raw_cwd is not None and not _cwd_within_workspace(raw_cwd, workspace):
                return None
            shell, command = approvals._shell_action(params)
            if shell:
                if (
                    not isinstance(command, str)
                    or not command.strip()
                    or _shell_hits_severe_floor(command)
                ):
                    return None
            elif params.get("phase") == "acp_permission":
                has_tool_input = isinstance(params.get("tool_input"), Mapping) and bool(
                    params.get("tool_input")
                )
                preview = params.get("content_preview")
                has_preview = isinstance(preview, str) and bool(preview.strip())
                if not (has_tool_input or has_preview):
                    return None
            elif params.get("phase") == "agy_permission":
                desc = params.get("action_description")
                preview = params.get("content_preview")
                spec = params.get("permission_spec")
                has_desc = isinstance(desc, str) and bool(desc.strip())
                has_preview = isinstance(preview, str) and bool(preview.strip())
                has_resource = (
                    isinstance(spec, Mapping)
                    and isinstance(spec.get("resource"), Mapping)
                    and bool(spec["resource"])
                )
                if not (has_desc or has_preview or has_resource):
                    return None
            projects = (_project_id_for(child), _project_id_for(root))
            scope = guidance._digest(
                [
                    "v2",
                    guidance._session_binding(child, root, owner),
                    workspace,
                    projects,
                    code,
                    fingerprint,
                    grant,
                    root.runner_id,
                    root.host_id,
                    document["levels"][code],
                    resolved_high_risk_categories(document),
                ]
            )
            if settled_scope is not None and scope != settled_scope:
                return None
            return Delegation(
                owner,
                document["authorization_revision"],
                child.id,
                elicitation_id,
                root.id,
                scope,
                approval_class=code,
                explicit_v2=True,
            )

        # Legacy v1 opt-in path (C1..C3 advisory offers only, never C4/C5 or C2 removals).
        if (
            code not in _LEGACY_CLASSES
            or params.get("approval_policy_degree") != "advise"
            or params.get("approval_mother_first") is not True
            or params.get("approval_blind") is not False
            or params.get("approval_advice_source") not in ("model", "session_explanation")
            or params.get("phase") == "permission_tier"
            or approvals.floor(params) != "clear"
            or approvals.classify_card(params) != "answer"
            or approvals._is_c4_context(params)
        ):
            return None
        if settled_scope is None and not _has_live_waiter(child.id, elicitation_id, fingerprint):
            return None
        if (
            not decision.mother_first_for_children
            or decision.degree != "advise"
            or decision.effective_advice_source != params["approval_advice_source"]
            or any(
                conv.labels.get(APPROVAL_CARD_MODE_LABEL_KEY, "inherit") != "inherit"
                for conv in (child, root)
            )
        ):
            return None
        if (settled_scope is None and not document["enabled"]) or code not in preference_snapshot(
            prefs, owner, document
        )["eligible_classes"]:
            return None
        if isinstance(document.get("high_risk_categories"), list) and (
            CLASS_TO_HIGH_RISK_CATEGORY.get(code) in set(resolved_high_risk_categories(document))
        ):
            return None
        projects = (_project_id_for(child), _project_id_for(root))
        if any(pid and not _project_allows(state, owner, pid, code) for pid in set(projects)):
            return None
        service = StandingApprovalService(store)
        grant = service.preview_resolve(root)
        if (
            service.root(child).id != root.id
            or approvals.APPROVAL_KIND not in grant["kinds"]
            or grant["exceptions"]
            or not approvals._active_root(root)
            or not approvals._holder_is_live(root, store)
        ):
            return None
        workspace = child.worktree or child.workspace
        shell, command = approvals._shell_action(params)
        if (
            not workspace
            or not shell
            or not command
            or params.get("cwd") != workspace
            or approvals.card_action(params)[1]
            or approvals._command_is_user_only(command)
            or approvals.auto_floor_asks(command)
            or (params.get("phase") == "acp_permission" and not params.get("acp_allow_once"))
        ):
            return None
        if code == "C2" and is_file_removal_approval(params):
            # Legacy advise-only delegation must never upgrade C2 file removals.
            return None
        scope = guidance._digest(
            [
                guidance._session_binding(child, root, owner),
                workspace,
                projects,
                code,
                fingerprint,
                grant,
                root.runner_id,
                root.host_id,
                resolved_high_risk_categories(document),
            ]
        )
        if settled_scope is not None and scope != settled_scope:
            return None
        return Delegation(
            owner,
            document["authorization_revision"],
            child.id,
            elicitation_id,
            root.id,
            scope,
            approval_class=code,
            explicit_v2=False,
        )
    except _READ_ERRORS:
        logger.warning("Additional parent approval eligibility could not be verified")
        return None


def current(delegation: Delegation, params: Mapping[str, Any], store: ConversationStore) -> bool:
    try:
        child = store.get_conversation(delegation.session_id)
        root = store.get_conversation(delegation.root_id)
    except _READ_ERRORS:
        return False
    return (
        child is not None
        and root is not None
        and (eligible(child, root, delegation.elicitation_id, params, store) == delegation)
    )
