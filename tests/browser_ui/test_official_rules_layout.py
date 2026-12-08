"""Official rules fields in the per-agent permission sheet fit desktop and phone."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from omnigent.agent_controls import agent_controls_snapshot
from tests.browser_ui._layout_helpers import assert_layout
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url

_VIEWPORTS = [(1280, 800), (390, 844)]
_LOCALES = ["en", "zh-CN"]
_DOCUMENT = {
    "version": 1,
    "agents": {
        "claude-native": {
            "official": {
                "auto_mode": {
                    "environment": [
                        "Source control: git.example.com/team and all repos under it",
                        "Trusted internal domains: *.internal.example.com",
                    ],
                    "hard_deny": ["Never publish packages to a public registry"],
                }
            }
        },
        "codex-native": {
            "official": {
                "auto_review_policy": (
                    "# Review policy\n\nAllow pushes to branches of our own fork.\n"
                    "Refuse anything that deletes data outside the workspace."
                )
            }
        },
    },
}


def _seed(browser_contract: BrowserContract) -> None:
    browser_contract.json("/v1/info", {"single_user": True, "features": {}})
    browser_contract.json("/v1/me", {"user_id": "local", "is_admin": True})
    browser_contract.json("/v1/agent-controls", agent_controls_snapshot(_DOCUMENT))
    browser_contract.json("/v1/calling-defaults/catalogs", {"rows": []})
    browser_contract.json("/v1/agents/with-sessions", {"agent_ids": []})
    browser_contract.json(
        "/v1/me/preferences/keep_warm/convert",
        {
            "layers": {"corner": {}, "hosts": {}, "agents": {}, "cells": {}, "hostWins": {}},
            "already": True,
        },
        method="POST",
    )
    browser_contract.json(
        "/v1/agents",
        {
            "data": [
                {
                    "id": "agent-claude",
                    "name": "claude-native-ui",
                    "harness": "claude-native",
                    "product_of": "claude-native",
                    "builtin": True,
                },
                {
                    "id": "agent-codex",
                    "name": "codex-native-ui",
                    "harness": "codex-native",
                    "product_of": "codex-native",
                    "builtin": True,
                },
            ],
            "has_more": False,
        },
    )
    browser_contract.json(
        "/v1/hosts",
        {
            "hosts": [
                {
                    "host_id": "example-host",
                    "name": "Example host",
                    "owner": "local",
                    "status": "online",
                    "configured_harnesses": {"claude-native": True, "codex-native": True},
                }
            ]
        },
    )


def _shot_dir(output_path: str) -> Path:
    target = Path(os.environ.get("OFFICIAL_RULES_CAPTURE_DIR") or output_path)
    target.mkdir(parents=True, exist_ok=True)
    return target


@pytest.mark.parametrize("locale", _LOCALES)
@pytest.mark.parametrize(("width", "height"), _VIEWPORTS)
@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
def test_official_rules_section_layout(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    output_path: str,
    harness: str,
    locale: str,
    width: int,
    height: int,
) -> None:
    _seed(browser_contract)
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script(f"localStorage.setItem('omnigent:ui-language', {json.dumps(locale)})")
    page.goto(f"{appearance_url}/settings/agents?tab=permission")

    edit = page.get_by_test_id(f"edit-agent-permissions-{harness}")
    expect(edit).to_be_visible(timeout=10_000)
    edit.click()
    sheet = page.get_by_test_id("agent-permission-editor-sheet")
    expect(sheet).to_be_visible()
    section = sheet.get_by_test_id("agent-official-rules")
    section.scroll_into_view_if_needed()
    expect(section).to_be_visible()
    title = "官方规则" if locale == "zh-CN" else "Official rules"
    expect(section.get_by_role("heading", name=title)).to_be_visible()
    if harness == "codex-native":
        expect(section.get_by_test_id("agent-official-rules-policy")).to_have_value(
            _DOCUMENT["agents"]["codex-native"]["official"]["auto_review_policy"]
        )
    else:
        expect(section.get_by_test_id("agent-official-rules-hard_deny")).to_have_value(
            "Never publish packages to a public registry"
        )
    expect(section.get_by_test_id("agent-official-rules-save")).to_be_disabled()

    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1
    box = section.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width + 1
    assert_layout(section, f"official-rules-{harness}-{locale}-{width}", Path(output_path))
    shot_dir = _shot_dir(output_path)
    sheet.screenshot(path=str(shot_dir / f"official-rules-{harness}-{locale}-{width}.png"))
    geometry_path = shot_dir / "geometry.json"
    geometry = json.loads(geometry_path.read_text()) if geometry_path.exists() else {}
    geometry[f"{harness}-{locale}-{width}"] = {
        "viewport": [width, height],
        "overflow_px": overflow,
        "section_box": box,
    }
    geometry_path.write_text(json.dumps(geometry, indent=2, sort_keys=True))
