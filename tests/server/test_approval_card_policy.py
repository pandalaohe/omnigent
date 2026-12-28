"""Unit and route tests for Slice 1: approval card classifier, policy, and overrides."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime import pending_elicitations
from omnigent.server.approval_card_policy import (
    APPROVAL_CARD_MODE_LABEL_KEY,
    APPROVAL_EXPIRY_DEFAULT_MINUTES,
    APPROVAL_EXPIRY_MAX_MINUTES,
    APPROVAL_EXPIRY_MIN_MINUTES,
    ApprovalCardPolicy,
    ProjectApprovalPolicyOverride,
    apply_project_override,
    classify_approval_class,
    resolve_approval_policy,
    resolve_class_decision,
    resolve_session_approval_policy,
    validate_approval_policy_write,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.child_approvals import _effective_offer_mode
from omnigent.server.routes.project_settings import (
    _apply_patch,
    _SettingsPatch,
    validate_project_orchestration,
)
from omnigent.server.routes.sessions.routes_elicitations import register_elicitations_routes
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.server.user_preferences_store import (
    SqlAlchemyUserPreferencesStore,
    UserPreferencesValidationError,
    read_approval_card_policy,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


class _HeaderAuth(AuthProvider):
    def get_user_id(self, request) -> str | None:
        return request.headers.get("x-test-user")


def test_classifier_returns_none_for_non_permission_cards() -> None:
    assert classify_approval_class({"ask_user_question": {"questions": []}}) is None
    assert classify_approval_class({"async_kind": "question", "phase": "async_question"}) is None
    assert classify_approval_class({"tool_name": "AskUserQuestion"}) is None
    assert classify_approval_class({"tool_name": "ExitPlanMode"}) is None
    assert (
        classify_approval_class(
            {
                "phase": "pi_extension_ui",
                "policy_name": "pi_native_extension_ui",
                "ask_user_question": {"questions": []},
                "pi_extension_ui": {"method": "select", "title": "Pick one"},
            }
        )
        is None
    )


def test_classifier_detects_pi_approval_declarations_and_confirm() -> None:
    assert (
        classify_approval_class(
            {
                "phase": "pi_extension_ui",
                "policy_name": "pi_native_extension_ui",
                "ask_user_question": {"questions": []},
                "approval": {"scope": "once", "action": "shell", "command": "rm -rf build"},
            }
        )
        == "C2"
    )
    assert (
        classify_approval_class(
            {
                "phase": "pi_extension_ui",
                "policy_name": "pi_native_extension_ui",
                "pi_extension_ui": {"method": "confirm", "title": "Proceed?"},
            }
        )
        == "C1"
    )


def test_classifier_c5_governance_priority() -> None:
    assert classify_approval_class({"tool_name": "mcp__omnigent__sys_host_restart"}) == "C5"
    assert classify_approval_class({"tool_name": "sys_standing_approval"}) == "C5"
    assert classify_approval_class({"policy_name": "instruction_update"}) == "C5"
    assert (
        classify_approval_class(
            {"tool_name": "Read", "terminal_access_owner": "alice"},
            tool_input={"file_path": "/opt/work/project/.env"},
        )
        == "C5"
    )


def test_classifier_c4_secrets_and_safe_env_templates() -> None:
    assert (
        classify_approval_class(
            {"tool_name": "Read"}, tool_input={"file_path": "/repo/.env.local"}
        )
        == "C4"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Read"}, tool_input={"file_path": "/repo/.env.example"}
        )
        == "C1"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Read"}, tool_input={"file_path": "/opt/work/project/.ssh/id_rsa"}
        )
        == "C4"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Read"}, tool_input={"file_path": "/vault/notes.secret.md"}
        )
        == "C4"
    )
    assert (
        classify_approval_class({"tool_name": "Bash"}, tool_input={"command": "gh auth token"})
        == "C4"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Bash"},
            tool_input={"command": f"echo {'sk'}-abcdef0123456789abcd"},
        )
        == "C4"
    )


def test_classifier_c3_external_vs_localhost() -> None:
    assert (
        classify_approval_class(
            {"tool_name": "Bash"}, tool_input={"command": "git push origin main"}
        )
        == "C3"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Bash"}, tool_input={"command": "git -C /opt/work/repo push origin main"}
        )
        == "C3"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Bash"},
            tool_input={"command": "git -C /opt/work/repo push --force origin main"},
        )
        == "C3"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Bash"},
            tool_input={"command": "curl -X POST https://api.github.com/repos"},
        )
        == "C3"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Bash"},
            tool_input={"command": "curl http://127.0.0.1:8787/health"},
        )
        == "C1"
    )
    assert (
        classify_approval_class({"phase": "mcp_elicitation", "url": "https://oauth.example.com"})
        == "C3"
    )


def test_classifier_c2_destructive_and_oversized_shell() -> None:
    assert (
        classify_approval_class({"tool_name": "Bash"}, tool_input={"command": "rm -rf /tmp/out"})
        == "C2"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Bash"}, tool_input={"command": "git reset --hard HEAD~1"}
        )
        == "C2"
    )
    assert classify_approval_class({"grant_root": True, "tool_name": "fileChange"}) == "C2"
    long_cmd = "echo " + ("a" * 17000)
    assert classify_approval_class({"tool_name": "Bash"}, tool_input={"command": long_cmd}) == "C2"


def test_classifier_c1_routine_operations() -> None:
    assert classify_approval_class({"tool_name": "Read"}, tool_input={"file_path": "."}) == "C1"
    assert (
        classify_approval_class(
            {"tool_name": "Bash"}, tool_input={"command": "pytest tests/server/test_foo.py -q"}
        )
        == "C1"
    )


_ACP_PATH_SCRIPT = "from pathlib import Path\nbase = Path('.')\nresult = base / 'report.json'"
_ACP_PATH_HEREDOC = f"python3 - <<'PY'\n{_ACP_PATH_SCRIPT}\nPY"
_ACP_COMPOUND_HEREDOC = r"""set -e
RUN_DIR=/work/project/tmp/run
PY=/work/project/.venv/bin/python
python3 tools/select.py --plan > "$RUN_DIR/selection.json"
PYTHONPATH="$PWD/src" "$PY" - "$RUN_DIR" <<'PY'
import json, pathlib, sys
from reports import summarize

directory = pathlib.Path(sys.argv[1])
selection = json.loads((directory / "selection.json").read_text())
metadata = json.loads((directory / "metadata.json").read_text())
previous = json.loads((directory / "previous.json").read_text())
files = sorted(set(selection["files"]) | set(previous["files"]))
print("notes:", [note for note in metadata.get("notes", []) if "record" in note])
if files:
    (directory / "files.txt").write_text("\n".join(files) + "\n")
groups = summarize(files)
(directory / "first.txt").write_text("\n".join(groups[0]))
(directory / "second.txt").write_text("\n".join(groups[1]))
(directory / "third.txt").write_text("\n".join(groups[2]))
PY"""
_ACP_REPORT_HEREDOC = """python3 - <<'PY'
import json, pathlib
directory = pathlib.Path("/work/project/tmp/run")
copy = directory / "copy"
report = json.loads((copy / "reports/result.json").read_text())
for key in ["status", "files"]:
    print(f"{key}: {report.get(key)}")
print("sections:", [(row.get("status"), row.get("files")) for row in report.get("sections", [])])
PY"""
_ACP_REPORT_WALK_HEREDOC = (
    _ACP_REPORT_HEREDOC.removesuffix("PY")
    + """\
for path in sorted((copy / "reports").rglob("result.json")):
    print("record:", path, json.loads(path.read_text()).get("status"))
PY"""
)
_ACP_CARD = {
    "phase": "acp_permission",
    "policy_name": "acp_permission",
    "tool_name": "run_command",
}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell command syntax")
@pytest.mark.parametrize(
    "command",
    [
        _ACP_PATH_HEREDOC,
        _ACP_PATH_HEREDOC.replace(" / ", "/"),
        _ACP_PATH_HEREDOC.replace("\nbase =", "; base =").replace("\nresult =", "; result ="),
        _ACP_PATH_HEREDOC.replace("base / 'report.json'", "(base /\n    'report.json')"),
        _ACP_PATH_HEREDOC.replace("result", "résultat"),
        _ACP_PATH_HEREDOC.replace("\nbase", "\nimport json\nbase").replace(
            "\nPY", "\ndata = json.loads((base / 'summary.json').read_text(encoding='utf-8'))\nPY"
        ),
        'python3 -c \'from pathlib import Path; base = Path("."); result = base / "report.json"\'',
    ],
    ids=[
        "heredoc",
        "compact",
        "semicolon",
        "multiline-expression",
        "unicode",
        "json-read",
        "inline",
    ],
)
def test_acp_classifier_treats_python_division_as_an_operator(command: str) -> None:
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(
        executor_factory=lambda: None, harness_label="ACP", startup_source="acp"
    )
    params = adapter._permission_card(
        "Run a command", {"CommandLine": command, "command": command, "Cwd": "/opt/work/project"}
    )
    assert classify_approval_class(params) == "C1"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell and path syntax")
@pytest.mark.parametrize(
    ("command", "extra", "expected"),
    [
        ("ls /", {}, "C2"),
        ('ls "/"', {}, "C2"),
        ("rm -rf /", {}, "C2"),
        ("touch /etc/example.conf", {}, "C2"),
        ("sh - <<'PY'\nprintf '%s' / report.json\nPY", {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("<<'PY'", "<<PY"), {}, "C2"),
        (_ACP_PATH_HEREDOC.removesuffix("PY"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("'report.json'", "'report.json"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("'report.json'", "name"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("base = Path('.')", "base = make_object()"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("\nresult", "\nbase = 'text'\nresult"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("python3 -", '"$INTERPRETER" -'), {}, "C2"),
        ("printf '%s' \\\n" + _ACP_REPORT_HEREDOC, {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("\nPY", "\nresult.unlink()\nPY"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("Path('.')", "Path('/var', 'db')"), {}, "C2"),
        (
            _ACP_PATH_HEREDOC.replace("Path('.')", "Path('/var')").replace(
                "'report.json'", "'db'"
            ),
            {},
            "C2",
        ),
        (
            _ACP_PATH_HEREDOC.replace("base / 'report.json'", "(Path('/var') / '.')/'db'"),
            {},
            "C2",
        ),
        (
            _ACP_COMPOUND_HEREDOC.replace("RUN_DIR=/work/project/tmp/run", "RUN_DIR=/var").replace(
                '(directory / "selection.json")', '(directory / "db/selection.json")'
            ),
            {},
            "C2",
        ),
        (_ACP_COMPOUND_HEREDOC.replace('"$RUN_DIR" <<', '"$UNKNOWN" <<'), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("'report.json'", "'../report.json'"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("\nPY", "\nroot = '/'\nPY"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("\nPY", "\nroot = Path('/')\nPY"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("\nPY", "\nroot = Path('/etc')\nPY"), {}, "C2"),
        (_ACP_PATH_HEREDOC + "\nrm -rf /etc/example", {}, "C2"),
        ("rm -rf tmp/old\n" + _ACP_COMPOUND_HEREDOC, {}, "C2"),
        ("echo check >/etc/example.conf\n" + _ACP_COMPOUND_HEREDOC, {}, "C2"),
        ("echo /\n" + _ACP_COMPOUND_HEREDOC, {}, "C2"),
        (_ACP_COMPOUND_HEREDOC.replace("PY=/work/project/.venv/bin/python", "PY=sh"), {}, "C2"),
        (_ACP_COMPOUND_HEREDOC.replace("RUN_DIR=/work/project/tmp/run", "RUN_DIR=/"), {}, "C2"),
        (_ACP_COMPOUND_HEREDOC.replace("<<'PY'", "<<PY"), {}, "C2"),
        (_ACP_PATH_HEREDOC.replace("- <<", "- > /etc/example.conf <<"), {}, "C2"),
        (_ACP_PATH_HEREDOC, {"file_edit": {"path": "/"}}, "C2"),
        (_ACP_PATH_HEREDOC, {"command": "ls /"}, "C2"),
        (_ACP_PATH_HEREDOC, {"grant_root": True}, "C2"),
        (_ACP_PATH_HEREDOC, {"command": None}, "C2"),
        (_ACP_PATH_HEREDOC, {"cwd": "/etc"}, "C2"),
        (_ACP_PATH_HEREDOC, {"cwd": "relative/workspace"}, "C2"),
        (_ACP_PATH_HEREDOC, {"tool_input": {"CommandLine": _ACP_PATH_HEREDOC}}, "C2"),
        (
            _ACP_PATH_HEREDOC,
            {"phase": "pre_tool_use", "policy_name": "claude_native_permission"},
            "C2",
        ),
        (_ACP_PATH_HEREDOC + "\ngit push origin main", {}, "C3"),
        (_ACP_PATH_HEREDOC.replace("\nPY", "\nprivate = base / '.env'\nPY"), {}, "C4"),
        (_ACP_PATH_HEREDOC + "\ncat .env", {"host_restart": {}}, "C5"),
    ],
)
def test_acp_classifier_preserves_other_risk_evidence(
    command: str, extra: dict, expected: str
) -> None:
    assert (
        classify_approval_class(
            _ACP_CARD
            | {
                "command": command,
                "tool_input": {"CommandLine": command, "Cwd": "/opt/work/project"},
            }
            | extra
        )
        == expected
    )


@pytest.mark.parametrize(
    ("class_code", "degree", "mode"),
    [("C1", "advise", "note_only"), ("C2", "advise", "note_only"), ("C2", "auto", "answer")],
)
def test_acp_offer_mode_honors_existing_policy(class_code: str, degree: str, mode: str) -> None:
    assert (
        _effective_offer_mode(
            _ACP_CARD
            | {
                "command": _ACP_PATH_HEREDOC,
                "approval_class": {"code": class_code},
                "approval_policy_degree": degree,
            }
        )
        == mode
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell and path syntax")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "operators", "cwd", "code", "degree", "offer"),
    [
        (_ACP_COMPOUND_HEREDOC, 7, "/work/project", "C1", "auto", "answer"),
        (_ACP_REPORT_WALK_HEREDOC, 3, "/work/project", "C1", "auto", "answer"),
        (_ACP_REPORT_HEREDOC, 2, "/work/project", "C1", "auto", "answer"),
        (_ACP_PATH_HEREDOC, 1, "/etc", "C2", "advise", "note_only"),
        (
            _ACP_REPORT_HEREDOC.removesuffix("PY") + "#" + "x" * 4100 + "\nPY",
            2,
            "/work/project",
            "C2",
            "advise",
            "note_only",
        ),
    ],
    ids=["compound-seven", "report-walk-three", "report-two", "critical-cwd", "truncated-copy"],
)
async def test_acp_path_operator_card_is_classified_on_publish(
    command: str, operators: int, cwd: str, code: str, degree: str, offer: str
) -> None:
    from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )

    assert command.count(" / ") == operators
    adapter = ExecutorAdapter(
        executor_factory=lambda: None, harness_label="ACP", startup_source="acp"
    )
    executor = AcpExecutor(AcpAgentConfig(command="unused"))
    executor._elicitation_choice_handler = adapter._stable_elicitation_choice_handler
    session_id = str(uuid.uuid4())

    async def elicit(eligibility_id, params):
        published = asyncio.Event()
        task = asyncio.create_task(
            _publish_and_wait_for_harness_elicitation(
                None,
                session_id=session_id,
                params=params,
                timeout_s=30,
                elicitation_id=eligibility_id,
                published=published,
            )
        )
        try:
            await asyncio.wait_for(published.wait(), 5)
            pending = pending_elicitations.lookup(eligibility_id, conversation_id=session_id)
            assert pending is not None
            card = pending[1]["params"]
            assert card["tool_name"] == "Run a command"
            assert card["approval_class"]["code"] == code
            assert card["approval_policy_degree"] == degree
            assert _effective_offer_mode(card) == offer
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            pending_elicitations.resolve(session_id, eligibility_id)
        return ElicitationResult(action="decline")

    adapter._current_ctx = SimpleNamespace(elicit=elicit, cancelled=asyncio.Event())
    assert await executor._decide_permission(
        {
            "toolCall": {
                "title": "Run a command",
                "kind": "execute",
                "rawInput": {"CommandLine": command, "Cwd": cwd},
            },
            "options": [
                {"optionId": "once", "name": "Allow", "kind": "allow_once"},
                {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
            ],
        }
    ) == (False, None)


def test_simple_defaults_and_j1_c4_redacted_toggle() -> None:
    policy = ApprovalCardPolicy()
    assert policy.mode == "simple"
    assert policy.timeout_minutes == APPROVAL_EXPIRY_DEFAULT_MINUTES == 60
    assert policy.async_approvals is True
    assert policy.stop_turn is True
    assert policy.mother_first_for_children is True
    assert policy.advice_source == "session_explanation"
    assert policy.c4_redacted_advice is False

    d1 = resolve_class_decision(policy, "C1")
    d2 = resolve_class_decision(policy, "C2")
    d3 = resolve_class_decision(policy, "C3")
    d4 = resolve_class_decision(policy, "C4")
    d5 = resolve_class_decision(policy, "C5")
    assert d1.degree == "auto"
    assert d2.degree == "advise"
    assert d3.degree == "advise"
    assert d4.degree == "blind"
    assert d4.effective_advice_source == "off"
    assert d4.mother_first_for_children is False
    assert d4.c4_redacted is False
    assert d5.degree == "advise"
    assert all(d.timeout_action == "deny" and d.timeout_s == 3600.0 for d in (d1, d2, d3, d4, d5))

    with_c4_redacted = ApprovalCardPolicy(c4_redacted_advice=True)
    d4_redacted = resolve_class_decision(with_c4_redacted, "C4")
    assert d4_redacted.degree == "advise"
    assert d4_redacted.c4_redacted is True
    assert d4_redacted.effective_advice_source == "session_explanation"
    assert d4_redacted.mother_first_for_children is True


def test_hard_locks_and_j2_timeout_approve_for_c1_to_c3() -> None:
    for cls in ("C4", "C5"):
        with pytest.raises(ValueError, match="cannot be set to auto-handle"):
            validate_approval_policy_write(
                {"mode": "advanced", "classes": {cls: {"degree": "auto"}}}
            )
        with pytest.raises(ValueError, match="cannot be set to approve on timeout"):
            validate_approval_policy_write(
                {
                    "mode": "advanced",
                    "classes": {cls: {"degree": "advise", "timeoutAction": "approve"}},
                }
            )
        with pytest.raises(ValueError):
            ProjectApprovalPolicyOverride.model_validate(
                {"follow_account": False, "classes": {cls: {"degree": "auto"}}}
            )

    # Corrupt stored policy still gets clamped safely on lenient read.
    corrupt = ApprovalCardPolicy.model_validate(
        {
            "mode": "advanced",
            "timeout_minutes": 99999,
            "classes": {
                "C1": {"degree": "auto", "timeout_action": "approve"},
                "C2": {"degree": "advise", "timeout_action": "approve"},
                "C3": {"degree": "advise", "timeout_action": "approve"},
                "C4": {"degree": "auto", "timeout_action": "approve"},
                "C5": {"degree": "auto", "timeout_action": "approve"},
            },
        }
    )
    assert corrupt.timeout_minutes == APPROVAL_EXPIRY_MAX_MINUTES
    for cls in ("C1", "C2", "C3"):
        assert resolve_class_decision(corrupt, cls).timeout_action == "approve"  # type: ignore[arg-type]
    for cls in ("C4", "C5"):
        res = resolve_class_decision(corrupt, cls)  # type: ignore[arg-type]
        assert res.degree == "advise"
        assert res.timeout_action == "deny"


def test_session_mode_tighten_only_and_project_override(db_uri: str) -> None:
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    convs = SqlAlchemyConversationStore(db_uri)

    project = projects.create(str(uuid.uuid4()), "Test", RESERVED_USER_LOCAL, config={})
    projects.update(
        project.id,
        config={
            "orchestration": {
                "approval_policy": {
                    "follow_account": False,
                    "mode": "advanced",
                    "timeout_minutes": APPROVAL_EXPIRY_MIN_MINUTES,
                    "mother_first_for_children": False,
                    "classes": {
                        "C1": {"degree": "auto", "timeout_action": "approve"},
                        "C2": {"degree": "advise", "timeout_action": "keep_waiting"},
                    },
                }
            }
        },
        user_id=RESERVED_USER_LOCAL,
    )
    stored_project = projects.get(project.id, user_id=RESERVED_USER_LOCAL)
    assert stored_project is not None
    validate_project_orchestration(stored_project.config["orchestration"])

    conv_id = str(uuid.uuid4())
    conv = convs.create_conversation(
        conversation_id=conv_id,
        title="Session",
        project_id=project.id,
        project_admission="inherit",
    )
    convs.set_labels(conv.id, {APPROVAL_CARD_MODE_LABEL_KEY: "advise_only"})

    resolved_policy, session_mode, _owner = resolve_session_approval_policy(
        conv.id,
        conversation_store=convs,
        permission_store=None,
        auth_provider=None,
        user_preferences_store=prefs,
        project_store=projects,
    )
    assert session_mode == "advise_only"
    assert resolved_policy.mother_first_for_children is False

    c1 = resolve_class_decision(resolved_policy, "C1", session_mode=session_mode)
    assert c1.degree == "advise"
    assert c1.timeout_action == "deny"
    c2 = resolve_class_decision(resolved_policy, "C2", session_mode=session_mode)
    assert c2.timeout_action == "keep_waiting"
    assert c2.timeout_s == 86400.0
    c4 = resolve_class_decision(resolved_policy, "C4", session_mode=session_mode)
    assert c4.degree == "blind"

    c1_blind = resolve_class_decision(resolved_policy, "C1", session_mode="blind_all")
    assert c1_blind.degree == "blind"
    assert c1_blind.effective_advice_source == "off"
    assert c1_blind.mother_first_for_children is False

    # _apply_patch sets and clears orchestration.approval_policy cleanly.
    patched_cfg, named = _apply_patch(
        {},
        _SettingsPatch.model_validate(
            {
                "expected_revision": "r1",
                "orchestration": {
                    "approval_policy": {
                        "follow_account": False,
                        "timeout_minutes": 90,
                    }
                },
            }
        ),
    )
    assert "orchestration.approval_policy" in named
    assert patched_cfg["orchestration"]["approval_policy"]["timeout_minutes"] == 90
    cleared_cfg, cleared_named = _apply_patch(
        patched_cfg,
        _SettingsPatch.model_validate(
            {
                "expected_revision": "r2",
                "orchestration": {"approval_policy": {"follow_account": True}},
            }
        ),
    )
    assert "orchestration.approval_policy" in cleared_named
    assert "orchestration" not in cleared_cfg

    # follow_account=True ignores stored project field overrides cleanly.
    followed = apply_project_override(
        ApprovalCardPolicy(timeout_minutes=90),
        {"follow_account": True, "timeout_minutes": 30},
    )
    assert followed.timeout_minutes == 90
    assert resolve_approval_policy(prefs, RESERVED_USER_LOCAL).timeout_minutes == 60


def test_user_preferences_store_persists_and_validates_policy(db_uri: str) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        "alice@example.com",
        "approval_timeout",
        {
            "timeoutMinutes": 120,
            "policy": {
                "mode": "advanced",
                "timeoutMinutes": 120,
                "motherFirstForChildren": False,
                "adviceSource": "model",
                "c4RedactedAdvice": True,
                "classes": {
                    "C1": {
                        "degree": "auto",
                        "adviceSource": "inherit",
                        "timeoutAction": "approve",
                    },
                    "C2": {
                        "degree": "advise",
                        "adviceSource": "session_explanation",
                        "timeoutAction": "approve",
                    },
                    "C4": {"degree": "advise", "adviceSource": "model", "timeoutAction": "deny"},
                },
            },
        },
    )
    loaded = read_approval_card_policy(store, "alice@example.com")
    assert loaded.timeout_minutes == 120
    assert loaded.mother_first_for_children is False
    assert loaded.advice_source == "model"
    assert loaded.effective_class_rule("C2").timeout_action == "approve"
    assert loaded.effective_class_rule("C4").degree == "advise"

    with pytest.raises(UserPreferencesValidationError):
        store.patch_namespace(
            "alice@example.com",
            "approval_timeout",
            {"policy": {"mode": "advanced", "classes": {"C5": {"degree": "auto"}}}},
        )


@pytest.mark.asyncio
async def test_session_approval_card_mode_route_blocks_runner_and_exposes_metadata(
    db_uri: str, tmp_path: Path
) -> None:
    convs = SqlAlchemyConversationStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    conv = convs.create_conversation(
        conversation_id=str(uuid.uuid4()),
        title="T",
        runner_id="runner-1",
    )

    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _on_omnigent_error(_request, exc: OmnigentError):
        status_code = 403 if exc.code == ErrorCode.FORBIDDEN else 400
        return JSONResponse({"detail": exc.message}, status_code=status_code)

    register_elicitations_routes(
        app,  # type: ignore[arg-type]
        conversation_store=convs,
        agent_store=agents,
        auth_provider=_HeaderAuth(),
        runner_tunnel_tokens=frozenset({"tok-runner-1"}),
    )

    params = ElicitationRequestParams(
        mode="form",
        message="Run rm",
        phase="pre_tool_use",
        policy_name="claude_native_permission",
        approval_class={"code": "C2", "key": "destructive", "hard_locked_no_auto": False},
        approval_advice={"status": "ready", "source": "session_explanation", "reason": "Cleanup"},
        approval_expiry={"expires_at": 1700003600, "timeout_s": 3600, "timeout_action": "deny"},
        approval_blind=False,
    )
    pending_elicitations.record_publish(
        conv.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_1",
            "params": params.model_dump(exclude_none=True),
        },
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            runner_resp = await client.patch(
                f"/sessions/{conv.id}/approval-card-mode",
                headers={"x-test-user": "alice", RUNNER_TUNNEL_TOKEN_HEADER: "tok-runner-1"},
                json={"mode": "advise_only"},
            )
            assert runner_resp.status_code == 403

            ok_resp = await client.patch(
                f"/sessions/{conv.id}/approval-card-mode",
                headers={"x-test-user": "alice"},
                json={"mode": "blind_all"},
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json() == {"session_id": conv.id, "mode": "blind_all"}
            stored_after_set = convs.get_conversation(conv.id)
            assert stored_after_set is not None
            assert stored_after_set.labels[APPROVAL_CARD_MODE_LABEL_KEY] == "blind_all"

            clear_resp = await client.patch(
                f"/sessions/{conv.id}/approval-card-mode",
                headers={"x-test-user": "alice"},
                json={"mode": "inherit"},
            )
            assert clear_resp.status_code == 200
            stored_after_clear = convs.get_conversation(conv.id)
            assert stored_after_clear is not None
            assert stored_after_clear.labels.get(APPROVAL_CARD_MODE_LABEL_KEY, "") == ""

            get_resp = await client.get(
                f"/sessions/{conv.id}/elicitations/elicit_1",
                headers={"x-test-user": "alice"},
            )
            assert get_resp.status_code == 200
            body = get_resp.json()
            assert body["approval_class"]["code"] == "C2"
            assert body["approval_advice"]["reason"] == "Cleanup"
            assert body["approval_expiry"]["timeout_action"] == "deny"
            assert body["approval_blind"] is False
    finally:
        pending_elicitations.resolve(conv.id, "elicit_1")


def test_classifier_c4_prefixed_env_credential_uri_printenv_and_benign_c1() -> None:
    # Build synthetic secret values at runtime so no secret literals appear in source.
    fake_tok = "tok" + "_val_" + "9876543210"
    fake_pw = "pw" + "_val_" + "abcdef"
    assert (
        classify_approval_class({"tool_name": "Bash", "command": f"MY_API_KEY={fake_tok} run"})
        == "C4"
    )
    assert (
        classify_approval_class({"tool_name": "Bash", "command": f"DB_PASSWORD={fake_pw} migrate"})
        == "C4"
    )
    assert (
        classify_approval_class(
            {"tool_name": "Bash", "command": f"curl postgres://app:{fake_pw}@db.example.invalid/x"}
        )
        == "C4"
    )
    assert (
        classify_approval_class({"tool_name": "Bash", "command": "printenv SECRET_TOKEN"}) == "C4"
    )
    assert classify_approval_class({"tool_name": "Bash", "command": "printenv"}) == "C4"
    assert classify_approval_class({"tool_name": "Bash", "command": "printenv -0"}) == "C4"
    assert classify_approval_class({"tool_name": "Bash", "command": "env -0"}) == "C4"
    assert classify_approval_class({"tool_name": "Bash", "command": "env --null"}) == "C4"
    assert classify_approval_class({"tool_name": "Bash", "command": "env -i"}) == "C4"
    assert classify_approval_class({"tool_name": "Bash", "command": "env -- FOO=bar"}) == "C4"
    assert classify_approval_class({"tool_name": "Bash", "command": "env -uFOO"}) == "C4"
    assert classify_approval_class({"tool_name": "Bash", "command": "env -iu FOO"}) == "C4"
    assert classify_approval_class({"tool_name": "Bash", "command": "env -S 'FOO=1'"}) == "C4"
    assert (
        classify_approval_class(
            {"tool_name": "Bash", "command": f"ssh://ops:{fake_pw}@host.example.invalid"}
        )
        == "C4"
    )
    assert classify_approval_class({"tool_name": "Bash", "command": "cat .env"}) == "C4"
    # Benign metadata commands stay C1.
    assert (
        classify_approval_class(
            {"tool_name": "Bash", "command": "env NODE_ENV=production npm test"}
        )
        == "C1"
    )
    assert classify_approval_class({"tool_name": "Bash", "command": "env -S 'npm test'"}) == "C1"
    assert classify_approval_class({"tool_name": "Bash", "command": "env -- npm test"}) == "C1"
    assert (
        classify_approval_class({"tool_name": "Bash", "command": "NODE_ENV=production npm test"})
        == "C1"
    )
    assert classify_approval_class({"tool_name": "Bash", "command": "python --version"}) == "C1"
    assert classify_approval_class({"tool_name": "Bash", "command": "git status"}) == "C1"


def test_c4_redaction_scrubs_credential_uri() -> None:
    from omnigent.runtime.pending_elicitations import redact_for_c4_text

    fake_pw = "pw" + "_secret_" + "xyz"
    scrubbed = redact_for_c4_text(f"connect postgres://reader:{fake_pw}@db.example.invalid/app")
    assert fake_pw not in scrubbed
    assert "postgres://reader:[REDACTED]@db.example.invalid/app" in scrubbed
    ssh_scrubbed = redact_for_c4_text(f"ssh://ops:{fake_pw}@host.example.invalid/repo")
    assert fake_pw not in ssh_scrubbed
    assert "ssh://ops:[REDACTED]@host.example.invalid/repo" in ssh_scrubbed


def test_c5_owner_only_and_delegable_project_governance_partition() -> None:
    from omnigent.server.approval_card_policy import (
        DELEGABLE_PROJECT_GOVERNANCE_TOOLS,
        OWNER_ONLY_GOVERNANCE_TOOLS,
        USER_ONLY_TOOLS,
    )

    assert OWNER_ONLY_GOVERNANCE_TOOLS | DELEGABLE_PROJECT_GOVERNANCE_TOOLS == USER_ONLY_TOOLS
    assert OWNER_ONLY_GOVERNANCE_TOOLS.isdisjoint(DELEGABLE_PROJECT_GOVERNANCE_TOOLS)
    assert "sys_scheduled_task_create" in DELEGABLE_PROJECT_GOVERNANCE_TOOLS
    for owner_tool in (
        "sys_standing_approval",
        "sys_add_policy",
        "sys_host_restart",
        "sys_instruction_layer_update",
        "sys_update_project_settings",
    ):
        assert owner_tool in OWNER_ONLY_GOVERNANCE_TOOLS


def test_extract_paths_supports_target_file_and_absolute_path() -> None:
    assert (
        classify_approval_class(
            {
                "phase": "acp_permission",
                "policy_name": "acp_permission",
                "tool_name": "write_to_file",
                "tool_input": {"TargetFile": "/etc/tmp-review/review.md"},
            }
        )
        == "C2"
    )
    assert (
        classify_approval_class(
            {
                "phase": "acp_permission",
                "policy_name": "acp_permission",
                "tool_name": "view_file",
                "tool_input": {"AbsolutePath": "/opt/work/project/.env"},
            }
        )
        == "C4"
    )
