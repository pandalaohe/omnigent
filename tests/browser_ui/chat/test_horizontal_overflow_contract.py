"""Browser contract for transcript horizontal-overflow lock and card wrapping."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    list_payload,
    message_item,
    tool_call_items,
)
from tests.browser_ui.conftest import BrowserContract

_LONG_PATH = (
    "/opt/work/example/workspace/.worktrees/service/"
    "feature-long-unbroken-worktree-segment-alpha-0123456789/subpath/"
    "very_long_file_name_without_spaces_0123456789.tsx"
)
_HEX_ID_A = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
_HEX_ID_B = "f0e1d2c3b4a5061728394a5b6c7d8e9f"
_LONG_URL = (
    "https://docs.example.com/workspaces/team-alpha/services/api-gateway/"
    "revisions/1a2b3c4d5e6f708192a3b4c5d6e7f809/diff#file-section-unbroken"
)
_LONG_TOOL = (
    "mcp__example_provider_long_unbroken_mcp_server_segment_without_breaks_0123456789abcdef__"
    "long_unbroken_tool_operation_name_without_any_breaks_012345"
)
_LONG_INLINE = (
    "very_long_inline_code_identifier_with_nested/path/and/segments/"
    "example_config_value_0123456789_abcdef"
)
_LONG_PRE = "X" * 160 + "_" + "Y" * 80
_LONG_CMD = (
    "/opt/work/example/bin/long_unbroken_runner_command_without_spaces "
    "--config=/opt/work/example/config/long_unbroken_profile_name_0123456789.toml"
)

_AUDIT_OVERFLOW_JS = """() => {
  const vw = window.innerWidth;
  const docEl = document.scrollingElement || document.documentElement;
  const shellEl = document.querySelector('.app-shell');
  const transcriptEl = document.querySelector('.session-chat-transcript');
  const conversationEl = document.querySelector('[role="log"]');
  const scroller = document.querySelector('[role="log"] > div');
  const scrollerRect = scroller ? scroller.getBoundingClientRect() : null;
  const scrollerLeft = scrollerRect ? scrollerRect.left : 0;
  const scrollerRight = scrollerRect ? scrollerRect.right : vw;
  const shellOverflowX = shellEl ? getComputedStyle(shellEl).overflowX : null;
  const transcriptOverflowX = transcriptEl ? getComputedStyle(transcriptEl).overflowX : null;
  const conversationOverflowX = conversationEl ? getComputedStyle(conversationEl).overflowX : null;
  const scrollerOverflowX = scroller ? getComputedStyle(scroller).overflowX : null;
  let scrollerMoved = 0;
  if (scroller) {
    const before = scroller.scrollLeft;
    scroller.scrollLeft = 40;
    scrollerMoved = scroller.scrollLeft;
    scroller.scrollLeft = before;
  }

  const intentionalInnerSelector =
    'pre, table, [data-streamdown="code-block-body"], ' +
    '[data-streamdown="table-wrapper"] > div:has(> table[data-streamdown="table"]), ' +
    '[data-testid="tool-prose-value"], [data-code-highlighted], ' +
    '[data-slot="alert"] pre, [data-slot="alert"] table';

  const isScrollXContainer = (el) => {
    const ox = getComputedStyle(el).overflowX;
    return ox === 'auto' || ox === 'scroll';
  };

  const hasIntentionalScrollXAncestor = (el, limitLeft, limitRight) => {
    let cur = el.parentElement;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      if (cur === scroller || cur === conversationEl) break;
      if (cur.matches(intentionalInnerSelector) && isScrollXContainer(cur)) {
        const cr = cur.getBoundingClientRect();
        if (cr.left >= limitLeft - 1.0 && cr.right <= limitRight + 1.0) {
          return true;
        }
      }
      cur = cur.parentElement;
    }
    return false;
  };

  const hasBoundedEllipsisAncestor = (el, limitLeft, limitRight) => {
    let cur = el.parentElement;
    while (cur && scroller && cur !== scroller && scroller.contains(cur)) {
      const cs = getComputedStyle(cur);
      const ox = cs.overflowX;
      const cr = cur.getBoundingClientRect();
      if (
        (ox === 'hidden' || ox === 'clip') &&
        cs.textOverflow === 'ellipsis' &&
        cr.left >= limitLeft - 1.0 &&
        cr.right <= limitRight + 1.0
      ) {
        return true;
      }
      cur = cur.parentElement;
    }
    return false;
  };

  const offenders = [];
  for (const el of document.querySelectorAll('*')) {
    if (el === document.documentElement || el === document.body) continue;
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    if (!el.checkVisibility({visibilityProperty: true, opacityProperty: true})) continue;
    if (el.getAttribute('aria-hidden') === 'true') continue;
    const collapsedAside = 'aside[aria-label="Workspace"][data-state="closed"]';
    if (el.closest(`[inert], [data-collapsed="true"], ${collapsedAside}`)) {
      continue;
    }
    if (style.clip === 'rect(0px, 0px, 0px, 0px)' || style.clipPath === 'inset(50%)') continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 1 && r.height <= 1) continue;
    if (r.width <= 0 || r.height <= 0) continue;
    if (r.bottom <= 0 || r.top >= window.innerHeight * 6) continue;

    const inScroller = Boolean(scroller && scroller.contains(el));
    const limitLeft = inScroller ? Math.max(0, scrollerLeft) : 0;
    const limitRight = inScroller ? Math.min(vw, scrollerRight) : vw;

    if (hasIntentionalScrollXAncestor(el, limitLeft, limitRight)) continue;
    if (inScroller && hasBoundedEllipsisAncestor(el, limitLeft, limitRight)) continue;

    if (r.left < limitLeft - 1.0 || r.right > limitRight + 1.0) {
      offenders.push({
        tag: el.tagName,
        testId: el.getAttribute('data-testid'),
        slot: el.getAttribute('data-slot'),
        cls: typeof el.className === 'string' ? el.className.slice(0, 100) : '',
        left: Math.round(r.left * 10) / 10,
        limitLeft: Math.round(limitLeft * 10) / 10,
        right: Math.round(r.right * 10) / 10,
        limitRight: Math.round(limitRight * 10) / 10,
        scrollWidth: Math.round(el.scrollWidth),
        clientWidth: Math.round(el.clientWidth),
        vw,
        text: (el.textContent || '').trim().slice(0, 60),
      });
      if (offenders.length >= 20) break;
    }
  }

  return {
    innerWidth: vw,
    docScrollWidth: Math.round(docEl.scrollWidth),
    docClientWidth: Math.round(docEl.clientWidth),
    htmlScrollWidth: Math.round(document.documentElement.scrollWidth),
    windowScrollX: Math.round(window.scrollX),
    shellOverflowX,
    transcriptOverflowX,
    conversationOverflowX,
    scrollerOverflowX,
    scrollerLeft: Math.round(scrollerLeft * 10) / 10,
    scrollerRight: Math.round(scrollerRight * 10) / 10,
    scrollerScrollWidth: scroller ? Math.round(scroller.scrollWidth) : null,
    scrollerClientWidth: scroller ? Math.round(scroller.clientWidth) : null,
    scrollerMoved,
    offenders,
  };
}"""


def _seed_overflow_fixture(chat: ChatSessionContract, browser_contract: BrowserContract) -> None:
    """Seed one transcript containing long unbroken strings in every message and card kind."""
    env_api = f"/v1/sessions/{chat.session_id}/resources/environments/default"
    browser_contract.json(env_api, {"metadata": {"root": "/opt/work/example/workspace"}})
    browser_contract.json(f"{env_api}/changes", list_payload([]))
    browser_contract.json(
        re.compile(
            rf"^{re.escape(browser_contract.base_url)}{re.escape(env_api)}"
            r"/filesystem(?:/.*)?(?:\?.*)?$"
        ),
        list_payload([]),
    )
    browser_contract.json(f"/v1/sessions/{chat.session_id}/comments", [])

    child_id = _HEX_ID_A
    browser_contract.json(
        "/v1/sessions/parent-session",
        {**chat.session_snapshot(), "id": "parent-session", "title": "CoordinatorSession_012345"},
    )
    browser_contract.json(
        f"/v1/sessions/{child_id}",
        {
            **chat.session_snapshot(),
            "id": child_id,
            "title": "WorkerSession_UnbrokenTitle_0123456789abcdef",
            "parent_session_id": chat.session_id,
            "kind": "sub_agent",
        },
    )

    advice_output = json.dumps(
        {
            "recommendations": [
                {
                    "title": f"task_{_HEX_ID_A}_{_LONG_TOOL}",
                    "agent": "worker_agent_long_name_0123456789",
                    "model": "example-provider/model-very-long-identifier-0123456789",
                    "rationale": f"Inspect {_LONG_PATH} and {_LONG_URL} before edits.",
                }
            ]
        }
    )

    wide_table = (
        "| ColumnPath | Identifier | EndpointURL | ToolSymbol | State | Notes |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        f"| `{_LONG_PATH}` | `{_HEX_ID_A}` | {_LONG_URL} | `{_LONG_TOOL}` | ready | "
        f"WideCell_{_LONG_INLINE} |\n"
    )

    peer_text = (
        f"[Peer message from session {_HEX_ID_A} msg={_HEX_ID_B} "
        '"LongUnbrokenPeerSessionTitleWithoutSpaces0123456789" '
        "(example-agent-worker · project-alpha) "
        "ref=ref_token_0123456789abcdef0123456789abcdef]\n\n"
        f"Compare `{_LONG_PATH}` against {_LONG_URL} ({_HEX_ID_B})."
    )

    system_text = (
        f"[System: task_completed LongUnbrokenSystemNoticeTitleWithoutSpaces_{_HEX_ID_A}]\n\n"
        f"Artifact saved at {_LONG_PATH} ({_LONG_URL})."
    )

    chronological: list[dict[str, Any]] = [
        message_item(
            "msg-user-long",
            "user",
            (
                f"Check path `{_LONG_PATH}`, id `{_HEX_ID_A}`, inline `{_LONG_INLINE}`, "
                f"and URL {_LONG_URL}.\n\n```text\n{_LONG_PRE}\n```"
            ),
            response_id="resp-long-1",
        ),
        {
            "id": "reason-long",
            "response_id": "resp-long-1",
            "type": "reasoning",
            "status": "completed",
            "model": "browser-model",
            "summary": [
                {
                    "type": "summary_text",
                    "text": f"Investigating_{_LONG_INLINE}",
                }
            ],
            "content": [
                {
                    "type": "reasoning_text",
                    "text": f"Inspect `{_LONG_PATH}` ({_HEX_ID_A}) and {_LONG_URL}.",
                }
            ],
        },
        *tool_call_items(
            "call-advise-1",
            "sys_advise_models",
            {
                "tasks": [
                    {
                        "title": f"task_{_HEX_ID_A}_{_LONG_TOOL}",
                        "agents": [{"agent": "worker_agent_long_name_0123456789"}],
                    }
                ]
            },
            advice_output,
            response_id="resp-long-1",
        ),
        *tool_call_items(
            "call-tool-long",
            _LONG_TOOL,
            {
                "workspace_path": _LONG_PATH,
                "request_id": _HEX_ID_A,
                "reference_url": _LONG_URL,
                "flags": [_LONG_INLINE],
            },
            json.dumps(
                {
                    "status": "ok",
                    "path": _LONG_PATH,
                    "trace_id": _HEX_ID_B,
                    "url": _LONG_URL,
                    "blob": _LONG_PRE,
                }
            ),
            response_id="resp-long-1",
        ),
        {
            "id": "route-long",
            "response_id": "resp-long-1",
            "type": "routing_decision",
            "status": "completed",
            "model": "example-provider/model-very-long-identifier-0123456789",
            "applied": True,
            "agent": "worker_agent_long_name_0123456789",
            "rationale": f"Selected for {_LONG_PATH} and {_LONG_URL}.",
        },
        {
            "id": "slash-long",
            "response_id": "resp-long-1",
            "type": "slash_command",
            "status": "completed",
            "kind": "skill",
            "name": f"example-plugin:{_LONG_TOOL}",
            "arguments": f"{_LONG_PATH} {_LONG_URL}",
            "output": f"Loaded {_LONG_PRE}",
        },
        {
            "id": "term-in-long",
            "response_id": "resp-long-1",
            "type": "terminal_command",
            "status": "completed",
            "kind": "input",
            "input": _LONG_CMD,
        },
        {
            "id": "term-out-long",
            "response_id": "resp-long-1",
            "type": "terminal_command",
            "status": "completed",
            "kind": "output",
            "stdout": _LONG_PRE,
            "stderr": _LONG_PATH,
        },
        message_item(
            "msg-assistant-long",
            "assistant",
            (
                f"Path `{_LONG_PATH}`, id `{_HEX_ID_B}`, inline `{_LONG_INLINE}`.\n\n"
                f"Bare URL: {_LONG_URL}\n\n"
                f"Linked: [{_LONG_URL}]({_LONG_URL})\n\n"
                f"```text\n{_LONG_PRE}\n```\n\n"
                f"{wide_table}"
            ),
            response_id="resp-long-1",
        ),
        message_item(
            "msg-peer-long",
            "user",
            peer_text,
            response_id="resp-peer-1",
        ),
        message_item(
            "msg-system-long",
            "user",
            system_text,
            response_id="resp-sys-1",
        ),
        {
            "id": "subagent-act-long",
            "response_id": "resp-sys-1",
            "type": "resource_event",
            "resource_type": "session",
            "event_type": "session.subagent.returned",
            "resource_id": child_id,
            "status": "completed",
            "resource": {
                "title": f"ChildWorker_{_LONG_INLINE}",
                "status": "completed",
            },
        },
        {
            "id": "err-long",
            "response_id": "resp-err-1",
            "type": "error",
            "status": "completed",
            "source": "example-runner",
            "code": "session_rotation_failed",
            "title": f"ErrorIn_{_LONG_TOOL}",
            "message": f"Failed at {_LONG_PATH}\nDiagnostics\n{_LONG_PRE}",
            "cause": f"Could not access {_LONG_URL} ({_HEX_ID_A}).",
            "remediation": _LONG_CMD,
        },
    ]
    chat.set_items(list(reversed(chronological)))


def _emit_live_cards(chat: ChatSessionContract) -> None:
    """Emit responded and pending approval cards plus policy denial over SSE."""
    resolved_req = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit-resolved-1",
        "params": {
            "mode": "form",
            "message": f"Worker wants to call **{_LONG_TOOL}**",
            "phase": "acp_permission",
            "policy_name": "acp_permission",
            "target_session_id": _HEX_ID_A,
            "source": {
                "session_id": _HEX_ID_A,
                "label": _HEX_ID_A,
                "agent": "acp-worker",
                "host": "example-build-host-01",
                "cwd": _LONG_PATH,
            },
            "requestedSchema": {},
        },
    }
    chat.emit({"event": "response.elicitation_request", "data": resolved_req})
    chat.emit(
        {
            "event": "response.elicitation_resolved",
            "data": {
                "elicitation_id": "elicit-resolved-1",
                "action": "accept",
                "reason": f"Approved inside {_LONG_PATH}",
                "answered_by": {
                    "session_id": "parent-session",
                    "title": f"Coordinator_{_HEX_ID_B[:12]}",
                },
            },
        }
    )

    chat.emit(
        {
            "event": "response.policy_denied",
            "data": {
                "phase": f"pre_tool_use_{_LONG_TOOL}",
                "reason": f"Blocked access to {_LONG_PATH} via {_LONG_URL}",
            },
        }
    )

    pending_mirrored = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit-pending-mirrored",
        "params": {
            "mode": "form",
            "message": f"Worker wants to call **{_LONG_TOOL}**",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
            "tool_name": _LONG_TOOL,
            "target_session_id": _HEX_ID_A,
            "content_preview": _LONG_PRE,
            "permission_directories": [_LONG_PATH],
            "source": {
                "session_id": _HEX_ID_A,
                "label": f"worker_{_HEX_ID_A}",
                "agent": "claude-native",
                "host": "example-host-02",
                "cwd": _LONG_PATH,
            },
            "triage": {
                "offer_id": "offer-long-1",
                "root_session_id": "parent-session",
                "mode": "answer",
                "state": "passed",
                "note": f"Verify {_LONG_URL} and {_LONG_PATH}",
                "recommend": "approve",
            },
            "requestedSchema": {},
        },
    }
    chat.emit({"event": "response.elicitation_request", "data": pending_mirrored})

    pending_codex = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit-pending-codex",
        "params": {
            "mode": "form",
            "message": "Codex wants to run command",
            "phase": "codex_command_approval",
            "policy_name": "codex_native_command",
            "command": _LONG_CMD,
            "cwd": _LONG_PATH,
            "reason": f"Inspect {_LONG_URL} ({_HEX_ID_B})",
            "execpolicy_amendment": ["/opt/work/example/bin/long_unbroken_binary_name"],
            "requestedSchema": {},
        },
    }
    chat.emit({"event": "response.elicitation_request", "data": pending_codex})

    pending_question = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit-pending-question",
        "params": {
            "mode": "form",
            "message": "Input needed",
            "phase": "codex_request_user_input",
            "policy_name": "codex_native_request_user_input",
            "context": f"Compare `{_LONG_PATH}` and {_LONG_URL}",
            "ask_user_question": {
                "questions": [
                    {
                        "id": "unbroken_choice",
                        "header": f"Header_{_HEX_ID_A[:12]}",
                        "question": f"Select target for {_LONG_TOOL}?",
                        "multiSelect": False,
                        "options": [
                            {
                                "label": f"Option_{_LONG_INLINE}",
                                "description": f"Applies to {_LONG_PATH} and {_LONG_URL}",
                            }
                        ],
                    }
                ]
            },
            "requestedSchema": {},
        },
    }
    chat.emit({"event": "response.elicitation_request", "data": pending_question})


def _assert_clean_horizontal_lock(page: Page, *, context_label: str) -> dict[str, Any]:
    report = page.evaluate(_AUDIT_OVERFLOW_JS)
    details = json.dumps(report, ensure_ascii=False)
    assert report["docScrollWidth"] <= report["docClientWidth"], f"{context_label}: {details}"
    assert report["htmlScrollWidth"] <= report["innerWidth"], f"{context_label}: {details}"
    assert report["windowScrollX"] == 0, f"{context_label}: {details}"
    assert report["shellOverflowX"] == "clip", f"{context_label}: {details}"
    assert report["transcriptOverflowX"] == "clip", f"{context_label}: {details}"
    assert report["conversationOverflowX"] == "clip", f"{context_label}: {details}"
    assert report["scrollerOverflowX"] in ("clip", "hidden"), f"{context_label}: {details}"
    assert report["scrollerLeft"] >= -1.0, f"{context_label}: {details}"
    assert report["scrollerRight"] <= report["innerWidth"] + 1.0, f"{context_label}: {details}"
    assert report["scrollerScrollWidth"] is not None, f"{context_label}: {details}"
    assert report["scrollerClientWidth"] is not None, f"{context_label}: {details}"
    assert report["scrollerMoved"] == 0, f"{context_label}: {details}"
    assert report["offenders"] == [], f"{context_label}: {details}"
    assert report["scrollerScrollWidth"] <= report["scrollerClientWidth"], (
        f"{context_label}: {details}"
    )
    return report


def _expand_all_visible(page: Page, selector: str, *, max_clicks: int = 24) -> None:
    """Click each visible collapsed trigger without relying on stale .all() indices."""
    locator = page.locator(selector)
    for _ in range(max_clicks):
        clicked = False
        for idx in range(locator.count()):
            candidate = locator.nth(idx)
            if candidate.is_visible():
                candidate.click()
                clicked = True
                break
        if not clicked:
            break


@pytest.mark.parametrize(
    ("width", "height", "mobile"),
    [
        pytest.param(
            390,
            844,
            True,
            marks=pytest.mark.browser_context_args(
                viewport={"width": 390, "height": 844},
                has_touch=True,
                is_mobile=True,
            ),
            id="mobile-390",
        ),
        pytest.param(
            1280,
            844,
            False,
            marks=pytest.mark.browser_context_args(
                viewport={"width": 1280, "height": 844},
                has_touch=False,
                is_mobile=False,
            ),
            id="desktop-side-panel",
        ),
    ],
)
def test_transcript_blocks_and_cards_never_overflow_horizontally(
    page: Page,
    chat_session_contract: ChatSessionContract,
    browser_contract: BrowserContract,
    width: int,
    height: int,
    mobile: bool,
) -> None:
    """Long unbroken strings wrap inside every block kind without widening the transcript."""
    chat = chat_session_contract
    page_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    _seed_overflow_fixture(chat, browser_contract)
    page.emulate_media(reduced_motion="reduce")
    page.set_viewport_size({"width": width, "height": height})
    page.goto(chat.url)
    chat.wait_for_stream()

    _emit_live_cards(chat)

    if not mobile:
        # Narrow desktop chat to a real side-panel width beside the sidebar and rail.
        shell = page.locator(".app-shell")
        if shell.get_attribute("data-sidebar-open") != "true":
            page.get_by_role("button", name="Open sidebar", exact=True).click()
        expand_btn = page.get_by_role("button", name="Expand right panel", exact=True).first
        expect(expand_btn).to_be_visible()
        expand_btn.click()
        rail = page.locator('aside[aria-label="Workspace"]')
        expect(rail).to_have_attribute("data-state", "open")
        rail.evaluate("el => Promise.all(el.getAnimations().map(a => a.finished))")
        page.wait_for_function(
            """() => {
                const el = document.querySelector('[data-chat-surface]');
                return Boolean(el && el.getBoundingClientRect().width < 900);
            }"""
        )
        transcript_width = page.locator("[data-chat-surface]").evaluate(
            "el => Math.round(el.getBoundingClientRect().width)"
        )
        assert transcript_width < 900, (
            f"expected narrow desktop side-panel width, got {transcript_width}"
        )

    responded_card = page.locator('[data-testid="approval-card"][data-state="responded"]')
    expect(responded_card.first).to_be_visible()
    expect(responded_card.first.get_by_test_id("approval-card-source")).to_be_visible()
    expect(
        page.locator('[data-testid="approval-card"][data-state="pending"]').first
    ).to_be_visible()

    # Verify the culprit source-line path actually wrapped onto >= 2 line boxes on narrow widths.
    source_line_rects = (
        responded_card.first.get_by_test_id("approval-card-source")
        .locator("code")
        .evaluate("el => el.getClientRects().length")
    )
    assert source_line_rects >= 2, f"expected wrapped cwd path lines, got {source_line_rects}"

    _assert_clean_horizontal_lock(page, context_label=f"{width}-bottom")

    # On 390px touchscreens, dragging sideways across the card must not pan the column.
    if mobile:
        target_card = responded_card.first
        target_card.scroll_into_view_if_needed()
        card_box = target_card.bounding_box()
        assert card_box is not None
        cx = card_box["x"] + card_box["width"] * 0.65
        cy = card_box["y"] + min(card_box["height"] / 2, 24)
        assert 0 <= cx <= width and 0 <= cy <= height, (
            f"responded card touch origin off-screen ({cx}, {cy}) for {card_box}"
        )
        hits_card = target_card.evaluate(
            "(el, pt) => { const hit = document.elementFromPoint(pt.x, pt.y); "
            "return Boolean(hit && (el === hit || el.contains(hit))); }",
            {"x": cx, "y": cy},
        )
        assert hits_card, f"touch start ({cx}, {cy}) missed responded card: {card_box}"
        cdp = page.context.new_cdp_session(page)
        try:
            cdp.send(
                "Input.dispatchTouchEvent",
                {"type": "touchStart", "touchPoints": [{"x": cx, "y": cy}]},
            )
            cdp.send(
                "Input.dispatchTouchEvent",
                {"type": "touchMove", "touchPoints": [{"x": cx - 80, "y": cy}]},
            )
            page.wait_for_timeout(120)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        finally:
            cdp.detach()
        _assert_clean_horizontal_lock(page, context_label=f"{width}-after-touch-drag")

    # Expand interactive folds and collapsibles so hidden bodies are audited too.
    expected_selectors = {
        "peer-message": '[data-testid="peer-message"]',
        "system-message": '[data-testid="system-message"]',
        "smart-routing-card": '[data-testid="smart-routing-card"]',
        "routing-decision-card": '[data-testid="routing-decision-card"]',
        "tool-value-view": '[data-testid="tool-value-view"]',
        "error-pill": '[data-testid="error-pill"]',
        "policy-notice": '[data-policy-notice="denied"]',
        "table-wrapper": '[data-streamdown="table-wrapper"]',
    }
    seen_selectors: set[str] = set()
    nowrap_tested = False
    table_scroll_verified = False
    tool_row_verified = False

    scroller = page.locator('[role="log"] > div').first
    for frac in (0.0, 0.35, 0.7, 1.0):
        scroller.evaluate("(el, f) => { el.scrollTop = Math.round(el.scrollHeight * f); }", frac)
        page.wait_for_timeout(80)
        # Audit the default collapsed state at this scroll offset before opening folds.
        _assert_clean_horizontal_lock(page, context_label=f"{width}-collapsed-{frac}")
        _expand_all_visible(page, '[data-testid="turn-fold-toggle"][aria-expanded="false"]')
        _expand_all_visible(
            page,
            '[data-testid="expand-session-message"][aria-expanded="false"], '
            'button[aria-expanded="false"]:has-text("Worked"), '
            'button[aria-expanded="false"]:has-text("Thought for"), '
            '[data-testid="system-message"] button[aria-expanded="false"], '
            '[data-testid="smart-routing-raw-toggle"][aria-expanded="false"], '
            '[data-testid="routing-decision-raw-toggle"][aria-expanded="false"], '
            'button[aria-expanded="false"]:has([data-testid="slash-command-card"]), '
            'button[aria-expanded="false"]:has('
            '[data-testid="terminal-command-card"][data-terminal-kind="output"])',
        )
        # Open folded tool groups ("Called 1 tool") before expanding the individual tool row.
        _expand_all_visible(page, 'button[aria-expanded="false"]:has-text("Called ")')
        # Expand the long generic tool row if collapsed so ToolValueView renders.
        tool_trigger = page.locator(
            "button", has_text=re.compile(r"example_provider|Long unbroken")
        )
        for idx in range(tool_trigger.count()):
            btn = tool_trigger.nth(idx)
            if btn.is_visible():
                row_check = btn.evaluate(
                    """el => {
                        const svg = el.querySelector('svg');
                        return {
                            scrollWidth: Math.round(el.scrollWidth),
                            clientWidth: Math.round(el.clientWidth),
                            iconWidth: svg ? Math.round(svg.getBoundingClientRect().width) : 0,
                        };
                    }"""
                )
                assert row_check["scrollWidth"] <= row_check["clientWidth"] + 1, row_check
                assert row_check["iconWidth"] >= 12, row_check
                tool_row_verified = True
                if btn.get_attribute("aria-expanded") == "false":
                    btn.click()
        _assert_clean_horizontal_lock(page, context_label=f"{width}-scroll-{frac}")
        for name, selector in expected_selectors.items():
            if page.locator(selector).count() >= 1:
                seen_selectors.add(name)
        if not table_scroll_verified:
            tw = page.locator('[data-streamdown="table-wrapper"]').first
            if tw.count() > 0 and tw.is_visible():
                table_metrics = tw.evaluate(
                    """el => {
                        const scroller = document.querySelector('[role="log"] > div');
                        const tableScroll = el.querySelector(
                            ':scope > div:has(> table[data-streamdown="table"])'
                        );
                        const table = el.querySelector('table[data-streamdown="table"]');
                        const bubble = el.closest('[data-testid="message-bubble"]');
                        const prose = bubble ? bubble.querySelector('.chat-markdown > p') : null;
                        let moved = 0;
                        if (tableScroll) {
                            const before = tableScroll.scrollLeft;
                            tableScroll.scrollLeft = 40;
                            moved = tableScroll.scrollLeft;
                            tableScroll.scrollLeft = before;
                        }
                        const sr = scroller.getBoundingClientRect();
                        const wr = el.getBoundingClientRect();
                        return {
                            hasTableScroll: Boolean(tableScroll),
                            scrollWidth: tableScroll ? Math.round(tableScroll.scrollWidth) : 0,
                            scrollClientWidth: tableScroll
                                ? Math.round(tableScroll.clientWidth)
                                : 0,
                            wrapperClientWidth: Math.round(el.clientWidth),
                            moved: Math.round(moved),
                            tableDisplay: table ? getComputedStyle(table).display : null,
                            fitsScroller: wr.left >= sr.left - 1 && wr.right <= sr.right + 1,
                            proseWidth: prose
                                ? Math.round(prose.getBoundingClientRect().width)
                                : 0,
                        };
                    }"""
                )
                assert table_metrics["hasTableScroll"], table_metrics
                assert table_metrics["fitsScroller"], table_metrics
                assert table_metrics["tableDisplay"] == "table", table_metrics
                assert table_metrics["scrollWidth"] > table_metrics["scrollClientWidth"], (
                    table_metrics
                )
                assert table_metrics["moved"] > 0, table_metrics
                if not mobile and table_metrics["proseWidth"] > 0:
                    assert (
                        table_metrics["wrapperClientWidth"] >= table_metrics["proseWidth"] - 2
                    ), table_metrics
                table_scroll_verified = True
        if not nowrap_tested:
            for block in page.locator(".chat-code-block").all():
                wrap_btn = block.locator('button[aria-label="Toggle word wrap"]').first
                if wrap_btn.count() > 0 and wrap_btn.is_visible():
                    wrap_btn.click()
                    _assert_clean_horizontal_lock(page, context_label=f"{width}-nowrap-pre")
                    code_body = block.locator('[data-streamdown="code-block-body"]').first
                    code_metrics = code_body.evaluate(
                        """el => {
                            const before = el.scrollLeft;
                            el.scrollLeft = 40;
                            const moved = el.scrollLeft;
                            el.scrollLeft = before;
                            return {
                                scrollWidth: Math.round(el.scrollWidth),
                                clientWidth: Math.round(el.clientWidth),
                                moved: Math.round(moved),
                            };
                        }"""
                    )
                    assert code_metrics["scrollWidth"] > code_metrics["clientWidth"], code_metrics
                    assert code_metrics["moved"] > 0, code_metrics
                    nowrap_tested = True
                    break

    missing = sorted(set(expected_selectors) - seen_selectors)
    assert missing == [], f"unobserved card kinds during overflow sweep: {missing}"
    assert tool_row_verified, "expected to verify long MCP server tool row fit"
    assert table_scroll_verified, "expected to verify Streamdown table inner-scroll & breakout"
    assert nowrap_tested, "expected to test unwrapped code-block horizontal containment"

    assert page_errors == [], page_errors
