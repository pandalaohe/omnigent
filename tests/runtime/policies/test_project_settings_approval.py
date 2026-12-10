"""Project-default updates ask unless an admin disables the default policy."""

import pytest

from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.builder import (
    any_policies_apply,
    build_policy_engine,
    invalidate_default_policy_specs_cache,
)
from omnigent.spec import AgentSpec
from omnigent.spec.types import Phase, PolicyAction
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore

_HANDLER = "omnigent.policies.builtins.safety.ask_on_project_settings_update"


@pytest.fixture(autouse=True)
def clear_default_policy_cache():
    invalidate_default_policy_specs_cache()
    yield
    invalidate_default_policy_specs_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,enabled", [(False, False), (True, True), (True, False)])
async def test_project_update_approval_default_can_be_changed_only_by_admin_policy(
    conversation_store, db_uri, configured, enabled
):
    conversation = conversation_store.create_conversation()
    policies = SqlAlchemyPolicyStore(db_uri)
    if configured:
        policies.create_default("a" * 32, "project approval", "python", _HANDLER, enabled=enabled)
    spec = AgentSpec(spec_version=1)
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conversation.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )
    for name in (
        "sys_project_settings_read",
        "sys_project_settings_update",
        "sys_calling_defaults_read",
        "sys_calling_defaults_update",
        "sys_model_overrides_read",
        "sys_model_overrides_clear",
    ):
        mutates = name.endswith(("update", "clear"))
        args = {
            "sys_calling_defaults_update": {
                "host_id": "*",
                "harness": "codex",
                "expected_revision": "rev-0",
                "fields": {"model": None},
            },
            "sys_model_overrides_clear": {
                "targets": [{"project_id": "project-a"}],
                "expected_revisions": {"project-a": "rev-0"},
                "confirmation": {
                    "project-a": "project-a / All hosts / legacy model: before → inherited"
                },
            },
        }.get(name, {"project_id": "project-a", "expected_revision": "rev-0"})
        assert any_policies_apply(
            spec=spec,
            conversation_id=conversation.id,
            default_policies=None,
            policy_store=policies,
            phase=Phase.TOOL_CALL,
            tool_name=name,
        ) == (mutates or (configured and enabled))
        result = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name=name,
                content={
                    "name": name,
                    "arguments": args,
                },
            )
        )
        assert result.action == (
            PolicyAction.ASK if mutates and (not configured or enabled) else PolicyAction.ALLOW
        )
        if name == "sys_model_overrides_clear" and result.action == PolicyAction.ASK:
            assert args["confirmation"]["project-a"] in result.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "orchestration",
    [
        {"child_cap": 2},
        {"child_cap": None},
        {"standing_approval": {"remove": None}},
        {"standing_approval": {"exceptions": ["production release"]}},
    ],
)
async def test_child_and_session_disabled_policy_cannot_remove_default_ask(
    conversation_store, db_uri, orchestration
):
    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        parent_conversation_id=root.id, kind="sub_agent"
    )
    policies = SqlAlchemyPolicyStore(db_uri)
    policies.create("b" * 32, root.id, "session override", "python", _HANDLER, enabled=False)
    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1),
        conversation_id=child.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_project_settings_update",
            content={
                "name": "different_transformed_name",
                "arguments": {
                    "project_id": "project-a",
                    "expected_revision": "rev-0",
                    "orchestration": orchestration,
                },
            },
        )
    )
    assert result.action == PolicyAction.ASK


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,enabled", [(False, False), (True, True), (True, False)])
async def test_session_choice_update_approval_is_default_and_admin_configurable(
    conversation_store, db_uri, configured, enabled
):
    conversation = conversation_store.create_conversation()
    policies = SqlAlchemyPolicyStore(db_uri)
    handler = "omnigent.policies.builtins.safety.ask_on_session_choice_update"
    if configured:
        policies.create_default("c" * 32, "choice approval", "python", handler, enabled=enabled)
    spec = AgentSpec(spec_version=1)
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conversation.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )
    for name in ("sys_session_choice_read", "sys_session_choice_update", "sys_quota_floor"):
        result = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name=name,
                content={
                    "name": name,
                    "arguments": {"settings": None, "expected_revision": "rev-0"},
                },
            )
        )
        assert result.action == (
            PolicyAction.ASK
            if name.endswith("update") and (not configured or enabled)
            else PolicyAction.ALLOW
        )
    assert any_policies_apply(
        spec=spec,
        conversation_id=conversation.id,
        default_policies=None,
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name="sys_session_choice_update",
    )


@pytest.mark.asyncio
async def test_session_choice_update_denies_invalid_and_oversized_before_asking(
    conversation_store, db_uri
):
    conversation = conversation_store.create_conversation()
    policies = SqlAlchemyPolicyStore(db_uri)
    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1),
        conversation_id=conversation.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )

    def oversized_choice(target_bytes: int) -> dict[str, object]:
        filler = "a" * 4096
        count = (target_bytes // len(filler)) + 2
        return {
            "schemaVersion": 2,
            "workTypes": [{"id": "work", "label": "Work"}],
            "presets": [
                {
                    "id": f"p{index}",
                    "name": f"Preset {index} {filler}",
                    "links": [{"agent": "agent-a"}],
                }
                for index in range(count)
            ],
            "limitRules": [],
        }

    for arguments, expected_fragment in (
        (
            {
                "settings": {
                    "workTypes": [{"id": "work", "label": "Work", "definition": "x" * 501}]
                },
                "expected_revision": "rev-1",
            },
            "500",
        ),
        (
            {"settings": {"unknownField": True}, "expected_revision": "rev-1"},
            "unknownField",
        ),
        (
            {"settings": oversized_choice(260 * 1024), "expected_revision": "rev-1"},
            "256 KiB",
        ),
        (
            {"settings": oversized_choice(530 * 1024), "expected_revision": "rev-1"},
            "256 KiB",
        ),
        (
            {"expected_revision": "rev-1"},
            "settings",
        ),
        (
            {"settings": None},
            "expected_revision",
        ),
    ):
        result = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name="sys_session_choice_update",
                content={"name": "sys_session_choice_update", "arguments": arguments},
            )
        )
        assert result.action == PolicyAction.DENY
        assert result.reason is not None
        assert expected_fragment in result.reason

    for valid_settings in (
        {
            "workTypes": [{"id": "work", "label": "Work", "definition": "x" * 500}],
        },
        oversized_choice(80 * 1024),
        None,
    ):
        valid = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name="sys_session_choice_update",
                content={
                    "name": "sys_session_choice_update",
                    "arguments": {
                        "settings": valid_settings,
                        "expected_revision": "rev-1",
                    },
                },
            )
        )
        assert valid.action == PolicyAction.ASK


@pytest.mark.asyncio
async def test_session_choice_invalid_payload_denied_even_when_default_policy_disabled(
    conversation_store, db_uri
):
    conversation = conversation_store.create_conversation()
    policies = SqlAlchemyPolicyStore(db_uri)
    policies.create_default(
        "d" * 32,
        "disable choice approval",
        "python",
        "omnigent.policies.builtins.safety.ask_on_session_choice_update",
        enabled=False,
    )
    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1),
        conversation_id=conversation.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )
    denied = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            tool_name="sys_session_choice_update",
            content={
                "name": "sys_session_choice_update",
                "arguments": {
                    "settings": {
                        "workTypes": [{"id": "w", "label": "W", "definition": "x" * 501}]
                    },
                    "expected_revision": "rev-1",
                },
            },
        )
    )
    assert denied.action == PolicyAction.DENY
    assert denied.reason is not None and "500" in denied.reason


@pytest.mark.asyncio
async def test_other_approval_tools_deny_over_cap_payloads_before_asking(
    conversation_store, db_uri
):
    conversation = conversation_store.create_conversation()
    policies = SqlAlchemyPolicyStore(db_uri)
    engine = build_policy_engine(
        spec=AgentSpec(spec_version=1),
        conversation_id=conversation.id,
        conversation_store=conversation_store,
        policy_store=policies,
    )

    for tool_name, bad_args_list, good_args in (
        (
            "sys_standing_approval",
            [
                {"op": "grant", "kinds": ["x" * 241]},
                {"op": "grant", "kinds": ["install"], "source": "s" * 257},
                {"op": "grant", "kinds": ["install"], "extra": True},
            ],
            {"op": "grant", "kinds": ["x" * 240], "source": "s" * 256},
        ),
        (
            "sys_project_settings_update",
            [
                {
                    "project_id": "project-a",
                    "expected_revision": "rev-0",
                    "orchestration": {"standing_approval": {"exceptions": ["e"] * 33}},
                },
                {"project_id": "project-a"},
                {"project_id": "project-a", "expected_revision": "rev-0", "extra": True},
            ],
            {
                "project_id": "project-a",
                "expected_revision": "rev-0",
                "orchestration": {
                    "standing_approval": {"exceptions": [f"e-{i}" for i in range(32)]}
                },
            },
        ),
        (
            "sys_instruction_layer_update",
            [
                {
                    "scope": "agent",
                    "agent_key": "a" * 65,
                    "text": "hello",
                    "expected_revision_id": None,
                },
                {"scope": "shared", "text": "hello"},
                {"scope": "shared", "expected_revision_id": None},
                {"scope": "shared", "text": "hello", "expected_revision_id": None, "extra": True},
            ],
            {"scope": "shared", "text": "hello", "expected_revision_id": None},
        ),
    ):
        for bad_args in bad_args_list:
            denied = await engine.evaluate(
                EvaluationContext(
                    phase=Phase.TOOL_CALL,
                    tool_name=tool_name,
                    content={"name": tool_name, "arguments": bad_args},
                )
            )
            assert denied.action == PolicyAction.DENY
        asked = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name=tool_name,
                content={"name": tool_name, "arguments": good_args},
            )
        )
        assert asked.action == PolicyAction.ASK
