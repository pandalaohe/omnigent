"""Approval card classification, hard-locked policies, and hierarchy resolution.

Every omnigent permission card is deterministically classified into C1..C5
before any agent-side handling or UI rendering. Non-permission cards
(structured questions, plan reviews) classify as ``None`` and keep their
existing question/plan lifecycle.

Policy precedence is Account default -> Project override (when not following
account) -> Session card mode (tighten-only). Two security invariants are
hard-locked server-side on both write validation and lenient reads:

- ``C4`` (secrets & credentials) and ``C5`` (governance & user-only controls)
  can never be auto-approved (``degree == "auto"``) or auto-approved on
  timeout (``timeout_action == "approve"``).
- ``C4`` defaults to ``blind`` (hidden from all agents) unless the user
  explicitly opts in to redacted advice (``c4_redacted_advice = True``).
"""

from __future__ import annotations

import ast
import logging
import os
import pathlib
import re
import shlex
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)

from omnigent.permission_tiers import (
    _INLINE_PYTHON_NAME,
    _SHELL_ASSIGNMENT,
    _shell_scan,
    _write_tokens,
)
from omnigent.permission_tiers.pi_light import (
    MAX_COMMAND_BYTES,
    PiHostFacts,
    _command_name,
    _command_reason,
    _credential_reason,
    _delete_reason,
    _git_reason,
    _git_subcommand,
    _is_critical,
    _is_key_material,
    _parts,
    _resolve,
    _system_reason,
    _too_long,
)
from omnigent.runtime.policies.builder import MANDATORY_GOVERNANCE_POLICY_NAMES

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.server.auth import AuthProvider
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.permission_store import PermissionStore
    from omnigent.stores.project_store import ProjectStore

_logger = logging.getLogger(__name__)

APPROVAL_EXPIRY_MIN_MINUTES = 30
APPROVAL_EXPIRY_DEFAULT_MINUTES = 60
APPROVAL_EXPIRY_MAX_MINUTES = 1440
APPROVAL_MAX_WAIT_SECONDS = 86400.0
APPROVAL_CARD_MODE_LABEL_KEY = "omnigent.approval_card_mode"

ApprovalClass = Literal["C1", "C2", "C3", "C4", "C5"]
ClassDegree = Literal["auto", "advise", "blind"]
AdviceSource = Literal["off", "session_explanation", "model"]
ClassAdviceSource = Literal["inherit", "off", "session_explanation", "model"]
TimeoutAction = Literal["deny", "keep_waiting", "approve"]
PolicyMode = Literal["simple", "advanced"]
SimpleTimeoutAction = Literal["deny", "keep_waiting"]
SessionCardMode = Literal["inherit", "advise_only", "blind_all"]

APPROVAL_CLASSES: tuple[ApprovalClass, ...] = ("C1", "C2", "C3", "C4", "C5")
HARD_LOCKED_NO_AUTO: frozenset[ApprovalClass] = frozenset({"C4", "C5"})
HARD_LOCKED_NO_TIMEOUT_APPROVE: frozenset[ApprovalClass] = frozenset({"C4", "C5"})

#: Project-scoped scheduling governance tools eligible when C5 is explicitly delegated.
DELEGABLE_PROJECT_GOVERNANCE_TOOLS: frozenset[str] = frozenset(
    {
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
        "sys_scheduled_task_delete",
        "sys_reminder_set",
    }
)

#: Server-owned tools restricted strictly to human decisions (C5 / user-only).
USER_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "AskUserQuestion",
        "ExitPlanMode",
        "EnterPlanMode",
        "request_user_input",
        "sys_host_restart",
        "sys_terminal_access",
        "sys_terminal_request_access",
        "sys_add_policy",
        "sys_standing_approval",
        "sys_standing_pass",
        "sys_update_instructions",
        "sys_instruction_layer_update",
        "sys_update_project_settings",
        "sys_project_settings_update",
        "sys_update_session_choice",
        "sys_session_choice_update",
        "sys_keep_warm_update",
        "sys_quota_floor",
        "sys_model_overrides_clear",
        "sys_calling_defaults_update",
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
        "sys_scheduled_task_delete",
        "sys_reminder_set",
        "sys_mcp_service_upsert",
        "sys_mcp_service_delete",
    }
)

#: Governance and question tools that never delegate to a parent session in any mode.
OWNER_ONLY_GOVERNANCE_TOOLS: frozenset[str] = USER_ONLY_TOOLS - DELEGABLE_PROJECT_GOVERNANCE_TOOLS

_GOVERNANCE_POLICY_NAMES: frozenset[str] = frozenset(
    {
        *MANDATORY_GOVERNANCE_POLICY_NAMES,
        "instruction_update",
        "project_settings_update",
        "session_choice_update",
        "host_restart",
        "terminal_agent_access",
        "standing_approval",
        "ask_on_standing_approval_grant",
        "permission_tier_governance",
    }
)

_NON_PERMISSION_POLICIES: frozenset[str] = frozenset(
    {
        "codex_native_request_user_input",
        "opencode_native_question",
        "agy_native_ask_question",
    }
)

_NON_PERMISSION_PHASES: frozenset[str] = frozenset({"async_question", "plan_review"})
_NON_PERMISSION_TOOLS: frozenset[str] = frozenset(
    {"AskUserQuestion", "ExitPlanMode", "EnterPlanMode", "request_user_input"}
)

CLASS_METADATA: dict[ApprovalClass, dict[str, Any]] = {
    "C1": {
        "code": "C1",
        "key": "routine",
        "hard_locked_no_auto": False,
        "hard_locked_no_timeout_approve": False,
    },
    "C2": {
        "code": "C2",
        "key": "destructive",
        "hard_locked_no_auto": False,
        "hard_locked_no_timeout_approve": False,
    },
    "C3": {
        "code": "C3",
        "key": "external",
        "hard_locked_no_auto": False,
        "hard_locked_no_timeout_approve": False,
    },
    "C4": {
        "code": "C4",
        "key": "secrets",
        "hard_locked_no_auto": True,
        "hard_locked_no_timeout_approve": True,
    },
    "C5": {
        "code": "C5",
        "key": "governance",
        "hard_locked_no_auto": True,
        "hard_locked_no_timeout_approve": True,
    },
}

_SECRET_LITERAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE KEY-----"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\b(?:xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b"),
    re.compile(
        r"\b[A-Z0-9_]*(?:API_KEY|APIKEY|SECRET_KEY|SECRET|ACCESS_TOKEN|AUTH_TOKEN|TOKEN|"
        r"PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL)[A-Z0-9_]*\s*=\s*"
        r"(?:[^\s'\"`]+|['\"][^'\"]{1,200}['\"])",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:https?|postgres(?:ql)?|mysql|mariadb|redis|rediss|amqp|amqps|"
        r"mongodb(?:\+srv)?|ssh|sftp|ftp|ftps|ldap|ldaps|mssql|oracle|"
        r"couchdb|nats|mqtt|neo4j|clickhouse)://[^:@/\s]+:[^@/\s]+@",
        re.IGNORECASE,
    ),
)
_SECRET_ENV_NAME_RE = re.compile(
    r"(?:SECRET|TOKEN|PASSWORD|PASSWD|API_KEY|APIKEY|PRIVATE_KEY|CREDENTIAL)",
    re.IGNORECASE,
)
_SECRET_CLI_TOOLS: frozenset[str] = frozenset({"op", "bao", "vault", "pass"})
_DOTENV_TEMPLATE_NAMES: frozenset[str] = frozenset(
    {".env.example", ".env.template", ".env.sample", ".env.dist"}
)
_SECRET_DIRS: frozenset[str] = frozenset(
    {".secrets", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".password-store", "keychains"}
)
_SECRET_FILENAMES: frozenset[str] = frozenset(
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
_EXTERNAL_URL_TOOLS: frozenset[str] = frozenset(
    {"webfetch", "web_fetch", "websearch", "web_search"}
)
_EXTERNAL_NETWORK_CMDS: frozenset[str] = frozenset(
    {"curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod", "http", "https"}
)
_EXTERNAL_PUBLISH_CMDS: frozenset[str] = frozenset(
    {"gh", "glab", "hub", "twine", "terraform", "kubectl", "helm", "stripe"}
)
_REMOTE_COPY_CMDS: frozenset[str] = frozenset({"ssh", "scp", "sftp"})
_DB_DESTRUCTIVE_RE = re.compile(
    r"\b(?:DROP\s+(?:TABLE|DATABASE|SCHEMA)|TRUNCATE\s+TABLE|alembic\s+downgrade|"
    r"prisma\s+migrate\s+reset)\b",
    re.IGNORECASE,
)
_SHELL_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")
_PYTHON_HEREDOC_RE = re.compile(
    r"^[^\n]*<<[ \t]*(['\"])([A-Za-z_]\w*)\1[ \t]*\n", re.ASCII | re.MULTILINE
)
_PYTHON_INLINE_RE = re.compile(r"[ \t]*python(?:3(?:\.\d+)?)?[ \t]+-c[ \t]+'([^']*)'[ \t]*\n*")
_PYTHON_ENCODING_RE = re.compile(r"^[ \t\f]*#.*?coding[:=]", re.MULTILINE)
_PYTHON_DESTRUCTIVE_CALLS = frozenset(
    {"rmtree", "unlink", "rmdir", "exec", "eval", "__import__", "setattr", "delattr"}
)
_PYTHON_SYSTEM_MODULES = frozenset({"os", "shutil", "subprocess"})
_URL_RE = re.compile(r"https?://([^\s/'\":]+)", re.IGNORECASE)
_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"})


def approval_class_metadata(approval_class: ApprovalClass) -> dict[str, Any]:
    """Return a fresh serializable metadata dict for ``approval_class``."""
    return dict(CLASS_METADATA[approval_class])


def clamp_approval_minutes(minutes: int) -> int:
    """Clamp user-facing expiry minutes into the allowed 30..1440 window."""
    return min(max(minutes, APPROVAL_EXPIRY_MIN_MINUTES), APPROVAL_EXPIRY_MAX_MINUTES)


def format_expiry_window(timeout_s: float) -> str:
    """Format a human-readable window string (e.g. ``1h``, ``45m``) from seconds."""
    minutes = max(1, round(timeout_s / 60.0))
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def _simple_classes(
    *,
    c4_redacted_advice: bool,
    simple_timeout_action: SimpleTimeoutAction,
) -> dict[ApprovalClass, ClassRule]:
    """Derive deterministic per-class rules for Simple mode (I5 + J1)."""
    return {
        "C1": ClassRule(
            degree="auto", advice_source="inherit", timeout_action=simple_timeout_action
        ),
        "C2": ClassRule(
            degree="advise", advice_source="inherit", timeout_action=simple_timeout_action
        ),
        "C3": ClassRule(
            degree="advise", advice_source="inherit", timeout_action=simple_timeout_action
        ),
        "C4": ClassRule(
            degree="advise" if c4_redacted_advice else "blind",
            advice_source="inherit",
            timeout_action=simple_timeout_action,
        ),
        "C5": ClassRule(
            degree="advise", advice_source="inherit", timeout_action=simple_timeout_action
        ),
    }


class ClassRule(BaseModel):
    """Per-class approval handling, advice source, and timeout disposition."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    degree: ClassDegree = "advise"
    advice_source: ClassAdviceSource = Field(
        default="inherit",
        validation_alias=AliasChoices("advice_source", "adviceSource"),
    )
    timeout_action: TimeoutAction = Field(
        default="deny",
        validation_alias=AliasChoices("timeout_action", "timeoutAction"),
    )


def _clamp_class_rule(approval_class: ApprovalClass, rule: ClassRule) -> ClassRule:
    """Enforce C4/C5 structural locks without raising during lenient reads."""
    degree = rule.degree
    timeout_action = rule.timeout_action
    if approval_class in HARD_LOCKED_NO_AUTO and degree == "auto":
        degree = "advise"
    if approval_class in HARD_LOCKED_NO_TIMEOUT_APPROVE and timeout_action == "approve":
        timeout_action = "deny"
    return ClassRule(
        degree=degree,
        advice_source=rule.advice_source,
        timeout_action=timeout_action,
    )


def _validate_class_rule_strict(approval_class: ApprovalClass, rule: ClassRule) -> ClassRule:
    """Reject attempts to enable auto or timeout-approve on hard-locked classes."""
    if approval_class in HARD_LOCKED_NO_AUTO and rule.degree == "auto":
        raise ValueError(f"{approval_class} cannot be set to auto-handle")
    if approval_class in HARD_LOCKED_NO_TIMEOUT_APPROVE and rule.timeout_action == "approve":
        raise ValueError(f"{approval_class} cannot be set to approve on timeout")
    return rule


def _default_classes_map() -> dict[ApprovalClass, ClassRule]:
    return _simple_classes(c4_redacted_advice=False, simple_timeout_action="deny")


class ApprovalCardPolicy(BaseModel):
    """Resolved account/effective approval policy across C1..C5."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    mode: PolicyMode = "simple"
    timeout_minutes: int = Field(
        default=APPROVAL_EXPIRY_DEFAULT_MINUTES,
        validation_alias=AliasChoices("timeout_minutes", "timeoutMinutes"),
    )
    stop_turn: bool = Field(
        default=True,
        validation_alias=AliasChoices("stop_turn", "stopTurn"),
    )
    async_approvals: bool = Field(
        default=True,
        validation_alias=AliasChoices("async_approvals", "asyncApprovals"),
    )
    mother_first_for_children: bool = Field(
        default=True,
        validation_alias=AliasChoices("mother_first_for_children", "motherFirstForChildren"),
    )
    advice_source: AdviceSource = Field(
        default="session_explanation",
        validation_alias=AliasChoices("advice_source", "adviceSource"),
    )
    c4_redacted_advice: bool = Field(
        default=False,
        validation_alias=AliasChoices("c4_redacted_advice", "c4RedactedAdvice"),
    )
    simple_timeout_action: SimpleTimeoutAction = Field(
        default="deny",
        validation_alias=AliasChoices("simple_timeout_action", "simpleTimeoutAction"),
    )
    classes: dict[ApprovalClass, ClassRule] = Field(default_factory=_default_classes_map)

    @model_validator(mode="after")
    def _normalize_bounds_and_locks(self) -> ApprovalCardPolicy:
        self.timeout_minutes = clamp_approval_minutes(self.timeout_minutes)
        if self.mode == "simple":
            self.classes = _simple_classes(
                c4_redacted_advice=self.c4_redacted_advice,
                simple_timeout_action=self.simple_timeout_action,
            )
            return self
        normalized: dict[ApprovalClass, ClassRule] = {}
        defaults = _default_classes_map()
        for cls in APPROVAL_CLASSES:
            rule = self.classes.get(cls, defaults[cls])
            normalized[cls] = _clamp_class_rule(cls, rule)
        self.classes = normalized
        return self

    def effective_class_rule(self, approval_class: ApprovalClass) -> ClassRule:
        """Return the effective rule for ``approval_class``, with hard locks intact."""
        if self.mode == "simple":
            return _simple_classes(
                c4_redacted_advice=self.c4_redacted_advice,
                simple_timeout_action=self.simple_timeout_action,
            )[approval_class]
        return _clamp_class_rule(
            approval_class,
            self.classes.get(approval_class, _default_classes_map()[approval_class]),
        )


class ProjectApprovalPolicyOverride(BaseModel):
    """Optional project-level overrides; unset or follow_account inherits account."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    follow_account: StrictBool = Field(
        default=True,
        validation_alias=AliasChoices("follow_account", "followAccount"),
    )
    mode: PolicyMode | None = None
    timeout_minutes: (
        Annotated[StrictInt, Field(ge=APPROVAL_EXPIRY_MIN_MINUTES, le=APPROVAL_EXPIRY_MAX_MINUTES)]
        | None
    ) = Field(
        default=None,
        validation_alias=AliasChoices("timeout_minutes", "timeoutMinutes"),
    )
    stop_turn: StrictBool | None = Field(
        default=None,
        validation_alias=AliasChoices("stop_turn", "stopTurn"),
    )
    async_approvals: StrictBool | None = Field(
        default=None,
        validation_alias=AliasChoices("async_approvals", "asyncApprovals"),
    )
    mother_first_for_children: StrictBool | None = Field(
        default=None,
        validation_alias=AliasChoices("mother_first_for_children", "motherFirstForChildren"),
    )
    advice_source: AdviceSource | None = Field(
        default=None,
        validation_alias=AliasChoices("advice_source", "adviceSource"),
    )
    c4_redacted_advice: StrictBool | None = Field(
        default=None,
        validation_alias=AliasChoices("c4_redacted_advice", "c4RedactedAdvice"),
    )
    simple_timeout_action: SimpleTimeoutAction | None = Field(
        default=None,
        validation_alias=AliasChoices("simple_timeout_action", "simpleTimeoutAction"),
    )
    classes: dict[ApprovalClass, ClassRule] | None = None

    @model_validator(mode="after")
    def _enforce_strict_locks(self) -> ProjectApprovalPolicyOverride:
        if self.classes is not None:
            for cls, rule in self.classes.items():
                _validate_class_rule_strict(cls, rule)
        return self


@dataclass(frozen=True)
class ResolvedClassDecision:
    """Resolved runtime handling for one permission card."""

    approval_class: ApprovalClass
    degree: ClassDegree
    effective_advice_source: AdviceSource
    mother_first_for_children: bool
    c4_redacted: bool
    timeout_s: float
    timeout_action: TimeoutAction
    async_approvals: bool
    stop_turn: bool
    session_mode: SessionCardMode


def parse_session_card_mode(labels: Mapping[str, str] | None) -> SessionCardMode:
    """Read a valid session quick-tighten mode from conversation labels."""
    if not isinstance(labels, Mapping):
        return "inherit"
    raw = labels.get(APPROVAL_CARD_MODE_LABEL_KEY)
    if raw in {"advise_only", "blind_all"}:
        return raw
    return "inherit"


def _coerce_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _parse_policy_lenient(raw_namespace: Mapping[str, Any] | None) -> ApprovalCardPolicy:
    """Parse ``approval_timeout`` preference dict into a hardened ApprovalCardPolicy."""
    if not isinstance(raw_namespace, Mapping):
        return ApprovalCardPolicy()
    raw_minutes = raw_namespace.get("timeoutMinutes")
    minutes = (
        clamp_approval_minutes(raw_minutes)
        if isinstance(raw_minutes, int) and not isinstance(raw_minutes, bool)
        else APPROVAL_EXPIRY_DEFAULT_MINUTES
    )
    stop_turn = _coerce_bool(raw_namespace.get("stopTurn"), True)
    async_approvals = _coerce_bool(raw_namespace.get("asyncApprovals"), True)
    raw_policy = raw_namespace.get("policy")
    if not isinstance(raw_policy, Mapping):
        return ApprovalCardPolicy(
            timeout_minutes=minutes,
            stop_turn=stop_turn,
            async_approvals=async_approvals,
        )
    merged = dict(raw_policy)
    merged.setdefault("timeout_minutes", minutes)
    merged.setdefault("stop_turn", stop_turn)
    merged.setdefault("async_approvals", async_approvals)
    try:
        return ApprovalCardPolicy.model_validate(merged)
    except ValidationError:
        _logger.warning("Ignoring invalid approval policy preferences; falling back to defaults")
        return ApprovalCardPolicy(
            timeout_minutes=minutes,
            stop_turn=stop_turn,
            async_approvals=async_approvals,
        )


def validate_approval_policy_write(raw_policy: object) -> dict[str, Any]:
    """Strictly validate an incoming ``approval_timeout.policy`` write payload."""
    if not isinstance(raw_policy, Mapping):
        raise ValueError("approval policy must be an object")
    raw_classes = raw_policy.get("classes")
    if raw_classes is not None:
        if not isinstance(raw_classes, Mapping):
            raise ValueError("approval policy classes must be an object")
        unknown_classes = set(raw_classes) - set(APPROVAL_CLASSES)
        if unknown_classes:
            raise ValueError(f"unsupported approval class: {sorted(unknown_classes)[0]}")
        for cls_name, rule_val in raw_classes.items():
            if not isinstance(rule_val, Mapping):
                raise ValueError(f"class rule for {cls_name} must be an object")
            try:
                rule = ClassRule.model_validate(rule_val)
            except ValidationError as exc:
                raise ValueError(f"invalid class rule for {cls_name}") from exc
            _validate_class_rule_strict(cls_name, rule)
    raw_minutes = raw_policy.get("timeout_minutes", raw_policy.get("timeoutMinutes"))
    if raw_minutes is not None:
        if (
            isinstance(raw_minutes, bool)
            or not isinstance(raw_minutes, int)
            or raw_minutes < APPROVAL_EXPIRY_MIN_MINUTES
            or raw_minutes > APPROVAL_EXPIRY_MAX_MINUTES
        ):
            raise ValueError(
                f"timeoutMinutes must be between {APPROVAL_EXPIRY_MIN_MINUTES} "
                f"and {APPROVAL_EXPIRY_MAX_MINUTES}"
            )
    try:
        parsed = ApprovalCardPolicy.model_validate(raw_policy)
    except ValidationError as exc:
        raise ValueError("invalid approval policy") from exc
    return parsed.model_dump(mode="json")


def apply_project_override(
    account_policy: ApprovalCardPolicy,
    raw_override: Mapping[str, Any] | None,
) -> ApprovalCardPolicy:
    """Overlay valid project overrides onto the resolved account policy."""
    if not isinstance(raw_override, Mapping) or not raw_override:
        return account_policy
    try:
        override = ProjectApprovalPolicyOverride.model_validate(raw_override)
    except ValidationError:
        _logger.warning(
            "Ignoring invalid project approval_policy override; keeping account policy"
        )
        return account_policy
    if override.follow_account:
        return account_policy
    merged_classes: dict[ApprovalClass, ClassRule] = {
        cls: account_policy.effective_class_rule(cls) for cls in APPROVAL_CLASSES
    }
    if override.classes:
        for cls, rule in override.classes.items():
            merged_classes[cls] = _clamp_class_rule(cls, rule)
    data = account_policy.model_dump()
    for field in (
        "mode",
        "timeout_minutes",
        "stop_turn",
        "async_approvals",
        "mother_first_for_children",
        "advice_source",
        "c4_redacted_advice",
        "simple_timeout_action",
    ):
        value = getattr(override, field)
        if value is not None:
            data[field] = value
    data["classes"] = merged_classes
    return ApprovalCardPolicy.model_validate(data)


def effective_timeout_action_for_card(
    timeout_action: str | None,
    approval_class: str | None,
    params: Mapping[str, Any] | None = None,
    *,
    tool_name: str | None = None,
    tool_input: Mapping[str, Any] | None = None,
) -> str | None:
    """Enforce central timeout-approval locks including C2 file removals."""
    if timeout_action != "approve":
        return timeout_action
    if approval_class in HARD_LOCKED_NO_TIMEOUT_APPROVE:
        return "deny"
    if approval_class == "C2":
        from omnigent.runtime.c2_recoverability import is_file_removal_approval

        merged: dict[str, Any] = dict(params) if isinstance(params, Mapping) else {}
        merged["approval_class"] = {"code": "C2"}
        if tool_name is not None and "tool_name" not in merged:
            merged["tool_name"] = tool_name
        if tool_input is not None and "tool_input" not in merged:
            merged["tool_input"] = tool_input
        if is_file_removal_approval(merged):
            return "deny"
    return timeout_action


def resolve_class_decision(
    policy: ApprovalCardPolicy,
    approval_class: ApprovalClass,
    *,
    session_mode: SessionCardMode = "inherit",
    params: Mapping[str, Any] | None = None,
    tool_name: str | None = None,
    tool_input: Mapping[str, Any] | None = None,
) -> ResolvedClassDecision:
    """Resolve effective handling, advice source, and timeout action for one card."""
    rule = policy.effective_class_rule(approval_class)
    degree = rule.degree
    effective_source: AdviceSource = (
        policy.advice_source if rule.advice_source == "inherit" else rule.advice_source
    )
    timeout_action = rule.timeout_action

    # Hard locks cannot be bypassed.
    if approval_class in HARD_LOCKED_NO_AUTO and degree == "auto":
        degree = "advise"
    clamped_timeout = effective_timeout_action_for_card(
        timeout_action,
        approval_class,
        params,
        tool_name=tool_name,
        tool_input=tool_input,
    )
    if clamped_timeout in {"deny", "keep_waiting", "approve"}:
        timeout_action = cast(TimeoutAction, clamped_timeout)

    # Session mode is tighten-only.
    if session_mode == "advise_only":
        if degree == "auto":
            degree = "advise"
        if timeout_action == "approve":
            timeout_action = "deny"
    elif session_mode == "blind_all":
        degree = "blind"
        effective_source = "off"
        if timeout_action == "approve":
            timeout_action = "deny"

    if degree == "blind":
        effective_source = "off"

    timeout_s = float(clamp_approval_minutes(policy.timeout_minutes)) * 60.0
    if timeout_action == "keep_waiting":
        timeout_s = APPROVAL_MAX_WAIT_SECONDS

    c4_redacted = approval_class == "C4" and degree != "blind"
    return ResolvedClassDecision(
        approval_class=approval_class,
        degree=degree,
        effective_advice_source=effective_source,
        mother_first_for_children=policy.mother_first_for_children and degree != "blind",
        c4_redacted=c4_redacted,
        timeout_s=timeout_s,
        timeout_action=timeout_action,
        async_approvals=policy.async_approvals,
        stop_turn=policy.stop_turn,
        session_mode=session_mode,
    )


def resolve_approval_policy(
    user_preferences_store: SqlAlchemyUserPreferencesStore | None,
    owner_id: str | None,
    *,
    project_store: ProjectStore | None = None,
    project_id: str | None = None,
    raise_on_error: bool = False,
) -> ApprovalCardPolicy:
    """Resolve account default + optional project override synchronously."""
    from omnigent.server.user_preferences_store import read_approval_timeout_raw

    raw_prefs = (
        read_approval_timeout_raw(user_preferences_store, owner_id, raise_on_error=True)
        if raise_on_error
        else read_approval_timeout_raw(user_preferences_store, owner_id)
    )
    account_policy = _parse_policy_lenient(raw_prefs)
    if not project_id:
        return account_policy
    if project_store is None:
        if raise_on_error:
            raise LookupError("Approval project store is unavailable")
        return account_policy
    try:
        project = project_store.get(project_id, user_id=owner_id)
    except Exception:
        if raise_on_error:
            raise
        _logger.warning("Failed to read project %s for approval policy; using account", project_id)
        return account_policy
    if project is None:
        if raise_on_error:
            raise LookupError("Approval project is unavailable")
        return account_policy
    if not isinstance(project.config, Mapping):
        if raise_on_error:
            raise ValueError("Invalid project configuration")
        return account_policy
    orchestration = project.config.get("orchestration", {})
    if not isinstance(orchestration, Mapping):
        if raise_on_error:
            raise ValueError("Invalid project orchestration settings")
        return account_policy
    return apply_project_override(account_policy, orchestration.get("approval_policy"))


def resolve_session_approval_policy(
    session_id: str,
    *,
    conversation_store: ConversationStore | None,
    permission_store: PermissionStore | None,
    auth_provider: AuthProvider | None,
    user_preferences_store: SqlAlchemyUserPreferencesStore | None,
    project_store: ProjectStore | None = None,
    conversation: Conversation | None = None,
    raise_on_error: bool = False,
) -> tuple[ApprovalCardPolicy, SessionCardMode, str | None]:
    """Resolve ``(policy, session_mode, owner_id)`` for ``session_id``."""
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_collab import collab_owner_for
    from omnigent.stores.conversation_store import PROJECT_LABEL_KEY

    conv = conversation
    if conv is None and conversation_store is not None:
        conv = conversation_store.get_conversation(session_id)
    if auth_provider is None:
        owner_id: str | None = RESERVED_USER_LOCAL
    elif conv is not None and conversation_store is not None:
        if raise_on_error:
            from omnigent.server.routes.sessions.routes_peer import effective_owner_id

            owner_id = effective_owner_id(conv, conversation_store, permission_store)
        else:
            owner_id = collab_owner_for(conv, conversation_store, permission_store)
    else:
        owner_id = None
    project_id = getattr(conv, "project_id", None) if conv is not None else None
    if not project_id and conv is not None and conv.labels:
        project_id = conv.labels.get(PROJECT_LABEL_KEY)
    if (
        not project_id
        and conv is not None
        and conversation_store is not None
        and conv.root_conversation_id
        and conv.root_conversation_id != conv.id
    ):
        root_conv = conversation_store.get_conversation(conv.root_conversation_id)
        if root_conv is not None:
            project_id = getattr(root_conv, "project_id", None) or (
                root_conv.labels.get(PROJECT_LABEL_KEY) if root_conv.labels else None
            )
    policy = resolve_approval_policy(
        user_preferences_store,
        owner_id,
        project_store=project_store,
        project_id=project_id,
        **({"raise_on_error": True} if raise_on_error else {}),
    )
    session_mode = parse_session_card_mode(conv.labels if conv is not None else None)
    return policy, session_mode, owner_id


# ── Deterministic 5-Class Classifier ─────────────────────────────────────────


def _host_facts(cwd: str | None = None) -> PiHostFacts:
    platform = "windows" if sys.platform == "win32" else sys.platform
    return PiHostFacts(
        platform=platform,
        home=os.path.expanduser("~"),
        cwd=cwd or "/workspace",
    )


def _split_shell_segments(command: str) -> list[list[str]]:
    segments: list[list[str]] = []
    for raw_seg in _SHELL_SPLIT_RE.split(command):
        chunk = raw_seg.strip()
        if not chunk:
            continue
        try:
            words = shlex.split(chunk, posix=sys.platform != "win32")
        except ValueError:
            words = chunk.split()
        if words:
            segments.append(words)
    return segments


def _collect_strings(value: Any, *, depth: int = 0) -> list[str]:
    if depth > 3 or value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, Mapping):
        out: list[str] = []
        for item in value.values():
            out.extend(_collect_strings(item, depth=depth + 1))
        return out
    if isinstance(value, list | tuple):
        out = []
        for item in value:
            out.extend(_collect_strings(item, depth=depth + 1))
        return out
    return []


def _extract_paths(
    *,
    path: str | None,
    params: Mapping[str, Any],
    tool_input: Mapping[str, Any] | None,
    command_texts: Sequence[str],
) -> list[str]:
    paths: list[str] = []
    if isinstance(path, str) and path.strip():
        paths.append(path.strip())
    if isinstance(tool_input, Mapping):
        for key in (
            "file_path",
            "path",
            "target_file",
            "TargetFile",
            "AbsolutePath",
            "notebook_path",
        ):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        for key in ("paths", "changes"):
            raw_list = tool_input.get(key)
            if isinstance(raw_list, list):
                for entry in raw_list:
                    if isinstance(entry, str) and entry.strip():
                        paths.append(entry.strip())
                    elif isinstance(entry, Mapping):
                        nested = (
                            entry.get("path")
                            or entry.get("file_path")
                            or entry.get("TargetFile")
                            or entry.get("AbsolutePath")
                        )
                        if isinstance(nested, str) and nested.strip():
                            paths.append(nested.strip())
    file_edit = params.get("file_edit")
    if isinstance(file_edit, Mapping):
        edit_path = file_edit.get("path") or file_edit.get("file_path")
        if isinstance(edit_path, str) and edit_path.strip():
            paths.append(edit_path.strip())
    for text in command_texts:
        for words in _split_shell_segments(text):
            for token in words[1:]:
                if token.startswith("-"):
                    if "=" in token:
                        _, rhs = token.split("=", 1)
                        if rhs:
                            paths.append(rhs)
                    continue
                if (
                    any(sep in token for sep in ("/", "\\", "~", ".env", ".secret", ".se."))
                    or token in _SECRET_FILENAMES
                    or token.endswith((".pem", ".key", ".p12", ".pfx"))
                ):
                    paths.append(token)
    return paths


def _python_heredoc_span(
    command: str, facts: PiHostFacts
) -> tuple[int, int, list[str | None]] | None:
    """Bind a final quoted heredoc to a Python stdin invocation."""
    header = _PYTHON_HEREDOC_RE.search(command)
    if header is None:
        return None

    prefix = command[: header.end()]
    end, outer, substitutions, closed = _shell_scan(command, keep_comments=True)
    if end != len(command) or not closed or substitutions or outer != prefix:
        return None

    words, raw_words = _write_tokens(prefix.rstrip(), windows=False)
    for word in words:
        if _SHELL_ASSIGNMENT.fullmatch(word):
            value = word.partition("=")[2]
            if value.startswith("/") and _is_critical(_resolve(value, facts), facts):
                return None
    line_start = next(
        (index + 1 for index in range(len(raw_words) - 1, -1, -1) if raw_words[index] == "\n"),
        0,
    )
    prelude = raw_words[:line_start]
    if any(word in {".", "source", "eval", "cd", "pushd", "popd"} for word in words[:line_start]):
        return None
    words, raw_words = words[line_start:], raw_words[line_start:]
    delimiter = header[1] + header[2] + header[1]
    if raw_words[-2:] != ["<<", delimiter]:
        return None
    executable = next(
        (i for i, word in enumerate(raw_words) if not _SHELL_ASSIGNMENT.fullmatch(word)),
        len(raw_words),
    )
    if words[executable + 1 : executable + 2] != ["-"]:
        return None
    if any(raw in {";", "&&", "||", "|", "<", ">", ">>", "(", ")"} for raw in raw_words[:-2]):
        return None

    def literal_argument(word: str, raw: str) -> str | None:
        if re.fullmatch(r"[/\w.-]+", word, re.ASCII) and raw in (word, f"'{word}'", f'"{word}"'):
            return word
        if not (variable := re.fullmatch(r'"\$([A-Za-z_]\w*)"', raw, re.ASCII)):
            return None
        name = variable[1]
        # Resolve only one standalone literal assignment in the shell prelude.
        bindings = re.findall(rf"(?m)^[ \t]*{name}=([^\n]*)", command[: header.start()])
        if (
            len(bindings) != 1
            or not re.fullmatch(r"[/\w.-]+", bindings[0], re.ASCII)
            or sum(word.startswith((f"{name}=", f"{name}+=")) for word in prelude + raw_words) != 1
            or any(word in {"read", "unset", "trap"} for word in prelude)
        ):
            return None
        return bindings[0]

    interpreter = literal_argument(words[executable], raw_words[executable])
    if interpreter is None or not _INLINE_PYTHON_NAME.fullmatch(interpreter.rsplit("/", 1)[-1]):
        return None

    if _command_reason(prefix, facts, windows_shell=False, depth=0) is not None:
        return None
    closing = re.compile(rf"^{header[2]}$", re.MULTILINE).search(command, header.end())
    if closing is None or command[closing.end() :].strip("\n"):
        return None
    arguments = slice(executable + 1, -2)
    argv = [
        literal_argument(word, raw)
        for word, raw in zip(words[arguments], raw_words[arguments], strict=True)
    ]
    return header.end(), closing.start(), argv


def _python_path_operators(
    tree: ast.Module, nodes: Sequence[ast.AST], facts: PiHostFacts, argv: Sequence[str | None]
) -> list[ast.BinOp]:
    """Find slash operators with statically known pathlib operands and targets."""
    bindings: Counter[str] = Counter()
    for node in nodes:
        match node:
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()) | ast.arg(arg=name):
                bindings[name] += 1
            case ast.alias(name=name, asname=alias):
                bindings[alias or name.partition(".")[0]] += 1
            case (
                ast.FunctionDef(name=name)
                | ast.AsyncFunctionDef(name=name)
                | ast.ClassDef(name=name)
            ):
                bindings[name] += 1
            case ast.ExceptHandler(name=str() as name) | ast.MatchAs(name=str() as name):
                bindings[name] += 1
            case ast.MatchStar(name=str() as name) | ast.MatchMapping(rest=str() as name):
                bindings[name] += 1

    paths: dict[str, pathlib.PurePosixPath] = {}
    constructors: set[str] = set()
    pathlib_modules: set[str] = set()
    sys_modules: set[str] = set()

    def constructor(node: ast.expr) -> bool:
        match node:
            case ast.Name(id=name):
                return name in constructors
            case ast.Attribute(value=ast.Name(id=name), attr="Path"):
                return name in pathlib_modules
        return False

    def path_argument(node: ast.expr) -> str | None:
        match node:
            case ast.Constant(value=str() as value):
                return value
            case ast.Subscript(
                value=ast.Attribute(value=ast.Name(id=name), attr="argv"),
                slice=ast.Constant(value=int() as index),
            ) if name in sys_modules and 0 < index < len(argv):
                return argv[index]
        return None

    sensitive_path = False

    def checked(path: pathlib.PurePosixPath) -> pathlib.PurePosixPath | None:
        nonlocal sensitive_path
        target = _resolve(str(path), facts)
        if _is_critical(target, facts) or _is_secret_path(target):
            sensitive_path = True
            return None
        return path

    def path_value(node: ast.expr) -> pathlib.PurePosixPath | None:
        match node:
            case ast.Name(id=name):
                return paths.get(name)
            case ast.Call(func=ast.Attribute(value=base, attr="cwd"), args=[], keywords=[]):
                return checked(pathlib.PurePosixPath(facts.cwd)) if constructor(base) else None
            case ast.Call(func=func, args=args, keywords=[]) if constructor(func):
                parts: list[str] = []
                for arg in args:
                    value = path_argument(arg)
                    if value is None or value.startswith(("//", "\\")) or ".." in _parts(value):
                        return None
                    parts.append(value)
                return checked(pathlib.PurePosixPath(*parts))
            case ast.BinOp(left=left, op=ast.Div(), right=ast.Constant(value=str() as name)):
                if not name.startswith(("/", "\\")) and ".." not in _parts(name):
                    if (parent := path_value(left)) is not None:
                        return checked(parent / name)
        return None

    operators: list[ast.BinOp] = []
    for statement in tree.body:
        for node in ast.walk(statement):
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Div)
                and path_value(node) is not None
            ):
                operators.append(node)
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                name = alias.asname or alias.name
                if bindings[name] == 1:
                    if alias.name == "pathlib":
                        pathlib_modules.add(name)
                    elif alias.name == "sys":
                        sys_modules.add(name)
        elif isinstance(statement, ast.ImportFrom):
            if statement.module == "pathlib" and statement.level == 0:
                for alias in statement.names:
                    name = alias.asname or alias.name
                    if alias.name == "Path" and bindings[name] == 1:
                        constructors.add(name)
        elif (
            isinstance(statement, ast.Assign)
            and (value := path_value(statement.value)) is not None
        ):
            for target in statement.targets:
                if isinstance(target, ast.Name) and bindings[target.id] == 1:
                    paths[target.id] = value
    return [] if sensitive_path else operators


def _mask_python_path_operators(command: str, facts: PiHostFacts) -> str:
    """Remove only unambiguous Python operator characters from the C2 root check."""
    try:
        if inline := _PYTHON_INLINE_RE.fullmatch(command):
            start, end = inline.span(1)
            argv: list[str | None] = []
        elif span := _python_heredoc_span(command, facts):
            start, end, argv = span
        else:
            return command

        source = command[start:end]
        if "\r" in source or _PYTHON_ENCODING_RE.search(source):
            return command
        tree = ast.parse(source)
        nodes = list(ast.walk(tree))
        operators = _python_path_operators(tree, nodes, facts, argv)
        source_bytes = bytearray(source, "utf-8")
    except (ValueError, SyntaxError, RecursionError):
        return command

    # AST columns are byte offsets. Keep literals and all other input intact.
    line_offsets = [0, *(newline.end() for newline in re.finditer(b"\n", source_bytes))]
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _is_critical(_resolve(node.value, facts), facts) or _is_secret_path(node.value):
                return command
        if isinstance(node, ast.alias) and node.name.split(".")[0] in _PYTHON_SYSTEM_MODULES:
            return command
        if isinstance(node, ast.alias) and node.name == "*":
            return command
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.partition(".")[0] in _PYTHON_SYSTEM_MODULES
        ):
            return command
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            return command
        if isinstance(node, ast.Call):
            function = node.func
            if (isinstance(function, ast.Name) and function.id in _PYTHON_DESTRUCTIVE_CALLS) or (
                isinstance(function, ast.Attribute) and function.attr in _PYTHON_DESTRUCTIVE_CALLS
            ):
                return command
    for node in operators:
        if node.left.end_lineno is None or node.left.end_col_offset is None:
            continue
        left_end = line_offsets[node.left.end_lineno - 1] + node.left.end_col_offset
        right_start = line_offsets[node.right.lineno - 1] + node.right.col_offset
        between = source_bytes[left_end:right_start]
        if re.fullmatch(rb"[ \t\n]+/[ \t\n]+", between):
            source_bytes[left_end + between.index(b"/")] = ord(" ")
    return command[:start] + source_bytes.decode("utf-8") + command[end:]


def _is_secret_path(raw_path: str) -> bool:
    if _is_key_material(raw_path):
        return True
    parts = _parts(raw_path)
    if not parts:
        return False
    basename = parts[-1]
    if basename in _DOTENV_TEMPLATE_NAMES:
        return False
    if basename == ".env" or (
        basename.startswith(".env.") and basename not in _DOTENV_TEMPLATE_NAMES
    ):
        return True
    if basename in _SECRET_FILENAMES:
        return True
    if ".secret" in basename or basename.endswith(".se") or ".se." in basename:
        return True
    return any(part in _SECRET_DIRS or part.endswith((".secret", ".se")) for part in parts)


def _is_non_local_url(text: str) -> bool:
    for match in _URL_RE.finditer(text):
        host = match.group(1).lower()
        if host not in _LOCAL_HOSTS:
            return True
    return False


def _is_env_assignment(arg: str) -> bool:
    return bool(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", arg))


def _is_env_dump(args: list[str], *, depth: int = 0) -> bool:
    """Return True when env/printenv prints environment values instead of running a command."""
    if depth > 8:
        return True
    long_value_flags = frozenset(
        {"--unset", "--chdir", "--block-signal", "--default-signal", "--ignore-signal"}
    )
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            return all(_is_env_assignment(rest) for rest in args[index + 1 :])
        if arg in {"--null", "--ignore-environment", "--debug"}:
            index += 1
            continue
        if arg in long_value_flags:
            index += 2
            continue
        if any(arg.startswith(f"{flag}=") for flag in long_value_flags):
            index += 1
            continue
        if arg == "--split-string" or arg.startswith("--split-string="):
            if arg == "--split-string":
                if index + 1 >= len(args):
                    return True
                payload = args[index + 1]
                next_idx = index + 2
            else:
                payload = arg.partition("=")[2]
                next_idx = index + 1
            try:
                split_parts = shlex.split(payload)
            except ValueError:
                return True
            return _is_env_dump([*split_parts, *args[next_idx:]], depth=depth + 1)
        if arg.startswith("-") and len(arg) > 1 and not arg.startswith("--"):
            consumed_next = False
            for offset, ch in enumerate(arg[1:], start=1):
                if ch in {"0", "i", "v"}:
                    continue
                if ch in {"u", "C", "P"}:
                    if offset == len(arg) - 1:
                        consumed_next = True
                    break
                if ch == "S":
                    if offset < len(arg) - 1:
                        payload = arg[offset + 1 :]
                        next_idx = index + 1
                    else:
                        if index + 1 >= len(args):
                            return True
                        payload = args[index + 1]
                        next_idx = index + 2
                    try:
                        split_parts = shlex.split(payload)
                    except ValueError:
                        return True
                    return _is_env_dump([*split_parts, *args[next_idx:]], depth=depth + 1)
                return False
            index += 2 if consumed_next else 1
            continue
        if _is_env_assignment(arg):
            index += 1
            continue
        return False
    return True


def classify_approval_class(
    params: Mapping[str, Any] | Any,
    *,
    tool_name: str | None = None,
    tool_input: Mapping[str, Any] | None = None,
    command: str | None = None,
    path: str | None = None,
    cwd: str | None = None,
) -> ApprovalClass | None:
    """Deterministically classify a permission card into C1..C5, or ``None``.

    Returns ``None`` for non-permission dialogs (structured user questions,
    plan reviews, text inputs). Priority order: ``C5 > C4 > C3 > C2 > C1``.
    """
    raw_params: Mapping[str, Any]
    if isinstance(params, Mapping):
        raw_params = params
    elif hasattr(params, "model_dump"):
        extra = getattr(params, "model_extra", None) or {}
        raw_params = {**params.model_dump(), **extra}
    else:
        raw_params = {}

    phase = str(raw_params.get("phase") or "")
    policy_name = str(raw_params.get("policy_name") or "")
    effective_tool = tool_name or (
        str(raw_params.get("tool_name")) if isinstance(raw_params.get("tool_name"), str) else ""
    )
    base_tool = effective_tool.rsplit("__", 1)[-1]
    stripped_mcp_tool = effective_tool.removeprefix("mcp__omnigent__")

    # Pi extension UI uses ask_user_question for select/input dialogs, but explicit
    # approval declarations and confirm dialogs are permission cards.
    pi_approval = raw_params.get("approval")
    pi_ui = raw_params.get("pi_extension_ui")
    is_pi_permission = isinstance(pi_approval, Mapping) or (
        isinstance(pi_ui, Mapping) and pi_ui.get("method") == "confirm"
    )
    if (
        raw_params.get("async_kind") == "question"
        or phase in _NON_PERMISSION_PHASES
        or policy_name in _NON_PERMISSION_POLICIES
        or base_tool in _NON_PERMISSION_TOOLS
        or (raw_params.get("ask_user_question") and not is_pi_permission)
    ):
        return None

    effective_input: Mapping[str, Any] | None = tool_input
    if effective_input is None and isinstance(raw_params.get("tool_input"), Mapping):
        effective_input = raw_params["tool_input"]
    if effective_input is None and isinstance(pi_approval, Mapping):
        effective_input = pi_approval

    command_texts: list[str] = []
    for candidate in (
        command,
        raw_params.get("command"),
        effective_input.get("command") if isinstance(effective_input, Mapping) else None,
        effective_input.get("cmd") if isinstance(effective_input, Mapping) else None,
        effective_input.get("CommandLine") if isinstance(effective_input, Mapping) else None,
        effective_input.get("script") if isinstance(effective_input, Mapping) else None,
    ):
        if isinstance(candidate, str) and candidate.strip():
            command_texts.append(candidate)

    preview = raw_params.get("content_preview")
    preview_str = preview if isinstance(preview, str) else ""
    message = raw_params.get("message")
    message_str = message if isinstance(message, str) else ""

    # Preview fallback for shell/command tools when structured command wasn't passed.
    if not command_texts and preview_str and base_tool.lower() in {"bash", "shell", "powershell"}:
        trimmed = preview_str.strip()
        if trimmed.startswith(f"{effective_tool}(") and trimmed.endswith(")"):
            trimmed = trimmed[len(effective_tool) + 1 : -1].strip()
        command_texts.append(trimmed or preview_str)

    # ── 1. C5: Governance & user-only controls ────────────────────────────────
    if (
        stripped_mcp_tool in USER_ONLY_TOOLS
        or base_tool in USER_ONLY_TOOLS
        or policy_name in _GOVERNANCE_POLICY_NAMES
        or policy_name.startswith("__ask_on_")
        or raw_params.get("terminal_access_owner") is not None
        or raw_params.get("host_restart") is not None
    ):
        return "C5"

    # ── 2. C4: Secrets & credentials ──────────────────────────────────────────
    extracted_paths = _extract_paths(
        path=path,
        params=raw_params,
        tool_input=effective_input,
        command_texts=command_texts,
    )
    if any(_is_secret_path(candidate) for candidate in extracted_paths):
        return "C4"

    for cmd_text in command_texts:
        for words in _split_shell_segments(cmd_text):
            cmd_name = _command_name(words[0])
            args = words[1:]
            lowered = [arg.lower() for arg in args]
            if cmd_name in {"env", "printenv"} and _is_env_dump(args):
                return "C4"
            if cmd_name == "printenv" and any(_SECRET_ENV_NAME_RE.search(arg) for arg in args):
                return "C4"
            if cmd_name in _SECRET_CLI_TOOLS:
                return "C4"
            if _credential_reason(cmd_name, args, lowered) is not None:
                return "C4"

    inspectable_blobs = [
        *command_texts,
        *_collect_strings(effective_input),
        preview_str,
        message_str,
    ]
    for blob in inspectable_blobs:
        if any(pattern.search(blob) for pattern in _SECRET_LITERAL_PATTERNS):
            return "C4"

    # ── 3. C3: External side effects & billing/identity ──────────────────────
    raw_meta = raw_params.get("_meta")
    is_mcp_tool_call = isinstance(raw_meta, Mapping) and (
        raw_meta.get("codex_approval_kind") == "mcp_tool_call"
    )
    if phase in {"mcp_elicitation", "codex_mcp_elicitation"}:
        if raw_params.get("url") or raw_params.get("mode") == "url" or is_mcp_tool_call:
            return "C3"
        # Non-URL MCP form prompts with requestedSchema are user input questions.
        if raw_params.get("requestedSchema") is not None:
            return None
        return "C3"
    if raw_params.get("url"):
        return "C3"
    if base_tool.lower() in _EXTERNAL_URL_TOOLS or effective_tool.lower().startswith("mcp__"):
        return "C3"

    url_candidates = [
        *(
            [effective_input.get("url"), effective_input.get("uri")]
            if isinstance(effective_input, Mapping)
            else []
        ),
        *command_texts,
        preview_str,
    ]
    for cmd_text in command_texts:
        for words in _split_shell_segments(cmd_text):
            cmd_name = _command_name(words[0])
            args = words[1:]
            lowered = [arg.lower() for arg in args]
            if cmd_name == "git" and args:
                sub, _rest = _git_subcommand(args)
                if sub == "push":
                    return "C3"
            if cmd_name in {"npm", "pnpm", "yarn", "cargo", "poetry", "docker", "podman"}:
                if any(tok in {"publish", "push", "login"} for tok in lowered[:3]):
                    return "C3"
            if cmd_name in _EXTERNAL_PUBLISH_CMDS:
                if cmd_name == "gh" and any(
                    tok in {"pr", "issue", "release", "api", "auth"} for tok in lowered[:2]
                ):
                    return "C3"
                if cmd_name in {"twine", "terraform", "stripe"}:
                    return "C3"
                if cmd_name in {"glab", "hub", "helm"} and any(
                    tok in {"push", "create", "release", "publish"} for tok in lowered[:3]
                ):
                    return "C3"
            if cmd_name in _EXTERNAL_NETWORK_CMDS and _is_non_local_url(cmd_text):
                return "C3"
            if cmd_name in _REMOTE_COPY_CMDS:
                return "C3"
            if cmd_name == "rsync" and any(":" in arg and not arg.startswith("-") for arg in args):
                return "C3"

    if any(isinstance(val, str) and _is_non_local_url(val) for val in url_candidates):
        if base_tool.lower() in _EXTERNAL_URL_TOOLS or any(
            cmd in (command_texts[0].lower() if command_texts else "")
            for cmd in _EXTERNAL_NETWORK_CMDS
        ):
            return "C3"

    # ── 4. C2: Destructive, system-wide, or unclassifiable >16 KiB shell ─────
    if raw_params.get("grant_root"):
        return "C2"

    effective_cwd = cwd or (
        str(raw_params.get("cwd")) if isinstance(raw_params.get("cwd"), str) else None
    )
    facts = _host_facts(effective_cwd)
    for cmd_text in command_texts:
        if (
            _too_long(cmd_text)
            or len(cmd_text.encode("utf-8", errors="replace")) > MAX_COMMAND_BYTES
        ):
            return "C2"
        if _DB_DESTRUCTIVE_RE.search(cmd_text):
            return "C2"
        for words in _split_shell_segments(cmd_text):
            cmd_name = _command_name(words[0])
            args = words[1:]
            lowered = [arg.lower() for arg in args]
            if _delete_reason(cmd_name, args, lowered, facts) is not None:
                return "C2"
            if cmd_name == "git" and _git_reason(cmd_name, args) is not None:
                return "C2"
            if _system_reason(cmd_name, args, lowered, facts) is not None:
                return "C2"

    critical_paths = [
        candidate
        for candidate in extracted_paths
        if _is_critical(_resolve(candidate, facts), facts)
    ]
    if any(candidate != "/" for candidate in critical_paths):
        return "C2"
    if critical_paths:
        acp_command = effective_input.get("CommandLine") if effective_input is not None else None
        acp_cwd = effective_input.get("Cwd") if effective_input is not None else None
        if (
            (phase, policy_name) != ("acp_permission", "acp_permission")
            or not isinstance(acp_command, str)
            or raw_params.get("command") != acp_command
            or facts.platform == "windows"
            or not isinstance(acp_cwd, str)
            or not re.fullmatch(r"/(?!/)[^\\:\r\n]*", acp_cwd)
            or (effective_cwd is not None and effective_cwd != acp_cwd)
        ):
            return "C2"
        acp_facts = _host_facts(acp_cwd)
        if _is_critical(_resolve(acp_cwd, acp_facts), acp_facts):
            return "C2"
        checked_command = _mask_python_path_operators(acp_command, acp_facts)
        if "/" in _extract_paths(
            path=path,
            params=raw_params,
            tool_input=effective_input,
            command_texts=[
                checked_command if text == acp_command else text for text in command_texts
            ],
        ):
            return "C2"

    # ── 5. C1: Routine local operations ──────────────────────────────────────
    return "C1"


__all__ = [
    "APPROVAL_CARD_MODE_LABEL_KEY",
    "APPROVAL_CLASSES",
    "APPROVAL_EXPIRY_DEFAULT_MINUTES",
    "APPROVAL_EXPIRY_MAX_MINUTES",
    "APPROVAL_EXPIRY_MIN_MINUTES",
    "APPROVAL_MAX_WAIT_SECONDS",
    "CLASS_METADATA",
    "DELEGABLE_PROJECT_GOVERNANCE_TOOLS",
    "HARD_LOCKED_NO_AUTO",
    "HARD_LOCKED_NO_TIMEOUT_APPROVE",
    "OWNER_ONLY_GOVERNANCE_TOOLS",
    "USER_ONLY_TOOLS",
    "AdviceSource",
    "ApprovalCardPolicy",
    "ApprovalClass",
    "ClassAdviceSource",
    "ClassDegree",
    "ClassRule",
    "PolicyMode",
    "ProjectApprovalPolicyOverride",
    "ResolvedClassDecision",
    "SessionCardMode",
    "SimpleTimeoutAction",
    "TimeoutAction",
    "apply_project_override",
    "approval_class_metadata",
    "clamp_approval_minutes",
    "classify_approval_class",
    "effective_timeout_action_for_card",
    "format_expiry_window",
    "parse_session_card_mode",
    "resolve_approval_policy",
    "resolve_class_decision",
    "resolve_session_approval_policy",
    "validate_approval_policy_write",
]
