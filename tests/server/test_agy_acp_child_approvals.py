"""Focused neutral-path tests for AGY native, AG ACP, auto-first ordering, and Path A sources."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from omnigent.entities import Conversation
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.permission_tiers import TierDecision, Verdict
from omnigent.runtime import pending_elicitations
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.server import child_approvals as approvals
from omnigent.server import parent_approval_preference as parent_pref
from omnigent.server.approval_card_policy import (
    _GOVERNANCE_POLICY_NAMES,
    OWNER_ONLY_GOVERNANCE_TOOLS,
)
from omnigent.server.routes._sessions import common as session_common
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import routes_hooks
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult


def _make_conv(
    conv_id: str,
    *,
    parent_id: str | None = None,
    root_id: str | None = None,
    workspace: str = "/opt/work/omnigent/project",
    archived: bool = False,
) -> Conversation:
    return Conversation(
        id=conv_id,
        created_at=1,
        updated_at=1,
        title=f"session-{conv_id}",
        parent_conversation_id=parent_id,
        root_conversation_id=root_id or conv_id,
        workspace=workspace,
        worktree=workspace,
        runner_id="runner-1",
        host_id="host-1",
        archived=archived,
        labels={},
    )


class _MemStore:
    def __init__(self, convs: dict[str, Conversation]) -> None:
        self.convs = dict(convs)
        self.items: list[tuple[str, list[object]]] = []

    def get_conversation(self, conv_id: str) -> Conversation | None:
        return self.convs.get(conv_id)

    def append(self, conv_id: str, items: list[object]) -> list[SimpleNamespace]:
        self.items.append((conv_id, list(items)))
        return [
            SimpleNamespace(
                id=f"item-{len(self.items)}",
                deduplicated=True,
                type=getattr(i, "type", "error"),
                data=getattr(i, "data", None),
                raw=i,
            )
            for i in items
        ]

    def list_detached_cards(self) -> list[object]:
        return []

    def get_detached_card(self, _eid: str) -> None:
        return None


def _acp_choice_params(
    *,
    allow_once: str | None = "Allow once",
    choices: list[str] | None = None,
    cwd: str = "/opt/work/omnigent/project",
    policy_ask: bool = False,
) -> dict[str, object]:
    opts = choices if choices is not None else ["Allow once", "Allow always", "Reject"]
    params: dict[str, object] = {
        "mode": "form",
        "message": "Agent wants to run **run_command**",
        "phase": "acp_permission",
        "policy_name": "acp_permission",
        "tool_name": "run_command",
        "command": "pytest -q",
        "cwd": cwd,
        "requestedSchema": {
            "type": "object",
            "properties": {"answer": {"type": "string", "enum": opts}},
            "required": ["answer"],
        },
        "approval_class": {"code": "C1"},
    }
    if allow_once is not None:
        params["acp_allow_once"] = allow_once
    if policy_ask:
        params["acp_policy_ask"] = True
    return params


def test_executor_adapter_stamps_acp_policy_ask_cwd_and_allow_once() -> None:
    adapter = object.__new__(ExecutorAdapter)
    adapter._startup_source = "acp"
    adapter._harness_label = "Agy"

    card = adapter._permission_card(
        "run_command",
        {"command": "echo ok", "cwd": " /opt/work/omnigent/project "},
        phase="policy_ask",
        allow_once="once-opt",
    )
    dumped = card.model_dump(mode="json")
    assert dumped["phase"] == "acp_permission"
    assert dumped["policy_name"] == "acp_permission"
    assert dumped["acp_policy_ask"] is True
    assert dumped["acp_allow_once"] == "once-opt"
    assert dumped["cwd"] == "/opt/work/omnigent/project"


def test_agy_shell_action_and_path_a_sources_classification() -> None:
    # Non-command AGY native permission with action_description is NOT classified as shell.
    non_cmd = {
        "phase": "agy_permission",
        "policy_name": "agy_native_permission",
        "tool_name": "browser_click",
        "action_description": "Click submit button",
        "permission_spec": {"resource": {"action": "browser_click"}},
    }
    assert approvals._shell_action(non_cmd) == (False, None)
    assert approvals.classify_card(non_cmd) == "answer"

    # Command-like AGY native permission missing command stays shell-incomplete (fail-closed).
    cmd_missing = {
        "phase": "agy_permission",
        "policy_name": "agy_native_permission",
        "tool_name": "run_command",
        "permission_spec": {"resource": {"action": "execute_command"}},
    }
    assert approvals._shell_action(cmd_missing) == (True, None)

    # Expanded Path A native and SDK sources.
    for source_policy in (
        "cursor_native_permission",
        "kimi_native_permission",
        "devin_native_permission",
        "goose_native_permission",
        "qwen_native_permission",
        "hermes_native_permission",
    ):
        assert (
            approvals.classify_card(
                {
                    "phase": "pre_tool_use",
                    "policy_name": source_policy,
                    "tool_name": "Bash",
                    "command": "echo hi",
                    "content_preview": "Bash(echo hi)",
                }
            )
            == "answer"
        )
    for sdk_policy in (
        "qwen_sdk_permission",
        "goose_sdk_permission",
        "copilot_sdk_permission",
        "cursor_sdk_permission",
    ):
        assert (
            approvals.classify_card(
                {
                    "phase": "tool_call",
                    "policy_name": sdk_policy,
                    "tool_name": "read_file",
                    "content_preview": "read_file(README.md)",
                }
            )
            == "answer"
        )

    # Non-governance binary YAML / OpenCode policy ASK with None or {} schema is answerable.
    for schema in (None, {}):
        assert (
            approvals.classify_card(
                {
                    "phase": "policy_ask",
                    "policy_name": "custom_repo_policy",
                    "tool_name": "read_file",
                    "requestedSchema": schema,
                    "content_preview": "read_file(src/app.py)",
                }
            )
            == "answer"
        )

    # Excluded protocols and governance/owner-only guards stay None.
    assert (
        approvals.classify_card(
            {
                "phase": "pre_tool_use",
                "policy_name": "kiro_native_permission",
                "tool_name": "Bash",
                "native_delivery": {"state": "ready", "attempt": "a1"},
            }
        )
        is None
    )
    assert (
        approvals.classify_card(
            {
                "phase": "policy_ask",
                "policy_name": "codex_native_permissions_approval",
                "tool_name": "Bash",
                "content_preview": "grant",
            }
        )
        is None
    )
    gov_policy = next(iter(_GOVERNANCE_POLICY_NAMES))
    assert (
        approvals.classify_card(
            {
                "phase": "policy_ask",
                "policy_name": gov_policy,
                "tool_name": "read_file",
                "content_preview": "read_file(x)",
            }
        )
        is None
    )
    assert (
        approvals.classify_card(
            {
                "phase": "policy_ask",
                "policy_name": "__ask_on_custom",
                "tool_name": "read_file",
                "content_preview": "read_file(x)",
            }
        )
        is None
    )
    owner_tool = next(iter(OWNER_ONLY_GOVERNANCE_TOOLS))
    assert (
        approvals.classify_card(
            {
                "phase": "policy_ask",
                "policy_name": "custom_repo_policy",
                "tool_name": owner_tool,
                "content_preview": "governance",
            }
        )
        is None
    )


def test_acp_timeout_approve_content_never_falls_back_to_choices_zero() -> None:
    assert orchestration._acp_timeout_approve_content(_acp_choice_params(allow_once=None)) is None
    assert (
        orchestration._acp_timeout_approve_content(
            _acp_choice_params(allow_once="Allow once", choices=["Allow always", "Reject"])
        )
        is None
    )
    assert orchestration._acp_timeout_approve_content(
        _acp_choice_params(allow_once="Allow once")
    ) == {"answer": "Allow once"}


def test_agy_policy_allows_reviewer_ignores_mother_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        routes_hooks,
        "resolve_class_decision",
        lambda *_a, **_kw: SimpleNamespace(degree="auto", mother_first_for_children=True),
    )
    monkeypatch.setattr(
        routes_hooks,
        "resolve_session_approval_policy",
        lambda *_a, **_kw: (SimpleNamespace(), "inherit", "local"),
    )
    params = ElicitationRequestParams(
        mode="form",
        message="Run command",
        phase="agy_permission",
        policy_name="agy_native_permission",
        tool_name="run_command",
    )
    assert (
        routes_hooks._agy_policy_allows_reviewer(
            session_id="child-1",
            params=params,
            conversation_store=_MemStore({}),  # type: ignore[arg-type]
            permission_store=None,
            prefs_store=None,
        )
        is True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["missing", "wrong_type", "unoffered", "duplicate", "empty_schema", "bad_flag", "wrong_phase"],
)
async def test_acp_answer_refuses_missing_allow_once_without_choices_zero(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    parent = _make_conv("parent-1")
    child = _make_conv("child-1", parent_id="parent-1", root_id="parent-1")
    store = _MemStore({"parent-1": parent, "child-1": child})
    eid = "elicit_acp_missing_once"
    params = _acp_choice_params()
    if case == "missing":
        params = _acp_choice_params(allow_once=None, choices=["Allow always", "Reject"])
    elif case == "wrong_type":
        params["acp_allow_once"] = True
    elif case == "unoffered":
        params["acp_allow_once"] = "Missing"
    elif case == "duplicate":
        params = _acp_choice_params(choices=["Allow once", "Allow once", "Reject"])
    elif case == "empty_schema":
        params["requestedSchema"] = {}
    elif case == "bad_flag":
        params["acp_policy_ask"] = "false"
    else:
        params.update(phase="policy_ask", requestedSchema=None)

    params["triage"] = {
        "offer_id": "offer-1",
        "root_session_id": "parent-1",
        "mode": "answer",
        "state": "offered",
    }
    pending_elicitations.record_publish(
        child.id, {"type": "response.elicitation_request", "elicitation_id": eid, "params": params}
    )
    returned: list[tuple[str, str, str]] = []

    async def fake_return(sid: str, el_id: str, oid: str, _store: object) -> None:
        returned.append((sid, el_id, oid))

    monkeypatch.setattr(approvals, "_active_root", lambda _r: True)
    monkeypatch.setattr(approvals, "holds_offer", lambda *_a: True)
    monkeypatch.setattr(
        approvals.StandingApprovalService,
        "resolve",
        lambda *_a: {"kinds": [approvals.APPROVAL_KIND]},
    )
    monkeypatch.setattr(approvals, "_return_to_user", fake_return)
    monkeypatch.setattr(orchestration, "_get_relay_auto_rotation_app_state", lambda _s: None)
    try:
        res = await approvals.answer(
            parent,
            child.id,
            eid,
            approvals.ApprovalAnswer(decision="approve", reason="Try approve"),
            store,  # type: ignore[arg-type]
        )
        assert res == {"status": "refused", "code": "ineligible"}
        if case in ("missing", "wrong_type", "unoffered"):
            assert returned == [(child.id, eid, "offer-1")]
        assert store.items == []
        assert pending_elicitations.lookup(eid, conversation_id=child.id) is not None
    finally:
        pending_elicitations.resolve(child.id, eid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "policy_name", "delivery_ok", "restriction", "expected_guidance"),
    [
        ("acp_permission", "acp_permission", True, False, "delivered"),
        ("acp_permission", "acp_permission", True, False, "pending"),
        ("acp_permission", "acp_permission", False, False, "undelivered"),
        ("acp_permission", "acp_permission", True, True, "withheld"),
        ("agy_permission", "agy_native_permission", True, False, "delivered"),
        ("agy_permission", "agy_native_permission", False, False, "undelivered"),
        *[
            (phase, policy, True, change, "withheld")
            for phase, policy in [
                ("agy_permission", "agy_native_permission"),
                ("acp_permission", "acp_permission"),
            ]
            for change in (
                "authenticated_no_app",
                "child_generation",
                "parent_generation",
                "child_runner",
                "parent_runner",
                "fenced",
                "blind",
                "advice",
                "superseded",
                "moved",
            )
        ],
        ("agy_permission", "agy_native_permission", True, True, "withheld"),
    ],
)
async def test_post_decline_continuation_receipt_statuses(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    policy_name: str,
    delivery_ok: bool,
    restriction: bool | str,
    expected_guidance: str,
) -> None:
    parent = _make_conv("parent-p")
    child = _make_conv("child-p", parent_id="parent-p", root_id="parent-p")
    store = _MemStore({"parent-p": parent, "child-p": child})
    eid = f"elicit_{phase}_{expected_guidance}"
    params: dict[str, object] = {
        "mode": "form",
        "message": "Run command",
        "phase": phase,
        "policy_name": policy_name,
        "tool_name": "run_command",
        "command": "rm -rf build",
        "cwd": "/opt/work/omnigent/project",
        "turn_id": "turn-1",
        "triage": {
            "offer_id": "offer-p",
            "root_session_id": "parent-p",
            "mode": "answer",
            "state": "offered",
        },
    }
    assert approvals._supports_post_decline_continuation(params) is True
    pending_elicitations.record_publish(
        child.id, {"type": "response.elicitation_request", "elicitation_id": eid, "params": params}
    )
    posted: list[tuple[str, str, str | None]] = []
    resolve_calls = {"count": 0}
    post_verdict_grant = {"kinds": [] if restriction is True else [approvals.APPROVAL_KIND]}
    # This store has no app. Do not inherit another test's server auth provider.
    auth_provider = object() if restriction == "authenticated_no_app" else None
    monkeypatch.setattr(session_common, "get_server_auth_provider", lambda: auth_provider)

    async def fake_resolve(*_a, **_kw) -> str:
        resolve_calls["count"] += 1
        if resolve_calls["count"] == 1:
            # Simulate revocation landing right after the verdict is committed.
            monkeypatch.setattr(
                approvals.StandingApprovalService,
                "resolve",
                lambda *_a: dict(post_verdict_grant),
            )
        if isinstance(restriction, str) and auth_provider is None:
            from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY

            changed = {
                "child_generation": replace(child, cancel_generation=2),
                "parent_generation": replace(parent, cancel_generation=2),
                "child_runner": replace(child, runner_id="replacement"),
                "parent_runner": replace(parent, runner_id="replacement"),
                "fenced": replace(child, cancel_fenced_generation=1),
                "blind": replace(child, labels={"omnigent.approval_card_mode": "blind_all"}),
                "advice": replace(parent, labels={"omnigent.approval_card_mode": "advise_only"}),
                "superseded": replace(parent, labels={SUCCEEDED_BY_LABEL_KEY: "other"}),
                "moved": replace(
                    child, parent_conversation_id="other", root_conversation_id="other"
                ),
            }[restriction]
            store.convs[changed.id] = changed
        return "won"

    async def fake_post(sid: str, text: str, **kwargs) -> bool:
        posted.append((sid, text, kwargs.get("approval_notice_id")))
        if expected_guidance == "delivered":
            approvals.confirm_offer_notice(sid, kwargs["approval_notice_id"])
        return delivery_ok

    from omnigent.server.routes import sessions as sessions_mod

    monkeypatch.setattr(approvals, "_active_root", lambda _r: True)
    monkeypatch.setattr(approvals, "holds_offer", lambda *_a: True)
    monkeypatch.setattr(
        approvals.StandingApprovalService,
        "resolve",
        lambda *_a: {"kinds": [approvals.APPROVAL_KIND]},
    )
    monkeypatch.setattr(orchestration, "_get_relay_auto_rotation_app_state", lambda _s: None)
    monkeypatch.setattr(orchestration, "_resolve_elicitation_locked", fake_resolve)
    monkeypatch.setattr(orchestration, "_post_system_message", fake_post)
    monkeypatch.setattr(
        sessions_mod,
        "_get_runner_client",
        AsyncMock(
            return_value=SimpleNamespace(
                post=AsyncMock(return_value=SimpleNamespace(raise_for_status=lambda: None))
            )
        ),
    )
    try:
        res = await approvals.answer(
            parent,
            child.id,
            eid,
            approvals.ApprovalAnswer(
                decision="decline",
                reason="Declined for safety",
                decline_reason="Action exceeds approved scope.",
                next_step="Inspect status only and report back.",
            ),
            store,  # type: ignore[arg-type]
        )
        assert res == {"status": "answered", "guidance": expected_guidance}
        assert resolve_calls["count"] == 1
        if expected_guidance == "withheld":
            assert posted == []
        else:
            assert len(posted) == 1
            assert posted[0][0] == child.id
            assert posted[0][2] is not None
        guidance_items = [
            json.loads(item.data.message)
            for _cid, batch in store.items
            for item in batch
            if getattr(item.data, "code", None) == "child_approval_guidance"
        ]
        if expected_guidance == "withheld":
            assert not guidance_items
        else:
            assert guidance_items and guidance_items[-1]["guidance"] == expected_guidance
        if expected_guidance == "pending":
            stable_id = posted[0][2]
            assert stable_id
            confirmed = asyncio.Event()
            original = approvals._record_guidance_receipt

            async def watch(*args):
                assert args[-1] == "delivered"
                result = await original(*args)
                confirmed.set()
                return result

            monkeypatch.setattr(approvals, "_record_guidance_receipt", watch)
            approvals.confirm_offer_notice(parent.id, stable_id)
            assert not confirmed.is_set()
            approvals.confirm_offer_notice(child.id, stable_id)
            await confirmed.wait()
    finally:
        pending_elicitations.resolve(child.id, eid)


@pytest.mark.asyncio
async def test_acp_auto_first_outcomes_and_cwd_grant_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False)
    )
    ex._turn_permission_tier = "auto"
    ex._elicitation_handler = AsyncMock(return_value=True)
    raw = {
        "toolCall": {
            "toolCallId": "tc-auto",
            "title": "read_file",
            "kind": "read",
            "rawInput": {"path": "/opt/work/omnigent/project/README.md"},
        },
        "options": [
            {"kind": "allow_once", "optionId": "once-1", "name": "Allow once"},
            {"kind": "reject_once", "optionId": "deny-1", "name": "Reject"},
        ],
    }
    monkeypatch.setattr(
        "omnigent.permission_tiers.host.evaluate_host_tool",
        lambda *_a, **_kw: TierDecision(Verdict.ALLOW, "auto-safe"),
    )
    assert await ex._evaluate_permission(raw) == (True, "once-1", None)
    ex._elicitation_handler.assert_not_awaited()

    monkeypatch.setattr(
        "omnigent.permission_tiers.host.evaluate_host_tool",
        lambda *_a, **_kw: TierDecision(Verdict.DENY, "blocked-rule"),
    )
    denied = await ex._evaluate_permission(raw)
    assert denied[0] is False and denied[1] is None
    ex._elicitation_handler.assert_not_awaited()

    # cwd outside workspace and non-empty grant exceptions fail closed in parent preference checks.
    assert (
        parent_pref._cwd_within_workspace("/opt/other/dir", "/opt/work/omnigent/project") is False
    )
    assert (
        parent_pref._cwd_within_workspace(
            "/opt/work/omnigent/project/sub", "/opt/work/omnigent/project"
        )
        is True
    )


@pytest.mark.asyncio
async def test_production_ag_acp_fails_closed_even_without_host_permission_tier() -> None:
    """Production AG ACP (host_permission_tier=False) must still deny on missing/failed eval."""
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=False, omnigent_mcp=False)
    )
    ex._turn_permission_tier = None
    params = {
        "toolCall": {
            "toolCallId": "tc-prod",
            "title": "run_command",
            "kind": "execute",
            "rawInput": {"command": "echo ok"},
        },
        "options": [{"kind": "allow_once", "optionId": "once-1", "name": "Allow once"}],
    }
    allowed, option_id, reason = await ex._evaluate_permission(params)
    assert allowed is False and option_id is None and reason is not None

    ex._policy_evaluator = AsyncMock(side_effect=RuntimeError("policy-error"))
    allowed, option_id, reason = await ex._evaluate_permission(params)
    assert allowed is False and option_id is None and reason is not None

    # Adapter policy elicitation denies for ACP when there is no active turn context.
    adapter = object.__new__(ExecutorAdapter)
    adapter._startup_source = "acp"
    adapter._current_ctx = None
    assert (
        await adapter._stable_policy_elicitation_handler("run_command", {"command": "ls"}) is False
    )


def test_legacy_v1_explicit_high_risk_clamps_auto_degree_to_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import decline_guidance as guidance

    parent = _make_conv("parent-v1")
    child = _make_conv("child-v1", parent_id="parent-v1", root_id="parent-v1")
    store = _MemStore({"parent-v1": parent, "child-v1": child})
    monkeypatch.setattr(session_common, "get_server_auth_provider", lambda: None)

    class _FakePrefs:
        def get_parent_approval_preference(self, _owner: str) -> dict[str, object]:
            return {
                "version": 1,
                "enabled": True,
                "levels": None,
                "high_risk_categories": ["destructive_ops"],
                "revision": "r1",
                "authorization_revision": "auth-r1",
            }

    monkeypatch.setattr(
        guidance,
        "_live_policy",
        lambda *_a, **_kw: ("local", SimpleNamespace(degree="auto")),
    )
    monkeypatch.setattr(guidance, "_active", lambda _conv: True)
    monkeypatch.setattr(
        parent_pref,
        "_strict_policy_from_prefs",
        lambda *_a, **_kw: (SimpleNamespace(mother_first_for_children=True), {}),
    )
    state = SimpleNamespace(user_preferences_store=_FakePrefs(), permission_store=None)
    assert parent_pref.resolve_effective_parent_level(child, parent, "C2", store, state) == (  # type: ignore[arg-type]
        "advice",
        "high_risk_override",
    )
    assert parent_pref.resolve_effective_parent_level(child, parent, "C1", store, state) == (  # type: ignore[arg-type]
        None,
        "legacy_v1",
    )


@pytest.mark.asyncio
async def test_ag_acp_auto_git_status_vs_multi_command_tee_stderr_routing(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto allows `git status`; `tee /dev/stderr` ASKs via the generic /dev guard."""
    from omnigent.server import decline_guidance as guidance

    ws = str(tmp_path)
    monkeypatch.setattr(session_common, "get_server_auth_provider", lambda: None)
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=False, omnigent_mcp=False),
        cwd=ws,
    )
    adapter = object.__new__(ExecutorAdapter)
    adapter._startup_source = "acp"
    adapter._harness_label = "Agy"

    captured_cards: list[dict[str, object]] = []

    async def choice_handler(
        tool_name: str,
        tool_input: dict[str, object],
        options: list[str],
        allow_once: str | None,
        policy_ask: bool,
    ) -> str | None:
        card = adapter._permission_card(
            tool_name,
            tool_input,
            phase="policy_ask" if policy_ask else "tool_call",
            allow_once=allow_once,
            requested_schema={
                "type": "object",
                "properties": {"answer": {"type": "string", "enum": list(options)}},
                "required": ["answer"],
            },
        )
        captured_cards.append(card.model_dump(mode="json"))
        return None

    ex._elicitation_choice_handler = choice_handler
    options = [
        {"kind": "allow_once", "optionId": "once-1", "name": "Allow once"},
        {"kind": "allow_always", "optionId": "always-1", "name": "Allow always"},
        {"kind": "reject_once", "optionId": "deny-1", "name": "Reject"},
    ]

    def _acp_params(command: str, call_id: str) -> dict[str, object]:
        return {
            "toolCall": {
                "toolCallId": call_id,
                "title": "run_command",
                "kind": "execute",
                "rawInput": {"CommandLine": command, "Cwd": ws},
            },
            "options": options,
        }

    # 1. Under auto, individual `git status` is allowed once without raising a card.
    ex._turn_permission_tier = "auto"
    assert await ex._evaluate_permission(_acp_params("git status", "tc-git-status")) == (
        True,
        "once-1",
        None,
    )
    assert captured_cards == []

    # 2. Under auto, `git status && git diff | tee /dev/stderr` hits the /dev guard and ASKs.
    tee_cmd = "git status && git diff | tee /dev/stderr"
    allowed, option_id, _ = await ex._evaluate_permission(_acp_params(tee_cmd, "tc-git-tee"))
    assert allowed is False and option_id is None
    assert len(captured_cards) == 1
    tee_card = captured_cards[0]
    assert tee_card["phase"] == "acp_permission"
    assert tee_card["policy_name"] == "acp_permission"
    assert tee_card["acp_allow_once"] == "Allow once"
    assert tee_card["cwd"] == ws
    # Delegation layer permits literal /dev/stderr duplication while auto-floor still ASKs.
    assert parent_pref._shell_hits_severe_floor(tee_cmd) is False

    # Route the ASK card through eligible() + prepare_offer() with C1=approve and high_risk=[].
    parent = _make_conv("parent-tee", workspace=ws)
    child = _make_conv("child-tee", parent_id="parent-tee", root_id="parent-tee", workspace=ws)
    store = _MemStore({"parent-tee": parent, "child-tee": child})
    parent_row = store.get_conversation("parent-tee")
    assert parent_row is not None

    class _Prefs:
        def get_parent_approval_preference(self, _owner: str) -> dict[str, object]:
            return {
                "version": 2,
                "enabled": True,
                "levels": dict.fromkeys(("C1", "C2", "C3", "C4", "C5"), "approve"),
                "high_risk_categories": [],
                "revision": "rev-tee",
                "authorization_revision": "auth-rev-tee",
            }

    state = SimpleNamespace(user_preferences_store=_Prefs(), permission_store=None)
    monkeypatch.setattr(approvals, "_active_root", lambda _r: True)
    monkeypatch.setattr(approvals, "_holder_is_live", lambda *_a: True)
    monkeypatch.setattr(
        approvals.StandingApprovalService,
        "resolve",
        lambda *_a: {"kinds": [approvals.APPROVAL_KIND], "exceptions": []},
    )
    monkeypatch.setattr(
        approvals.StandingApprovalService,
        "preview_resolve",
        lambda *_a: {"kinds": [approvals.APPROVAL_KIND], "exceptions": []},
    )
    monkeypatch.setattr(
        approvals.StandingApprovalService,
        "root",
        lambda _self, _conv: parent_row,
    )
    monkeypatch.setattr(orchestration, "_get_relay_auto_rotation_app_state", lambda _s: state)
    monkeypatch.setattr(
        guidance,
        "_live_policy",
        lambda *_a, **_kw: ("local", SimpleNamespace(degree="auto")),
    )
    monkeypatch.setattr(guidance, "_active", lambda _conv: True)
    monkeypatch.setattr(
        parent_pref,
        "_strict_policy_from_prefs",
        lambda *_a, **_kw: (SimpleNamespace(mother_first_for_children=True), {}),
    )
    monkeypatch.setattr(
        parent_pref,
        "_is_live_runner_relayed_source",
        lambda *_a, **_kw: True,
    )

    tee_card["approval_class"] = {"code": "C1"}
    assert parent_pref.eligible(child, parent_row, "elicit_tee", tee_card, store) is not None  # type: ignore[arg-type]
    tee_ticket = await approvals.prepare_offer(child.id, "elicit_tee", tee_card, store)  # type: ignore[arg-type]
    assert tee_ticket is not None
    assert tee_card["triage"]["mode"] == "answer"

    # Negative severe-floor checks: device, system path, and dynamic tee targets stay ineligible.
    from omnigent.server.approval_card_policy import classify_approval_class

    for idx, bad_tee in enumerate(
        (
            "git diff | tee /dev/sda",
            "git diff | tee /dev/stderr /etc/hosts",
            "git diff | tee $OUT",
        )
    ):
        assert parent_pref._shell_hits_severe_floor(bad_tee) is True
        bad_card = {
            **tee_card,
            "command": bad_tee,
            "tool_input": {"command": bad_tee, "cwd": ws},
        }
        bad_card.pop("triage", None)
        bad_card["approval_class"] = {"code": classify_approval_class(bad_card) or "C1"}
        bad_id = f"elicit_bad_tee_{idx}"
        assert parent_pref.eligible(child, parent_row, bad_id, bad_card, store) is None  # type: ignore[arg-type]
        bad_ticket = await approvals.prepare_offer(child.id, bad_id, bad_card, store)  # type: ignore[arg-type]
        assert bad_ticket is not None
        assert bad_card["triage"]["mode"] == "note_only"
        assert bad_card["triage"]["delegation_reason"] == "ineligible"

    # 3. Contrast: non-severe AG ACP ASK (`tier="ask"`, `git status`) offers as answerable.
    ex._turn_permission_tier = "ask"
    await ex._evaluate_permission(_acp_params("git status", "tc-git-ask"))
    assert len(captured_cards) == 2
    ask_card = captured_cards[1]
    ask_card["approval_class"] = {"code": "C1"}
    assert parent_pref._shell_hits_severe_floor("git status") is False
    assert parent_pref.eligible(child, parent_row, "elicit_ask", ask_card, store) is not None  # type: ignore[arg-type]
    ask_ticket = await approvals.prepare_offer(child.id, "elicit_ask", ask_card, store)  # type: ignore[arg-type]
    assert ask_ticket is not None
    assert ask_card["triage"]["mode"] == "answer"


@pytest.mark.asyncio
async def test_agy_native_auto_inner_error_missing_deny_and_known_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGY native allows known safe commands, routes errors/missing once, and keeps denies."""
    import time

    from starlette.requests import Request

    from omnigent import agent_controls as controls_mod
    from omnigent.server import decline_guidance as guidance
    from omnigent.server import permission_reviewer as pr
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.permission_tiers import ConfirmedPermissionState
    from omnigent.server.routes._antigravity_elicitation import to_elicitation_params
    from omnigent.server.schemas import ElicitationResult

    ws = str(tmp_path)
    monkeypatch.setattr(session_common, "get_server_auth_provider", lambda: None)

    ag = controls_mod.effective_controls("antigravity-native", None)
    omni = ag.entry_for("omni-auto")
    assert omni is not None
    ready_labels = ConfirmedPermissionState("accept-edits", 1, "ready").labels(
        "antigravity-native"
    )
    parent = _make_conv("parent-agy", workspace=ws)
    child = Conversation(
        id="child-agy",
        created_at=1,
        updated_at=1,
        title="session-child-agy",
        parent_conversation_id="parent-agy",
        root_conversation_id="parent-agy",
        workspace=ws,
        worktree=ws,
        runner_id="runner-1",
        host_id="host-1",
        archived=False,
        labels={
            **ready_labels,
            "omnigent.antigravity_native.permission_tier": "accept-edits",
            controls_mod.PERMISSION_ENTRY_LABEL_KEY: controls_mod.encode_permission_entry_label(
                omni
            ),
        },
    )
    no_entry_child = _make_conv(
        "child-agy-no-entry", parent_id="parent-agy", root_id="parent-agy", workspace=ws
    )
    store = _MemStore(
        {"parent-agy": parent, "child-agy": child, "child-agy-no-entry": no_entry_child}
    )

    class _Prefs:
        def __init__(self, *, unreadable: bool = False) -> None:
            self.unreadable = unreadable

        def read_agent_controls(self, _owner: str) -> tuple[dict[str, object] | None, bool]:
            return None, self.unreadable

        def get_parent_approval_preference(self, _owner: str) -> dict[str, object]:
            return {
                "version": 2,
                "enabled": True,
                "levels": dict.fromkeys(("C1", "C2", "C3", "C4", "C5"), "approve"),
                "high_risk_categories": [],
                "revision": "rev-agy",
                "authorization_revision": "auth-rev-agy",
            }

    def _make_req(prefs_store: _Prefs, path: str) -> Request:
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        scope = {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": [],
            "query_string": b"",
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    auth_provider=None,
                    user_preferences_store=prefs_store,
                    project_store=None,
                    host_registry=None,
                )
            ),
        }
        return Request(scope, receive=queue.get)

    def _cmd_params(command: str, step_index: int) -> ElicitationRequestParams:
        return to_elicitation_params(
            {
                "kind": "permission",
                "trajectory_id": "traj-agy-1",
                "step_index": step_index,
                "spec": {
                    "resource": {"action": "command", "target": command},
                    "actionDescription": f"Run {command}",
                },
            },
            echo_waiting_step_id=True,
        )

    published: list[tuple[str, str, ElicitationRequestParams]] = []

    async def fake_publish(
        _req_group: object,
        *,
        session_id: str,
        elicitation_id: str,
        params: ElicitationRequestParams,
        **_kwargs: object,
    ) -> ElicitationResult:
        published.append((session_id, elicitation_id, params))
        return ElicitationResult(action="accept")

    monkeypatch.setattr(routes_hooks, "_publish_and_wait_for_harness_elicitation", fake_publish)
    monkeypatch.setattr(routes_hooks, "_forward_session_change_to_runner", AsyncMock())

    routes_hooks.clear_agy_review_settlements()
    try:
        # 1. Ordinary known safe command allows directly with zero manual cards.
        pwd_params = _cmd_params("pwd", 1)
        assert (
            controls_mod.answer_native_permission(child, None, pwd_params).decision == "allow_once"
        )
        res_allow = await routes_hooks._settle_agy_elicitation_request(
            request=_make_req(_Prefs(), "/hooks/agy"),
            session_id=child.id,
            elicitation_id="elicit_agy_ok_1",
            params=pwd_params,
            hook_started=time.monotonic(),
            hook_timeout_s=30.0,
            user_id=RESERVED_USER_LOCAL,
            conversation_store=store,  # type: ignore[arg-type]
            permission_store=None,
        )
        assert res_allow is not None and res_allow.action == "accept"
        assert published == []

        # 2. Actual inner exception inside auto_floor_decision routes ONCE to manual card / mother.
        with monkeypatch.context() as ctx:
            ctx.setattr(
                approvals,
                "_scan_lenient_statements",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("scanner-boom")),
            )
            err_verdict = controls_mod.answer_native_permission(child, None, pwd_params)
            assert err_verdict.decision == "ask_user"
            assert err_verdict.reason == "evaluator_error"

            published.clear()
            res_err = await routes_hooks._settle_agy_elicitation_request(
                request=_make_req(_Prefs(), "/hooks/agy"),
                session_id=child.id,
                elicitation_id="elicit_agy_err_1",
                params=pwd_params,
                hook_started=time.monotonic(),
                hook_timeout_s=30.0,
                user_id=RESERVED_USER_LOCAL,
                conversation_store=store,  # type: ignore[arg-type]
                permission_store=None,
            )
            assert res_err is not None and res_err.action == "accept"
            assert len(published) == 1

        # Verify fallback card routes to mother after scanner patch is restored.
        with monkeypatch.context() as offer_ctx:
            card_dict = published[0][2].model_dump(mode="json")
            card_dict["approval_class"] = {"code": "C1"}
            card_dict["cwd"] = ws
            card_dict["command"] = "pwd"
            parent_row = store.get_conversation(parent.id)
            assert parent_row is not None
            state = SimpleNamespace(user_preferences_store=_Prefs(), permission_store=None)
            offer_ctx.setattr(approvals, "_active_root", lambda _r: True)
            offer_ctx.setattr(approvals, "_holder_is_live", lambda *_a: True)
            offer_ctx.setattr(
                approvals.StandingApprovalService,
                "resolve",
                lambda *_a: {"kinds": [approvals.APPROVAL_KIND], "exceptions": []},
            )
            offer_ctx.setattr(
                approvals.StandingApprovalService,
                "preview_resolve",
                lambda *_a: {"kinds": [approvals.APPROVAL_KIND], "exceptions": []},
            )
            offer_ctx.setattr(approvals.StandingApprovalService, "root", lambda _s, _c: parent_row)
            offer_ctx.setattr(
                orchestration, "_get_relay_auto_rotation_app_state", lambda _s: state
            )
            offer_ctx.setattr(
                guidance,
                "_live_policy",
                lambda *_a, **_kw: ("local", SimpleNamespace(degree="auto")),
            )
            offer_ctx.setattr(guidance, "_active", lambda _conv: True)
            offer_ctx.setattr(
                parent_pref,
                "_strict_policy_from_prefs",
                lambda *_a, **_kw: (SimpleNamespace(mother_first_for_children=True), {}),
            )
            offer_ctx.setattr(
                parent_pref, "_is_live_runner_relayed_source", lambda *_a, **_kw: True
            )
            offer_ctx.setattr(parent_pref, "_has_live_waiter", lambda *_a: True)
            assert (
                parent_pref.eligible(child, parent_row, "elicit_agy_err_1", card_dict, store)
                is not None
            )  # type: ignore[arg-type]
            ticket = await approvals.prepare_offer(child.id, "elicit_agy_err_1", card_dict, store)  # type: ignore[arg-type]
            assert ticket is not None
            assert card_dict["triage"]["mode"] == "answer"

        # 2b. Blank command target returns ask_user/unclassifiable_command and routes once.
        blank_params = _cmd_params("   ", 3)
        blank_verdict = controls_mod.answer_native_permission(child, None, blank_params)
        assert blank_verdict.decision == "ask_user"
        assert blank_verdict.reason == "unclassifiable_command"
        published.clear()
        res_blank = await routes_hooks._settle_agy_elicitation_request(
            request=_make_req(_Prefs(), "/hooks/agy"),
            session_id=child.id,
            elicitation_id="elicit_agy_blank_1",
            params=blank_params,
            hook_started=time.monotonic(),
            hook_timeout_s=30.0,
            user_id=RESERVED_USER_LOCAL,
            conversation_store=store,  # type: ignore[arg-type]
            permission_store=None,
        )
        assert res_blank is not None and res_blank.action == "accept"
        assert len(published) == 1

        # 3a. Missing composite entry routes once.
        published.clear()
        res_no_entry = await routes_hooks._settle_agy_elicitation_request(
            request=_make_req(_Prefs(), "/hooks/agy"),
            session_id=no_entry_child.id,
            elicitation_id="elicit_agy_no_entry_1",
            params=pwd_params,
            hook_started=time.monotonic(),
            hook_timeout_s=30.0,
            user_id=RESERVED_USER_LOCAL,
            conversation_store=store,  # type: ignore[arg-type]
            permission_store=None,
        )
        assert res_no_entry is not None and len(published) == 1

        # 3b. Unreadable agent controls routes once.
        published.clear()
        res_unreadable = await routes_hooks._settle_agy_elicitation_request(
            request=_make_req(_Prefs(unreadable=True), "/hooks/agy"),
            session_id=child.id,
            elicitation_id="elicit_agy_unreadable_1",
            params=pwd_params,
            hook_started=time.monotonic(),
            hook_timeout_s=30.0,
            user_id=RESERVED_USER_LOCAL,
            conversation_store=store,  # type: ignore[arg-type]
            permission_store=None,
        )
        assert res_unreadable is not None and len(published) == 1

        # 3c. answer_native_permission raising routes once.
        with monkeypatch.context() as ctx:
            ctx.setattr(
                controls_mod,
                "answer_native_permission",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("native-boom")),
            )
            published.clear()
            res_raise = await routes_hooks._settle_agy_elicitation_request(
                request=_make_req(_Prefs(), "/hooks/agy"),
                session_id=child.id,
                elicitation_id="elicit_agy_raise_1",
                params=pwd_params,
                hook_started=time.monotonic(),
                hook_timeout_s=30.0,
                user_id=RESERVED_USER_LOCAL,
                conversation_store=store,  # type: ignore[arg-type]
                permission_store=None,
            )
            assert res_raise is not None and len(published) == 1

        # 4. Explicit deny from auto-reviewer returns decline directly with zero manual cards.
        severe_params = _cmd_params("rm -rf /", 2)
        with monkeypatch.context() as ctx:
            ctx.setattr(routes_hooks, "_agy_policy_allows_reviewer", lambda *_a, **_kw: True)
            ctx.setattr(
                pr,
                "read_owner_reviewer_settings",
                lambda *_a, **_kw: pr.ReviewerSettings(enabled=True),
            )
            ctx.setattr(
                pr,
                "answer_with_reviewer",
                AsyncMock(
                    return_value=pr.ReviewOutcome(
                        decision="block",
                        reason="Unsafe delete",
                        model="test-model",
                        latency_ms=1,
                        prompt_digest="d",
                    )
                ),
            )
            published.clear()
            res_deny = await routes_hooks._settle_agy_elicitation_request(
                request=_make_req(_Prefs(), "/hooks/agy"),
                session_id=child.id,
                elicitation_id="elicit_agy_block_1",
                params=severe_params,
                hook_started=time.monotonic(),
                hook_timeout_s=30.0,
                user_id=RESERVED_USER_LOCAL,
                conversation_store=store,  # type: ignore[arg-type]
                permission_store=None,
            )
            assert res_deny is not None and res_deny.action == "decline"
            assert published == []
    finally:
        routes_hooks.clear_agy_review_settlements()


@pytest.mark.asyncio
async def test_c3_lan_status_routing_and_all_classes_empty_unset_mixed_revoke(
    tmp_path: Path, db_uri: str, runtime_init: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify C3 LAN routing, C1..C5 empty/unset/mixed matrices, and revoke/withdrawal."""
    import httpx

    from omnigent.server import decline_guidance as guidance
    from omnigent.server.approval_card_policy import APPROVAL_CLASSES, classify_approval_class
    from omnigent.server.routes import parent_approval_preference as pref_route
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from tests.server.test_user_preferences import _preferences_app

    ws = str(tmp_path)
    alice = "alice@example.test"
    monkeypatch.setattr(session_common, "get_server_auth_provider", lambda: None)

    parent = _make_conv("parent-c3", workspace=ws)
    child = _make_conv("child-c3", parent_id="parent-c3", root_id="parent-c3", workspace=ws)
    store = _MemStore({"parent-c3": parent, "child-c3": child})
    parent_row = store.get_conversation("parent-c3")
    assert parent_row is not None

    lan_cmd = "curl -s http://192.0.2.10/status"
    base_c3_card: dict[str, object] = {
        "mode": "form",
        "message": "Agent wants to run **run_command**",
        "phase": "acp_permission",
        "policy_name": "acp_permission",
        "tool_name": "run_command",
        "command": lan_cmd,
        "cwd": ws,
        "acp_allow_once": "Allow once",
        "requestedSchema": {
            "type": "object",
            "properties": {"answer": {"type": "string", "enum": ["Allow once", "Reject"]}},
            "required": ["answer"],
        },
        "approval_class": {"code": "C3"},
    }
    assert classify_approval_class(base_c3_card) == "C3"

    class _MatrixPrefs:
        def __init__(self, doc: dict[str, object]) -> None:
            self.doc = dict(doc)

        def get_parent_approval_preference(self, _owner: str) -> dict[str, object]:
            return dict(self.doc)

    monkeypatch.setattr(approvals, "_active_root", lambda _r: True)
    monkeypatch.setattr(approvals, "_holder_is_live", lambda *_a: True)
    monkeypatch.setattr(
        approvals.StandingApprovalService,
        "resolve",
        lambda *_a: {"kinds": [approvals.APPROVAL_KIND], "exceptions": []},
    )
    monkeypatch.setattr(
        approvals.StandingApprovalService,
        "preview_resolve",
        lambda *_a: {"kinds": [approvals.APPROVAL_KIND], "exceptions": []},
    )
    monkeypatch.setattr(approvals.StandingApprovalService, "root", lambda _s, _c: parent_row)
    monkeypatch.setattr(
        guidance, "_live_policy", lambda *_a, **_kw: ("local", SimpleNamespace(degree="auto"))
    )
    monkeypatch.setattr(guidance, "_active", lambda _conv: True)
    monkeypatch.setattr(
        parent_pref,
        "_strict_policy_from_prefs",
        lambda *_a, **_kw: (SimpleNamespace(mother_first_for_children=True), {}),
    )
    monkeypatch.setattr(parent_pref, "_is_live_runner_relayed_source", lambda *_a, **_kw: True)

    all_approve = dict.fromkeys(APPROVAL_CLASSES, "approve")
    all_hr = [
        "destructive_ops",
        "external_actions",
        "secrets_credentials",
        "governance_controls",
    ]

    # 1. C3 LAN status routing under external_actions checked vs explicit [] vs advice/hidden.
    for idx, (level, hr_cats, expected_eff, expected_offer, expect_blind) in enumerate(
        (
            (
                "approve",
                ["external_actions"],
                ("advice", "high_risk_override"),
                "note_only",
                False,
            ),
            ("approve", [], ("approve", "account_level"), "answer", False),
            ("advice", [], ("advice", "account_level"), "note_only", False),
            ("hidden", [], ("hidden", "account_level"), None, True),
        )
    ):
        doc = {
            "version": 2,
            "enabled": True,
            "levels": {**all_approve, "C3": level},
            "high_risk_categories": hr_cats,
            "revision": f"rev-c3-{idx}",
            "authorization_revision": f"auth-rev-c3-{idx}",
        }
        state = SimpleNamespace(user_preferences_store=_MatrixPrefs(doc), permission_store=None)
        monkeypatch.setattr(
            orchestration, "_get_relay_auto_rotation_app_state", lambda _s, st=state: st
        )
        assert (
            parent_pref.resolve_effective_parent_level(child, parent_row, "C3", store, state)
            == expected_eff
        )  # type: ignore[arg-type]
        card = dict(base_c3_card)
        eid = f"elicit_c3_lan_{idx}"
        if expected_offer == "answer":
            assert parent_pref.eligible(child, parent_row, eid, card, store) is not None  # type: ignore[arg-type]
        else:
            assert parent_pref.eligible(child, parent_row, eid, card, store) is None  # type: ignore[arg-type]
        ticket = await approvals.prepare_offer(child.id, eid, card, store)  # type: ignore[arg-type]
        if expected_offer is None:
            assert ticket is None
            assert card.get("approval_blind") is expect_blind
        else:
            assert ticket is not None
            assert card["triage"]["mode"] == expected_offer

    # 2. C1..C5 matrix across unset v1, v1 explicit [], v1 explicit [external_actions],
    #    legacy v2 (unset high_risk), v2 explicit [], individual categories, and mixed matrix.
    def _resolve_all(doc: dict[str, object]) -> dict[str, tuple[str | None, str]]:
        state = SimpleNamespace(user_preferences_store=_MatrixPrefs(doc), permission_store=None)
        return {
            cls: parent_pref.resolve_effective_parent_level(child, parent_row, cls, store, state)  # type: ignore[arg-type]
            for cls in APPROVAL_CLASSES
        }

    assert parent_pref.resolved_high_risk_categories({"version": 1, "levels": None}) == all_hr
    assert _resolve_all(
        {"version": 1, "levels": None, "high_risk_categories": None}
    ) == dict.fromkeys(APPROVAL_CLASSES, (None, "legacy_v1"))
    assert _resolve_all(
        {"version": 1, "levels": None, "high_risk_categories": []}
    ) == dict.fromkeys(APPROVAL_CLASSES, (None, "legacy_v1"))
    v1_c3 = _resolve_all(
        {"version": 1, "levels": None, "high_risk_categories": ["external_actions"]}
    )
    assert v1_c3["C3"] == ("advice", "high_risk_override")
    assert v1_c3["C1"] == (None, "legacy_v1")

    # Legacy v2 (levels present, high_risk omitted) keeps explicit matrix with no overrides.
    assert _resolve_all({"version": 2, "enabled": True, "levels": all_approve}) == dict.fromkeys(
        APPROVAL_CLASSES, ("approve", "account_level")
    )
    assert _resolve_all(
        {"version": 2, "enabled": True, "levels": all_approve, "high_risk_categories": []}
    ) == dict.fromkeys(APPROVAL_CLASSES, ("approve", "account_level"))

    for cat, mapped_cls in (
        ("destructive_ops", "C2"),
        ("external_actions", "C3"),
        ("secrets_credentials", "C4"),
        ("governance_controls", "C5"),
    ):
        res = _resolve_all(
            {"version": 2, "enabled": True, "levels": all_approve, "high_risk_categories": [cat]}
        )
        for cls in APPROVAL_CLASSES:
            expected = (
                ("advice", "high_risk_override")
                if cls == mapped_cls
                else ("approve", "account_level")
            )
            assert res[cls] == expected

    mixed = _resolve_all(
        {
            "version": 2,
            "enabled": True,
            "levels": {
                "C1": "approve",
                "C2": "advice",
                "C3": "approve",
                "C4": "hidden",
                "C5": "approve",
            },
            "high_risk_categories": ["external_actions"],
        }
    )
    assert mixed == {
        "C1": ("approve", "account_level"),
        "C2": ("advice", "account_level"),
        "C3": ("advice", "high_risk_override"),
        "C4": ("hidden", "account_level"),
        "C5": ("approve", "account_level"),
    }

    # 3. API revoke & legacy-v1 first-time high_risk_categories withdrawal.
    app = _preferences_app(db_uri, tmp_path)
    pref_store = SqlAlchemyUserPreferencesStore(db_uri)
    withdraw_calls: list[tuple[set[str] | None, set[str]]] = []

    async def record_withdraw(
        _conv_store: object,
        owner: str,
        _rev: str,
        *,
        classes=None,
        hidden_classes=None,
    ) -> None:
        assert owner == alice
        withdraw_calls.append((set(classes) if classes else None, set(hidden_classes or ())))

    monkeypatch.setattr(pref_route, "withdraw_parent_offers", record_withdraw)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": alice},
    ) as client:
        # Legacy v1 first-time high_risk_categories PATCH must withdraw C3 pending offers.
        initial = (await client.get("/v1/me/parent-approval-preference")).json()
        assert initial["has_explicit_levels"] is False
        assert initial["has_explicit_high_risk_categories"] is False
        v1_patch = await client.patch(
            "/v1/me/parent-approval-preference",
            json={
                "high_risk_categories": ["external_actions"],
                "expected_revision": initial["revision"],
                "confirm_expansion": True,
            },
        )
        assert v1_patch.status_code == 200
        assert withdraw_calls == [({"C3"}, set())]

        # V2 all-approve with [], then full revoke hides all 5 classes & restores all 4 categories.
        v2_full = await client.patch(
            "/v1/me/parent-approval-preference",
            json={
                "levels": all_approve,
                "high_risk_categories": [],
                "expected_revision": v1_patch.json()["revision"],
                "confirm_expansion": True,
            },
        )
        assert v2_full.status_code == 200
        assert v2_full.json()["eligible_classes"] == list(APPROVAL_CLASSES)

        withdraw_calls.clear()
        revoked = await client.patch(
            "/v1/me/parent-approval-preference",
            json={
                "levels": dict.fromkeys(APPROVAL_CLASSES, "hidden"),
                "high_risk_categories": all_hr,
                "expected_revision": v2_full.json()["revision"],
            },
        )
        assert revoked.status_code == 200
        revoked_body = revoked.json()
        assert revoked_body["eligible_classes"] == []
        assert revoked_body["high_risk_categories"] == all_hr
        assert withdraw_calls == [(set(APPROVAL_CLASSES), set(APPROVAL_CLASSES))]
        assert pref_store.get_parent_approval_preference(alice)["high_risk_categories"] == all_hr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "policy_name"),
    [
        ("acp_permission", "acp_permission"),
        ("agy_permission", "agy_native_permission"),
    ],
)
async def test_agy_and_acp_duplicate_parent_answers_and_reoffer_suppression(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    policy_name: str,
) -> None:
    """Duplicate re-offers never mint a second ticket; concurrent answers resolve strictly once."""
    from omnigent.server._elicitation_registry import (
        _harness_elicitation_owners,
        _harness_elicitation_registry,
        _harness_pre_resolved_elicitations,
    )
    from omnigent.server.routes import sessions as sessions_mod

    parent = _make_conv("parent-dup")
    child = _make_conv("child-dup", parent_id="parent-dup", root_id="parent-dup")
    store = _MemStore({"parent-dup": parent, "child-dup": child})
    monkeypatch.setattr(approvals, "_active_root", lambda _r: True)
    monkeypatch.setattr(approvals, "holds_offer", lambda *_a: True)
    monkeypatch.setattr(
        approvals.StandingApprovalService,
        "resolve",
        lambda *_a: {"kinds": [approvals.APPROVAL_KIND]},
    )

    # This memory store has no app or accounts. A preceding app can leave an auth provider.
    monkeypatch.setattr(session_common, "get_server_auth_provider", lambda: None)
    monkeypatch.setattr(orchestration, "_get_relay_auto_rotation_app_state", lambda _s: None)

    def _card_params(command: str) -> dict[str, object]:
        if phase == "acp_permission":
            params = _acp_choice_params(allow_once="Allow once")
            params["command"] = command
            return params
        return {
            "mode": "form",
            "message": f"Antigravity wants to run: {command}",
            "phase": phase,
            "policy_name": policy_name,
            "tool_name": "run_command",
            "command": command,
            "cwd": "/opt/work/omnigent/project",
            "turn_id": "turn-dup",
        }

    # 1. Duplicate prepare_offer keeps old_triage; mutated command flips state to unanswered.
    reoffer_eid = f"elicit_reoffer_{phase}"
    live_params = {
        **_card_params("echo ok"),
        "triage": {
            "offer_id": f"offer-live-{phase}",
            "root_session_id": "parent-dup",
            "mode": "answer",
            "state": "offered",
        },
    }
    pending_elicitations.record_publish(
        child.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": reoffer_eid,
            "params": live_params,
        },
    )
    try:
        same_params = _card_params("echo ok")
        assert await approvals.prepare_offer(child.id, reoffer_eid, same_params, store) is None  # type: ignore[arg-type]
        assert same_params["triage"] == live_params["triage"]

        mutated_params = _card_params("echo mutated")
        assert await approvals.prepare_offer(child.id, reoffer_eid, mutated_params, store) is None  # type: ignore[arg-type]
        assert mutated_params["triage"]["state"] == "unanswered"  # type: ignore[index]
    finally:
        pending_elicitations.resolve(child.id, reoffer_eid)

    # 2. Concurrent approve and guided decline resolve strictly once via real resolver.
    orig_resolve = orchestration._resolve_elicitation_locked
    for decision in ("approve", "decline", "plain"):
        eid = f"elicit_dup_{phase}_{decision}"
        params = {
            **_card_params("git status"),
            "triage": {
                "offer_id": f"offer-{phase}-{decision}",
                "root_session_id": "parent-dup",
                "mode": "answer",
                "state": "offered",
            },
        }
        pending_elicitations.record_publish(
            child.id,
            {"type": "response.elicitation_request", "elicitation_id": eid, "params": params},
        )
        fut: asyncio.Future[ElicitationResult] | None = None
        if phase == "agy_permission":
            fut = asyncio.get_running_loop().create_future()
            _harness_elicitation_registry[eid] = fut
            _harness_elicitation_owners[eid] = child.id

        resolve_calls = 0
        runner_posts: list[tuple[str, dict[str, object]]] = []
        posted_notices: list[str | None] = []
        store.items.clear()

        async def _counting_real_resolve(
            *args: object,
            _orig: object = orig_resolve,
            **kwargs: object,
        ) -> str:
            nonlocal resolve_calls
            resolve_calls += 1
            return await _orig(*args, **kwargs)  # type: ignore[misc,no-any-return]

        async def _counting_runner_post(
            url: str,
            _posts: list[tuple[str, dict[str, object]]] = runner_posts,
            **kwargs: object,
        ) -> SimpleNamespace:
            _posts.append((url, dict(kwargs)))
            return SimpleNamespace(status_code=204, raise_for_status=lambda: None)

        async def _get_counting_runner(
            *_args: object,
            _post: object = _counting_runner_post,
            **_kwargs: object,
        ) -> SimpleNamespace:
            return SimpleNamespace(post=_post)

        async def _post_once(
            _sid: str,
            _text: str,
            _notices: list[str | None] = posted_notices,
            **kwargs: object,
        ) -> bool:
            _notices.append(kwargs.get("approval_notice_id"))  # type: ignore[arg-type]
            return True

        monkeypatch.setattr(orchestration, "_resolve_elicitation_locked", _counting_real_resolve)
        monkeypatch.setattr(sessions_mod, "_get_runner_client", _get_counting_runner)
        monkeypatch.setattr(orchestration, "_post_system_message", _post_once)
        if decision == "plain":
            answer_payload = approvals.ApprovalAnswer(decision="decline", reason="Stop here")
        elif decision == "approve":
            answer_payload = approvals.ApprovalAnswer(
                decision="approve", reason="Single-use approve"
            )
        else:
            answer_payload = approvals.ApprovalAnswer(
                decision="decline",
                reason="Single-use decline",
                decline_reason="Out of scope.",
                next_step="Inspect status only.",
            )
        try:
            r1, r2 = await asyncio.gather(
                approvals.answer(parent, child.id, eid, answer_payload, store),  # type: ignore[arg-type]
                approvals.answer(parent, child.id, eid, answer_payload, store),  # type: ignore[arg-type]
            )
            statuses = sorted(r["status"] for r in (r1, r2))
            assert statuses == ["already_resolved", "answered"]
            assert resolve_calls == 1
            if phase == "acp_permission":
                assert len(runner_posts) == 1
            else:
                assert runner_posts == []
                assert fut is not None and fut.done()
                expected_action = "accept" if decision == "approve" else "decline"
                verdict = fut.result()
                assert verdict.action == expected_action and verdict.meta is not None
                actor = verdict.meta["omnigent_answered_by"]
                assert (actor.get("decline_guidance") == "post") == (decision == "decline")
            assert pending_elicitations.lookup(eid, conversation_id=child.id) is None
            if decision == "decline":
                assert len(posted_notices) == 1 and posted_notices[0]
                guidance_codes = [
                    getattr(item.data, "code", None)
                    for _cid, batch in store.items
                    for item in batch
                    if getattr(item.data, "code", None) == "child_approval_guidance"
                ]
                assert len(guidance_codes) == 1
            else:
                assert posted_notices == []
        finally:
            _harness_elicitation_registry.pop(eid, None)
            _harness_elicitation_owners.pop(eid, None)
            _harness_pre_resolved_elicitations.pop(eid, None)
            mirror_tasks = list(approvals._mirror_tasks)
            if mirror_tasks:
                await asyncio.gather(*mirror_tasks, return_exceptions=True)
            pending_elicitations.resolve(child.id, eid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "policy_name"),
    [
        ("acp_permission", "acp_permission"),
        ("agy_permission", "agy_native_permission"),
    ],
)
async def test_agy_and_acp_section4b_redacted_advice_only_without_expanding_authority(
    tmp_path: Path,
    db_uri: str,
    runtime_init: None,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    policy_name: str,
) -> None:
    """Section 4B exclusions stay note_only/blind on AGY & ACP with redacted advice support."""
    from omnigent.runtime.c2_recoverability import C2RecoverabilityReport
    from omnigent.server import approval_advice
    from omnigent.server import decline_guidance as guidance
    from omnigent.server.approval_card_policy import (
        APPROVAL_CLASSES,
        ApprovalCardPolicy,
        resolve_class_decision,
    )
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    del runtime_init
    ws = str(tmp_path)
    monkeypatch.setattr(session_common, "get_server_auth_provider", lambda: None)

    pref_store = SqlAlchemyUserPreferencesStore(db_uri)
    initial = pref_store.get_parent_approval_preference("local")
    pref_store.update_parent_approval_preference(
        "local",
        expected_revision=initial["revision"],
        levels=dict.fromkeys(APPROVAL_CLASSES, "approve"),
        high_risk_categories=[],
    )
    parent = _make_conv(uuid4().hex, workspace=ws)
    child = _make_conv(uuid4().hex, parent_id=parent.id, root_id=parent.id, workspace=ws)
    store = SqlAlchemyConversationStore(db_uri)
    store.create_conversation(
        conversation_id=parent.id, title=parent.title, host_id=None, workspace=ws
    )
    parent_row = store.get_conversation(parent.id)
    assert parent_row is not None
    child_row = store.create_conversation(
        conversation_id=child.id,
        title=child.title,
        host_id=None,
        workspace=ws,
        parent_conversation_id=parent.id,
    )
    approvals.StandingApprovalService(store).change(
        parent_row, "grant", [approvals.APPROVAL_KIND], source="test"
    )
    app_state = SimpleNamespace(
        user_preferences_store=pref_store, permission_store=None, project_store=None
    )
    monkeypatch.setattr(approvals, "_active_root", lambda _r: True)
    monkeypatch.setattr(approvals, "_holder_is_live", lambda *_a: True)
    monkeypatch.setattr(orchestration, "_get_relay_auto_rotation_app_state", lambda _s: app_state)
    monkeypatch.setattr(
        guidance, "_live_policy", lambda *_a, **_kw: ("local", SimpleNamespace(degree="auto"))
    )
    monkeypatch.setattr(guidance, "_active", lambda _conv: True)
    monkeypatch.setattr(
        parent_pref,
        "_strict_policy_from_prefs",
        lambda *_a, **_kw: (SimpleNamespace(mother_first_for_children=True), {}),
    )
    monkeypatch.setattr(parent_pref, "_is_live_runner_relayed_source", lambda *_a, **_kw: True)

    def _raw_params(command: str, cls_code: str, **extra: object) -> dict[str, object]:
        base: dict[str, object] = (
            {**_acp_choice_params(allow_once="Allow once", cwd=ws), "command": command}
            if phase == "acp_permission"
            else {
                "mode": "form",
                "message": f"Antigravity wants to run: {command}",
                "phase": phase,
                "policy_name": policy_name,
                "tool_name": "run_command",
                "command": command,
                "cwd": ws,
                "action_description": "Run command",
            }
        )
        base["approval_class"] = {"code": cls_code}
        base.update(extra)
        return base

    secret_val = "sk" + "_test_" + "redacted_9876543210"
    secret_cmd = f"API_KEY={secret_val} curl https://example.invalid"

    # 1. C4 raw secret + c4_redacted_advice=True -> note_only + redacted advice (no decide).
    c4_advice_dec = resolve_class_decision(
        ApprovalCardPolicy(mode="simple", c4_redacted_advice=True), "C4"
    )
    c4_model = ElicitationRequestParams.model_validate(_raw_params(secret_cmd, "C4"))
    approval_advice.prepare_card_advice_for_decision(
        c4_model,
        session_id=child_row.id,
        decision=c4_advice_dec,
        conversation_store=store,
        is_async=False,
    )
    c4_params = c4_model.model_dump(mode="json", exclude_none=True)
    c4_eid = f"elicit_4b_c4_adv_{phase}"
    ticket = await approvals.prepare_offer(child_row.id, c4_eid, c4_params, store)
    assert ticket is not None
    assert c4_params["triage"]["mode"] == "note_only"
    assert c4_params["triage"]["state"] == "unanswered"
    assert c4_params["triage"]["delegation_reason"] == "c4_raw_secret_withheld"
    assert c4_params["triage"]["approve_blocked_reason"] == "c4_raw_secret_withheld"
    assert '"reason": "c4_raw_secret_withheld"' in ticket.text
    assert "[withheld: sensitive command or environment values]" in ticket.text
    assert '"cwd": null' in ticket.text
    assert '"c4_redacted": true' in ticket.text
    assert '"decision": "advise_only"' in ticket.text
    assert secret_val not in ticket.text
    pending_elicitations.record_publish(
        child_row.id,
        {"type": "response.elicitation_request", "elicitation_id": c4_eid, "params": c4_params},
    )
    try:
        assert await approvals.answer(
            parent_row,
            child_row.id,
            c4_eid,
            approvals.ApprovalAnswer(decision="approve", reason="Try approve"),
            store,
        ) == {"status": "refused", "code": "user_only"}
        assert await approvals.answer(
            parent_row,
            child_row.id,
            c4_eid,
            approvals.ApprovalAnswer(decision="decline", reason="Try decline"),
            store,
        ) == {"status": "refused", "code": "user_only"}
        passed = await approvals.answer(
            parent_row,
            child_row.id,
            c4_eid,
            approvals.ApprovalAnswer(
                decision="pass_to_user",
                reason="Escalate with redacted note",
                note=f"Avoid leaking {secret_val}",
                recommend="decline",
            ),
            store,
        )
        assert passed == {"status": "passed"}
        stored_c4 = pending_elicitations.lookup(c4_eid, conversation_id=child_row.id)
        assert stored_c4 is not None
        advice = stored_c4[1]["params"]["approval_advice"]
        assert advice["c4_redacted"] is True
        assert secret_val not in advice["explanation"]
    finally:
        pending_elicitations.resolve(child_row.id, c4_eid)

    # An explicit v2 approval level overrides the legacy simple default.
    # Exercise the hidden ceiling with the actual saved restriction in place.
    current = pref_store.get_parent_approval_preference("local")
    pref_store.update_parent_approval_preference(
        "local",
        expected_revision=current["revision"],
        levels={**current["levels"], "C4": "hidden"},
    )
    c4_blind_dec = resolve_class_decision(
        ApprovalCardPolicy(mode="simple", c4_redacted_advice=False), "C4"
    )
    assert c4_blind_dec.degree == "blind"
    assert (
        parent_pref.resolve_effective_parent_level(child_row, parent_row, "C4", store, app_state)[
            0
        ]
        == "hidden"
    )
    c4_blind_model = ElicitationRequestParams.model_validate(_raw_params(secret_cmd, "C4"))
    approval_advice.prepare_card_advice_for_decision(
        c4_blind_model,
        session_id=child_row.id,
        decision=c4_blind_dec,
        conversation_store=store,
        is_async=False,
    )
    c4_blind_params = c4_blind_model.model_dump(mode="json", exclude_none=True)
    assert c4_blind_params["approval_blind"] is True
    c4_blind_eid = f"elicit_4b_c4_blind_{phase}"
    assert (
        await approvals.prepare_offer(child_row.id, c4_blind_eid, c4_blind_params, store) is None
    )
    assert "triage" not in c4_blind_params
    pending_elicitations.record_publish(
        child_row.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": c4_blind_eid,
            "params": c4_blind_params,
        },
    )
    try:
        assert await approvals.answer(
            parent_row,
            child_row.id,
            c4_blind_eid,
            approvals.ApprovalAnswer(decision="approve", reason="Try blind approve"),
            store,
        ) == {"status": "refused", "code": "blind"}
    finally:
        pending_elicitations.resolve(child_row.id, c4_blind_eid)

    # 3. >16 KiB truncated_command, unverified C2 removal, and severe shell floor -> note_only.
    cases = (
        ("trunc", _raw_params("echo " + ("a" * 17000), "C2"), "truncated_command", False),
        (
            "c2",
            _raw_params(
                "rm -rf build_out",
                "C2",
                c2_recoverability=C2RecoverabilityReport(
                    verdict="unverified",
                    evidence_categories=(),
                    unverified_reasons=("missing_git_object",),
                    target_count=1,
                    inspected_entries=1,
                    binding=None,
                ).to_public_summary(),
            ),
            None,
            True,
        ),
        ("severe", _raw_params("rm -rf /etc/hosts", "C2"), "ineligible", False),
    )
    for tag, params, expected_reason, expect_c2_summary in cases:
        eid = f"elicit_4b_{tag}_{phase}"
        ticket = await approvals.prepare_offer(child_row.id, eid, params, store)
        assert ticket is not None
        triage = params["triage"]
        assert isinstance(triage, dict)
        assert triage["mode"] == "note_only"
        assert triage["state"] == "unanswered"
        if tag == "trunc":
            assert triage["delegation_reason"] == "truncated_command"
            assert triage["approve_blocked_reason"] == expected_reason
            assert '"reason": "truncated_command"' in ticket.text
        elif expected_reason is not None:
            assert triage["delegation_reason"] == expected_reason
        assert '"decision": "advise_only"' in ticket.text
        assert '"parent_approve_allowed": false' in ticket.text
        if expect_c2_summary:
            assert '"c2_recoverability"' in ticket.text
            assert '"missing_git_object"' in ticket.text
        pending_elicitations.record_publish(
            child_row.id,
            {"type": "response.elicitation_request", "elicitation_id": eid, "params": params},
        )
        try:
            for decision in ("approve", "decline"):
                assert await approvals.answer(
                    parent_row,
                    child_row.id,
                    eid,
                    approvals.ApprovalAnswer(decision=decision, reason="Try decide"),
                    store,
                ) == {"status": "refused", "code": "user_only"}
            assert await approvals.answer(
                parent_row,
                child_row.id,
                eid,
                approvals.ApprovalAnswer(
                    decision="pass_to_user",
                    reason="Advise only",
                    note="Please confirm manually.",
                    recommend="decline",
                ),
                store,
            ) == {"status": "passed"}
        finally:
            pending_elicitations.resolve(child_row.id, eid)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [204, 200, 503, 202, None])
async def test_only_retry_unacknowledged_runner_winner(monkeypatch, first):
    import httpx

    from omnigent.server import _elicitation_registry as registry
    from omnigent.server.routes import sessions

    child = _make_conv("child-retry", parent_id="parent", root_id="parent")
    store = _MemStore({child.id: child, "parent": _make_conv("parent")})
    eid = f"runner-retry-{first}"
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": eid,
        "params": {
            "mode": "form",
            "message": "Review command",
            "phase": "acp_permission",
            "policy_name": "acp_permission",
            "acp_allow_once": "Once",
        },
    }
    pending_elicitations.record_publish(child.id, event)
    sent = []

    async def send(_url, **kwargs):
        sent.append(kwargs["json"]["data"]["action"])
        if len(sent) == 1 and first is None:
            raise httpx.ConnectError("offline")
        return SimpleNamespace(status_code=first if len(sent) == 1 else 204)

    monkeypatch.setattr(
        sessions, "_get_runner_client", AsyncMock(return_value=SimpleNamespace(post=send))
    )

    async def answer(action):
        return await orchestration._resolve_elicitation_with_outcome(
            child.id,
            {"elicitation_id": eid, "action": action},
            None,
            store,
        )

    try:
        await answer("decline")
        store.convs[child.id] = replace(child, runner_id="another")
        await answer("accept")
        assert sent == ["decline"]
        store.convs[child.id] = child
        await asyncio.gather(answer("accept"), answer("accept"))
        assert sent == ["decline"] * (1 if first in (200, 204) else 2)
        assert registry._harness_pre_resolved_elicitations[eid].runner_acknowledged
    finally:
        registry._harness_pre_resolved_elicitations.pop(eid, None)
        pending_elicitations.resolve(child.id, eid)


def test_moved_child_mirror_revalidated_and_silently_retired(monkeypatch):
    from omnigent.server.routes._sessions import helpers

    old, new = _make_conv("previous"), _make_conv("next")
    child = replace(_make_conv("child", parent_id=old.id, root_id=old.id), kind="sub_agent")
    store = _MemStore({row.id: row for row in (child, old, new)})
    monkeypatch.setattr(
        store, "get_conversations", lambda ids: {i: store.convs.get(i) for i in ids}, raising=False
    )
    eid = "mirror-move"
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": eid,
        "params": {"message": "private", "mode": "form"},
    }
    try:
        pending_elicitations.record_publish(child.id, event)
        helpers._publish_elicitation_request_to_ancestors(store, child.id, event)
        assert pending_elicitations.count_for(old.id) == 1
        assert len(helpers._pending_elicitation_snapshot_for_session(store, old)) == 1
        store.convs[child.id] = replace(
            child, parent_conversation_id=new.id, root_conversation_id=new.id
        )
        assert helpers._pending_elicitation_snapshot_for_session(store, old) == []
        hidden = {**event, "params": {**event["params"], "approval_blind": True}}
        pending_elicitations.record_publish(child.id, hidden)
        helpers._publish_elicitation_request_to_ancestors(store, child.id, event)
        assert pending_elicitations.count_for(old.id) == 0
        assert pending_elicitations.native_resolution_for(old.id, eid) is None
        assert pending_elicitations.snapshot_for(new.id)[0]["params"]["approval_blind"]
        # An unrelated request taking the old slot is never retired with this child.
        pending_elicitations.record_publish(old.id, event)
        helpers._publish_elicitation_request_to_ancestors(store, child.id, hidden)
        assert pending_elicitations.snapshot_for(old.id) == [event]
    finally:
        for row in (old, new, child):
            pending_elicitations.resolve(row.id, eid)


def test_queued_guidance_rechecks_restrictions_before_each_claim_and_after_restore():
    from omnigent.runtime import pending_inputs

    live = True
    sid = "guard-session"
    pid = pending_inputs.record(
        sid, [], stable_id="guidance", runtime_notice=True, claim_guard=lambda: live
    )
    try:
        attempt = pending_inputs.delivery_attributes_for(sid, pid)["delivery_attempt_id"]

        def claim():
            return pending_inputs.claim_runner_input(
                sid, pid, "claim", expected_attempt_id=attempt
            )

        assert claim()
        live = False
        assert not claim()
        drained = pending_inputs.resolve(sid, pid)
        assert drained is not None
        pending_inputs.restore(sid, drained)
        assert not claim()
    finally:
        pending_inputs.resolve(sid, pid)
