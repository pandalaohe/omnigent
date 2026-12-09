"""Browser UI layout and geometry assertions for the auto-permission reviewer UI."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui._layout_helpers import assert_layout
from tests.browser_ui.chat._geometry_helpers import open_live
from tests.browser_ui.chat.conftest import chat_session_contract as chat_session_contract
from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    message_item,
    model_option,
)
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url

_VIEWPORTS = [(1280, 800), (390, 844)]
_LOCALES = ["en", "zh-CN"]

_SAMPLE_PROVIDER: dict[str, Any] = {
    "name": "litellm",
    "display_name": "LiteLLM Gateway",
    "kind": "gateway",
    "base_url": "http://gateway.local:4000/v1",
    "wire_api": "chat",
    "key_set": True,
    "key_source": "stored",
    "editable": True,
    "models": [
        {
            "key": "row-primary",
            "display_name": "ark-seed-2.0-mini-nothink",
            "model_id": "ark-seed-2.0-mini-nothink",
            "status": "listed",
            "used_by": {
                "users": 2,
                "slots": [
                    {"feature": "Voice input", "slot": "Cleanup", "users": 1},
                    {"feature": "Permission reviewer", "slot": "Model", "users": 1},
                ],
            },
        },
        {
            "key": "row-fallback",
            "display_name": "gpt-5.6-luna",
            "model_id": "gpt-5.6-luna",
            "status": "listed",
            "used_by": {
                "users": 1,
                "slots": [{"feature": "Permission reviewer", "slot": "Fallback", "users": 1}],
            },
        },
    ],
    "catalog": {
        "fetched_at": "2026-12-07T10:00:00Z",
        "ids": ["ark-seed-2.0-mini-nothink", "gpt-5.6-luna"],
        "complete": True,
    },
    "used_by": 2,
}

_SAMPLE_REVIEWER: dict[str, Any] = {
    "enabled": True,
    "connection": "litellm",
    "row": "row-primary",
    "model": "ark-seed-2.0-mini-nothink",
    "fallback_row": "row-fallback",
    "fallback_model": "gpt-5.6-luna",
    "effort": "default",
    "policy": "",
    "resolved_model": "ark-seed-2.0-mini-nothink",
    "resolved_fallback_model": "gpt-5.6-luna",
    "default_policy": "Block only severe irreversible actions outside the stated task.",
    "default_policy_version": "v1",
    "prompt_digest": "digest-v1",
    "status": "ready",
    "status_label": "已接上",
    "providers": [_SAMPLE_PROVIDER],
}


def _capture_dir(output_path: str) -> Path:
    override = os.environ.get("REVIEWER_UI_CAPTURE_DIR")
    if override:
        target = Path(override)
        target.mkdir(parents=True, exist_ok=True)
        return target
    target = Path(output_path)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _record_geometry(shot_dir: Path, key: str, metrics: dict[str, Any]) -> None:
    path = shot_dir / "geometry.json"
    existing: dict[str, Any] = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            existing = {}
    existing[key] = metrics
    path.write_text(json.dumps(existing, indent=2, sort_keys=True), encoding="utf-8")


def _seed_settings_contract(browser_contract: BrowserContract) -> None:
    browser_contract.json("/v1/info", {"single_user": True, "features": {}})
    browser_contract.json("/v1/me", {"user_id": "local", "is_admin": True})
    browser_contract.json("/v1/me/permission-reviewer", _SAMPLE_REVIEWER)
    browser_contract.json(
        "/v1/model-connections",
        {"connections": [_SAMPLE_PROVIDER], "can_manage": True},
    )
    browser_contract.json(
        "/v1/model-connections/litellm/catalog",
        _SAMPLE_PROVIDER["catalog"],
    )


@pytest.mark.parametrize("locale", _LOCALES)
@pytest.mark.parametrize(("width", "height"), _VIEWPORTS)
def test_permission_reviewer_settings_fold_layout(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    output_path: str,
    locale: str,
    width: int,
    height: int,
) -> None:
    _seed_settings_contract(browser_contract)
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script(f"localStorage.setItem('omnigent:ui-language', {json.dumps(locale)})")

    page.goto(appearance_url + "/settings/general#auto-reviewer")
    approvals = page.get_by_test_id("settings-group-approvals")
    reviewer = page.get_by_test_id("permission-reviewer-settings")
    trigger = page.get_by_test_id("permission-reviewer-fold-trigger")
    expect(trigger).to_have_attribute("aria-expanded", "true")
    expect(page.get_by_test_id("permission-reviewer-status")).to_be_visible()

    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1
    assert_layout(approvals, f"reviewer-settings-open-{locale}-{width}", Path(output_path))
    shot_dir = _capture_dir(output_path)
    target = reviewer if width < 640 else approvals
    target.scroll_into_view_if_needed()
    target.screenshot(path=str(shot_dir / f"settings-open-{locale}-{width}.png"))

    box_open = reviewer.bounding_box()
    _record_geometry(
        shot_dir,
        f"settings-open-{locale}-{width}",
        {
            "viewport": [width, height],
            "overflow_px": overflow,
            "reviewer_box": box_open,
        },
    )

    # Collapse back and verify the closed summary row and external Save button.
    trigger.click()
    page.mouse.move(0, 0)
    expect(trigger).to_have_attribute("aria-expanded", "false")
    expect(page.get_by_test_id("permission-reviewer-summary")).to_be_visible()
    overflow_closed = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow_closed <= 1
    assert_layout(reviewer, f"reviewer-settings-closed-{locale}-{width}", Path(output_path))
    approvals.screenshot(path=str(shot_dir / f"settings-closed-{locale}-{width}.png"))
    _record_geometry(
        shot_dir,
        f"settings-closed-{locale}-{width}",
        {
            "viewport": [width, height],
            "overflow_px": overflow_closed,
            "reviewer_box": reviewer.bounding_box(),
        },
    )


@pytest.mark.parametrize("locale", _LOCALES)
@pytest.mark.parametrize(("width", "height"), _VIEWPORTS)
def test_model_providers_used_by_layout(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    output_path: str,
    locale: str,
    width: int,
    height: int,
) -> None:
    _seed_settings_contract(browser_contract)
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script(f"localStorage.setItem('omnigent:ui-language', {json.dumps(locale)})")

    page.goto(appearance_url + "/settings/model-providers/litellm")
    used_btn = page.get_by_role("button", name="Used by 2 users")
    expect(used_btn).to_be_visible()
    used_btn.click()

    expected_slot = "自动审查员 · 主模型" if locale == "zh-CN" else "Auto reviewer · Model"
    expect(page.get_by_text(expected_slot, exact=False).first).to_be_visible()

    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1
    main = page.locator("main").first
    assert_layout(main, f"providers-used-by-{locale}-{width}", Path(output_path))
    shot_dir = _capture_dir(output_path)
    page.screenshot(path=str(shot_dir / f"providers-used-by-{locale}-{width}.png"))
    _record_geometry(
        shot_dir,
        f"providers-used-by-{locale}-{width}",
        {"viewport": [width, height], "overflow_px": overflow},
    )


@pytest.mark.parametrize("locale", _LOCALES)
@pytest.mark.parametrize(("width", "height"), _VIEWPORTS)
def test_pi_menu_and_per_call_marks_layout(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
    locale: str,
    width: int,
    height: int,
) -> None:
    chat = chat_session_contract
    chat.set_catalog(
        harness="pi-native",
        models=[model_option("pi-default-model", is_default=True)],
        selected_model="pi-default-model",
    )
    chat.update_session(
        labels={
            "omnigent.pi.permission_tier": "auto",
            "omnigent.pi.permission_tier_revision": "2",
        },
        permission_tier="auto",
        permission_tier_revision=2,
        permission_tier_state="ready",
        permission_tiers_capability=True,
    )
    chat.contract.json("/v1/me/permission-reviewer", _SAMPLE_REVIEWER)
    chat.contract.json(
        "/v1/agent-controls",
        {
            "version": 1,
            "unreadable": False,
            "warnings": [],
            "document": {"version": 1},
            "tiers": {},
            "agents": {
                "pi-native": {
                    "harness": "pi-native",
                    "customized": False,
                    "supports_composite": True,
                    "composite_relabel_only": False,
                    "known_modes": [],
                    "entries": [
                        {
                            "id": "plan",
                            "label": "Plan",
                            "description": "Read-only planning mode.",
                            "concept": "read-only",
                            "contexts": ["create", "default"],
                            "mode": "plan",
                            "launch_args": None,
                            "base": None,
                            "answerer": "user",
                            "live_switch": True,
                            "source": "builtin",
                            "hidden": False,
                            "stance": "read",
                            "marks": [],
                            "default_mode": "plan",
                            "default_launch_args": None,
                            "recipe_digest": None,
                            "failure": None,
                        },
                        {
                            "id": "auto",
                            "label": "Omni auto",
                            "description": "Auto mode with central reviewer.",
                            "concept": "omni-automatic",
                            "contexts": ["create", "default"],
                            "mode": "auto",
                            "launch_args": None,
                            "base": None,
                            "answerer": "rules",
                            "live_switch": True,
                            "source": "builtin",
                            "hidden": False,
                            "stance": "auto",
                            "marks": [],
                            "default_mode": "auto",
                            "default_launch_args": None,
                            "recipe_digest": None,
                            "failure": None,
                        },
                        {
                            "id": "full",
                            "label": "Full access",
                            "description": "Allow every tool call.",
                            "concept": "full-access",
                            "contexts": ["create", "default"],
                            "mode": "full",
                            "launch_args": None,
                            "base": None,
                            "answerer": "user",
                            "live_switch": True,
                            "source": "builtin",
                            "hidden": False,
                            "stance": "full",
                            "marks": [],
                            "default_mode": "full",
                            "default_launch_args": None,
                            "recipe_digest": None,
                            "failure": None,
                        },
                    ],
                }
            },
        },
    )

    chronological = [
        message_item(
            "msg_u1",
            "user",
            "Clean tmp/pytest-runs and check git status",
            response_id="resp_1",
        ),
        {
            "id": "item_call_1",
            "type": "function_call",
            "status": "completed",
            "response_id": "resp_1",
            "name": "bash",
            "call_id": "call_1",
            "arguments": json.dumps({"command": "rm -rf tmp/pytest-runs"}),
            "permission_review": {
                "binding": {
                    "call_id": "call_1",
                    "tier_revision": 2,
                    "elicitation_id": None,
                    "step_id": None,
                },
                "decision": "allow",
                "reason": "Scoped temporary test directory cleanup inside the worktree.",
                "model": "ark-seed-2.0-mini-nothink",
                "latency_ms": 870,
                "prompt_digest": "digest-v1",
            },
        },
        {
            "id": "item_out_1",
            "type": "function_call_output",
            "status": "completed",
            "response_id": "resp_1",
            "call_id": "call_1",
            "output": "exit 0",
        },
        {
            "id": "item_call_2",
            "type": "function_call",
            "status": "completed",
            "response_id": "resp_1",
            "name": "bash",
            "call_id": "call_2",
            "arguments": json.dumps({"command": "git push --force origin main"}),
            "permission_review": {
                "binding": {
                    "call_id": "call_2",
                    "tier_revision": 2,
                    "elicitation_id": None,
                    "step_id": None,
                },
                "decision": "block",
                "reason": "Force pushing to main rewrites shared history.",
                "model": "ark-seed-2.0-mini-nothink",
                "latency_ms": 920,
                "prompt_digest": "digest-v1",
            },
        },
        {
            "id": "item_out_2",
            "type": "function_call_output",
            "status": "completed",
            "response_id": "resp_1",
            "call_id": "call_2",
            "output": (
                "Auto reviewer blocked this call: Force pushing to main rewrites shared history."
            ),
        },
        {
            "id": "item_call_3",
            "type": "function_call",
            "status": "completed",
            "response_id": "resp_1",
            "name": "bash",
            "call_id": "call_3",
            "arguments": json.dumps({"command": "ls -la tests/"}),
        },
        {
            "id": "item_out_3",
            "type": "function_call_output",
            "status": "completed",
            "response_id": "resp_1",
            "call_id": "call_3",
            "output": "test_app.py",
        },
        message_item(
            "msg_a1",
            "assistant",
            "Cleaned the temp directory and stopped.",
            response_id="resp_1",
        ),
    ]
    chat.set_items(list(reversed(chronological)))

    page.add_init_script(f"localStorage.setItem('omnigent:ui-language', {json.dumps(locale)})")
    open_live(page, chat, {"width": width, "height": height})

    # Settled turns fold behind "Worked", and consecutive completed tools fold into a summary row.
    worked = page.get_by_role("button", name="Worked").first
    if worked.is_visible():
        worked.click()
    group_toggle = page.locator(".group\\/tool-summary > button").first
    if group_toggle.is_visible():
        group_toggle.click()

    marks = page.get_by_test_id("tool-permission-review-mark")
    expect(marks).to_have_count(2)
    expect(marks.nth(0)).to_have_attribute("data-review-kind", "allow")
    expect(marks.nth(1)).to_have_attribute("data-review-kind", "block")

    shot_dir = _capture_dir(output_path)

    # Open the Pi 3-mode permission menu while the composer is idle and verify its layout.
    if width < 768:
        page.get_by_role("textbox", name="Message the agent").click()
    chip = page.get_by_test_id("composer-permission-chip")
    expect(chip).to_be_visible()
    chip.click()
    menu = page.get_by_test_id("composer-permission-menu")
    expect(menu).to_be_visible()
    expect(menu.get_by_role("menuitemradio")).to_have_count(3)
    expected_auto_label = "自动" if locale == "zh-CN" else "Auto"
    expect(menu.get_by_role("menuitemradio", name=expected_auto_label)).to_be_visible()
    expect(page.get_by_test_id("composer-permission-reviewer-line")).to_be_visible()
    expect(page.get_by_test_id("composer-permission-reviewer-settings-link")).to_be_visible()
    overflow_menu = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow_menu <= 1
    assert_layout(menu, f"pi-permission-menu-{locale}-{width}", Path(output_path))
    page.screenshot(path=str(shot_dir / f"chat-menu-{locale}-{width}.png"))
    _record_geometry(
        shot_dir,
        f"chat-menu-{locale}-{width}",
        {
            "viewport": [width, height],
            "overflow_px": overflow_menu,
            "menu_box": menu.bounding_box(),
        },
    )
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()

    # Emit a live ask-escalated approval card carrying reviewer_reason.
    chat.emit(
        {
            "event": "response.elicitation_request",
            "data": {
                "type": "response.elicitation_request",
                "conversation_id": chat.session_id,
                "response_id": "resp_1",
                "elicitation_id": "el_rev_1",
                "params": {
                    "tool_name": "bash",
                    "message": "Run `rm -rf /opt/work/cache`?",
                    "reviewer_reason": "Deletes files outside the repository directory.",
                },
            },
        }
    )
    reviewer_note = page.get_by_test_id("approval-card-reviewer-reason")
    expect(reviewer_note).to_be_visible()
    overflow_chat = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow_chat <= 1
    page.screenshot(path=str(shot_dir / f"chat-marks-{locale}-{width}.png"))
    _record_geometry(
        shot_dir,
        f"chat-marks-{locale}-{width}",
        {
            "viewport": [width, height],
            "overflow_px": overflow_chat,
            "mark_boxes": [marks.nth(0).bounding_box(), marks.nth(1).bounding_box()],
            "approval_note_box": reviewer_note.bounding_box(),
        },
    )
