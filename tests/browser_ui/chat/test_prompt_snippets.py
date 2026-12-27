"""Browser UI contracts and acceptance screenshots for saved prompt snippets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.chat._geometry_helpers import (
    assert_no_overlap,
    assert_within_viewport,
    box,
    open_landing,
    open_live,
)
from tests.browser_ui.chat.session_contract import ChatSessionContract

SHOTS_DIR = Path(__file__).resolve().parents[3] / "tmp" / "prompt-snippets" / "shots"
MOBILE_390 = {"width": 390, "height": 844}
DESKTOP_1280 = {"width": 1280, "height": 800}

SEEDED_SNIPPETS = {
    "version": 1,
    "snippets": [
        {
            "id": "snp-zhd",
            "abbreviation": "zhd",
            "title": "中文汇总并列风险",
            "content": "请用中文总结以上改动，并列出剩余风险与验证命令。",
            "updatedAt": 1000,
        },
        {
            "id": "snp-rev",
            "abbreviation": "rev",
            "title": "Code review checklist",
            "content": "Review the diff focusing on edge cases and regressions.",
            "shortcut": {"code": "Digit1", "modifiers": ["alt", "shift"]},
            "updatedAt": 900,
        },
        {
            "id": "snp-zhd-fake",
            "abbreviation": "misc",
            "title": "zhd notes follow-up",
            "content": "Lower priority snippet mentioning zhd only in title.",
            "updatedAt": 800,
        },
    ],
}


def _install_snippet_routes(chat: ChatSessionContract, saved_store: dict[str, Any]) -> list[Any]:
    patches: list[Any] = []
    chat.contract.json(
        "/v1/me",
        lambda _req: {
            "user_id": "local",
            "is_admin": True,
            "preferences": {
                "version": 1,
                "settings": {"prompt_snippets": saved_store},
            },
        },
    )
    chat.contract.json(
        "/v1/me/preferences",
        lambda _req: {
            "user_id": "local",
            "preferences": {
                "version": 1,
                "settings": {"prompt_snippets": saved_store},
            },
        },
    )

    def handle_patch(request: Request) -> dict[str, Any]:
        payload = request.post_data_json
        if isinstance(payload, dict) and isinstance(payload.get("value"), dict):
            patch_val = payload["value"]
            if "upserts" in patch_val or "deletes" in patch_val:
                deletes = set(patch_val.get("deletes") or [])
                upserts = patch_val.get("upserts") or []
                upserts_by_id = {item["id"]: item for item in upserts if item["id"] not in deletes}
                existing = [
                    item for item in saved_store.get("snippets", []) if item["id"] not in deletes
                ]
                seen = {item["id"] for item in existing}
                kept = [upserts_by_id.get(item["id"], item) for item in existing]
                created = [
                    item
                    for item in upserts
                    if item["id"] not in seen and item["id"] not in deletes
                ]
                saved_store["version"] = 1
                saved_store["snippets"] = created + kept
            else:
                saved_store.clear()
                saved_store.update(patch_val)
            patches.append(patch_val)
        return {"version": 1, "settings": {"prompt_snippets": saved_store}}

    chat.contract.json("/v1/me/preferences/prompt_snippets", handle_patch, method="PATCH")
    return patches


def _seed_page_snippets(_page: Page) -> None:
    # Browser tests hydrate seeded snippets from /v1/me via the scoped storage key.
    return None


def _save_shot(page: Page, name: str) -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SHOTS_DIR / name), animations="disabled")


def test_desktop_prompt_snippets_picker_shortcuts_and_settings(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    saved_store = json.loads(json.dumps(SEEDED_SNIPPETS))
    patches = _install_snippet_routes(chat_session_contract, saved_store)
    _seed_page_snippets(page)

    open_live(page, chat_session_contract, DESKTOP_1280)
    composer = page.get_by_label("Message the agent")
    composer.click()
    composer.fill("Draft prefix: ")

    # Alt+Shift+P opens picker cleanly.
    page.keyboard.press("Alt+Shift+KeyP")
    search = page.get_by_test_id("prompt-snippets-search-input")
    expect(search).to_be_visible()
    _save_shot(page, "desktop-picker-open.png")

    # Exact abbreviation match ranks #1 ahead of title substring match.
    search.fill("zhd")
    options = page.get_by_role("option")
    expect(options.first).to_contain_text("中文汇总并列风险")
    _save_shot(page, "desktop-match-zhd.png")

    # Enter inserts without sending.
    search.press("Enter")
    expect(search).not_to_be_visible()
    expect(composer).to_have_value(
        "Draft prefix: 请用中文总结以上改动，并列出剩余风险与验证命令。"
    )
    assert chat_session_contract.event_posts == []
    _save_shot(page, "desktop-inserted.png")

    # Per-snippet direct shortcut inserts directly without opening picker.
    page.keyboard.press("Alt+Shift+Digit1")
    expect(composer).to_have_value(
        "Draft prefix: 请用中文总结以上改动，并列出剩余风险与验证命令。"
        "Review the diff focusing on edge cases and regressions."
    )
    assert chat_session_contract.event_posts == []

    # Save draft inside picker and verify sync PATCH is queued.
    page.get_by_test_id("composer-snippets").click()
    page.get_by_test_id("prompt-snippets-save-draft").click()
    page.get_by_test_id("prompt-snippet-abbr-input").fill("drf")
    page.get_by_test_id("prompt-snippet-title-input").fill("Saved from draft")

    def _is_snippet_patch(response: Any) -> bool:
        return response.request.method == "PATCH" and response.url.endswith(
            "/v1/me/preferences/prompt_snippets"
        )

    with page.expect_response(_is_snippet_patch):
        page.get_by_test_id("prompt-snippet-form-save").click()
    expect(page.get_by_role("option").first).to_contain_text("Saved from draft")
    assert len(patches) >= 1

    # Manage opens the Saved prompts section, including from the old bookmark.
    page.get_by_test_id("prompt-snippets-manage").click()
    expect(page).to_have_url(f"{chat_session_contract.base_url}/settings/snippets#prompt-snippets")
    settings_list = page.get_by_test_id("settings-prompt-snippets-list")
    expect(settings_list).to_be_visible()
    expect(settings_list).to_contain_text("Saved from draft")
    _save_shot(page, "desktop-settings.png")


def test_landing_composer_offers_saved_prompts(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    saved_store = json.loads(json.dumps(SEEDED_SNIPPETS))
    _install_snippet_routes(chat_session_contract, saved_store)
    _seed_page_snippets(page)

    open_landing(page, chat_session_contract, DESKTOP_1280)
    landing_input = page.get_by_test_id("new-chat-landing-input")
    expect(landing_input).to_be_visible()
    expect(page.get_by_test_id("new-chat-landing-snippets")).to_be_visible()

    page.get_by_test_id("new-chat-landing-snippets").click()
    search = page.get_by_test_id("prompt-snippets-search-input")
    search.fill("zhd")
    search.press("Enter")
    expect(landing_input).to_have_value("请用中文总结以上改动，并列出剩余风险与验证命令。")


@pytest.mark.browser_context_args(has_touch=True, is_mobile=True)
def test_mobile_390px_saved_prompts_button_and_sheet(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    saved_store = json.loads(json.dumps(SEEDED_SNIPPETS))
    _install_snippet_routes(chat_session_contract, saved_store)
    _seed_page_snippets(page)

    open_live(page, chat_session_contract, MOBILE_390)
    card = page.locator("[data-composer-card]")
    expect(card).to_have_attribute("data-mobile-composer", "collapsed")

    add_btn = page.get_by_test_id("composer-attach")
    snippets_btn = page.get_by_test_id("composer-snippets")
    send_btn = page.get_by_role("button", name="Send", exact=True)
    expect(add_btn).to_be_visible()
    expect(snippets_btn).to_be_visible()
    expect(send_btn).to_be_visible()

    add_box = box(add_btn)
    snippets_box = box(snippets_btn)
    send_box = box(send_btn)
    assert_within_viewport(snippets_box, MOBILE_390["width"])
    assert_no_overlap(add_box, snippets_box)
    assert_no_overlap(snippets_box, send_box)
    assert snippets_box["width"] >= 44 and snippets_box["height"] >= 44
    _save_shot(page, "mobile-composer-button.png")

    # Tapping the mobile button opens the full-height mobile sheet picker without overlap.
    snippets_btn.tap()
    dialog = page.get_by_role("dialog", name="Saved prompts")
    expect(dialog).to_be_visible()
    dialog_box = box(dialog)
    assert_within_viewport(dialog_box, MOBILE_390["width"])
    _save_shot(page, "mobile-picker-open.png")

    search = page.get_by_test_id("prompt-snippets-search-input")
    search.fill("zhd")
    first_option = page.get_by_role("option").first
    expect(first_option).to_contain_text("中文汇总并列风险")
    first_option.tap()

    expect(dialog).not_to_be_visible()
    composer = page.get_by_label("Message the agent")
    expect(composer).to_have_value("请用中文总结以上改动，并列出剩余风险与验证命令。")
    assert chat_session_contract.event_posts == []
    _save_shot(page, "mobile-inserted.png")
