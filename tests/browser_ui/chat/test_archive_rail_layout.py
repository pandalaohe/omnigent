"""Browser-lane geometry assertions for the right-panel Archive Library tab."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from playwright.sync_api import Locator, Page, expect

from tests.browser_ui.chat._geometry_helpers import open_live
from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    list_payload,
    message_item,
)


def _seed_archive_data(chat: ChatSessionContract) -> None:
    now = int(time.time())
    archived_id = "archived-session-alpha"
    archived_session = {
        "id": archived_id,
        "object": "session",
        "title": "Archived session alpha",
        "project_id": None,
        "host_id": chat.host_id,
        "workspace": "/opt/work/omnigent/fork/example",
        "status": "idle",
        "archived": True,
        "archived_at": now - 1800,
        "created_at": now - 7200,
        "updated_at": now - 1800,
        "labels": {"omni_project": "example-project"},
        "agent_name": chat.agent_id,
        "harness": chat.harness,
    }
    environment_api = f"/v1/sessions/{chat.session_id}/resources/environments/default"
    chat.contract.json(environment_api, {"metadata": {"root": "/opt/work/omnigent/fork/example"}})
    chat.contract.json(
        f"{environment_api}/filesystem",
        list_payload(
            [
                {"path": "scratchpad", "name": "scratchpad", "type": "directory"},
                {"path": "scripts", "name": "scripts", "type": "directory"},
                {"path": "share", "name": "share", "type": "directory"},
            ]
        ),
    )
    chat.contract.json(f"{environment_api}/changes", list_payload([]))
    chat.contract.json(
        "/v1/sessions/archived-facets",
        {
            "projects": ["example-project"],
            "host_ids": [chat.host_id],
            "agent_names": [chat.agent_id],
        },
    )
    chat.contract.json(
        re.compile(
            rf"^{re.escape(chat.base_url)}/v1/sessions\?(?:.*&)?archived_only=true(?:&.*)?$"
        ),
        list_payload([archived_session]),
    )
    chat.contract.json(f"/v1/sessions/{archived_id}", archived_session)
    chat.contract.json(
        f"/v1/sessions/{archived_id}/items",
        list_payload(
            [
                message_item(
                    "arch-msg-1",
                    "user",
                    "Confirm the right panel layout.",
                    response_id="arch-resp-1",
                ),
                message_item(
                    "arch-msg-2",
                    "assistant",
                    "The archive tab fills the full right panel height.",
                    response_id="arch-resp-1",
                ),
            ]
        ),
    )


def _assert_archive_fills_desktop_rail(rail: Locator, archive_rail: Locator) -> None:
    tab_strip = rail.get_by_role("toolbar", name="Workspace tabs")
    content_slot = rail.locator("[data-workspace-panel-content]")
    rail_box = rail.bounding_box()
    tabs_box = tab_strip.bounding_box()
    content_box = content_slot.bounding_box()
    archive_box = archive_rail.bounding_box()
    assert (
        rail_box is not None
        and tabs_box is not None
        and content_box is not None
        and archive_box is not None
    )
    assert abs(archive_box["y"] - content_box["y"]) <= 2, (archive_box, content_box)
    assert abs(archive_box["y"] - (tabs_box["y"] + tabs_box["height"])) <= 2, (
        archive_box,
        tabs_box,
    )
    assert (
        abs((archive_box["y"] + archive_box["height"]) - (rail_box["y"] + rail_box["height"])) <= 2
    ), (
        archive_box,
        rail_box,
    )
    assert abs(archive_box["height"] - content_box["height"]) <= 2, (archive_box, content_box)


def test_archive_tab_fills_right_panel_on_desktop(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
) -> None:
    """Desktop Archive tab fills the content slot with no Files tree above it."""
    chat = chat_session_contract
    _seed_archive_data(chat)
    ws_state = [
        {"id": chat.session_id, "state": {"open": True, "widthPx": 460, "rightRailTab": "archive"}}
    ]
    page.add_init_script(
        "localStorage.setItem('omnigent:session-workspace-state', "
        f"{json.dumps(json.dumps(ws_state))});"
    )
    open_live(page, chat, {"width": 1440, "height": 900})

    rail = page.get_by_role("complementary", name="Workspace")
    expect(rail).to_be_visible(timeout=15_000)
    archive_rail = rail.get_by_test_id("archive-library-rail")
    expect(archive_rail).to_be_visible(timeout=15_000)
    expect(archive_rail.get_by_role("option", name="Archived session alpha")).to_be_visible(
        timeout=15_000
    )
    expect(
        archive_rail.get_by_text("The archive tab fills the full right panel height.")
    ).to_be_visible(timeout=15_000)
    # Wait for any mounted FilesPanel spinner to settle before capturing geometry.
    expect(rail.get_by_text("Loading…")).to_have_count(0, timeout=10_000)

    shot_dir = Path(output_path)
    shot_dir.mkdir(parents=True, exist_ok=True)
    rail.screenshot(path=str(shot_dir / "archive-rail-desktop.png"))
    page.screenshot(path=str(shot_dir / "archive-page-desktop.png"))

    expect(rail.get_by_role("tab", name="Archive Library")).to_have_attribute(
        "aria-selected", "true"
    )
    expect(rail.get_by_text("scratchpad")).to_have_count(0)
    expect(rail.get_by_text("scripts")).to_have_count(0)
    _assert_archive_fills_desktop_rail(rail, archive_rail)

    # Switching to Files and back keeps Archive full-height without stacking Files above it.
    rail.get_by_role("tab", name="Files").click()
    expect(rail.get_by_text("scratchpad")).to_be_visible(timeout=10_000)
    expect(rail.get_by_test_id("archive-library-rail")).to_have_count(0)

    rail.get_by_role("tab", name="Archive Library").click()
    expect(rail.get_by_test_id("archive-library-rail")).to_be_visible(timeout=10_000)
    expect(rail.get_by_text("scratchpad")).to_have_count(0)
    _assert_archive_fills_desktop_rail(rail, archive_rail)


def test_archive_drawer_fills_phone_viewport(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
) -> None:
    """390 px phone opens the Archive drawer full-screen with zero horizontal overflow."""
    chat = chat_session_contract
    _seed_archive_data(chat)
    open_live(page, chat, {"width": 390, "height": 844})

    page.get_by_role("button", name="Conversation actions", exact=True).click()
    page.get_by_role("menuitem", name="Archived sessions").click()

    drawer = page.get_by_test_id("archive-panel-drawer")
    expect(drawer).to_have_attribute("data-state", "open", timeout=10_000)
    expect(page.get_by_role("menu")).to_have_count(0, timeout=5_000)
    archive_rail = drawer.get_by_test_id("archive-library-rail")
    expect(archive_rail).to_be_visible(timeout=15_000)
    expect(archive_rail.get_by_role("option", name="Archived session alpha")).to_be_visible(
        timeout=15_000
    )
    page.wait_for_function(
        "() => { const d = document.querySelector('[data-testid=\"archive-panel-drawer\"]'); "
        "return d !== null && Math.abs(d.getBoundingClientRect().x) <= 1; }",
        timeout=5_000,
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    drawer_box = drawer.bounding_box()
    archive_box = archive_rail.bounding_box()
    assert drawer_box is not None and archive_box is not None
    assert abs(drawer_box["x"]) <= 2 and abs(drawer_box["y"]) <= 2, drawer_box
    assert abs(drawer_box["width"] - 390) <= 2, drawer_box
    assert abs(drawer_box["height"] - 844) <= 2, drawer_box
    assert abs((archive_box["y"] + archive_box["height"]) - 844) <= 2, archive_box

    shot_dir = Path(output_path)
    shot_dir.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(shot_dir / "archive-drawer-phone.png"))
