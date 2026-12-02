"""Preview text matches the real composer for each launch family."""

import json

import pytest

from omnigent.runtime.prompt import (
    build_instructions,
    build_instructions_nullable,
    native_startup_instructions,
    session_instruction_parts,
)
from omnigent.server.instruction_preview import preview_instructions
from omnigent.spec import AgentSpec, ExecutorSpec
from omnigent.stores.global_instructions_store import GlobalInstructionRevision


def _revision(scope: str, text: str, *, agent_key: str = "", host_id: str = ""):
    return GlobalInstructionRevision(
        id=f"{scope}-{agent_key}-{host_id}",
        text=text,
        created_at=1,
        created_by=None,
        scope=scope,
        agent_key=agent_key,
        host_id=host_id,
    )


def test_codex_parent_column_does_not_leak_into_claude_preview():
    preview = preview_instructions(
        [_revision("parent", "Codex only", agent_key="codex")],
        host_id="host_a",
        agent_key="claude",
        spec=None,
        name="Claude",
        harness="claude-native",
        has_parent=False,
        spawn=True,
        peer=False,
        quota_line="Quota",
    )
    assert preview["text"] == ""
    assert preview["parts"] == []


@pytest.mark.parametrize("role", ["parent", "child"])
@pytest.mark.parametrize("independent", [" \n", " Role cell "])
@pytest.mark.parametrize("route_independent", [False, True])
def test_preview_role_sources_keep_original_keys(role, independent, route_independent):
    layers = [
        _revision("shared", "Route"),
        _revision(role, " Shared role "),
        _revision(role, " Column ", agent_key="codex"),
        _revision(role, " Host ", host_id="host_a"),
        _revision(role, independent, agent_key="codex", host_id="host_a"),
        _revision(role, "Other agent", agent_key="claude"),
        _revision(role, "Other host", host_id="host_b"),
    ]
    if route_independent:
        layers.append(_revision("independent", "Own route", agent_key="codex", host_id="host_a"))
    preview = preview_instructions(
        layers,
        host_id="host_a",
        agent_key="codex",
        spec=None,
        name="Test",
        harness="codex-native",
        has_parent=role == "child",
        spawn=True,
        peer=False,
        quota_line="Quota",
    )
    selected = [layers[4]] if independent.strip() else layers[1:4]
    role_parts = [p for p in preview["parts"] if p.get("scope") == role and p["sent"]]
    assert [(p["agent_key"], p["host_id"], p["revision_id"], p["text"]) for p in role_parts] == [
        (r.agent_key, r.host_id, r.id, r.text) for r in selected
    ]
    expected = "\n\n".join(
        ["Own route" if route_independent else "Route"] + [r.text for r in selected]
    )
    if role == "parent":
        expected += "\n\nQuota"
    assert preview["text"] == expected
    assert preview["total_chars"] == len(expected)


@pytest.mark.parametrize("harness", ["codex-native", "claude-sdk", "opencode-native"])
@pytest.mark.parametrize("quota", ["", "Quota evidence"])
def test_preview_matches_composer_with_untrimmed_inner_layers(harness: str, quota: str) -> None:
    spec = AgentSpec(spec_version=1, instructions=" Author ", spawn=True)
    layers = [
        _revision("shared", "  Shared  "),
        _revision("agent", "  Agent  ", agent_key="codex"),
        _revision("host", "  Host  ", host_id="host_a"),
        _revision("parent", "  Parent  "),
    ]
    preview = preview_instructions(
        layers,
        host_id="host_a",
        agent_key="codex",
        spec=spec,
        name="Test",
        harness=harness,
        has_parent=False,
        spawn=True,
        peer=False,
        quota_line=quota,
    )
    route = "  Shared  \n\n  Agent  \n\n  Host  \n\n  Parent  "
    if quota:
        route += "\n\n" + quota
    if harness == "codex-native":
        expected = native_startup_instructions(spec, global_instructions=route)
    elif harness == "opencode-native":
        expected = build_instructions_nullable(
            spec,
            None,
            [
                {"type": "function", "function": {"name": "open_in_panel", "parameters": {}}},
                {"type": "function", "function": {"name": "browser_navigate", "parameters": {}}},
            ],
            framework_instructions=[route],
        )
    else:
        expected = build_instructions(
            spec,
            None,
            [{"type": "function", "function": {"name": "open_in_panel", "parameters": {}}}],
            framework_instructions=[route],
        )
    assert preview["text"] == expected
    assert preview["total_chars"] == len(expected)
    assert (
        "\n\n".join(p["text"] for p in preview["parts"] if p["sent"] and p["text"] is not None)
        == expected
    )
    assert [p["scope"] for p in preview["parts"] if p.get("scope") and p["sent"]] == [
        "shared",
        "agent",
        "host",
        "parent",
    ]
    assert all(
        p["sent"] and p["text"] is None
        for p in preview["parts"]
        if p["kind"] in {"worktree", "project_code", "per_request", "skills_hint", "routing_note"}
    )


def test_non_native_preview_marks_browser_guidance_unresolved_when_catalog_unknown() -> None:
    from omnigent.runtime.prompt import EMBEDDED_BROWSER_PRIORITY_INSTRUCTION
    from omnigent.spec.types import ToolGroupsConfig

    panel_sentence = (
        "Show files the user should read (HTML reports, Markdown, PDF) in Omnigent's right panel."
    )
    browser_only = EMBEDDED_BROWSER_PRIORITY_INSTRUCTION.removesuffix(f" {panel_sentence}")

    def _run(harness: str, *, browser: bool) -> dict:
        return preview_instructions(
            [_revision("shared", "Route")],
            host_id=None,
            agent_key=None,
            spec=AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(browser=browser)),
            name="Test",
            harness=harness,
            has_parent=False,
            spawn=False,
            peer=False,
        )

    # OpenCode shares startup's synthesized relay surface: concrete guidance, no unresolved parts.
    oc_on = _run("opencode-native", browser=True)
    assert EMBEDDED_BROWSER_PRIORITY_INSTRUCTION in oc_on["text"]
    assert all(
        part["kind"] not in {"browser_guidance", "panel_guidance"} for part in oc_on["parts"]
    )
    oc_off = _run("opencode-native", browser=False)
    assert browser_only not in oc_off["text"]
    assert panel_sentence in oc_off["text"]
    assert all(
        part["kind"] not in {"browser_guidance", "panel_guidance"} for part in oc_off["parts"]
    )

    # Request-driven non-ACP (claude-sdk): open_in_panel is known advertised;
    # browser_* is unresolved only when the browser group is enabled.
    sdk_on = _run("claude-sdk", browser=True)
    assert browser_only not in sdk_on["text"]
    assert panel_sentence in sdk_on["text"]
    assert {
        "kind": "browser_guidance",
        "text": None,
        "chars": 0,
        "sent": False,
        "unresolved": True,
        "readonly": True,
    } in sdk_on["parts"]
    assert all(part["kind"] != "panel_guidance" for part in sdk_on["parts"])
    sdk_off = _run("claude-sdk", browser=False)
    assert panel_sentence in sdk_off["text"]
    assert all(part["kind"] != "browser_guidance" for part in sdk_off["parts"])

    # ACP with runtime-fitted relay (ag-acp): both browser and panel depend on post-fit catalog
    # and runner env, so entries are unresolved (not sent).
    acp_on = _run("ag-acp", browser=True)
    assert browser_only not in acp_on["text"]
    assert panel_sentence not in acp_on["text"]
    assert any(
        part["kind"] == "browser_guidance"
        and part["text"] is None
        and part["sent"] is False
        and part.get("unresolved") is True
        for part in acp_on["parts"]
    )
    assert any(
        part["kind"] == "panel_guidance"
        and part["text"] is None
        and part["sent"] is False
        and part.get("unresolved") is True
        for part in acp_on["parts"]
    )
    acp_off = _run("ag-acp", browser=False)
    assert all(part["kind"] != "browser_guidance" for part in acp_off["parts"])
    assert any(
        part["kind"] == "panel_guidance"
        and part["text"] is None
        and part["sent"] is False
        and part.get("unresolved") is True
        for part in acp_off["parts"]
    )

    # ACP with omnigent_mcp=False (jcode): relay is off, so neither guidance nor unresolved parts.
    jcode_on = _run("jcode", browser=True)
    assert browser_only not in jcode_on["text"]
    assert panel_sentence not in jcode_on["text"]
    assert all(
        part["kind"] not in {"browser_guidance", "panel_guidance"} for part in jcode_on["parts"]
    )


def test_acp_preview_respects_spec_and_configured_opt_outs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from omnigent.runtime.prompt import EMBEDDED_BROWSER_PRIORITY_INSTRUCTION
    from omnigent.spec.types import ToolGroupsConfig

    panel_sentence = (
        "Show files the user should read (HTML reports, Markdown, PDF) in Omnigent's right panel."
    )
    browser_only = EMBEDDED_BROWSER_PRIORITY_INSTRUCTION.removesuffix(f" {panel_sentence}")

    # 1. Embedded acp_agent with omnigent_mcp: false -> browser/panel guidance absent
    #    (not unresolved); runner env HARNESS_ACP_INJECT_SYSTEM_PROMPT still lives on the runner,
    #    so startup parts are marked unresolved (not sent).
    no_mcp_spec = AgentSpec(
        spec_version=1,
        instructions="Custom author",
        tool_groups=ToolGroupsConfig(browser=True),
        executor=ExecutorSpec(
            config={
                "harness": "acp:custom",
                "acp_agent": {
                    "name": "Custom",
                    "command": "custom --acp",
                    "omnigent_mcp": False,
                },
            }
        ),
    )
    no_mcp = preview_instructions(
        [_revision("shared", "Shared route")],
        host_id=None,
        agent_key=None,
        spec=no_mcp_spec,
        name="Custom",
        harness="acp:custom",
        has_parent=False,
        spawn=False,
        peer=False,
    )
    assert "Shared route" in no_mcp["text"]
    assert "Custom author" in no_mcp["text"]
    assert browser_only not in no_mcp["text"]
    assert panel_sentence not in no_mcp["text"]
    assert all(
        part["kind"] not in {"browser_guidance", "panel_guidance"} for part in no_mcp["parts"]
    )
    shared_no_mcp = next(p for p in no_mcp["parts"] if p.get("scope") == "shared")
    assert shared_no_mcp["sent"] is False
    assert shared_no_mcp.get("unresolved") is True

    # 2. Embedded acp_agent with inject_system_prompt: false -> launch forces =0, so startup
    #    lines are definitively not sent (not unresolved) and text is empty.
    no_inject_spec = AgentSpec(
        spec_version=1,
        instructions="Custom author",
        spawn=True,
        tool_groups=ToolGroupsConfig(browser=True),
        executor=ExecutorSpec(
            config={
                "harness": "acp:omp",
                "acp_agent": {
                    "name": "Omp",
                    "command": "omp --acp",
                    "inject_system_prompt": False,
                },
            }
        ),
    )
    no_inject = preview_instructions(
        [_revision("shared", "Shared route"), _revision("parent", "Parent block")],
        host_id=None,
        agent_key=None,
        spec=no_inject_spec,
        name="Omp",
        harness="acp:omp",
        has_parent=False,
        spawn=True,
        peer=True,
        quota_line="Quota: sample",
    )
    assert no_inject["text"] == ""
    assert no_inject["total_chars"] == 0
    assert no_inject["parts"]
    assert all(part["sent"] is False and not part.get("unresolved") for part in no_inject["parts"])
    assert any(
        part.get("scope") == "shared" and part["text"] == "Shared route"
        for part in no_inject["parts"]
    )
    assert all(
        part["kind"] not in {"browser_guidance", "panel_guidance"} for part in no_inject["parts"]
    )

    # 3. Built-in ACP CLI precedence (jcode): conflicting top-level and embedded config flags
    #    are ignored just as at launch; browser/panel guidance stays absent (not unresolved),
    #    and an authored layer containing the exact file-review sentence is preserved.
    jcode_conflict_spec = AgentSpec(
        spec_version=1,
        instructions="Jcode author",
        tool_groups=ToolGroupsConfig(browser=True),
        executor=ExecutorSpec(
            config={
                "harness": "jcode",
                "omnigent_mcp": True,
                "inject_system_prompt": False,
                "acp_agent": {
                    "name": "Override",
                    "command": "override --acp",
                    "omnigent_mcp": True,
                    "inject_system_prompt": False,
                },
            }
        ),
    )
    jcode_conflict = preview_instructions(
        [_revision("shared", panel_sentence)],
        host_id=None,
        agent_key=None,
        spec=jcode_conflict_spec,
        name="Jcode",
        harness="jcode",
        has_parent=False,
        spawn=False,
        peer=False,
    )
    assert browser_only not in jcode_conflict["text"]
    assert panel_sentence in jcode_conflict["text"]
    assert all(
        part["kind"] not in {"browser_guidance", "panel_guidance"}
        for part in jcode_conflict["parts"]
    )
    jcode_shared = next(p for p in jcode_conflict["parts"] if p.get("scope") == "shared")
    assert jcode_shared["text"] == panel_sentence
    assert jcode_shared["sent"] is False
    assert jcode_shared.get("unresolved") is True

    # 4. Generic ACP without embedded acp_agent (remote host config + ignored top-level keys):
    #    preview never reads server-local acp_agents() and never reads top-level spec keys;
    #    affected entries are marked unresolved (not sent).
    monkeypatch.setattr(
        "omnigent.onboarding.acp_auth.acp_agents",
        lambda: [
            SimpleNamespace(
                slug="remote-quiet",
                name="Remote Quiet",
                omnigent_mcp=False,
                inject_system_prompt=False,
            )
        ],
    )
    remote_spec = AgentSpec(
        spec_version=1,
        instructions="Remote author",
        tool_groups=ToolGroupsConfig(browser=True),
        executor=ExecutorSpec(
            config={
                "harness": "acp:remote-quiet",
                "omnigent_mcp": False,
                "inject_system_prompt": False,
            }
        ),
    )
    remote = preview_instructions(
        [_revision("shared", "Shared route")],
        host_id="host_remote",
        agent_key="acp:remote-quiet",
        spec=remote_spec,
        name="Remote Quiet",
        harness="acp:remote-quiet",
        has_parent=False,
        spawn=False,
        peer=False,
    )
    remote_shared = next(p for p in remote["parts"] if p.get("scope") == "shared")
    assert remote_shared["sent"] is False
    assert remote_shared.get("unresolved") is True
    assert any(
        part["kind"] == "browser_guidance"
        and part["sent"] is False
        and part.get("unresolved") is True
        for part in remote["parts"]
    )
    assert any(
        part["kind"] == "panel_guidance"
        and part["sent"] is False
        and part.get("unresolved") is True
        for part in remote["parts"]
    )


def test_independent_replaced_layers_are_visible_but_not_sent() -> None:
    spec = AgentSpec(spec_version=1)
    preview = preview_instructions(
        [
            _revision("shared", "Shared"),
            _revision("independent", " Own ", agent_key="codex", host_id="host_a"),
        ],
        host_id="host_a",
        agent_key="codex",
        spec=spec,
        name="Test",
        harness="codex-native",
        has_parent=False,
        spawn=False,
        peer=False,
    )
    assert "Shared" not in preview["text"]
    assert next(p for p in preview["parts"] if p.get("scope") == "shared")["sent"] is False
    assert next(p for p in preview["parts"] if p.get("scope") == "independent")["sent"]


def test_role_blocks_follow_route_and_are_exclusive() -> None:
    spec = AgentSpec(spec_version=1, spawn=True)
    layers = [
        _revision("shared", "Route"),
        _revision("parent", "Parent"),
        _revision("child", "Child"),
    ]
    parent = preview_instructions(
        layers,
        host_id=None,
        agent_key=None,
        spec=spec,
        name="Test",
        harness="codex-native",
        has_parent=False,
        spawn=True,
        peer=False,
    )
    child = preview_instructions(
        layers,
        host_id=None,
        agent_key=None,
        spec=spec,
        name="Test",
        harness="codex-native",
        has_parent=True,
        spawn=True,
        peer=False,
    )
    assert "Route\n\nParent" in parent["text"]
    assert "Child" not in parent["text"]
    assert "Route\n\nChild" in child["text"]
    assert "Parent" not in child["text"]
    assert child["parts"][-2]["sent"] is True
    assert child["parts"][-2]["kind"] == "child_question"


@pytest.mark.parametrize("harness", ["codex-native", "claude-sdk", "opencode-native"])
def test_child_preview_matches_runner_fold_with_peer_and_padding(harness: str) -> None:
    spec = AgentSpec(spec_version=1, instructions=" Author ", spawn=True)
    layers = [_revision("shared", "  Shared  "), _revision("child", " Child ")]
    preview = preview_instructions(
        layers,
        host_id=None,
        agent_key=None,
        spec=spec,
        name="Child",
        harness=harness,
        has_parent=True,
        spawn=True,
        peer=True,
    )
    folded = "\n\n".join(
        part.text
        for part in session_instruction_parts(
            "  Shared  \n\n Child ",
            workspace=None,
            worktree=None,
            peer_messaging_enabled=True,
            has_parent=True,
        )
    )
    if harness == "codex-native":
        expected = native_startup_instructions(
            spec, global_instructions=folded, has_parent=True, peer_messaging_enabled=True
        )
    elif harness == "opencode-native":
        expected = build_instructions_nullable(
            spec,
            None,
            [
                {"type": "function", "function": {"name": "open_in_panel", "parameters": {}}},
                {"type": "function", "function": {"name": "browser_navigate", "parameters": {}}},
            ],
            framework_instructions=[folded],
            has_parent=True,
        )
    else:
        expected = build_instructions(
            spec,
            None,
            [{"type": "function", "function": {"name": "open_in_panel", "parameters": {}}}],
            framework_instructions=[folded],
            has_parent=True,
        )
    assert preview["text"] == expected
    assert (
        "\n\n".join(p["text"] for p in preview["parts"] if p["sent"] and p["text"] is not None)
        == expected
    )


def test_preview_never_serializes_executor_connection_settings() -> None:
    marker = "synthetic-connection-setting"
    spec = AgentSpec(
        spec_version=1,
        instructions="Safe author text",
        executor=ExecutorSpec(config={"connection_marker": marker}),
    )
    preview = preview_instructions(
        [],
        host_id=None,
        agent_key=None,
        spec=spec,
        name="Test",
        harness="claude-sdk",
        has_parent=False,
        spawn=False,
        peer=False,
    )
    assert marker not in json.dumps(preview)


@pytest.mark.parametrize("product", ["codex", "claude", "opencode"])
def test_native_aliases_use_the_same_composer_and_child_instructions(product: str) -> None:
    spec = AgentSpec(spec_version=1, instructions=" Author ", spawn=True)
    arguments = {
        "host_id": None,
        "agent_key": product,
        "spec": spec,
        "name": "Child",
        "has_parent": True,
        "spawn": True,
        "peer": True,
    }
    layers = [_revision("shared", " Shared ")]
    canonical = preview_instructions(layers, harness=f"{product}-native", **arguments)
    alias = preview_instructions(layers, harness=f"native-{product}", **arguments)
    assert alias["text"] == canonical["text"]
    assert alias["parts"] == canonical["parts"]


@pytest.mark.parametrize(
    "harness",
    [
        "claude-native",
        "codex-native",
        "pi-native",
        "antigravity-native",
        "hermes-native",
        "qwen-native",
    ],
)
@pytest.mark.parametrize("has_parent", [False, True])
@pytest.mark.parametrize("peer", [False, True])
def test_native_preview_matches_delivered_startup(harness, has_parent, peer):
    spec = AgentSpec(spec_version=1, instructions=" Author ", spawn=True)
    layers = [_revision("shared", " Global ")]
    preview = preview_instructions(
        layers,
        host_id=None,
        agent_key=None,
        spec=spec,
        name="agent",
        harness=harness,
        has_parent=has_parent,
        spawn=True,
        peer=peer,
    )
    session = session_instruction_parts(
        " Global ",
        workspace=None,
        worktree=None,
        peer_messaging_enabled=peer,
        has_parent=has_parent,
    )
    from omnigent.runtime.prompt import native_startup_instruction_parts

    expected = "\n\n".join(
        part.text
        for part in native_startup_instruction_parts(
            spec,
            session,
            has_parent=has_parent
            and harness in {"claude-native", "codex-native", "pi-native", "antigravity-native"},
            peer_messaging_enabled=peer,
        )
        if part.text is not None
    )
    assert preview["text"] == expected
    assert preview["total_chars"] == len(expected)
