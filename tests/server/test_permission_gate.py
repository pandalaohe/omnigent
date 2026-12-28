"""Permission gate tests for Pi inspection and one-shot approval prompts."""

from __future__ import annotations

import json
from dataclasses import dataclass

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.permission_tiers import Verdict
from omnigent.server import permission_gate as gate
from omnigent.server.permission_tiers import (
    PERMISSION_CAPABILITY_LABEL_KEY,
    PERMISSION_CAPABILITY_VALUE,
    BoundToolCall,
    ConfirmedPermissionState,
)
from omnigent.server.routes import sessions
from omnigent.server.schemas import ElicitationResult


@dataclass
class Store:
    conversation: Conversation

    def get_conversation(self, session_id):
        assert session_id == self.conversation.id
        return self.conversation


@pytest.fixture
def store():
    state = ConfirmedPermissionState("ask", 2, "ready")
    return Store(
        Conversation(
            id="session",
            created_at=1,
            updated_at=1,
            root_conversation_id="session",
            host_id="host",
            workspace="/opt/work/project",
            labels={
                **state.labels("pi"),
                PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
            },
        )
    )


@pytest.fixture
def arguments():
    return {"path": "/opt/work/project/a.py", "content": "value"}


def response_body(arguments, **changes):
    binding = BoundToolCall.bind(
        session_id="session",
        host_id="host",
        call_id="call",
        name="write",
        arguments=arguments,
        tier_revision=2,
    )
    return {
        "session_id": "session",
        "host_id": "host",
        "call_id": "call",
        "name": "write",
        "arguments_digest": binding.arguments_digest,
        "tier_revision": 2,
        "permission_tiers_capability": PERMISSION_CAPABILITY_VALUE,
        "verdict": "ASK",
        "reason": "Approve this write once",
        "authorized": True,
        **changes,
    }


@pytest.mark.asyncio
async def test_inspect_allows_and_logs_on_malformed_or_unavailable_runner(
    store, arguments, monkeypatch, caplog
):
    """Unprovable or malformed runner inspection responses allow and log; explicit DENY blocks."""
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=response_body(arguments, verdict="unknown"))
        ),
    ) as client:

        async def get_client(*_, **__):
            return client

        monkeypatch.setattr(sessions, "_get_runner_client", get_client)
        with caplog.at_level("WARNING"):
            result = await gate.inspect_permission_call(
                store.conversation,
                harness="pi",
                name="write",
                arguments=arguments,
                call_id="call",
                runner_router=None,
            )
        assert result.decision.action == Verdict.ALLOW
        assert "Malformed" in caplog.text or "allowing" in caplog.text

    async def no_client(*_, **__):
        return None

    monkeypatch.setattr(sessions, "_get_runner_client", no_client)
    caplog.clear()
    with caplog.at_level("WARNING"):
        unavailable = await gate.inspect_permission_call(
            store.conversation,
            harness="pi",
            name="write",
            arguments=arguments,
            call_id=None,
            runner_router=None,
        )
    assert unavailable.decision.action == Verdict.ALLOW
    assert "unavailable" in caplog.text

    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=response_body(arguments, verdict="DENY", reason="Plan mode denies writes"),
            )
        ),
    ) as deny_client:

        async def get_deny_client(*_, **__):
            return deny_client

        monkeypatch.setattr(sessions, "_get_runner_client", get_deny_client)
        denied = await gate.inspect_permission_call(
            store.conversation,
            harness="pi",
            name="write",
            arguments=arguments,
            call_id="call",
            runner_router=None,
        )
        assert denied.decision.action == Verdict.DENY
        assert denied.decision.reason == "Plan mode denies writes"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["accept", "decline", "no-verdict", "read-only"])
async def test_authorize_prompts_on_ask_and_honors_user_verdict(
    store, arguments, monkeypatch, outcome
):
    from omnigent.server.routes._sessions import orchestration

    requests, cards = [], []
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda req: (
                requests.append(json.loads(req.content))
                or httpx.Response(200, json=response_body(arguments))
            )
        ),
    ) as client:

        async def get_client(*_, **__):
            return client

        monkeypatch.setattr(sessions, "_get_runner_client", get_client)
        inspection = await gate.inspect_permission_call(
            store.conversation,
            harness="pi",
            name="write",
            arguments=arguments,
            call_id="call",
            runner_router=None,
        )
        gate._active_approvals.clear()
        gate._consumed_approvals.clear()
        gate._settled_authorizations.clear()

        async def approve(*_, **kwargs):
            cards.append(kwargs)
            if outcome == "no-verdict":
                return None
            return ElicitationResult(action="decline" if outcome == "decline" else "accept")

        monkeypatch.setattr(orchestration, "_publish_and_wait_for_harness_elicitation", approve)
        decision = await gate.authorize_permission_call(
            inspection,
            request=None,
            harness="pi",
            arguments=arguments,
            conversation_store=store,
            runner_router=None,
            can_approve=outcome != "read-only",
        )
        assert decision.action == (Verdict.ALLOW if outcome == "accept" else Verdict.DENY)
        if outcome == "accept":
            assert len(cards) == 1
            assert cards[0]["elicitation_id"] == inspection.binding.approval_id()
            assert cards[0]["params"].phase == "permission_tier"
            # No extra runner lease authorization roundtrip.
            assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["blocked", "switching", "ready"])
async def test_full_tier_allows_without_blocked_lockout(store, arguments, status):
    store.conversation.labels.update(
        ConfirmedPermissionState("full", 2, status, "tx").labels("pi")
    )
    result = await gate.inspect_permission_call(
        store.conversation,
        harness="pi",
        name="write",
        arguments=arguments,
        call_id="call",
        runner_router=None,
    )
    assert result.decision.action == Verdict.ALLOW


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [None, "antigravity-native", "codex-native", "claude-native"])
async def test_non_pi_harnesses_are_not_gated_by_permission_gate(store, arguments, harness):
    result = await gate.inspect_permission_call(
        store.conversation,
        harness=harness,
        name="write",
        arguments=arguments,
        call_id="call",
        runner_router=None,
    )
    assert result.decision.action == Verdict.ALLOW


@pytest.mark.asyncio
async def test_permission_gate_skips_c2_probe_and_binding_when_card_becomes_blind(
    store, monkeypatch
):
    from omnigent.server import c2_recoverability as server_c2
    from omnigent.server.routes._sessions import orchestration

    shell_args = {"command": "rm -rf job-tmp-001"}
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    **response_body(
                        shell_args,
                        name="sys_os_shell",
                        arguments_digest=BoundToolCall.bind(
                            session_id="session",
                            host_id="host",
                            call_id="call",
                            name="sys_os_shell",
                            arguments=shell_args,
                            tier_revision=2,
                        ).arguments_digest,
                    )
                },
            )
        ),
    ) as client:

        async def get_client(*_, **__):
            return client

        monkeypatch.setattr(sessions, "_get_runner_client", get_client)
        inspection = await gate.inspect_permission_call(
            store.conversation,
            harness="pi",
            name="sys_os_shell",
            arguments=shell_args,
            call_id="call",
            runner_router=None,
        )
        gate._active_approvals.clear()
        gate._consumed_approvals.clear()
        gate._settled_authorizations.clear()

        def stamp_blind(params, **_kwargs):
            params.approval_blind = True
            params.approval_policy_degree = "blind"
            params.approval_advice = {"source": "blind", "status": "blind"}

        probe_calls: list[str] = []

        async def fail_if_probed(*args, **kwargs):
            probe_calls.append(kwargs.get("elicitation_id", ""))
            return {"status": "recoverable"}, None

        cards: list[dict] = []

        async def capture_card(*_, **kwargs):
            cards.append(kwargs)
            return ElicitationResult(action="decline")

        monkeypatch.setattr(gate, "_prepare_gate_card_advice", stamp_blind)
        monkeypatch.setattr(server_c2, "evaluate_card", fail_if_probed)
        monkeypatch.setattr(
            orchestration, "_publish_and_wait_for_harness_elicitation", capture_card
        )

        decision = await gate.authorize_permission_call(
            inspection,
            request=None,
            harness="pi",
            arguments=shell_args,
            conversation_store=store,
            runner_router=None,
            can_approve=True,
        )
        assert decision.action == Verdict.DENY
        assert probe_calls == []
        assert len(cards) == 1
        assert getattr(cards[0]["params"], "c2_recoverability", None) is None


def _make_synthetic_command(kind: str) -> str:
    prefix = "echo '准备启动另一个程序'\n"
    if kind == "short":
        return prefix + "echo done_short"
    if kind == "gt_1024":
        body = "\n".join(f"echo line_{i}_{'a' * 60}" for i in range(20))
        return prefix + body + "\necho TAIL_1024"
    if kind == "gt_4096":
        body = "\n".join(f"echo line_{i}_{'b' * 80}" for i in range(55))
        return prefix + body + "\necho TAIL_4096"
    body = "\n".join(f"echo line_{i}_{'c' * 100}" for i in range(160))
    return prefix + body + "\necho TAIL_16384"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["deferred", "blocking"])
@pytest.mark.parametrize("kind", ["short", "gt_1024", "gt_4096", "gt_16384"])
async def test_permission_gate_long_command_continuity_and_no_raw_persistence(
    store, monkeypatch, mode, kind
):
    from types import SimpleNamespace

    from omnigent.server.approval_card_policy import ResolvedClassDecision
    from omnigent.server.approval_command_review import (
        command_sha256,
        rehydrate_restored_safe_command,
    )
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import routes_hooks as hooks

    cmd = _make_synthetic_command(kind)
    shell_args = {"command": cmd, "description": "Synthetic review continuity test"}
    expected_sha = command_sha256(cmd)

    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=response_body(
                    shell_args,
                    name="sys_os_shell",
                    arguments_digest=BoundToolCall.bind(
                        session_id="session",
                        host_id="host",
                        call_id="call",
                        name="sys_os_shell",
                        arguments=shell_args,
                        tier_revision=2,
                    ).arguments_digest,
                ),
            )
        ),
    ) as client:

        async def get_client(*_, **__):
            return client

        monkeypatch.setattr(sessions, "_get_runner_client", get_client)
        inspection = await gate.inspect_permission_call(
            store.conversation,
            harness="pi-native" if mode == "deferred" else "pi",
            name="sys_os_shell",
            arguments=shell_args,
            call_id="call",
            runner_router=None,
        )
        gate._active_approvals.clear()
        gate._consumed_approvals.clear()
        gate._settled_authorizations.clear()

        resolved = ResolvedClassDecision(
            approval_class="C1",
            degree="advise",
            effective_advice_source="off",
            timeout_s=1800.0,
            timeout_action="deny",
            stop_turn=False,
            async_approvals=(mode == "deferred"),
            mother_first_for_children=False,
            c4_redacted=False,
            session_mode="inherit",
        )
        monkeypatch.setattr(gate, "_resolve_gate_card_policy", lambda **_kw: (resolved, "local"))
        monkeypatch.setattr(
            gate,
            "_prepare_gate_card_advice",
            lambda *_a, **_kw: SimpleNamespace(
                append_self_prompt=False, start_bg_mode="none", c4_redacted=False
            ),
        )

        if mode == "deferred":
            captured: list[dict] = []

            async def fake_open(session_id, params, **kwargs):
                captured.append({"params": params, "live_params": kwargs.get("live_params")})

            monkeypatch.setattr(hooks, "_open_detached_card", fake_open)

            async def no_grant(*_a, **_kw):
                return None

            monkeypatch.setattr(hooks, "_consume_grant_with_expiry", no_grant)
            decision = await gate.authorize_permission_call(
                inspection,
                request=None,
                harness="pi-native",
                arguments=shell_args,
                conversation_store=store,
                runner_router=None,
                can_approve=True,
            )
            assert decision.rule_id == "deferred_approval"
            assert len(captured) == 1
            db_params = captured[0]["params"]
            live_params = captured[0]["live_params"]
            db_dump = db_params.model_dump(mode="json")
            live_dump = live_params.model_dump(mode="json")

            assert "full_command" not in db_dump
            assert "command" not in db_dump
            assert db_dump["command_sha256"] == expected_sha
            assert live_dump["full_command"] == cmd
            assert live_dump["command_sha256"] == expected_sha
            assert orchestration._harness_elicitation_request_fingerprint(
                live_params
            ) == orchestration._harness_elicitation_request_fingerprint(db_params)

            rehydrated = rehydrate_restored_safe_command(db_dump)
            if kind == "gt_16384":
                assert db_dump["tool_input"]["truncated"] is True
                assert "full_command" not in rehydrated
                assert rehydrated["command_incomplete"] is True
            else:
                assert db_dump["tool_input"]["command"] == cmd
                assert rehydrated["full_command"] == cmd
        else:
            cards: list[dict] = []

            async def capture_card(*_, **kwargs):
                cards.append(kwargs)
                return ElicitationResult(action="decline")

            monkeypatch.setattr(
                orchestration, "_publish_and_wait_for_harness_elicitation", capture_card
            )
            decision = await gate.authorize_permission_call(
                inspection,
                request=None,
                harness="pi",
                arguments=shell_args,
                conversation_store=store,
                runner_router=None,
                can_approve=True,
            )
            assert decision.action == Verdict.DENY
            assert len(cards) == 1
            live_dump = cards[0]["params"].model_dump(mode="json")
            assert live_dump["full_command"] == cmd
            assert live_dump["command_sha256"] == expected_sha


@pytest.mark.asyncio
@pytest.mark.parametrize("privacy_mode", ["c4", "dynamic_hidden", "c5_user_only"])
async def test_permission_gate_privacy_and_user_only_boundaries(store, monkeypatch, privacy_mode):
    from types import SimpleNamespace

    from omnigent.server.approval_card_policy import ResolvedClassDecision
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import routes_hooks as hooks

    if privacy_mode == "c4":
        secret_tok = "sk" + "_test_" + "1234567890abcdef"
        tool_name = "sys_os_shell"
        args = {"command": f"cat /opt/work/project/.env && echo {'x' * 1500} {secret_tok}"}
        cls = "C4"
    elif privacy_mode == "dynamic_hidden":
        tool_name = "sys_os_shell"
        args = {"command": "echo 'safe'\n" + ("y" * 1500)}
        cls = "C1"
    else:
        tool_name = "mcp__omnigent__sys_standing_approval"
        args = {"action": "read"}
        cls = "C5"

    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=response_body(
                    args,
                    name=tool_name,
                    arguments_digest=BoundToolCall.bind(
                        session_id="session",
                        host_id="host",
                        call_id="call",
                        name=tool_name,
                        arguments=args,
                        tier_revision=2,
                    ).arguments_digest,
                ),
            )
        ),
    ) as client:

        async def get_client(*_, **__):
            return client

        monkeypatch.setattr(sessions, "_get_runner_client", get_client)
        inspection = await gate.inspect_permission_call(
            store.conversation,
            harness="pi-native",
            name=tool_name,
            arguments=args,
            call_id="call",
            runner_router=None,
        )
        gate._active_approvals.clear()
        gate._consumed_approvals.clear()
        gate._settled_authorizations.clear()

        resolved = ResolvedClassDecision(
            approval_class=cls,
            degree="blind" if privacy_mode == "c4" else "advise",
            effective_advice_source="off",
            timeout_s=1800.0,
            timeout_action="deny",
            stop_turn=False,
            async_approvals=True,
            mother_first_for_children=False,
            c4_redacted=False,
            session_mode="inherit",
        )
        monkeypatch.setattr(gate, "_resolve_gate_card_policy", lambda **_kw: (resolved, "local"))

        def fake_prepare(params, **_kw):
            if privacy_mode == "dynamic_hidden":
                params.approval_blind = True
                params.approval_policy_degree = "blind"
                params.approval_advice = {"source": "blind", "status": "blind"}
            return SimpleNamespace(
                append_self_prompt=False, start_bg_mode="none", c4_redacted=False
            )

        monkeypatch.setattr(gate, "_prepare_gate_card_advice", fake_prepare)
        opened: list[dict] = []
        waited: list[dict] = []

        async def fake_open(session_id, params, **kwargs):
            opened.append(
                {
                    "session_id": session_id,
                    "params": params,
                    "live_params": kwargs.get("live_params"),
                }
            )

        async def fake_wait(*_a, **kwargs):
            waited.append(kwargs)
            return ElicitationResult(action="decline")

        async def no_grant(*_a, **_kw):
            return None

        monkeypatch.setattr(hooks, "_open_detached_card", fake_open)
        monkeypatch.setattr(hooks, "_consume_grant_with_expiry", no_grant)
        monkeypatch.setattr(orchestration, "_publish_and_wait_for_harness_elicitation", fake_wait)

        await gate.authorize_permission_call(
            inspection,
            request=None,
            harness="pi-native",
            arguments=args,
            conversation_store=store,
            runner_router=None,
            can_approve=True,
        )

        if privacy_mode == "c5_user_only":
            assert opened == []
            assert len(waited) == 1
        else:
            assert len(opened) == 1
            db_dump = opened[0]["params"].model_dump(mode="json")
            live_dump = opened[0]["live_params"].model_dump(mode="json")
            assert "full_command" not in db_dump
            assert "full_command" not in live_dump
            assert "command_sha256" not in db_dump
            assert "command_sha256" not in live_dump
            assert len(db_dump["content_preview"]) <= 1024


def test_permission_gate_distinguishes_four_denial_outcomes():
    from omnigent.server.decline_guidance import format_blocking_denial_message

    timeout_msg = format_blocking_denial_message(
        ElicitationResult(
            action="decline",
            content={"reason": "Approval expired without an answer after 1h and was denied."},
            _meta={"omnigent_timeout": True, "omnigent_timeout_action": "deny"},
        ),
        window_label="1h",
        continuation_guidance="Continue safely.",
    )
    assert "expired" in timeout_msg.lower()
    assert "<instructions>" not in timeout_msg

    disconnect_msg = format_blocking_denial_message(None, window_label="1h", disconnected=True)
    assert "disconnected" in disconnect_msg.lower()

    error_msg = format_blocking_denial_message(None, window_label="1h", disconnected=False)
    assert "delivery error" in error_msg.lower()

    parent_msg = format_blocking_denial_message(
        ElicitationResult(
            action="decline",
            content={"feedback": "Reason: Scope too wide.\nNext step: Inspect summary only."},
            _meta={"omnigent_answered_by": {"session_id": "root_1", "title": "Root"}},
        ),
        continuation_guidance="Advance remaining authorized steps.",
    )
    assert "parent session" in parent_msg.lower()
    assert "Reason: Scope too wide." in parent_msg
    assert "<instructions>\nAdvance remaining authorized steps.\n</instructions>" in parent_msg

    user_msg = format_blocking_denial_message(
        ElicitationResult(action="decline", content={"feedback": "Not authorized."}),
        continuation_guidance=None,
    )
    assert "declined by the user" in user_msg.lower()
    assert "Not authorized." in user_msg
    assert "<instructions>" not in user_msg

    blind_msg = format_blocking_denial_message(
        ElicitationResult(
            action="decline",
            content={"feedback": "Private detail"},
            _meta={"omnigent_answered_by": {"session_id": "root_1", "title": "Root"}},
        ),
        blind=True,
        continuation_guidance="Hidden guidance.",
    )
    assert "parent session" in blind_msg.lower()
    assert "Private detail" not in blind_msg
    assert "<instructions>" not in blind_msg
