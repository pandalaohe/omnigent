"""The built Log view's shared filter bar and sort at desktop and phone widths."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url


def _entries(now: datetime) -> list[dict[str, object]]:
    """Three rows in two task groups, with distinct hosts and agents."""
    specs = (
        ("retry", "Retry failed uploads", "uploads", "Bench host", "bench-host", "codex", 1),
        ("drain", "Drain the queue", "uploads", "Bench host", "bench-host", "claude", 5),
        ("archive", "Archive old reports", "reports", "Office host", "office-host", "codex", 30),
    )
    entries: list[dict[str, object]] = []
    for uid, title, group, group_name, host, agent, hours in specs:
        at = (now - timedelta(hours=hours)).isoformat()
        entries.append(
            {
                "uid": uid,
                "title": title,
                "progress": "in-process",
                "omnigent.ai:source": "example",
                "omnigent.ai:group": {"id": group, "name": group_name},
                "omnigent.ai:sourceDisplay": {
                    "version": 1,
                    "identity": {
                        "key": uid,
                        "label": title,
                        "groupId": group,
                        "groupLabel": group_name,
                    },
                    "events": [
                        {
                            "id": f"{uid}-row",
                            "at": at,
                            "kind": "start",
                            "task": {"source": "example", "uid": uid},
                            "agentId": agent,
                            "host": host,
                        }
                    ],
                },
                "omnigent.ai:history": [
                    {"id": f"{uid}-row", "time": at, "kind": "start", "label": "Started"}
                ],
            }
        )
    return entries


@pytest.mark.parametrize(("width", "height"), [(1280, 900), (390, 844)])
def test_task_board_log_filters_and_sort(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    output_path: str,
    width: int,
    height: int,
) -> None:
    now = datetime.now(UTC)
    browser_contract.json(
        "/v1/info",
        {
            "single_user": True,
            "accounts_enabled": False,
            "features": {},
            "task_board_enabled": True,
        },
    )
    preferences = {
        "user_id": "local",
        "is_admin": True,
        "preferences": {
            "version": 1,
            "settings": {
                "session_navigation": {"showTaskBoard": True},
                "task_board": {"defaultView": "log", "refresh": 0},
            },
        },
    }
    browser_contract.json("/v1/me", preferences)
    browser_contract.json("/v1/me/preferences", preferences)
    browser_contract.json(
        "/v1/me/preferences/task_board", {"version": 1, "settings": {}}, method="PATCH"
    )
    browser_contract.json(
        "/v1/agents/with-sessions", {"agent_ids": [], "template_by_agent_id": {}}
    )
    browser_contract.json(
        "/v1/me/preferences/keep_warm/convert", {"layers": {}, "already": True}, method="POST"
    )
    browser_contract.json(
        "/v1/system/settings",
        {"health_check": {"project_id": None, "host_id": None, "prompt": None}},
    )
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    browser_contract.json("/v1/sessions", {"data": [], "has_more": False, "last_id": None})
    entries = _entries(now)
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/sources",
        {"sources": [{"id": "example", "name": "Example tracker", "issues": []}]},
    )
    browser_contract.json(
        "/v1/me/tasks",
        {"entries": entries, "updated": now.isoformat()},
    )
    browser_contract.json(
        "/v1/me/tasks/history",
        {
            "entries": [
                {
                    "source": "example",
                    "uid": entry["uid"],
                    "id": f"{entry['uid']}-row",
                    "time": entry["omnigent.ai:history"][0]["time"],
                    "kind": "start",
                    "label": "Started",
                }
                for entry in entries
            ]
        },
    )
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": height})
    page.goto(appearance_url + "/task-board")
    log = page.get_by_role("region", name="Log", exact=True)
    expect(log).to_be_visible()
    rows = log.locator(".lr b")
    expect(rows).to_have_count(3)
    # Newest first by default, and the shared bar sits beside the existing controls.
    expect(rows.nth(0)).to_have_text("Retry failed uploads")
    filters = log.get_by_role("group", name="Board filters")
    expect(filters).to_be_visible()
    sort = filters.get_by_role("combobox", name="Sort", exact=True)
    expect(sort).to_be_visible()
    # The log never overflows its column at either width.
    assert log.evaluate(
        "log => { const main = log.closest('main'); return log.scrollWidth <= log.clientWidth"
        " && (!main || main.scrollWidth <= main.clientWidth); }"
    )
    sort.select_option("oldest")
    expect(rows.nth(0)).to_have_text("Archive old reports")
    assert "sort=oldest" in page.url
    filters.get_by_role("combobox", name="Host", exact=True).select_option("office-host")
    expect(rows).to_have_count(1)
    expect(rows.nth(0)).to_have_text("Archive old reports")
    filters.get_by_role("combobox", name="Host", exact=True).select_option("")
    filters.get_by_role("combobox", name="Time window", exact=True).select_option("24h")
    expect(rows).to_have_count(2)
    filters.get_by_role("combobox", name="Time window", exact=True).select_option("")
    # The group filter carries the source with the id, the value Routes writes, and
    # narrowing leaves every group on offer.
    group = filters.get_by_role("combobox", name="Group", exact=True)
    # The value is JSON.stringify's output, which has no space after the comma.
    qualified = json.dumps(["example", "reports"], separators=(",", ":"))
    group.select_option(qualified)
    expect(rows).to_have_count(1)
    expect(rows.nth(0)).to_have_text("Archive old reports")
    # Narrowing keeps both groups on offer: clear row plus the two groups.
    expect(group.locator("option")).to_have_count(3)
    group.select_option("")
    expect(rows).to_have_count(3)
    # The existing kind filter and group-by still drive the same list.
    log.get_by_role("radio", name="By task group", exact=True).click()
    expect(log.get_by_role("radio", name="By task group", exact=True)).to_have_attribute(
        "aria-checked", "true"
    )
    expect(rows).to_have_count(3)
    # Oldest first, the group holding the oldest displayed row leads: the
    # "reports" group owns the 30-hour row, ahead of "uploads" (oldest 5 hours).
    expect(rows.nth(0)).to_have_text("Archive old reports")
    expect(log.locator(".l-g").nth(0)).to_contain_text("Archive old reports")
    expect(log.locator(".l-g").nth(0)).not_to_contain_text("Retry failed uploads")
    sort.select_option("newest")
    # Newest first, the group holding the newest row leads again.
    expect(log.locator(".l-g").nth(0)).to_contain_text("Retry failed uploads")
    output = Path(output_path)
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"task-board-log-filters-{width}.png"), full_page=True)
    log.locator(".l-bar").screenshot(path=str(output / f"task-board-log-filters-bar-{width}.png"))
    assert not errors
