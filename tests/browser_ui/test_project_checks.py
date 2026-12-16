"""Drive the built project checks surface at desktop and phone widths."""

import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui._layout_helpers import assert_layout
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url


@pytest.fixture
def appearance_features() -> dict[str, bool]:
    return {"project_kanban": True, "check_handbacks": True}


@pytest.mark.parametrize(("width", "height"), [(1280, 800), (390, 844)])
def test_project_check_arrangement_and_receipt(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    output_path: str,
    width: int,
    height: int,
) -> None:
    project = {"id": "project-checks", "name": "Example", "config": {}}
    api = "/v1/projects/project-checks"
    browser_contract.json("/v1/sessions/projects", [project])
    browser_contract.json(api, project)
    browser_contract.json(f"{api}/entries", {"entries": []})
    browser_contract.json(f"{api}/host-roots", {"roots": []})
    browser_contract.json(
        f"{api}/collaboration", {"repositories": [], "bindings": [], "problems": []}
    )
    check = {
        "id": "build-check",
        "version": 1,
        "title": "Build failed",
        "source": "ci",
        "revision": "2" * 40,
        "status": "pending",
        "reason": None,
        "due_at": None,
        "url": "https://ci.example.test/build/42",
        "excerpt": "Build ended with exit 1",
        "original_session_id": "build-session",
        "target_session_id": None,
        "arrangement": None,
    }
    packet = {
        "checks": [check],
        "sessions": [{"id": "build-session", "title": "Build", "is_parent": True}],
        "defaults": {},
        "watches": [],
    }
    browser_contract.json(f"{api}/checks", lambda _request: packet)
    browser_contract.json(
        re.compile(r"/v1/projects/project-checks/checks/schedule-preview\?"),
        {"due_at": 1797486600},
    )

    def arrange(request: Request) -> dict:
        assert request.post_data_json == {
            "version": 1,
            "save_default": False,
            "arrangement": {
                "mode": "now",
                "target": "new_session",
                "local_time": None,
                "timezone": None,
                "parent_session_id": None,
            },
        }
        check.update(
            status="delivered",
            target_session_id="receiver",
            version=2,
            arrangement=request.post_data_json["arrangement"],
        )
        return check

    browser_contract.json(f"{api}/checks/build-check/arrangement", arrange, method="PUT")
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{appearance_url.rstrip('/')}/projects/Example")
    page.get_by_role("button", name="Project actions for Example", exact=True).last.click()
    page.get_by_role("menuitem", name="Checks", exact=True).click()
    dialog = page.get_by_role("dialog", name="Project checks")
    row = dialog.get_by_test_id("check-row-build-check")
    expect(row.get_by_test_id("check-status-build-check")).to_have_text("Pending")
    row.get_by_role("button", name="Set arrangement").click()
    expect(row.get_by_label("Who handles it")).to_have_value("new_session")
    expect(row.get_by_label("When")).to_have_value("now")
    row.get_by_label("When").select_option("daily")
    expect(row.get_by_role("status").filter(has_text="Next scheduled time")).to_be_visible()
    assert_layout(dialog, f"project-checks-daily-{width}", Path(output_path))
    page.screenshot(path=str(Path(output_path) / f"project-checks-daily-{width}.png"))
    row.get_by_label("When").select_option("now")
    row.get_by_role("button", name="Save arrangement").click()
    expect(row.get_by_test_id("check-status-build-check")).to_have_text("Delivered")
    expect(row.get_by_role("link", name="Open receiving session")).to_have_attribute(
        "href", "/c/receiver"
    )
    assert_layout(dialog, f"project-checks-{width}", Path(output_path))
    page.screenshot(path=str(Path(output_path) / f"project-checks-{width}.png"))
