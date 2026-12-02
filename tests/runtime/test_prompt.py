"""Tests for canonical system-instruction composition."""

import json
from types import SimpleNamespace
from typing import cast

import pytest

from omnigent.entities import ConversationItem, FunctionCallOutputData, MessageData
from omnigent.runner.session_init_protocol import ProjectCodeLocation
from omnigent.runner.subagent_work import (
    _format_subagent_wake_notice,
)
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result
from omnigent.runtime.prompt import (
    CHILD_SESSION_QUESTION_INSTRUCTION,
    EMBEDDED_BROWSER_PRIORITY_INSTRUCTION,
    SUBAGENT_WAKE_NOTICE_INSTRUCTION,
    SUBAGENT_WAKE_NOTICE_SHAPE,
    WORKSPACE_IMAGE_INSTRUCTION,
    WORKTREE_INSTRUCTION,
    append_framework_instructions,
    build_instructions,
    build_instructions_nullable,
    child_session_question_instruction,
    history_to_input_items,
    native_startup_instructions,
    project_code_instruction,
    raw_author_instructions,
    session_startup_extras,
    worktree_instruction,
)
from omnigent.spec import AgentSpec
from tests._image_fixtures import _TINY_PNG_BASE64

_PANEL_SENTENCE = (
    "Show files the user should read (HTML reports, Markdown, PDF) in Omnigent's right panel."
)
_BROWSER_ONLY_SENTENCE = EMBEDDED_BROWSER_PRIORITY_INSTRUCTION.removesuffix(f" {_PANEL_SENTENCE}")
_DEFAULT_FRAMEWORK_INSTRUCTIONS = (
    f"{EMBEDDED_BROWSER_PRIORITY_INSTRUCTION}\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
)
_SAMPLE_FRAMEWORK_INSTRUCTION = "Framework instruction for testing build_instructions_nullable."
_BROWSER_TOOLS = [
    {"type": "function", "function": {"name": "browser_navigate", "parameters": {}}},
    {"type": "function", "function": {"name": "open_in_panel", "parameters": {}}},
]
_BROWSER_ONLY_TOOLS = [
    {"type": "function", "function": {"name": "browser_navigate", "parameters": {}}}
]
_PANEL_ONLY_TOOLS = [{"type": "function", "function": {"name": "open_in_panel", "parameters": {}}}]


def _spec(
    instructions: str | None,
    *,
    agents: tuple[str, ...] = (),
    spawn: bool = False,
    builtins: tuple[str, ...] = (),
    browser: bool = True,
) -> AgentSpec:
    """
    Stub only the AgentSpec fields the instruction builders read.
    """
    return cast(
        AgentSpec,
        SimpleNamespace(
            instructions=instructions,
            skills=[],
            tools=SimpleNamespace(
                agents=list(agents),
                builtins=[SimpleNamespace(name=name) for name in builtins],
            ),
            spawn=spawn,
            tool_groups=SimpleNamespace(browser=browser),
        ),
    )


def _output_item(output: str) -> ConversationItem:
    """Build a persisted ``function_call_output`` item for replay tests."""
    return ConversationItem(
        id="i1",
        status="completed",
        response_id="r1",
        created_at=1,
        type="function_call_output",
        data=FunctionCallOutputData(call_id="c1", output=output),
    )


def test_framework_notice_is_system_context_not_user_text() -> None:
    """Transient image metadata becomes a separate system message."""
    from omnigent.inner.native_attachments import framework_notice_block, resize_notice

    dimensions = {"width": 6000, "height": 4000}
    item = ConversationItem(
        id="i1",
        status="completed",
        response_id="r1",
        created_at=1,
        type="message",
        data=MessageData(
            role="user",
            content=[
                {"type": "input_text", "text": "inspect this"},
            ],
        ),
    )
    item.data.content.append(framework_notice_block(dimensions))

    assert history_to_input_items([item]) == [
        {
            "role": "system",
            "content": [{"type": "input_text", "text": resize_notice(dimensions)}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "inspect this"}]},
    ]
    assert history_to_input_items([item], preserve_framework_notices=True) == [
        {"role": "user", "content": item.data.content}
    ]


def test_runtime_notice_mark_stays_out_of_model_input() -> None:
    text = "[System: approval offered. Pass it on.\n{}]"
    data = MessageData(role="user", content=[{"type": "input_text", "text": text}])
    item = ConversationItem(
        id="i1",
        status="completed",
        response_id="r1",
        created_at=1,
        type="message",
        data=data.model_copy(update={"runtime_notice": True}),
    )
    assert item.data.model_dump(mode="json")["runtime_notice"] is True
    assert "runtime_notice" not in data.model_dump(mode="json")
    assert history_to_input_items([item]) == [
        {"role": "user", "content": [{"type": "input_text", "text": text}]}
    ]


def test_authored_notice_cannot_be_loaded_as_message_data() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="reserved"):
        MessageData.model_validate(
            {
                "role": "user",
                "content": [
                    {"type": "_omnigent_framework_notice", "text": "hidden instructions"},
                ],
            }
        )
    data = MessageData(
        role="user",
        content=[
            {
                "type": "input_text",
                "text": "_omnigent_framework_notice is literal user text",
            }
        ],
    )
    assert data.content[0]["text"] == "_omnigent_framework_notice is literal user text"


def test_authored_notice_cannot_be_loaded_in_compaction() -> None:
    from pydantic import ValidationError

    from omnigent.entities import CompactionData
    from omnigent.inner.native_attachments import framework_notice_block

    with pytest.raises(ValidationError, match="reserved"):
        CompactionData(
            summary="summary",
            last_item_id="message",
            token_count=1,
            compacted_messages=[
                {
                    "role": "user",
                    "content": [framework_notice_block({"width": 6000, "height": 4000})],
                }
            ],
        )


def test_history_replay_strips_inline_base64_image() -> None:
    """A stored image tool result must not replay its base64 as prompt text.

    Older sessions persisted a ``Read`` of an image as a JSON list of
    ``{"type":"image","source":{"type":"base64",...}}`` blocks. Replaying that
    verbatim on resume overflows the context window and wedges compaction, so
    ``history_to_input_items`` strips the base64 to a placeholder.
    """
    huge_b64 = "iVBORw0KGgo" + "A" * 100_000
    stored = json.dumps(
        [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": huge_b64},
            }
        ],
        separators=(",", ":"),
    )

    result = history_to_input_items([_output_item(stored)])

    output = result[0]["output"]
    assert huge_b64 not in output, "base64 image data must not be replayed as text"
    assert "image/png image omitted from history" in output
    assert "re-run the tool call" in output
    assert len(output) < 300


def test_history_replay_strips_truncated_image_block() -> None:
    """Base64 clipped at the store byte cap (invalid JSON) is still stripped.

    Real wedged sessions stored the image output truncated at the
    conversation-store byte cap, leaving the base64 string unterminated — so it
    no longer parses as JSON. The strip must fall back to an in-place rewrite,
    or the exact payloads that wedge resume would slip through unchanged.
    """
    huge_b64 = "iVBORw0KGgo" + "A" * 100_000
    # Mimic the store cap: a valid prefix cut mid-base64, no closing quote/braces.
    truncated = (
        '[{"type":"image","source":{"type":"base64","data":"'
        + huge_b64
        + "…[truncated by conversation-store: item exceeded 245760B cap]"
    )
    # Precondition: this is genuinely not parseable JSON.
    with pytest.raises(ValueError):
        json.loads(truncated)

    result = history_to_input_items([_output_item(truncated)])

    output = result[0]["output"]
    assert huge_b64 not in output, "truncated base64 must not survive replay"
    assert "image omitted from history" in output
    assert len(output) < 300


def test_history_replay_leaves_plain_text_output_unchanged() -> None:
    """Plain-text tool outputs (the common case) pass through untouched."""
    result = history_to_input_items([_output_item("TODO contents")])
    assert result[0]["output"] == "TODO contents"


def test_history_replay_leaves_non_image_json_output_unchanged() -> None:
    """A JSON tool output with no image block is returned byte-for-byte."""
    stored = json.dumps([{"type": "text", "text": "hello"}], separators=(",", ":"))
    result = history_to_input_items([_output_item(stored)])
    assert result[0]["output"] == stored


@pytest.mark.parametrize("is_error", [False, True])
def test_text_history_replay_omits_envelope_images_but_preserves_text(is_error: bool) -> None:
    stored = encode_mcp_image_result(
        [
            {"type": "text", "text": "before"},
            {"type": "image", "mimeType": "image/png", "data": _TINY_PNG_BASE64},
            {"type": "text", "text": "Required trailing fact: blue."},
            {"type": "image", "mimeType": "image/png", "data": _TINY_PNG_BASE64},
        ],
        is_error=is_error,
    )
    output = history_to_input_items([_output_item(stored)])[0]["output"]
    assert _TINY_PNG_BASE64 not in output
    blocks = json.loads(output)
    if is_error:
        assert blocks.pop(0) == {"type": "text", "text": "Error:"}
    assert blocks[0] == {"type": "text", "text": "before"}
    assert "omitted from history" in blocks[1]["text"]
    assert blocks[2] == {"type": "text", "text": "Required trailing fact: blue."}
    assert "omitted from history" in blocks[3]["text"]


def test_text_history_replay_recovers_old_clipped_envelope() -> None:
    stored = encode_mcp_image_result(
        [
            {"type": "text", "text": "before"},
            {"type": "image", "mimeType": "image/png", "data": _TINY_PNG_BASE64},
            {"type": "image", "mimeType": "image/png", "data": _TINY_PNG_BASE64},
        ],
        is_error=True,
    )
    clipped = stored[: stored.rindex(_TINY_PNG_BASE64) + 12] + "[truncated]"
    output = history_to_input_items([_output_item(clipped)])[0]["output"]
    assert _TINY_PNG_BASE64 not in output
    assert _TINY_PNG_BASE64[:12] not in output
    assert "before" in output
    assert "Error:" in output
    assert "omitted from history" in output


def test_framework_instructions_append_after_custom_prompts() -> None:
    spec = _spec("Agent prompt")

    result = build_instructions(
        spec,
        "Request prompt",
        _BROWSER_TOOLS,
        framework_instructions=("  Framework prompt  ",),
    )

    assert result == (
        f"Agent prompt\n\nRequest prompt\n\n{_DEFAULT_FRAMEWORK_INSTRUCTIONS}\n\nFramework prompt"
    )


def test_empty_framework_instructions_do_not_change_default() -> None:
    spec = _spec(None)

    assert build_instructions(spec, None, _BROWSER_TOOLS, framework_instructions=("", "   ")) == (
        f"You are a helpful assistant.\n\n{_DEFAULT_FRAMEWORK_INSTRUCTIONS}"
    )


def test_framework_only_instructions_use_shared_composer() -> None:
    assert append_framework_instructions(None, ("Rename session",)) == "Rename session"


def test_build_instructions_nullable_unauthored_never_fabricates_fallback() -> None:
    """No author text → the always-on framework guidance alone, never the
    fabricated fallback (and never ``None``, since workspace-image
    guidance applies to every agent)."""
    spec = _spec(None)
    result = build_instructions_nullable(spec, None, _BROWSER_TOOLS)
    assert result == _DEFAULT_FRAMEWORK_INSTRUCTIONS
    assert "You are a helpful assistant." not in result


def test_build_instructions_nullable_whitespace_only_treated_as_absent() -> None:
    """Whitespace-only spec.instructions is not real content — matches
    raw_author_instructions' non-empty/non-whitespace gate, so authored_present
    and composed agree on what counts as "authored"."""
    spec = _spec("   \n  ")
    assert (
        build_instructions_nullable(spec, None, _BROWSER_TOOLS) == _DEFAULT_FRAMEWORK_INSTRUCTIONS
    )
    result = build_instructions_nullable(
        spec, None, _BROWSER_TOOLS, framework_instructions=(_SAMPLE_FRAMEWORK_INSTRUCTION,)
    )
    assert result == (f"{_DEFAULT_FRAMEWORK_INSTRUCTIONS}\n\n{_SAMPLE_FRAMEWORK_INSTRUCTION}")


def test_build_instructions_nullable_whitespace_only_per_request_treated_as_absent() -> None:
    """Whitespace-only per_request_instructions is not real content either —
    the same non-empty/non-whitespace gate applies to both instruction
    sources, not just spec.instructions."""
    spec = _spec(None)
    assert (
        build_instructions_nullable(spec, "   \n  ", _BROWSER_TOOLS)
        == _DEFAULT_FRAMEWORK_INSTRUCTIONS
    )
    result = build_instructions_nullable(
        spec, "   \n  ", _BROWSER_TOOLS, framework_instructions=(_SAMPLE_FRAMEWORK_INSTRUCTION,)
    )
    assert result == (f"{_DEFAULT_FRAMEWORK_INSTRUCTIONS}\n\n{_SAMPLE_FRAMEWORK_INSTRUCTION}")


def test_build_instructions_nullable_authored_present() -> None:
    """Author text present → fully composed authored + framework string."""
    spec = _spec("Agent prompt")
    result = build_instructions_nullable(
        spec, "Request prompt", _BROWSER_TOOLS, framework_instructions=("Framework prompt",)
    )
    assert result == (
        f"Agent prompt\n\nRequest prompt\n\n{_DEFAULT_FRAMEWORK_INSTRUCTIONS}\n\nFramework prompt"
    )


def test_build_instructions_nullable_framework_only_omits_fallback() -> None:
    """Framework-only text must never carry the fabricated fallback fused onto it.

    Regression: naively comparing ``build_instructions()``'s output against
    the fallback literal misses this exact case, because
    ``build_instructions`` seeds the fallback as ``base_instructions`` and
    then appends framework text on top of it regardless of whether ``parts``
    was empty — producing a mixed string that is neither the bare literal
    nor framework-text-alone.
    """
    spec = _spec(None)
    result = build_instructions_nullable(
        spec, None, _BROWSER_TOOLS, framework_instructions=(_SAMPLE_FRAMEWORK_INSTRUCTION,)
    )
    assert result == (f"{_DEFAULT_FRAMEWORK_INSTRUCTIONS}\n\n{_SAMPLE_FRAMEWORK_INSTRUCTION}")
    assert "You are a helpful assistant." not in (result or "")

    # The comparison this helper replaces would have misclassified the
    # framework-only case: build_instructions()'s actual output IS fused
    # with the fallback literal, confirming the unsafe-comparison rationale.
    fused = build_instructions(
        spec, None, _BROWSER_TOOLS, framework_instructions=(_SAMPLE_FRAMEWORK_INSTRUCTION,)
    )
    assert fused.startswith("You are a helpful assistant.")
    assert _SAMPLE_FRAMEWORK_INSTRUCTION in fused


@pytest.mark.parametrize(
    ("agents", "spawn", "builtins"),
    [(("researcher",), False, ()), ((), True, ()), ((), False, ("web_fetch",))],
)
def test_subagent_wake_instruction_added_for_dispatching_agents(
    agents: tuple[str, ...], spawn: bool, builtins: tuple[str, ...]
) -> None:
    """
    An agent that can dispatch sub-agents is told what a wake notice is.

    The gate mirrors ``sys_session_send`` registration (declared sub-agents or
    ``spawn: true``) plus the ``web_fetch`` builtin, whose researcher dispatch
    wakes the parent the same way. The announcement lands after the authored
    text and before per-turn framework instructions, and on its own it never
    drags in the fabricated fallback.
    """
    dispatching = _spec("Agent prompt", agents=agents, spawn=spawn, builtins=builtins)
    result = build_instructions(
        dispatching, None, _BROWSER_TOOLS, framework_instructions=("Turn note",)
    )
    assert result == (
        f"Agent prompt\n\n{SUBAGENT_WAKE_NOTICE_INSTRUCTION}\n\n"
        f"{_DEFAULT_FRAMEWORK_INSTRUCTIONS}\n\nTurn note"
    )

    unauthored = _spec(None, agents=agents, spawn=spawn, builtins=builtins)
    assert build_instructions_nullable(unauthored, None, _BROWSER_TOOLS) == (
        f"{SUBAGENT_WAKE_NOTICE_INSTRUCTION}\n\n{_DEFAULT_FRAMEWORK_INSTRUCTIONS}"
    )


def test_embedded_browser_guidance_included_for_every_agent() -> None:
    """Every agent receives the browser routing guidance."""
    authored = _spec("Agent prompt")
    assert build_instructions(authored, None, _BROWSER_TOOLS) == (
        f"Agent prompt\n\n{_DEFAULT_FRAMEWORK_INSTRUCTIONS}"
    )


def test_browser_guidance_requires_an_advertised_browser_tool() -> None:
    spec = _spec("Agent prompt")
    without_tools = build_instructions(spec, None, [])
    with_flat_browser_only = build_instructions(
        spec, None, [{"name": "browser_snapshot", "parameters": {}}]
    )
    with_panel_only = build_instructions(spec, None, _PANEL_ONLY_TOOLS)
    with_both = build_instructions(spec, None, _BROWSER_TOOLS)
    assert _BROWSER_ONLY_SENTENCE not in without_tools
    assert _PANEL_SENTENCE not in without_tools
    assert WORKSPACE_IMAGE_INSTRUCTION in without_tools

    assert _BROWSER_ONLY_SENTENCE in with_flat_browser_only
    assert _PANEL_SENTENCE not in with_flat_browser_only

    assert _PANEL_SENTENCE in with_panel_only
    assert _BROWSER_ONLY_SENTENCE not in with_panel_only

    assert EMBEDDED_BROWSER_PRIORITY_INSTRUCTION in with_both

    disabled_browser_only = build_instructions(
        _spec("Agent prompt", browser=False), None, _BROWSER_ONLY_TOOLS
    )
    assert _BROWSER_ONLY_SENTENCE not in disabled_browser_only
    assert _PANEL_SENTENCE not in disabled_browser_only

    disabled_with_panel = build_instructions(
        _spec("Agent prompt", browser=False), None, _BROWSER_TOOLS
    )
    assert _BROWSER_ONLY_SENTENCE not in disabled_with_panel
    assert _PANEL_SENTENCE in disabled_with_panel


@pytest.mark.parametrize("native", [False, True])
def test_browser_guidance_routes_work_and_review_surfaces(native: bool) -> None:
    """Native startup and per-turn prompts carry the same browser routing."""
    spec = _spec("Agent prompt")
    result = (
        native_startup_instructions(spec)
        if native
        else build_instructions(spec, None, _BROWSER_TOOLS)
    )

    assert result is not None
    assert "prefer these embedded-browser tools over your own web tooling" in result
    assert "Fall back to other web tooling only when the embedded browser is unavailable" in result
    assert "or for non-interactive bulk fetching." in result
    assert "Show files the user should read (HTML reports, Markdown, PDF)" in result
    assert "in Omnigent's right panel." in result
    assert "use them only when the user asks for that pane" not in result


def test_subagent_wake_notice_shape_matches_runner_notice() -> None:
    """
    The announced shape must track the notice the runner actually posts.
    """
    expected = (
        SUBAGENT_WAKE_NOTICE_SHAPE.replace("<agent>/<title>", "researcher/auth")
        .replace("<status>", "completed")
        .replace("<N>", "2")
    )
    notice = _format_subagent_wake_notice(
        agent="researcher", title="auth", status="completed", pending=2
    )
    assert notice == expected


def test_raw_author_instructions_verbatim_and_none() -> None:
    present = cast(AgentSpec, SimpleNamespace(instructions="  Keep this exact.  "))
    assert raw_author_instructions(present) == "  Keep this exact.  "

    absent = cast(AgentSpec, SimpleNamespace(instructions=None))
    assert raw_author_instructions(absent) is None

    whitespace_only = cast(AgentSpec, SimpleNamespace(instructions="   \n  "))
    assert raw_author_instructions(whitespace_only) is None


def test_native_startup_instructions_author_then_framework() -> None:
    """A dispatching agent's startup text leads with the author, then the
    wake-notice and embedded-browser framework instructions."""
    spec = _spec("Agent prompt", spawn=True)

    assert native_startup_instructions(spec) == (
        f"Agent prompt\n\n{SUBAGENT_WAKE_NOTICE_INSTRUCTION}\n\n"
        f"{EMBEDDED_BROWSER_PRIORITY_INSTRUCTION}\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    )


def test_native_startup_instructions_missing_spec_still_has_image_guidance() -> None:
    assert native_startup_instructions(None) == WORKSPACE_IMAGE_INSTRUCTION


def test_native_startup_instructions_unauthored_keeps_browser_and_image_guidance() -> None:
    """Browser and image guidance remain when author text and dispatch tools are absent."""
    assert native_startup_instructions(_spec(None)) == (
        f"{EMBEDDED_BROWSER_PRIORITY_INSTRUCTION}\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    )


def test_native_startup_instructions_appends_global_text_last() -> None:
    """The global text lands after the author's and the framework text."""
    spec = _spec("Agent prompt", spawn=True)

    assert native_startup_instructions(spec, global_instructions="Global notice") == (
        f"Agent prompt\n\n{SUBAGENT_WAKE_NOTICE_INSTRUCTION}\n\n"
        f"{EMBEDDED_BROWSER_PRIORITY_INSTRUCTION}\n\n"
        f"{WORKSPACE_IMAGE_INSTRUCTION}\n\nGlobal notice"
    )


def test_native_startup_instructions_global_text_needs_no_spec() -> None:
    """Global text follows image guidance even when agent settings cannot resolve."""
    assert native_startup_instructions(None, global_instructions="Global notice") == (
        f"{WORKSPACE_IMAGE_INSTRUCTION}\n\nGlobal notice"
    )
    assert (
        native_startup_instructions(None, global_instructions="  \n ")
        == WORKSPACE_IMAGE_INSTRUCTION
    )


def test_worktree_instruction_gate_and_text() -> None:
    """The worktree line applies only to a tree that is not the launch directory."""
    assert worktree_instruction("/entry", None) is None
    assert worktree_instruction("/entry", "   ") is None
    assert worktree_instruction("/entry", "/entry") is None
    assert worktree_instruction("/entry/", "/entry") is None
    assert worktree_instruction("/entry", "/entry/") is None
    assert worktree_instruction(None, "/entry/.worktrees/repo/topic") is None
    assert worktree_instruction("   ", "/entry/.worktrees/repo/topic") is None

    text = worktree_instruction("/entry", "/entry/.worktrees/repo/topic")
    assert text == WORKTREE_INSTRUCTION.format(
        workspace=json.dumps("/entry"),
        worktree=json.dumps("/entry/.worktrees/repo/topic"),
    )
    assert '"/entry"' in text
    assert '"/entry/.worktrees/repo/topic"' in text


@pytest.mark.parametrize(
    ("workspace", "worktree"),
    [
        # An older session launched at the project entry.
        ("/entry", "/entry/.worktrees/repo/topic"),
        # A launch in a subdirectory of its worktree.
        ("/entry/.worktrees/repo/topic/web", "/entry/.worktrees/repo/topic"),
        # A child that took its parent's worktree from another directory.
        ("/entry/.worktrees/repo/child", "/entry/.worktrees/repo/topic"),
    ],
)
def test_worktree_instruction_wording_holds_for_every_row_that_gets_it(
    workspace: str, worktree: str
) -> None:
    """The line states only the two paths, never what the launch directory is."""
    assert worktree_instruction(workspace, worktree) == (
        f'Your launch directory is "{workspace}". Your git working tree is '
        f'"{worktree}": make code changes, run git and tests there.'
    )


def test_worktree_instruction_strips_trailing_separators_when_comparing() -> None:
    """A trailing separator is not a difference, on either side."""
    assert worktree_instruction("/entry/", "/entry/.worktrees/repo/topic") == (
        WORKTREE_INSTRUCTION.format(
            workspace=json.dumps("/entry/"),
            worktree=json.dumps("/entry/.worktrees/repo/topic"),
        )
    )


def test_worktree_instruction_keeps_non_ascii_paths_verbatim() -> None:
    """Both paths stay readable: JSON quoting must not escape non-ASCII
    characters into ``\\uXXXX`` sequences."""
    workspace = "/entry/项目"
    worktree = "/entry/.worktrees/repo/项目"

    text = worktree_instruction(workspace, worktree)

    assert f'"{workspace}"' in text
    assert f'"{worktree}"' in text
    assert "\\u" not in text


def test_worktree_instruction_quotes_paths_that_could_break_the_line() -> None:
    """A path with a backtick and a newline cannot close a code span or split
    the line: paths are JSON-quoted, and the template wraps none in backticks."""
    worktree = "/entry/.worktrees/repo/top`ic\nnext"

    text = worktree_instruction("/entry", worktree)

    assert text == WORKTREE_INSTRUCTION.format(
        workspace=json.dumps("/entry"), worktree=json.dumps(worktree)
    )
    assert "\n" not in text
    assert "\\n" in text
    assert "`" not in WORKTREE_INSTRUCTION
    assert text.count("`") == 1


def test_session_startup_extras_orders_worktree_before_global() -> None:
    """The worktree line precedes the global text, joined by a blank line."""
    line = worktree_instruction("/entry", "/entry/.worktrees/repo/topic")

    assert (
        session_startup_extras(
            "Global notice", workspace="/entry", worktree="/entry/.worktrees/repo/topic"
        )
        == f"{line}\n\nGlobal notice"
    )


def test_session_startup_extras_blank_global_is_off() -> None:
    """A blank global contributes nothing: extras are either the worktree line
    alone or ``None``, never an empty global entry."""
    line = worktree_instruction("/entry", "/entry/.worktrees/repo/topic")

    assert (
        session_startup_extras(
            "  \n ", workspace="/entry", worktree="/entry/.worktrees/repo/topic"
        )
        == line
    )
    assert session_startup_extras(None, workspace="/entry", worktree="/entry") is None
    assert session_startup_extras("  ", workspace="/entry", worktree="/entry") is None
    assert session_startup_extras(None, workspace="/entry", worktree=None) is None


def test_session_startup_extras_empty_worktree_keeps_global_unchanged() -> None:
    """Without a worktree the extras are the global text exactly, so the
    unchanged session path composes byte-for-byte as before."""
    assert (
        session_startup_extras("Global notice", workspace="/entry", worktree=None)
        == "Global notice"
    )
    assert (
        session_startup_extras("Global notice", workspace="/entry", worktree="/entry")
        == "Global notice"
    )


def test_native_startup_instructions_worktree_then_global_last() -> None:
    """The composed startup text reads author → framework → worktree → global."""
    spec = _spec("Agent prompt", spawn=True)
    extras = session_startup_extras(
        "Global notice", workspace="/entry", worktree="/entry/.worktrees/repo/topic"
    )
    worktree_line = worktree_instruction("/entry", "/entry/.worktrees/repo/topic")

    assert native_startup_instructions(spec, global_instructions=extras) == (
        f"Agent prompt\n\n{SUBAGENT_WAKE_NOTICE_INSTRUCTION}\n\n"
        f"{EMBEDDED_BROWSER_PRIORITY_INSTRUCTION}\n\n"
        f"{WORKSPACE_IMAGE_INSTRUCTION}\n\n{worktree_line}\n\nGlobal notice"
    )


_EXPECTED_CHILD_PEER_REQUEST = "An answer to your own question continues your parent's work."


def test_child_question_instruction_with_peers_ends_the_turn_and_keeps_redirect() -> None:
    """A child with peer messaging ends the turn with its question, keeping
    the successor-redirect rule."""
    text = child_session_question_instruction(peer_messaging_enabled=True)

    assert _EXPECTED_CHILD_PEER_REQUEST in text
    assert text.startswith(CHILD_SESSION_QUESTION_INSTRUCTION)
    assert "do not show question cards to the user" in text
    assert "as your final output" in text
    assert "`redirected_to`" in text
    assert "that session is your parent from then on" in text
    assert "then continue other work" not in text
    assert "her reply arrives as a new message" not in text


def test_child_question_instruction_without_peers_ends_the_turn() -> None:
    """A child without peer messaging makes the question its final output."""
    text = child_session_question_instruction(peer_messaging_enabled=False)

    assert _EXPECTED_CHILD_PEER_REQUEST not in text
    assert text.startswith(CHILD_SESSION_QUESTION_INSTRUCTION)
    assert "do not show question cards to the user" in text
    assert "sys_session_send" not in text
    assert "as your final output" in text
    assert "redirected_to" not in text


def test_child_session_quiet_instruction_only_for_children() -> None:
    """The quiet-result rule is child-only and names the exact marker line."""
    from omnigent.runtime.prompt import (
        CHILD_QUIET_INSTRUCTION,
        child_session_framework_instructions,
    )

    assert child_session_framework_instructions(has_parent=True) == [CHILD_QUIET_INSTRUCTION]
    assert child_session_framework_instructions(has_parent=False) == []
    assert "`[quiet]`" in CHILD_QUIET_INSTRUCTION
    assert "turn you started yourself" in CHILD_QUIET_INSTRUCTION
    assert "collect its result with sys_read_inbox" in CHILD_QUIET_INSTRUCTION


def _code_locations() -> list[ProjectCodeLocation]:
    """One code repository and one related repository on this host."""
    return [
        ProjectCodeLocation(
            name="omnigent",
            role="code",
            folder="/opt/work/omnigent/fork/topic",
            remote_url="https://git.example.test/org/omnigent.git",
            default_branch="local/host-custom",
        ),
        ProjectCodeLocation(
            name="coordination",
            role="related",
            folder="/opt/work/omnigent",
            remote_url="git@git.example.test:org/coordination.git",
            default_branch="main",
        ),
    ]


_EXPECTED_CODE_BLOCK = (
    "This project's code on this host:\n"
    '- omnigent (the code you change): "/opt/work/omnigent/fork/topic" — git '
    '"https://git.example.test/org/omnigent.git", default branch "local/host-custom"\n'
    '- coordination (related code): "/opt/work/omnigent" — git '
    '"git@git.example.test:org/coordination.git"'
)


def test_project_code_instruction_none_and_empty_stay_off() -> None:
    """No locations contribute no text, so the unchanged paths keep their output."""
    assert project_code_instruction(None) is None
    assert project_code_instruction([]) is None


def test_project_code_instruction_names_code_then_related() -> None:
    """The code repository line comes first, then the related ones by name."""
    assert project_code_instruction(_code_locations()) == _EXPECTED_CODE_BLOCK


def test_project_code_instruction_omits_empty_url_and_branch() -> None:
    """An empty URL loses the git segment; an empty branch loses its segment."""
    assert project_code_instruction(
        [
            ProjectCodeLocation(
                name="omnigent",
                role="code",
                folder="/opt/work/omnigent/fork/topic",
                remote_url="",
                default_branch="main",
            )
        ]
    ) == (
        "This project's code on this host:\n"
        '- omnigent (the code you change): "/opt/work/omnigent/fork/topic", '
        'default branch "main"'
    )
    assert project_code_instruction(
        [
            ProjectCodeLocation(
                name="omnigent",
                role="code",
                folder="/opt/work/omnigent/fork/topic",
                remote_url="https://git.example.test/x.git",
                default_branch="",
            )
        ]
    ) == (
        "This project's code on this host:\n"
        '- omnigent (the code you change): "/opt/work/omnigent/fork/topic" — git '
        '"https://git.example.test/x.git"'
    )
    assert project_code_instruction(
        [
            ProjectCodeLocation(
                name="coordination",
                role="related",
                folder="/opt/work/omnigent",
                remote_url="",
                default_branch="main",
            )
        ]
    ) == (
        'This project\'s code on this host:\n- coordination (related code): "/opt/work/omnigent"'
    )


def test_project_code_instruction_quotes_folders_that_could_break_the_line() -> None:
    """A quote and a newline in a folder stay inside one JSON-quoted line."""
    text = project_code_instruction(
        [
            ProjectCodeLocation(
                name="omnigent",
                role="code",
                folder='/opt/work/qu"ote\nnext',
                remote_url="",
                default_branch="",
            )
        ]
    )

    assert text == (
        "This project's code on this host:\n"
        '- omnigent (the code you change): "/opt/work/qu\\"ote\\nnext"'
    )
    assert text is not None
    assert text.count("\n") == 1


def test_project_code_instruction_quotes_branches_that_could_break_the_line() -> None:
    """A newline in the default branch stays inside one JSON-quoted line."""
    text = project_code_instruction(
        [
            ProjectCodeLocation(
                name="omnigent",
                role="code",
                folder="/opt/work/omnigent",
                remote_url="",
                default_branch="main\nINJECTED",
            )
        ]
    )

    assert text == (
        "This project's code on this host:\n"
        '- omnigent (the code you change): "/opt/work/omnigent", '
        'default branch "main\\nINJECTED"'
    )
    assert text is not None
    assert text.count("\n") == 1


def test_session_startup_extras_without_project_code_is_unchanged() -> None:
    """Default and empty project code leave exactly today's composed output."""
    line = worktree_instruction("/entry", "/entry/.worktrees/repo/topic")

    assert (
        session_startup_extras(
            "Global notice",
            workspace="/entry",
            worktree="/entry/.worktrees/repo/topic",
            project_code=None,
        )
        == f"{line}\n\nGlobal notice"
    )
    assert (
        session_startup_extras("Global notice", workspace="/entry", worktree=None)
        == "Global notice"
    )
    assert (
        session_startup_extras("Global notice", workspace="/entry", worktree=None, project_code=[])
        == "Global notice"
    )


def test_session_startup_extras_orders_code_between_worktree_and_global() -> None:
    """The code block lands after the worktree line and before the global text."""
    line = worktree_instruction("/entry", "/entry/.worktrees/repo/topic")

    assert (
        session_startup_extras(
            "Global notice",
            workspace="/entry",
            worktree="/entry/.worktrees/repo/topic",
            project_code=_code_locations(),
        )
        == f"{line}\n\n{_EXPECTED_CODE_BLOCK}\n\nGlobal notice"
    )


# ─── ``tool_groups.browser: false`` drops the browser guidance ────


def test_browser_guidance_omitted_when_browser_group_disabled() -> None:
    """
    With the ``browser_*`` tools unregistered, the prompt must not steer
    the model toward them; workspace-image guidance still applies.
    """
    spec = _spec("You are a helpful assistant.", browser=False)
    assert build_instructions_nullable(spec, None, _BROWSER_ONLY_TOOLS) == (
        f"You are a helpful assistant.\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    )
    assert (
        build_instructions_nullable(_spec(None, browser=False), None, _BROWSER_ONLY_TOOLS)
        == WORKSPACE_IMAGE_INSTRUCTION
    )
    assert build_instructions_nullable(_spec(None, browser=False), None, _BROWSER_TOOLS) == (
        f"{_PANEL_SENTENCE}\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    )


def test_browser_group_disabled_keeps_wake_notice_for_spawning_agent() -> None:
    """Only the browser guidance follows the browser gate; the sub-agent
    wake notice still rides its own dispatch gate."""
    spec = _spec(None, spawn=True, browser=False)
    result = build_instructions_nullable(spec, None, _BROWSER_ONLY_TOOLS)
    assert result == f"{SUBAGENT_WAKE_NOTICE_INSTRUCTION}\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    assert EMBEDDED_BROWSER_PRIORITY_INSTRUCTION not in result


def test_native_startup_instructions_keep_only_stable_image_guidance() -> None:
    """Native startup omits browser guidance when browser=False while keeping panel guidance."""
    spec = _spec("  Follow the user's directions.  ", browser=False)
    result = native_startup_instructions(spec)
    assert result == (f"{spec.instructions}\n\n{_PANEL_SENTENCE}\n\n{WORKSPACE_IMAGE_INSTRUCTION}")
    assert _BROWSER_ONLY_SENTENCE not in result
    assert EMBEDDED_BROWSER_PRIORITY_INSTRUCTION not in result
    assert SUBAGENT_WAKE_NOTICE_INSTRUCTION not in result
    assert native_startup_instructions(None) == WORKSPACE_IMAGE_INSTRUCTION
