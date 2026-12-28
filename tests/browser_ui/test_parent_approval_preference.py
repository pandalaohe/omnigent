"""Account parent approval 5x3 matrix through the built Settings page."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url
from tests.browser_ui.test_settings_streamline import settings_contract as settings_contract


@pytest.mark.parametrize("width,language", [(390, "zh-CN"), (1280, "en")])
def test_parent_approval_preference_save_reload_and_disable(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    output_path: str,
    width: int,
    language: str,
) -> None:
    path = "/v1/me/parent-approval-preference"
    levels: dict[str, str] = {
        "C1": "approve",
        "C2": "advice",
        "C3": "advice",
        "C4": "hidden",
        "C5": "advice",
    }
    revision = "initial"
    reads: list[str] = []
    writes: list[dict[str, object]] = []

    def snapshot() -> dict[str, object]:
        eligible = [cls for cls in ("C1", "C2", "C3", "C4", "C5") if levels[cls] == "approve"]
        return {
            "version": 2,
            "enabled": any(levels[cls] == "approve" for cls in ("C2", "C3", "C4", "C5")),
            "has_explicit_levels": True,
            "levels": dict(levels),
            "offer_guidance": None,
            "decline_guidance": None,
            "default_offer_guidance": "Proactively approve recoverable in-scope actions.",
            "default_decline_guidance": "Stop the declined method and continue safely.",
            "guidance_max_chars": 2000,
            "revision": revision,
            "eligible_classes": eligible,
            "constraint": "none" if len(eligible) == 5 else "restricted",
        }

    def read(_incoming: Request) -> dict[str, object]:
        reads.append(revision)
        return snapshot()

    def save(incoming: Request) -> dict[str, object]:
        nonlocal levels, revision
        change = incoming.post_data_json
        writes.append(change)
        assert change["expected_revision"] == revision
        levels = dict(change["levels"])
        revision = f"saved-{len(writes)}"
        return snapshot()

    browser_contract.json(path, read)
    browser_contract.json(path, save, method="PATCH")

    chinese = language == "zh-CN"
    save_label = "保存设置" if chinese else "Save changes"
    revoke_label = "立即撤回全部授权" if chinese else "Revoke all now"
    confirm_label = (
        "我已了解并确认：扩大所选类别的档位后，母会话可查看脱敏事实或逐卡审批符合条件的新请求。"
        if chinese
        else (
            "I understand expanding these classes lets the parent session see redacted "
            "facts or decide eligible new child requests in the selected classes."
        )
    )
    saved_text = "母会话审批偏好已保存。" if chinese else "Parent approval preference saved."
    revoked_text = "已撤回全部母会话委托。" if chinese else "All parent delegation revoked."

    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem('omnigent:ui-language', '{language}')")
    page.goto(f"{appearance_url}/settings/general#approval-timeout")
    expect(page.get_by_test_id("parent-approval-preference")).to_have_count(0)
    page.get_by_test_id("approval-policy-mode-advanced").click()
    expect(page.get_by_test_id("parent-level-C1-approve")).to_be_enabled()
    assert reads == ["initial"]
    assert writes == []

    # Expand C2 and C4 -> requires confirmation once.
    page.get_by_test_id("parent-level-C2-approve").click()
    page.get_by_test_id("parent-level-C4-approve").click()
    expect(page.get_by_test_id("parent-approval-diff")).to_be_visible()
    save_btn = page.get_by_role("button", name=save_label)
    expect(save_btn).to_be_disabled()
    page.get_by_label(confirm_label).click()
    expect(save_btn).to_be_enabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    save_btn.click()
    expect(page.get_by_text(saved_text, exact=True)).to_be_visible()
    assert writes == [
        {
            "levels": {
                "C1": "approve",
                "C2": "approve",
                "C3": "advice",
                "C4": "approve",
                "C5": "advice",
            },
            "expected_revision": "initial",
            "confirm_expansion": True,
        }
    ]
    assert reads == ["initial", "saved-1"]

    output = Path(output_path)
    output.mkdir(parents=True, exist_ok=True)
    page.get_by_test_id("parent-approval-preference").screenshot(
        path=output / f"parent-approval-5x3-{width}.png", animations="disabled"
    )

    page.reload()
    expect(page.get_by_test_id("parent-level-C4-approve")).to_have_attribute(
        "aria-checked", "true"
    )

    # Revoke all immediately without expansion confirmation.
    page.get_by_role("button", name=revoke_label).click()
    expect(page.get_by_text(revoked_text, exact=True)).to_be_visible()
    assert writes[1] == {
        "levels": {
            "C1": "hidden",
            "C2": "hidden",
            "C3": "hidden",
            "C4": "hidden",
            "C5": "hidden",
        },
        "expected_revision": "saved-1",
    }
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
