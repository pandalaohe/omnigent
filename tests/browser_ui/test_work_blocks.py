"""Exercise a synthetic continuation in the real chat shell and task board."""

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui.chat._geometry_helpers import open_live
from tests.browser_ui.chat.conftest import chat_session_contract as chat_session_contract
from tests.browser_ui.chat.session_contract import ChatSessionContract, list_payload
from tests.browser_ui.task_board_contract import empty_task_board_overview


def _install_work_plan(chat: ChatSessionContract) -> None:
    chat.seed_transcript(1)
    chat.update_session(status="running")
    sid = chat.session_id
    register = chat.contract.json
    now = int(time.time())
    stamp = datetime.fromtimestamp(now, UTC).isoformat()
    register(
        "/v1/info",
        {
            "task_board_enabled": True,
            "single_user": True,
            "session_journal": True,
            "features": {"workflows": True},
            "sharing_mode": "off",
        },
    )
    register(f"/v1/sessions/{sid}/policies", list_payload([]))
    register("/v1/policy-registry", list_payload([]))
    register(f"/v1/sessions/{sid}/owner", {"owner": None})
    register("/v1/workflows", list_payload([]))
    register("/v1/me/tasks/overview", empty_task_board_overview(stamp))
    register("/v1/me/tasks/sources", {"sources": [{"id": "example", "name": "Example"}]})
    task = {
        "uid": "checks",
        "title": "Review publication",
        "updated": stamp,
        "progress": "in-process",
        "omnigent.ai:source": "example",
        "omnigent.ai:key": "EX-1",
        "omnigent.ai:workedBy": [{"session": sid, "from": stamp}],
    }
    register("/v1/me/tasks", {"entries": [task], "updated": stamp})
    register("/v1/me/tasks/item", task)
    register("/v1/me/tasks/history", {"entries": []})
    register("/v1/me/tasks/follows", {"follows": [], "notices": []})
    register("/v1/me/tasks/by-session", {"session": sid, "entries": [task]})
    register("/v1/me/usage", {"accounts": []})
    register("/v1/scheduled-tasks", {"scheduled_tasks": []})
    register("/v1/system/status", {"hosts": [], "findings": [], "level": "ok", "revision": 0})
    steps = [
        {"id": f"s{i}", "name": name, "goal": name, "depends_on": []}
        for i, name in enumerate(["Original review", "Boundary review", "Verify output"])
    ]
    blocks = [
        {"block_id": f"g{i}", "title": f"Phase {i}", "kind": "delivery", "steps": []}
        for i in range(1, 21)
    ]
    blocks[15].update(title="Publication", steps=[step["id"] for step in steps])
    base = {"author": {"type": "agent"}, "scheduled_task_run_id": None}
    plan = {
        **base,
        "id": "revision",
        "position": 0,
        "kind": "plan",
        "step": None,
        "created_at": now - 200000,
        "content": {
            "name": "Publish documentation",
            "version": 2,
            "source": "agent",
            "steps": steps,
            "lineage_id": "original",
            "source_plan_id": "previous",
            "work_blocks_v1": blocks,
        },
    }
    statuses = [
        {
            **base,
            "id": f"j{i}",
            "position": i + 1,
            "step": step["id"],
            "kind": "status",
            "content": {"status": "done", "text": "Reviewed"},
            "created_at": now - 48 * 3600 - 1 + i,
        }
        for i, step in enumerate(steps[:2])
    ]
    register(f"/v1/sessions/{sid}/journal", list_payload([*reversed(statuses), plan]))
    items: list[dict[str, Any]] = [
        {
            **block,
            "project_id": "Example",
            "series_id": "Guide",
            "state": "empty",
            "done": 0,
            "total": 0,
            "outcome": "Publish a reviewed guide",
            "step_details": [],
            "task_refs": [],
        }
        for block in blocks
    ]
    items[15].update(
        done=2,
        total=3,
        state="ready",
        restricted=True,
        task_refs=[{"source_id": "example", "uid": "checks", "progress": "in-process"}],
        step_details=[
            {
                **step,
                "status": "done" if i < 2 else "ready",
                "waiting_on": [],
                "status_id": f"j{i}" if i < 2 else None,
                "updated_at": statuses[i]["created_at"] if i < 2 else None,
            }
            for i, step in enumerate(steps)
        ],
    )
    register(
        f"/v1/sessions/{sid}/journal/work-blocks",
        {
            "items": items,
            "revision": "revision",
            "lineage_id": "original",
            "server_time": now,
            "ungrouped": [],
        },
    )


@pytest.mark.parametrize(("width", "height"), [(390, 844), (900, 900), (1440, 900)])
def test_group_navigation(
    page: Page,
    chat_session_contract: ChatSessionContract,
    output_path: str,
    width: int,
    height: int,
) -> None:
    chat = chat_session_contract
    _install_work_plan(chat)
    open_live(page, chat, {"width": width, "height": height})
    page.get_by_test_id("tasks-preview").click()
    panel = page.get_by_test_id("tasks-panel")
    group = page.get_by_role("region", name="Work groups")
    expect(group).to_have_attribute("data-revision", "revision")
    toggle = group.get_by_role("button", name=re.compile("Publication"))
    toggle.focus()
    toggle.press("Enter")
    expect(toggle).to_be_focused()
    expect(group.locator('[data-step-id="s0"]')).to_have_count(0)
    expect(group.locator('[data-step-id="s1"]')).to_be_visible()
    expect(group.get_by_text("Restricted dependency")).to_be_visible()
    group.get_by_role("button", name="Show all · 1 older").click()
    expect(group.locator('[data-step-id="s0"]')).to_be_visible()
    board = group.get_by_role("link", name="Open Publication on board")
    board.focus()
    board.scroll_into_view_if_needed()
    scroll = panel.evaluate("el => el.scrollTop")
    assert scroll > 0
    page.screenshot(path=Path(output_path) / f"tasks-{width}.png")
    board.press("Enter")
    summary = group.locator("summary").filter(has_text="Publication")
    expect(summary).to_be_focused()
    expect(group).to_have_attribute("data-revision", "revision")
    expect(group.get_by_role("link", name=re.compile("Original review"))).to_have_count(0)
    expect(group.get_by_role("link", name=re.compile("Boundary review"))).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=Path(output_path) / f"board-{width}.png")
    page.go_back()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(group.get_by_role("button", name="Last 48 hours")).to_be_visible()
    expect(board).to_be_focused()
    assert abs(panel.evaluate("el => el.scrollTop") - scroll) <= 2
    page.screenshot(path=Path(output_path) / f"back-{width}.png", animations="disabled")
    board.press("Enter")
    expect(summary).to_be_focused()
    group.get_by_role("link", name=re.compile("Verify output")).press("Enter")
    row = panel.locator('[data-step-id="s2"]')
    expect(group).to_have_attribute("data-revision", "revision")
    expect(row).to_be_focused()
    expect(row).to_be_in_viewport()
    page.screenshot(path=Path(output_path) / f"step-{width}.png", animations="disabled")


def test_card_step_and_unavailable_reference(
    page: Page, chat_session_contract: ChatSessionContract, output_path: str
) -> None:
    chat = chat_session_contract
    _install_work_plan(chat)
    page.set_viewport_size({"width": 1440, "height": 900})
    base = chat.contract.base_url + "/task-board?"
    query = urlencode({"detail": "session:" + chat.session_id, "lineage": "other", "block": "g16"})
    page.goto(base + query + "#tab=sessions")
    expect(page.get_by_text("Source unavailable", exact=True)).to_be_visible()
    expect(page.get_by_text("Publication", exact=True)).to_have_count(0)
    page.screenshot(path=Path(output_path) / "unavailable.png")
    page.goto(
        base + urlencode({"detail": json.dumps(["example", "checks"], separators=(",", ":"))})
    )
    card = page.get_by_role("region", name="Details: Review publication")
    expect(card).to_be_visible()
    link = card.get_by_role("link", name=re.compile("Verify output"))
    expect(link).to_be_visible()
    page.screenshot(path=Path(output_path) / "card.png")
    link.press("Enter")
    expect(page.locator('[data-step-id="s2"]')).to_be_focused()
