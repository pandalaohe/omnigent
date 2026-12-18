"""The built task board's settings, sidebar, link safety and narrow-screen list."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from playwright.sync_api import Page, Request, Response, expect

from tests.browser_ui._layout_helpers import assert_layout
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.task_board_contract import empty_task_board_overview
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url


@pytest.mark.parametrize(
    "width,theme", [(1440, "dark"), (1440, "light"), (390, "dark"), (390, "light")]
)
def test_task_board_display_switch_and_source_list(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    width: int,
    theme: str,
    request: pytest.FixtureRequest,
) -> None:
    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    page.clock.set_fixed_time(now)
    browser_contract.json(
        "/v1/info",
        {
            "single_user": True,
            "accounts_enabled": False,
            "features": {},
            "task_board_enabled": True,
        },
    )
    settings: dict[str, object] = {"showTaskBoard": False}
    board_settings: dict[str, object] = {}

    def preferences(_: Request) -> dict[str, object]:
        return {
            "user_id": "local",
            "is_admin": True,
            "preferences": {
                "version": 1,
                "settings": {"session_navigation": settings, "task_board": board_settings},
            },
        }

    def save(request: Request) -> dict[str, bool]:
        settings.clear()
        settings.update(request.post_data_json["value"] or {})
        return {"ok": True}

    def save_board(request: Request) -> dict[str, object]:
        board_settings.update(request.post_data_json["value"] or {})
        return {"version": 1, "settings": {"task_board": board_settings}}

    browser_contract.json("/v1/me", preferences)
    browser_contract.json("/v1/me/preferences", preferences)
    browser_contract.json("/v1/me/preferences/session_navigation", save, method="PATCH")
    browser_contract.json("/v1/me/preferences/task_board", save_board, method="PATCH")
    browser_contract.json("/v1/model-connections", {"connections": [], "can_manage": True})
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
    native_sessions = [
        {
            "id": "parent",
            "title": "Transfer reliability",
            "status": "running",
            "host_id": "workstation",
            "updated_at": now.timestamp(),
        },
        {
            "id": "child",
            "title": "Check retry behaviour",
            "status": "waiting",
            "parent_session_id": "parent",
            "host_id": "workstation",
            "pending_elicitations_count": 1,
            "pending_approval_ids": ["retry-question"],
            "pending_elicitation_key": "retry-revision",
            "updated_at": now.timestamp(),
        },
        {
            "id": "archived",
            "title": "Document recovery",
            "status": "idle",
            "archived": True,
            "archived_at": now.timestamp(),
            "host_id": "workstation",
            "updated_at": now.timestamp(),
        },
    ]
    board_session_queries: list[dict[str, list[str]]] = []

    def session_list(request: Request) -> dict[str, object]:
        query = parse_qs(urlparse(request.url).query)
        if query.get("kind") == ["any"]:
            board_session_queries.append(query)
            archived = "archived_only" in query
            rows = [row for row in native_sessions if bool(row.get("archived")) == archived]
        else:
            rows = []
        return {"data": rows, "has_more": False, "last_id": None, "first_id": None}

    browser_contract.json(
        "/v1/me/tasks/by-session",
        lambda request: {
            "session": (parse_qs(urlparse(request.url).query).get("session") or [""])[0],
            "entries": [],
        },
    )
    browser_contract.json("/v1/sessions", session_list)
    for session in native_sessions:
        browser_contract.json(
            f"/v1/sessions/{session['id']}",
            {
                **session,
                "total_cost_usd": 0.75,
                "todos": [{"content": "Verify resumed chunks", "status": "in_progress"}],
                "pending_elicitations": [
                    {
                        "elicitation_id": "retry-question",
                        "params": {"message": "Check retry behaviour?"},
                    }
                ]
                if session["id"] == "child"
                else [],
            },
        )
    watch_frames: list[dict[str, object]] = []

    def socket(ws):
        def message(body):
            if not urlparse(ws.url).query:
                watch_frames.append(json.loads(body))

        ws.on_message(message)

    browser_contract.websocket("**/v1/sessions/updates*", socket)
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    now_iso = now.isoformat().replace("+00:00", "Z")
    past_iso = (now - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    future_iso = (now + timedelta(hours=12)).isoformat().replace("+00:00", "Z")
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/overview",
        {
            "asOf": now_iso,
            "project": None,
            "tiles": {
                "done24": 1,
                "done24Projects": 1,
                "now": 1,
                "otherOpen": 0,
                "shelved": 0,
                "stalled": 0,
                "waitingTasks": 1,
                "runningTasks": 0,
            },
            "waiting": {
                "decide": [
                    {
                        "source": "example",
                        "uid": "retry",
                        "projectKey": "src:example",
                        "groupId": "v2",
                        "key": "ENG-1",
                        "title": "Retry failed uploads",
                        "progress": "in-process",
                        "state": "waiting",
                        "scheduled": False,
                        "plannedAt": None,
                        "waitingNote": "Approve the retry budget",
                        "at": now_iso,
                        "stale": False,
                        "liveSessions": ["parent"],
                        "workedSessions": ["parent"],
                    }
                ],
                "stalled": [],
            },
            "now": {"total": 1, "items": []},
            "timeline": {
                "pastFrom": past_iso,
                "now": now_iso,
                "futureTo": future_iso,
                "done24Total": 1,
                "started24Total": 0,
                "done6h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=18 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 1 if i == 3 else 0,
                        "items": [],
                    }
                    for i in range(4)
                ],
                "done2h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 2))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=22 - i * 2))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 1 if i == 11 else 0,
                        "items": [],
                    }
                    for i in range(12)
                ],
                "started6h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=18 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 0,
                        "items": [],
                    }
                    for i in range(4)
                ],
                "started3h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 3))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=21 - i * 3))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 0,
                        "items": [],
                    }
                    for i in range(8)
                ],
                "earlier": {"count": 0, "items": []},
                "future12h": {"count": 0, "items": []},
                "later": {"count": 0, "items": []},
                "unplannedTodo": {"count": 0, "items": []},
                "sourcesWithoutPlanned": ["example"],
            },
            "projects": [
                {
                    "key": "src:example",
                    "name": "Example tracker",
                    "now": 1,
                    "wait": 1,
                    "run": 0,
                    "rest": 0,
                    "open": 1,
                    "shelved": 0,
                    "done24": 1,
                    "stalled": 0,
                }
            ],
        },
    )
    source_name = "Example tracker"
    browser_contract.json("/v1/me/tasks/by-session", {"session": "sess-worker", "entries": []})
    browser_contract.json(
        "/v1/me/tasks/sources",
        {
            "sources": [
                {
                    "id": "example",
                    "name": source_name,
                    "source": "https://tracker.example.com",
                    "created": "2026-11-06T06:30:00Z",
                    "last_write": None,
                    "counts": {"open": 1, "closed": 1, "gone": 0},
                    "issues": [],
                }
            ]
        },
    )
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/tree",
        lambda incoming: {
            "asOf": now_iso,
            "openProject": parse_qs(urlparse(incoming.url).query).get("project", [None])[0],
            "openGroup": parse_qs(urlparse(incoming.url).query).get("group", [None])[0],
            "projects": [
                {
                    "key": "src:example",
                    "name": source_name,
                    "open": 1,
                    "activeOpen": 1,
                    "shelved": 0,
                    "now": 1,
                    "wait": 1,
                    "run": 1,
                    "nowComputed": True,
                    "series": [
                        {
                            "id": "v2",
                            "name": "Version two",
                            "open": 1,
                            "activeOpen": 1,
                            "shelved": 0,
                            "now": 1,
                            "wait": 1,
                            "run": 1,
                        }
                    ],
                }
            ],
            "seriesDone": (
                {"within7d": 1, "within30d": 1, "hasOlder": False}
                if parse_qs(urlparse(incoming.url).query).get("group") == ["v2"]
                else None
            ),
        },
    )
    browser_contract.json(
        "/v1/me/tasks",
        lambda incoming: {
            "@type": "Group",
            "uid": "omnigent:tasks",
            "updated": now_iso,
            "entries": [
                entry
                for entry in [
                    {
                        "@type": "Task",
                        "uid": "retry",
                        "updated": now_iso,
                        "title": "Retry failed uploads",
                        "progress": "in-process",
                        "omnigent.ai:source": "example",
                        "omnigent.ai:project": "src:example",
                        "omnigent.ai:key": "ENG-1",
                        "omnigent.ai:waiting": {"on": "user", "note": "Approve the retry budget"},
                        "omnigent.ai:next": "Check a slow connection",
                        "omnigent.ai:workedBy": [
                            {"session": "parent", "from": "2026-11-06T05:00:00Z"}
                        ],
                        "omnigent.ai:group": {"id": "v2", "name": "Version two"},
                        "relatedTo": {"drop": {"relation": {"next": True}}},
                        "links": {
                            "page": {
                                "@type": "Link",
                                "rel": "alternate",
                                "href": "https://tracker.example.com/retry",
                            }
                        },
                    },
                    {
                        "@type": "Task",
                        "uid": "drop",
                        "updated": now.isoformat(),
                        "progressUpdated": now.isoformat(),
                        "title": "Drop the legacy endpoint",
                        "progress": "cancelled",
                        "omnigent.ai:source": "example",
                        "omnigent.ai:project": "src:example",
                        "omnigent.ai:group": {"id": "v2", "name": "Version two"},
                        "links": {
                            "page": {
                                "@type": "Link",
                                "rel": "alternate",
                                "href": "javascript:alert(1)",
                            }
                        },
                    },
                    {
                        "uid": "past",
                        "title": "Earlier recovery check",
                        "progress": "completed",
                        "omnigent.ai:source": "example",
                        "omnigent.ai:project": "src:example",
                        "omnigent.ai:group": {"id": "past", "name": "Earlier checks"},
                        "progressUpdated": (now - timedelta(days=180)).isoformat(),
                    },
                ]
                if (
                    parse_qs(urlparse(incoming.url).query).get("state", ["all"])[0] == "all"
                    or (
                        parse_qs(urlparse(incoming.url).query).get("state", ["all"])[0] == "open"
                        and entry["progress"] in ("in-process", "needs-action")
                    )
                    or (
                        parse_qs(urlparse(incoming.url).query).get("state", ["all"])[0] == "closed"
                        and entry["progress"] not in ("in-process", "needs-action")
                        and (
                            "group" not in parse_qs(urlparse(incoming.url).query)
                            or entry.get("omnigent.ai:group", {}).get("id", "")
                            == parse_qs(urlparse(incoming.url).query)["group"][0]
                        )
                    )
                )
            ],
        },
    )
    browser_contract.json(
        "/v1/me/tasks/history",
        {
            "entries": [
                {
                    "id": "event-one",
                    "time": "2026-11-06T06:30:00Z",
                    "kind": "commit",
                    "note": "Keep confirmed chunks",
                    "source": "example",
                    "uid": "retry",
                }
            ]
        },
    )
    browser_contract.json(
        "/v1/me/tasks/summary",
        {
            "projects": [
                {
                    "project": "src:example",
                    "open": 3,
                    "done": 2,
                    "cancelled": 0,
                    "firstAt": "2026-10-01T00:00:00Z",
                    "lastDoneAt": "2026-11-06T06:00:00Z",
                }
            ]
        },
    )
    browser_contract.json("/v1/me/tasks/project-usage", {"projects": []})
    browser_contract.json("/v1/me/tasks/account-spend", {"cost_usd": 0, "priced_days": 0})
    browser_contract.json(
        "/v1/me/tasks/counts",
        {
            "closed": 2,
            "opened": 5,
            "done": 2,
            "failed": 0,
            "cancelled": 0,
            "groups": 1,
            "days": [
                {
                    "day": "2026-11-06",
                    "project": "src:example",
                    "closed": 2,
                    "opened": 0,
                    "done": 2,
                    "failed": 0,
                    "cancelled": 0,
                }
            ],
            "projects": [
                {
                    "project": "src:example",
                    "closed": 2,
                    "opened": 0,
                    "done": 2,
                    "failed": 0,
                    "cancelled": 0,
                    "groups": 1,
                }
            ],
        },
    )
    browser_contract.json("/v1/me/tasks/search/options", {"hosts": ["alpha"], "agents": ["codex"]})
    history_searches: list[dict[str, list[str]]] = []

    def history_search(request) -> dict:
        query = parse_qs(urlparse(request.url).query)
        history_searches.append(query)
        return {
            "entries": [
                {
                    "uid": "drop",
                    "title": "Drop the legacy endpoint",
                    "omnigent.ai:source": "example",
                    "omnigent.ai:project": "src:example",
                    "omnigent.ai:key": "EX-7",
                    "progress": "cancelled",
                    "progressUpdated": "2026-11-06T06:00:00Z",
                    "omnigent.ai:gone": {"at": "2026-11-06T07:00:00Z"},
                }
            ],
            "more": False,
        }

    browser_contract.json("/v1/me/tasks/search", history_search)
    browser_contract.json(
        "/v1/me/tasks/sources/example/display",
        {
            "display": {
                "version": 1,
                "asOf": "2026-11-06T07:00:00Z",
                "timeZone": "UTC",
                "identity": {"label": source_name},
            }
        },
    )
    browser_contract.json(
        "/v1/me/tasks/item",
        lambda request: {
            "uid": "retry"
            if parse_qs(urlparse(request.url).query).get("uid") == ["retry"]
            else "drop",
            "title": "Retry failed uploads"
            if parse_qs(urlparse(request.url).query).get("uid") == ["retry"]
            else "Drop the legacy endpoint",
            "omnigent.ai:source": "example",
            "progress": "in-process"
            if parse_qs(urlparse(request.url).query).get("uid") == ["retry"]
            else "cancelled",
            **(
                {
                    "omnigent.ai:next": "Check a slow connection",
                    "omnigent.ai:waiting": {"on": "user", "note": "Approve the retry budget"},
                    "omnigent.ai:workedBy": [
                        {"session": "parent", "from": "2026-11-06T05:00:00Z"}
                    ],
                    "links": {
                        "page": {"rel": "alternate", "href": "https://tracker.example.com/retry"}
                    },
                    "omnigent.ai:history": [
                        {
                            "id": "commit",
                            "time": "2026-11-06T06:30:00Z",
                            "kind": "commit",
                            "note": "Keep confirmed chunks",
                        }
                    ],
                }
                if parse_qs(urlparse(request.url).query).get("uid") == ["retry"]
                else {}
            ),
        },
    )
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem('web-theme', {json.dumps(theme)})")
    page.goto(appearance_url + "/task-board")
    page.get_by_role("link", name="Turn it on in Settings").click()
    toggle = page.get_by_role("switch", name="Show Task board")
    expect(toggle).not_to_be_checked()
    with page.expect_response(
        lambda response: (
            response.request.method == "PATCH" and response.url.endswith("/session_navigation")
        )
    ):
        toggle.click()
    calls: list[Request] = []
    page.on(
        "request",
        lambda request: (
            calls.append(request) if urlparse(request.url).path.startswith("/v1/") else None
        ),
    )
    expect(toggle).to_be_checked()
    page.goto(appearance_url + "/task-board")
    if width < 768:
        menu = page.get_by_role("button", name="Open sidebar", exact=True)
        for close in (lambda: page.keyboard.press("Escape"), page.go_back):
            menu.click()
            expect(page.get_by_test_id("sidebar-scrim")).to_be_visible()
            close()
            expect(page.get_by_test_id("sidebar-scrim")).not_to_be_visible()
        menu.click()
        page.get_by_test_id("sidebar-primary-nav").get_by_role(
            "button", name=re.compile(r"^More menus\b"), expanded=False
        ).click()
    page.get_by_role("link", name="Task board", exact=True).click()
    overview_region = page.get_by_role("region", name="Overview", exact=True)
    expect(overview_region).to_be_visible()
    overview_region.get_by_role("button", name="Expand", exact=True).click()
    tl_page = page.get_by_role("region", name="Timeline · All projects", exact=True)
    expect(tl_page).to_be_visible()
    assert "#tab=tl" in page.url
    page.go_back()
    expect(overview_region).to_be_visible()
    overview_region.get_by_role("button", name="Expand", exact=True).click()
    expect(tl_page).to_be_visible()
    page.get_by_role("radio", name="Overview", exact=True).click()
    expect(overview_region).to_be_visible()
    page.get_by_role("navigation", name="Board views").get_by_role(
        "radio", name="Sessions", exact=True
    ).click()
    native = page.get_by_role("region", name="Sessions", exact=True)
    expect(native.get_by_text("Transfer reliability", exact=True)).to_be_visible()
    if width == 390:
        query = urlencode({"detail": json.dumps(["example", "retry"], separators=(",", ":"))})
        page.goto(f"{appearance_url}/task-board?{query}")
        sheet = page.get_by_role("complementary", name="Selected item details")
        expect(sheet).to_be_visible()
        expect(sheet.locator(".tb-side-panel-body .tb-dc")).to_be_visible()
        assert sheet.evaluate("""sheet => {
            const rect = sheet.getBoundingClientRect();
            const body = sheet.querySelector(".tb-side-panel-body");
            return rect.left >= 0 && rect.right <= innerWidth &&
                Math.abs(rect.bottom - innerHeight) <= 1 &&
                body.scrollWidth <= body.clientWidth &&
                document.documentElement.scrollWidth <= innerWidth;
        }""")
        expect(sheet.get_by_role("button", name="Close details panel", exact=True)).to_be_focused()
        page.keyboard.press("Escape")
        expect(sheet).to_have_count(0)
        page.get_by_role("navigation", name="Board views").get_by_role(
            "radio", name="Sessions", exact=True
        ).click()
        expect(native.get_by_text("Transfer reliability", exact=True)).to_be_visible()
    expect(
        native.get_by_role("button", name="Session details: Check retry behaviour", exact=True)
    ).to_be_visible()
    expect(native.locator('[data-session-id="child"].child')).to_be_visible()
    native.get_by_role("button", name=re.compile(r"^All")).click()
    expect(
        native.get_by_role("button", name="Session details: Document recovery", exact=True)
    ).to_be_visible()
    native.get_by_role("button", name=re.compile(r"^Running")).click()
    native.get_by_role("button", name="Session details: Transfer reliability", exact=True).click()
    side = page.get_by_role("complementary", name="Selected item details")
    session_detail = side.get_by_role(
        "region", name="Session details: Transfer reliability", exact=True
    )
    expect(session_detail.get_by_text("No tasks are linked to this session yet.")).to_be_visible()
    expect(session_detail.get_by_text("Verify resumed chunks")).to_be_visible()
    expect(session_detail.get_by_role("link", name="Open session")).to_have_attribute(
        "href", "/c/parent"
    )
    side.get_by_role("button", name="Close details panel", exact=True).click()
    page.get_by_role("button", name="1 Waiting on me", exact=True).click()
    waiting = page.get_by_role("region", name="Waiting on me", exact=True)
    expect(waiting.get_by_text("Approve the retry budget")).to_have_count(0)
    expect(waiting.get_by_role("link", name=re.compile("Go to request"))).to_have_attribute(
        "href", re.compile(r"^/c/child\?elicitation=")
    )
    side.get_by_role("button", name="Close details panel", exact=True).click()
    page.get_by_role("navigation", name="Board views").get_by_role(
        "radio", name="Tasks", exact=True
    ).click()
    region = page.get_by_role("region", name="Tasks", exact=True)
    panel = page.get_by_role("complementary", name="Selected item details", exact=True)
    close_panel = panel.get_by_role("button", name="Close details panel", exact=True)
    # Legacy By group / By host / By time view tabs are removed.
    expect(region.get_by_role("radio", name="By group", exact=True)).to_have_count(0)
    expect(region.get_by_role("radio", name="By host", exact=True)).to_have_count(0)
    expect(region.get_by_role("radio", name="By time", exact=True)).to_have_count(0)
    retry_row = region.get_by_role("button", name=re.compile("Retry failed uploads"))
    expect(retry_row).to_be_visible()
    retry_row.click()
    detail = panel.get_by_role("region", name="Details: Retry failed uploads", exact=True)
    expect(detail.get_by_text("Check a slow connection")).to_be_visible()
    expect(detail.locator('a[href="https://tracker.example.com/retry"]')).to_be_visible()
    linked_session = detail.get_by_role("button", name="Transfer reliability", exact=True)
    expect(linked_session).to_be_visible()
    linked_session.click()
    session_overlay = panel.get_by_role(
        "region", name="Session details: Transfer reliability", exact=True
    )
    expect(session_overlay.get_by_role("link", name="Open session")).to_have_attribute(
        "href", "/c/parent"
    )
    panel.get_by_role("button", name="Back in details", exact=True).click()
    expect(detail).to_be_visible()
    tiles = detail.locator(".tb-dc-tiles")
    expect(tiles).to_be_hidden()
    detail.get_by_text("More details", exact=True).click()
    expect(tiles).to_be_visible()
    close_panel.click()
    expect(retry_row).to_be_focused()
    # Select Version two to inspect completed items and verify unsafe URLs stay plain text.
    tree_nav = region.get_by_role("navigation", name="Projects and series", exact=True)
    if width <= 860:
        tree_nav.locator(".tb-tree-mobile-toggle").click()
    tree_nav.get_by_role("button", name=re.compile("Version two")).click()
    closed_task = region.get_by_role("button", name=re.compile("Drop the legacy endpoint"))
    expect(closed_task).to_be_visible()
    closed_task.click()
    no_page = panel.get_by_role("region", name="Details: Drop the legacy endpoint", exact=True)
    expect(no_page.locator("a[href^=javascript]")).to_have_count(0)
    expect(page.locator('a[href^="javascript:"]')).to_have_count(0)
    close_panel.click()
    # Expand collapsed per-project timeline (S6 component) and open dedicated timeline page.
    region.get_by_text("Project timeline", exact=True).click()
    expect(region.locator(".tb-tl")).to_be_visible()
    region.get_by_role("button", name="Expand timeline", exact=True).click()
    scoped_tl = page.get_by_role("region", name=re.compile("Timeline ·"))
    expect(scoped_tl).to_be_visible()
    assert "#tab=tl" in page.url
    page.go_back()
    expect(region).to_be_visible()
    assert page.locator("main").last.evaluate(
        "element => element.scrollWidth <= element.clientWidth"
    )
    page.locator(".tb-page-header").scroll_into_view_if_needed()
    title = page.locator(".tb-page-header").bounding_box()
    header = page.get_by_role("banner").bounding_box()
    assert title and header and title["y"] >= header["y"] + header["height"]
    assert board_session_queries and all(
        query["kind"] == ["any"] for query in board_session_queries
    )
    assert watch_frames and all(frame["type"] == "watch" for frame in watch_frames)
    page.get_by_role("radio", name="History", exact=True).click()
    history = page.get_by_role("region", name="History", exact=True)
    expect(
        history.get_by_text("Nothing is loaded until you search or pick a common query.")
    ).to_have_count(0)
    expect(
        history.get_by_role("button", name="Done in the last 24 hours", exact=True)
    ).to_be_visible()
    assert history_searches == []
    history.get_by_role("button", name="Cancelled in the last 30 days", exact=True).click()
    history.get_by_role("button", name="Drop the legacy endpoint", exact=True).click()
    expect(history.get_by_text("Archived", exact=True)).to_be_visible()
    assert history_searches and history_searches[0]["state"] == ["cancelled"]
    close_panel.click()
    history.get_by_role("radio", name="Summary", exact=True).click()
    expect(history.locator(".s-project").first).to_contain_text(source_name)
    expect(
        history.get_by_role("button", name="Query this project's tasks", exact=True)
    ).to_be_visible()
    assert page.locator("main").last.evaluate(
        "element => element.scrollWidth <= element.clientWidth"
    )
    page.get_by_role("button", name="Settings", exact=True).click()
    display = page.get_by_role("region", name="Settings", exact=True)
    display.get_by_role("radio", name="Dark" if theme == "dark" else "Light", exact=True).click()
    refresh_off = display.get_by_role("radio", name="Off", exact=True)
    refresh_off.click()
    expect(refresh_off).to_have_attribute("aria-checked", "true")
    expect(refresh_off).to_have_css(
        "background-color", "rgb(232, 236, 240)" if theme == "dark" else "rgb(17, 23, 28)"
    )
    project_bullet = display.locator(".tb-project-bullet")
    expect(project_bullet).to_have_css("border-radius", "50%")
    expect(project_bullet).to_have_css("background-color", "rgb(238, 53, 46)")
    display.get_by_role("button", name=source_name, exact=True).click()
    page.get_by_role("navigation", name="Board views").get_by_role(
        "radio", name="Tasks", exact=True
    ).click()
    expect(page.get_by_role("button", name=re.compile("Retry failed uploads"))).to_have_count(0)
    page.get_by_role("button", name="Settings", exact=True).click()
    display.get_by_role("button", name="Restore defaults", exact=True).click()
    reply_tier = display.get_by_role("switch", name="Waiting for your reply")
    with page.expect_response(
        lambda response: (
            urlparse(response.url).path == "/v1/me/preferences/task_board"
            and response.request.method == "PATCH"
            and response.request.post_data_json["value"].get("replyTier") is True
        )
    ):
        reply_tier.click()
    expect(reply_tier).to_be_checked()
    expect(display.get_by_role("status")).to_contain_text("Saved in this browser")
    expect(page.locator("main").last).to_be_visible()
    assert page.locator("main").last.evaluate(
        "element => element.scrollWidth <= element.clientWidth"
    )
    # The app shell reports the browser's automation timezone on each page load.
    board_api = re.compile(r"^/v1/(?:me/tasks|sessions)(?:/|$)")
    board_calls = [
        (call.method, path) for call in calls if board_api.match(path := urlparse(call.url).path)
    ]
    assert board_calls, "No task or session API requests observed"
    bad = sorted({(method, path) for method, path in board_calls if method != "GET"})
    assert not bad, f"Non-GET task or session API requests: {bad}"
    assert not errors
    output = Path(request.config.getoption("--output"))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"task-board-{width}-{theme}.png"), full_page=True)
    reply_tier.locator("xpath=ancestor::section[1]").screenshot(
        path=str(output / f"task-board-settings-{width}-{theme}.png")
    )
    detail_query = urlencode({"detail": json.dumps(["example", "retry"], separators=(",", ":"))})
    page.goto(f"{appearance_url}/frame/task-board?{detail_query}")
    expect(linked_session).to_be_visible()
    linked_session.click()
    frame_overlay = panel.get_by_role(
        "region", name="Session details: Transfer reliability", exact=True
    )
    frame_open = frame_overlay.get_by_role("link", name="Open session")
    expect(frame_open).to_have_attribute("href", "/c/parent")
    expect(frame_open).to_have_attribute("target", "_blank")
    if width == 390:
        browser_contract.json(
            "/v1/me/tasks",
            {"entries": [], "updated": "2026-11-06T06:30:00Z"},
        )
        browser_contract.json("/v1/me/tasks/history", {"entries": []})
        browser_contract.json("/v1/me/tasks/summary", {"projects": []})
        browser_contract.json(
            "/v1/me/tasks/counts",
            {
                "closed": 0,
                "opened": 0,
                "done": 0,
                "failed": 0,
                "cancelled": 0,
                "groups": 0,
                "days": [],
                "projects": [],
            },
        )
        browser_contract.json("/v1/me/tasks/account-spend", {"cost_usd": 0, "priced_days": 0})
        browser_contract.json("/v1/me/tasks/files/tree", {"total": 0, "projects": []})
        browser_contract.json(
            "/v1/me/tasks/files/tasks",
            {
                "tasks": [],
                "next_cursor": None,
                "capped": False,
                "matched": {"tasks": 0, "files": 0},
                "closed_matched": {"tasks": 0, "files": 0},
                "scope_files": 0,
            },
        )
        board_settings.update(theme="dark", defaultView="log")
        for route in ("/task-board", "/frame/task-board"):
            page.goto(appearance_url + route)
            expect(
                page.get_by_role("region", name="History", exact=True).get_by_role(
                    "button", name="Done in the last 24 hours", exact=True
                )
            ).to_be_visible()
            expect(
                page.get_by_text(
                    "Nothing is loaded until you search or pick a common query.", exact=True
                )
            ).to_have_count(0)
            page.get_by_role("region", name="History", exact=True).get_by_role(
                "radio", name="Summary", exact=True
            ).click()
            expect(
                page.locator(".s-list").get_by_text("No project has tasks yet.", exact=True)
            ).to_be_visible()
            navigation = page.get_by_role("navigation", name="Board views")
            tabs = navigation.get_by_role("radio")
            expect(tabs).to_have_count(6)
            geometry = tabs.evaluate_all(
                """controls => {
                  const header = controls[0].closest('.tb-page-header');
                  const title = header.querySelector('h1').getBoundingClientRect();
                  const actions = header.querySelector('.tb-header-controls')
                    .getBoundingClientRect();
                  const nav = controls[0].closest('nav').getBoundingClientRect();
                  return controls.map(control => {
                    const rect = control.getBoundingClientRect();
                    const hit = document.elementFromPoint(
                      rect.left + rect.width / 2, rect.top + rect.height / 2
                    );
                    return {
                      firstRowBottom: Math.max(title.bottom, actions.bottom),
                      navTop: nav.top, top: rect.top,
                      left: rect.left, right: rect.right, width: rect.width,
                      viewport: innerWidth, clickable: control.contains(hit),
                    };
                  });
                }"""
            )
            assert all(
                tab["top"] >= tab["firstRowBottom"] - 1
                and abs(tab["top"] - geometry[0]["top"]) <= 1
                and tab["top"] >= tab["navTop"] - 1
                and tab["left"] >= -1
                and tab["right"] <= tab["viewport"] + 1
                and tab["width"] > 0
                and tab["clickable"]
                for tab in geometry
            ), geometry
            page.screenshot(
                path=str(output / f"empty-{route.strip('/').replace('/', '-')}-dark.png")
            )
            for label in ("Overview", "Tasks", "Timeline", "Documents", "History", "Sessions"):
                tab = navigation.get_by_role("radio", name=label, exact=True)
                tab.click()
                expect(tab).to_be_checked()
            expect(page.get_by_role("region", name="Sessions", exact=True)).to_be_visible()
    observed = now.isoformat()
    ref = {"source": "example", "uid": "observations"}
    checks = [
        {"id": verdict, "host": f"host-{verdict}", "verdict": verdict, "count": 7, "at": observed}
        for verdict in ("passed", "failed", "flaky")
    ]
    # These observed sessions only exist in the task source's display payload.
    for session_id in ("source-stale", "source-archive"):
        browser_contract.json(
            f"/v1/sessions/{session_id}",
            {"error": {"code": "not_found", "message": "Session not found"}},
            status=404,
        )
    browser_contract.json(
        "/v1/me/tasks",
        {
            "entries": [
                {
                    "uid": "observations",
                    "title": "Recovery observations",
                    "omnigent.ai:source": "example",
                    "omnigent.ai:sourceDisplay": {
                        "version": 1,
                        "state": "blocked",
                        "current": "Verify the recovery path",
                        "identity": {
                            "key": "ENG-2",
                            "label": "Recovery observations",
                            "groupId": "v2",
                            "groupLabel": "Version two",
                        },
                        "actors": [{"id": "owner", "agentId": "codex", "label": "Recovery owner"}],
                        "sessions": [
                            {
                                "id": "source-stale",
                                "task": ref,
                                "role": "root",
                                "agentId": "codex",
                                "label": "Source stale",
                                "title": "Source stale",
                                "status": "running",
                                "createdAt": observed,
                                "lastActivityAt": observed,
                                "idleSeconds": 1300,
                                "context": 0.9,
                                "steps": [
                                    {
                                        "id": "step",
                                        "kind": "you",
                                        "label": "Review recovered output",
                                        "state": "current",
                                    }
                                ],
                            },
                            {
                                "id": "source-archive",
                                "task": ref,
                                "role": "root",
                                "agentId": "codex",
                                "label": "Source archive",
                                "title": "Source archive",
                                "status": "archived",
                                "createdAt": observed,
                                "lastActivityAt": observed,
                                "archivedAt": observed,
                                "context": 0.85,
                            },
                        ],
                        "checks": checks,
                        "events": [
                            {
                                "id": check["id"],
                                "at": observed,
                                "kind": "check",
                                "task": ref,
                                "checkId": check["id"],
                            }
                            for check in checks
                        ],
                    },
                }
            ],
            "updated": observed,
        },
    )
    board_settings.update(theme=theme, defaultView="sessions")
    page.goto(appearance_url + "/task-board")
    stale_row = page.locator('[data-session-id="source-stale"]')
    danger = "rgb(231, 98, 125)" if theme == "dark" else "rgb(193, 49, 74)"
    expect(stale_row.locator('.tb-s2-icon[data-state="stale"]')).to_have_css("color", danger)
    if width >= 721:
        expect(stale_row.locator(".tb-s2-plan")).to_contain_text("0/1")
    stale_row.click()
    side = page.get_by_role("complementary", name="Selected item details")
    expect(side.locator(".tb-sd-context-bar b.hot")).to_have_css("background-color", danger)
    expect(side.get_by_text("Review recovered output")).to_be_visible()
    side.get_by_role("button", name="Close details panel", exact=True).click()
    page.get_by_role("button", name=re.compile(r"^All")).click()
    archive_row = page.locator('[data-session-id="source-archive"]')
    expect(archive_row.locator('.tb-s2-icon[data-state="archived"]')).to_be_visible()
    archive_row.click()
    expect(side.locator(".tb-sd-context-bar b.hot")).to_have_count(0)
    side.get_by_role("button", name="Close details panel", exact=True).click()
    # Related-task navigation from a task tree row opens target in SidePanel and restores focus.
    nav_first = {
        "uid": "nav-0",
        "title": "Navigation task 1",
        "created": (now - timedelta(minutes=10)).isoformat(),
        "updated": observed,
        "progress": "in-process",
        "omnigent.ai:workedBy": [{"session": "worker-0", "from": observed}],
        "omnigent.ai:source": "example",
        "omnigent.ai:project": "src:example",
        "omnigent.ai:group": {"id": "group-0", "name": "Group 1"},
        "relatedTo": {"nav-1": {"relation": {"next": True}}},
        "omnigent.ai:relatedTargets": {"nav-1": {"source": "example", "uid": "nav-1"}},
        "omnigent.ai:relationStates": {"nav-1": {"progress": "in-process"}},
    }
    nav_last = {
        "uid": "nav-1",
        "title": "Navigation task 2",
        "created": (now - timedelta(minutes=5)).isoformat(),
        "updated": observed,
        "progress": "in-process",
        "omnigent.ai:source": "example",
        "omnigent.ai:project": "src:example",
        "omnigent.ai:group": {"id": "group-1", "name": "Group 2"},
    }
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/tree",
        {
            "asOf": observed,
            "openProject": "src:example",
            "openGroup": None,
            "projects": [
                {
                    "key": "src:example",
                    "name": "Example",
                    "open": 2,
                    "activeOpen": 2,
                    "shelved": 0,
                    "now": 2,
                    "wait": 0,
                    "run": 1,
                    "nowComputed": True,
                    "series": [
                        {
                            "id": "group-0",
                            "name": "Group 1",
                            "open": 1,
                            "activeOpen": 1,
                            "shelved": 0,
                            "now": 1,
                            "wait": 0,
                            "run": 1,
                        },
                        {
                            "id": "group-1",
                            "name": "Group 2",
                            "open": 1,
                            "activeOpen": 1,
                            "shelved": 0,
                            "now": 1,
                            "wait": 0,
                            "run": 0,
                        },
                    ],
                }
            ],
            "seriesDone": None,
        },
    )
    browser_contract.json("/v1/me/tasks", {"entries": [nav_first, nav_last], "updated": observed})
    browser_contract.json(
        "/v1/me/tasks/item",
        lambda incoming: (
            nav_first if parse_qs(urlparse(incoming.url).query)["uid"][0] == "nav-0" else nav_last
        ),
    )
    browser_contract.json("/v1/me/tasks/lookup", {"entries": [nav_last]}, method="POST")
    board_settings.update({"theme": theme, "defaultView": "routes", "refresh": 0})
    page.goto(appearance_url + "/task-board")
    routes = page.get_by_role("region", name="Tasks", exact=True)
    trigger = routes.get_by_role("button", name=re.compile("Navigation task 1"))
    expect(trigger).to_be_visible()
    trigger.click()
    current_detail = panel.get_by_role("region", name="Details: Navigation task 1", exact=True)
    expect(current_detail).to_be_visible()
    current_detail.get_by_role("button", name=re.compile("Navigation task 2")).click()
    destination = panel.get_by_role("region", name="Details: Navigation task 2", exact=True)
    expect(destination).to_be_visible()
    if width == 390:
        assert panel.evaluate(
            "el => Math.abs(el.getBoundingClientRect().bottom - innerHeight) <= 1"
        )
    close_panel.click()
    expect(trigger).to_be_focused()
    assert not errors


@pytest.mark.parametrize(
    "width,theme", [(1440, "dark"), (1440, "light"), (390, "dark"), (390, "light")]
)
def test_task_board_history_summary_and_query_fit(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    width: int,
    theme: str,
    request: pytest.FixtureRequest,
) -> None:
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
                "task_board": {"theme": theme, "defaultView": "history", "refresh": 0},
            },
        },
    }
    browser_contract.json("/v1/me", preferences)
    browser_contract.json("/v1/me/preferences", preferences)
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
    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    past_iso = (now - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    future_iso = (now + timedelta(hours=12)).isoformat().replace("+00:00", "Z")
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/overview",
        {
            "asOf": now_iso,
            "project": None,
            "tiles": {
                "done24": 1,
                "done24Projects": 1,
                "now": 1,
                "otherOpen": 0,
                "shelved": 0,
                "stalled": 0,
                "waitingTasks": 1,
                "runningTasks": 0,
            },
            "waiting": {
                "decide": [
                    {
                        "source": "example",
                        "uid": "retry",
                        "projectKey": "src:example",
                        "groupId": "v2",
                        "key": "ENG-1",
                        "title": "Retry failed uploads",
                        "progress": "in-process",
                        "state": "waiting",
                        "scheduled": False,
                        "plannedAt": None,
                        "waitingNote": "Approve the retry budget",
                        "at": now_iso,
                        "stale": False,
                        "liveSessions": ["parent"],
                        "workedSessions": ["parent"],
                    }
                ],
                "stalled": [],
            },
            "now": {"total": 1, "items": []},
            "timeline": {
                "pastFrom": past_iso,
                "now": now_iso,
                "futureTo": future_iso,
                "done24Total": 1,
                "started24Total": 0,
                "done6h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=18 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 1 if i == 3 else 0,
                        "items": [],
                    }
                    for i in range(4)
                ],
                "done2h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 2))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=22 - i * 2))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 1 if i == 11 else 0,
                        "items": [],
                    }
                    for i in range(12)
                ],
                "started6h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=18 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 0,
                        "items": [],
                    }
                    for i in range(4)
                ],
                "started3h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 3))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=21 - i * 3))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 0,
                        "items": [],
                    }
                    for i in range(8)
                ],
                "earlier": {"count": 0, "items": []},
                "future12h": {"count": 0, "items": []},
                "later": {"count": 0, "items": []},
                "unplannedTodo": {"count": 0, "items": []},
                "sourcesWithoutPlanned": ["example"],
            },
            "projects": [
                {
                    "key": "src:example",
                    "name": "Example tracker",
                    "now": 1,
                    "wait": 1,
                    "run": 0,
                    "rest": 0,
                    "open": 1,
                    "shelved": 0,
                    "done24": 1,
                    "stalled": 0,
                }
            ],
        },
    )
    browser_contract.json("/v1/me/tasks/history", {"entries": []})
    observed = datetime.now(UTC).isoformat()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 900})
    output = Path(request.config.getoption("--output"))
    output.mkdir(parents=True, exist_ok=True)
    source_ids = [f"project-{index:02d}" for index in range(1, 11)]
    browser_contract.json("/v1/me/tasks/by-session", {"session": "sess-worker", "entries": []})
    browser_contract.json(
        "/v1/me/tasks/sources",
        {
            "sources": [
                {"id": source, "name": source, "source": None, "created": observed, "issues": []}
                for source in source_ids
            ]
        },
    )
    projects = [f"src:{source}" for source in source_ids]
    closed_at = (datetime.now(UTC) - timedelta(hours=2)).isoformat()

    def board_tasks(request: Request) -> dict:
        query = parse_qs(urlparse(request.url).query)
        if query.get("group") and query.get("state") == ["closed"]:
            return {
                "entries": [
                    {
                        "uid": "done-0",
                        "title": "Closed check 0 with a long title that wraps on a phone",
                        "omnigent.ai:source": source_ids[0],
                        "omnigent.ai:project": projects[0],
                        "omnigent.ai:key": "26KEY-000",
                        "progress": "completed",
                        "progressUpdated": closed_at,
                        "omnigent.ai:workedBy": [
                            {
                                "session": "sess-worker",
                                "from": closed_at,
                                "to": closed_at,
                                "agent": "codex",
                            }
                        ],
                    }
                ],
                "updated": observed,
            }
        return {"entries": [], "updated": observed}

    browser_contract.json("/v1/me/tasks", board_tasks)
    browser_contract.json(
        "/v1/me/tasks/summary",
        {
            "projects": [
                {
                    "project": project,
                    "open": 100,
                    "done": 1065 - index,
                    "cancelled": 35,
                    "firstAt": "2026-09-12T00:00:00Z",
                    "lastDoneAt": closed_at,
                }
                for index, project in enumerate(projects)
            ]
        },
    )
    browser_contract.json("/v1/me/tasks/project-usage", {"projects": []})
    browser_contract.json("/v1/me/tasks/account-spend", {"cost_usd": 7.5, "priced_days": 1})
    closed_day = closed_at[:10]
    browser_contract.json(
        "/v1/me/tasks/counts",
        {
            "closed": 10,
            "opened": 10,
            "done": 8,
            "failed": 1,
            "cancelled": 1,
            "groups": 10,
            "days": [
                {
                    "day": closed_day,
                    "project": project,
                    "closed": 1,
                    "opened": 1,
                    "done": 1,
                    "failed": 0,
                    "cancelled": 0,
                }
                for project in projects
            ],
            "projects": [
                {
                    "project": project,
                    "closed": 1,
                    "opened": 1,
                    "done": 1,
                    "failed": 0,
                    "cancelled": 0,
                    "groups": 1,
                }
                for project in projects
            ],
        },
    )
    browser_contract.json(
        "/v1/me/tasks/summary/groups",
        {
            "project": projects[0],
            "groups": [
                {
                    "group": "g1",
                    "label": "First series",
                    "closed": 1,
                    "done": 1,
                    "failed": 0,
                    "cancelled": 0,
                    "latest": closed_at,
                    "days": [
                        {
                            "day": closed_day,
                            "closed": 1,
                            "done": 1,
                            "failed": 0,
                            "cancelled": 0,
                        }
                    ],
                }
            ],
        },
    )
    browser_contract.json(
        "/v1/me/tasks/item/sessions",
        {
            "source": source_ids[0],
            "uid": "done-0",
            "sessions": [
                {
                    "session": "sess-worker",
                    "firstAt": closed_at,
                    "lastAt": closed_at,
                }
            ],
            "truncated": False,
        },
    )
    browser_contract.json(
        "/v1/me/tasks/search/options",
        {"hosts": ["alpha", "beta"], "agents": ["claude", "codex"]},
    )
    browser_contract.json(
        "/v1/me/tasks/search",
        {
            "entries": [
                {
                    "uid": f"done-{index}",
                    "title": f"Closed check {index} with a long title that wraps on a phone",
                    "omnigent.ai:source": source,
                    "omnigent.ai:project": f"src:{source}",
                    "omnigent.ai:key": f"26KEY-{index:03d}",
                    "progress": "completed",
                    "progressUpdated": closed_at,
                    **({"omnigent.ai:gone": {"at": closed_at}} if index % 3 == 0 else {}),
                }
                for index, source in enumerate(source_ids)
            ],
            "more": True,
            "cursor": "next",
        },
    )
    page.goto(appearance_url + "/task-board")
    history = page.get_by_role("region", name="History", exact=True)
    fits = "element => element.scrollWidth <= element.clientWidth + 1"
    expect(history.get_by_role("radio", name="Query", exact=True)).to_have_attribute(
        "aria-checked", "true"
    )
    expect(
        history.get_by_text("Nothing is loaded until you search or pick a common query.")
    ).to_have_count(0)
    assert page.locator("main").last.evaluate(fits)
    page.screenshot(path=str(output / f"history-query-empty-{width}-{theme}.png"), full_page=True)
    history.get_by_role("button", name="Done in the last 24 hours", exact=True).click()
    expect(history.locator(".hq-result-table tbody tr")).to_have_count(len(source_ids))
    expect(history.get_by_role("status")).to_contain_text("more than 10")
    assert page.locator("main").last.evaluate(fits)
    for selector in (".hq-form", ".hq-results", ".hq-result-table tbody tr"):
        box = page.locator(selector).first.bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, (selector, box)
    page.screenshot(path=str(output / f"history-query-{width}-{theme}.png"), full_page=True)
    history.get_by_role("radio", name="Summary", exact=True).click()
    expect(history.locator(".s-project")).to_have_count(len(source_ids))
    expect(history.locator(".hc svg")).to_be_visible()
    for selector in (".s-range", ".hq-kpis", ".hc", ".s-filters", ".s-project .s-row"):
        box = page.locator(selector).first.bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, (selector, box)
    assert page.locator("main").last.evaluate(fits)
    page.screenshot(path=str(output / f"history-summary-{width}-{theme}.png"), full_page=True)
    # Expand project → series → task → sessions, all read lazily for the expanded project.
    first_project = history.locator(".s-project").first
    first_project.locator(".s-row").click()
    expect(first_project.locator(".s-series-row")).to_have_count(1)
    first_project.locator(".s-series-row").click()
    expect(first_project.locator(".s-task-row")).to_have_count(1)
    first_project.locator(".s-task-row").click()
    session = first_project.locator(".s-session")
    expect(session).to_have_count(1)
    # Spans plus a link to the session; host, agent and price come from the board's
    # authorized session list, and a missing row shows a dash instead of fake data.
    expect(session.locator(".s-span")).to_contain_text(" to ")
    expect(session.locator("a")).to_have_count(1)
    expect(session.locator(".s-host")).to_contain_text("—")
    assert page.locator("main").last.evaluate(fits)
    page.screenshot(
        path=str(output / f"history-summary-expanded-{width}-{theme}.png"), full_page=True
    )
    # The trailing query button hands off to the Query sub-tab with this project filtered.
    history.locator(".s-project").first.get_by_role(
        "button", name="Query this project's tasks", exact=True
    ).click()
    expect(history.get_by_role("radio", name="Query", exact=True)).to_have_attribute(
        "aria-checked", "true"
    )
    assert not errors


@pytest.mark.parametrize(("width", "height"), [(1280, 800), (390, 844)])
def test_task_board_attention_ui_layout(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    output_path: str,
    width: int,
    height: int,
) -> None:
    now = datetime(2026, 12, 7, 10, tzinfo=UTC)
    now_sec = int(now.timestamp())
    page.clock.set_fixed_time(now)
    browser_contract.json(
        "/v1/info",
        {
            "single_user": True,
            "accounts_enabled": False,
            "login_url": None,
            "needs_setup": False,
            "databricks_features": False,
            "managed_sandboxes_enabled": False,
            "sandbox_provider": None,
            "sandbox_providers": [],
            "sandbox_provider_capabilities": {},
            "enabled_connections": [],
            "sharing_mode": "off",
            "public_sharing_enabled": False,
            "server_version": "browser-contract",
            "smart_routing_enabled": False,
            "smart_routing_sources": {"external": False, "oss": False},
            "features": {},
            "harness_install_enabled": False,
            "installable_harnesses": [],
            "dictation_available": False,
            "branding": {
                "app_name": None,
                "heading": None,
                "logos": {"main": None, "loading": None, "favicon": None},
                "powered_by": True,
            },
            "task_board_enabled": True,
            "task_board_native_attention_enabled": True,
            "attention_hub_enabled": True,
        },
    )
    preferences = {
        "user_id": "local",
        "is_admin": True,
        "preferences": {
            "version": 1,
            "settings": {
                "session_navigation": {"showTaskBoard": True},
                "task_board": {"defaultView": "routes", "refresh": 0},
            },
        },
    }
    browser_contract.json("/v1/me", preferences)
    browser_contract.json("/v1/me/preferences", preferences)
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
    browser_contract.json("/v1/system/status", {"hosts": [], "findings": [], "level": "ok"})
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    now_iso = now.isoformat().replace("+00:00", "Z")
    past_iso = (now - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    future_iso = (now + timedelta(hours=12)).isoformat().replace("+00:00", "Z")
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/overview",
        {
            "asOf": now_iso,
            "project": None,
            "tiles": {
                "done24": 1,
                "done24Projects": 1,
                "now": 1,
                "otherOpen": 0,
                "shelved": 0,
                "stalled": 0,
                "waitingTasks": 1,
                "runningTasks": 0,
            },
            "waiting": {
                "decide": [
                    {
                        "source": "example",
                        "uid": "retry",
                        "projectKey": "src:example",
                        "groupId": "v2",
                        "key": "ENG-1",
                        "title": "Retry failed uploads",
                        "progress": "in-process",
                        "state": "waiting",
                        "scheduled": False,
                        "plannedAt": None,
                        "waitingNote": "Approve the retry budget",
                        "at": now_iso,
                        "stale": False,
                        "liveSessions": ["parent"],
                        "workedSessions": ["parent"],
                    }
                ],
                "stalled": [],
            },
            "now": {"total": 1, "items": []},
            "timeline": {
                "pastFrom": past_iso,
                "now": now_iso,
                "futureTo": future_iso,
                "done24Total": 1,
                "started24Total": 0,
                "done6h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=18 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 1 if i == 3 else 0,
                        "items": [],
                    }
                    for i in range(4)
                ],
                "done2h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 2))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=22 - i * 2))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 1 if i == 11 else 0,
                        "items": [],
                    }
                    for i in range(12)
                ],
                "started6h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=18 - i * 6))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 0,
                        "items": [],
                    }
                    for i in range(4)
                ],
                "started3h": [
                    {
                        "index": i,
                        "from": (now - timedelta(hours=24 - i * 3))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "to": (now - timedelta(hours=21 - i * 3))
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "count": 0,
                        "items": [],
                    }
                    for i in range(8)
                ],
                "earlier": {"count": 0, "items": []},
                "future12h": {"count": 0, "items": []},
                "later": {"count": 0, "items": []},
                "unplannedTodo": {"count": 0, "items": []},
                "sourcesWithoutPlanned": ["example"],
            },
            "projects": [
                {
                    "key": "src:example",
                    "name": "Example tracker",
                    "now": 1,
                    "wait": 1,
                    "run": 0,
                    "rest": 0,
                    "open": 1,
                    "shelved": 0,
                    "done24": 1,
                    "stalled": 0,
                }
            ],
        },
    )
    project_obj = {
        "id": "proj-core",
        "name": "Example Core",
        "config": {},
        "config_revision": "rev-1",
    }
    browser_contract.json("/v1/sessions/projects", [project_obj])
    browser_contract.json("/v1/projects", {"object": "list", "data": [project_obj]})
    browser_contract.json("/v1/projects/proj-core", project_obj)
    browser_contract.json("/v1/projects/proj-core/entries", {"entries": []})
    browser_contract.json("/v1/projects/proj-core/host-roots", {"roots": []})
    browser_contract.json(
        "/v1/projects/proj-core/collaboration",
        {"repositories": [], "bindings": [], "problems": []},
    )
    browser_contract.json(
        "/v1/projects/proj-core/attention",
        {
            "coordinator_session_id": "sess-worker",
            "expected_default_hours": 24,
            "stall_after_minutes": 120,
            "max_nudges": 2,
            "close_gate": "block",
            "done_unticked_nudge": True,
        },
        method="PATCH",
    )
    browser_contract.json("/v1/hosts", {"hosts": []})
    browser_contract.json("/v1/skills", {"skills": []})
    browser_contract.json("/v1/agents", {"data": [], "has_more": False})
    browser_contract.json("/v1/calling-defaults/catalogs", {"rows": []})
    browser_contract.json("/v1/calling-defaults/sync", {"rows": []}, method="POST")
    browser_contract.json(
        "/v1/calling-defaults/resolve",
        {
            "agent_id": None,
            "harness": None,
            "model": None,
            "effort": None,
            "sources": {},
            "problems": [],
        },
    )
    browser_contract.json(
        "/v1/sessions",
        {
            "data": [
                {
                    "id": "sess-worker",
                    "title": "Worker session",
                    "status": "idle",
                    "project_id": "proj-core",
                    "host_id": "workstation",
                    "updated_at": now_sec - 60,
                }
            ],
            "has_more": False,
            "last_id": None,
            "first_id": None,
        },
    )
    browser_contract.json(
        "/v1/sessions/sess-worker",
        {
            "id": "sess-worker",
            "title": "Worker session",
            "status": "idle",
            "project_id": "proj-core",
            "host_id": "workstation",
            "updated_at": now_sec - 60,
            "pending_elicitations": [],
        },
    )
    browser_contract.json("/v1/me/tasks/by-session", {"session": "sess-worker", "entries": []})
    browser_contract.json(
        "/v1/me/tasks/sources",
        {
            "sources": [
                {
                    "id": "native",
                    "name": "Omnigent",
                    "source": None,
                    "created": now.isoformat(),
                    "last_write": now.isoformat(),
                    "counts": {"open": 1, "closed": 0, "gone": 0},
                    "issues": [],
                }
            ]
        },
    )
    native_task = {
        "uid": "n-ui-1",
        "title": "Verify attention side panel layout",
        "progress": "in-process",
        "created": (now - timedelta(hours=30)).isoformat(),
        "updated": (now - timedelta(hours=1)).isoformat(),
        "omnigent.ai:source": "native",
        "omnigent.ai:project": "proj-core",
        "omnigent.ai:group": {"id": "proj-core", "name": "Example Core"},
        "omnigent.ai:owner": "session:sess-worker",
        "omnigent.ai:workedBy": [
            {"session": "sess-worker", "from": (now - timedelta(hours=30)).isoformat()}
        ],
    }
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/tree",
        {
            "asOf": now.isoformat(),
            "openProject": "proj-core",
            "openGroup": None,
            "projects": [
                {
                    "key": "proj-core",
                    "name": "Example Core",
                    "open": 1,
                    "activeOpen": 1,
                    "shelved": 0,
                    "now": 1,
                    "wait": 0,
                    "run": 1,
                    "nowComputed": True,
                    "series": [
                        {
                            "id": "proj-core",
                            "name": "Example Core",
                            "open": 1,
                            "activeOpen": 1,
                            "shelved": 0,
                            "now": 1,
                            "wait": 0,
                            "run": 1,
                        }
                    ],
                }
            ],
            "seriesDone": None,
        },
    )
    browser_contract.json("/v1/me/tasks", {"entries": [native_task], "updated": now.isoformat()})
    browser_contract.json("/v1/me/tasks/item", native_task)
    browser_contract.json("/v1/me/tasks/history", {"entries": []})
    attention_row = {
        "ref": "native/n-ui-1",
        "star": 1,
        "star_actor": "user:local",
        "star_at": now_sec - 3600,
        "watch": True,
        "watch_reason": "manual",
        "expected_by": now_sec - 3600,
        "effective_expected_by": now_sec - 3600,
        "snooze_until": None,
        "snooze_on_activity": False,
        "pinned_note": "Check zero horizontal overflow on desktop and phone.",
        "pinned_actor": "user:local",
        "checklist": [
            {
                "id": "ck-1",
                "text": "Desktop layout verified",
                "done": True,
                "actor": "session:sess-worker",
                "at": now_sec - 1800,
                "evidence": "contract ok",
            },
            {
                "id": "ck-2",
                "text": "Phone layout verified",
                "done": False,
                "actor": "user:local",
                "at": now_sec - 900,
                "evidence": None,
            },
        ],
        "updated_at": now_sec - 900,
        "item": native_task,
        "session": None,
        "gone": False,
        "starred": True,
        "watched": True,
        "overdue": True,
        "waiting_on_me": False,
        "stalled": False,
        "stuck": False,
        "closed_unticked": False,
        "events": [
            {
                "id": "ev-1",
                "time": now_sec - 3600,
                "actor": "user:local",
                "kind": "star",
                "payload": {"star": 1},
            }
        ],
    }
    browser_contract.json("/v1/me/tasks/attention", {"items": [attention_row]})
    browser_contract.json("/v1/me/tasks/attention/item", attention_row)
    browser_contract.json(
        "/v1/me/attention/settings",
        {
            "personal": {
                "timezone": "UTC",
                "auto_watch": {"created": True, "dispatched": True, "replied": True},
                "window_minutes": 30,
                "wake_cap_hour": 2,
                "wake_cap_day": 20,
                "quiet_hours": {"enabled": False, "start": "22:00", "end": "08:00"},
                "digests": [],
            },
            "project": {
                "coordinator_session_id": "sess-worker",
                "expected_default_hours": 24,
                "stall_after_minutes": 120,
                "max_nudges": 2,
                "close_gate": "remind",
                "done_unticked_nudge": True,
            },
        },
    )
    browser_contract.json(
        "/v1/me/schedule",
        {
            "target": None,
            "reminders": [
                {
                    "id": "rem-1",
                    "target": "session:sess-worker",
                    "ref": "native/n-ui-1",
                    "text": "Follow up on phone layout check",
                    "when": {"every_minutes": 60},
                    "action": "review_close",
                    "channel": "session_queue",
                    "confirm_after_minutes": 120,
                    "last_receipt": {
                        "event_id": "rcpt-ui-0",
                        "reminder_id": "rem-1",
                        "delivery_id": "del-ui-1",
                        "status": "seen",
                        "actor": "session:sess-worker",
                        "time": now_sec - 120,
                    },
                    "condition_kind": None,
                    "condition_ref": None,
                    "next_due_at": now_sec + 1800,
                    "active": True,
                    "created_actor": "user:local",
                    "created_at": now_sec - 600,
                }
            ],
            "deliveries": [],
            "items": [
                {
                    "id": "rem-1",
                    "origin": "attention_reminder",
                    "kind": "reminder",
                    "target": "session:sess-worker",
                    "ref": "native/n-ui-1",
                    "text": "Follow up on phone layout check",
                    "action": "review_close",
                    "channel": "session_queue",
                    "last_receipt": {
                        "event_id": "rcpt-ui-0",
                        "reminder_id": "rem-1",
                        "delivery_id": "del-ui-1",
                        "status": "seen",
                        "actor": "session:sess-worker",
                        "time": now_sec - 120,
                    },
                    "next_fire_at": now_sec + 1800,
                    "state": "active",
                    "can_merge": True,
                }
            ],
            "unconfirmed_deliveries": [],
            "excluded_sources": ["flows"],
            "notes": "",
            "window_minutes": 30,
        },
    )
    browser_contract.json(
        "/v1/me/schedule/reminders",
        {
            "reminder": {
                "id": "rem-created",
                "target": "user",
                "ref": "native/n-ui-1",
                "text": "Verify build before release",
                "when": {"every_minutes": 60},
                "action": "check_checklist",
                "channel": "inbox",
                "confirm_after_minutes": 120,
                "condition_kind": None,
                "condition_ref": None,
                "next_due_at": now_sec + 3600,
                "active": True,
                "created_actor": "user:local",
                "created_at": now_sec,
            },
            "merge_suggestions": [],
        },
        method="POST",
    )
    browser_contract.json(
        "/v1/me/schedule/reminders/receipt",
        {
            "receipt": {
                "event_id": "rcpt-ui-1",
                "reminder_id": "rem-1",
                "delivery_id": "del-ui-1",
                "ref": "native/n-ui-1",
                "status": "done",
                "actor": "user:local",
                "sender": "user:local",
                "time": now_sec,
                "note": None,
                "snooze_until": None,
                "sender_notified": False,
                "snooze_delivery_id": None,
            }
        },
        method="POST",
    )
    browser_contract.json(
        "/v1/me/schedule/suggest",
        {
            "target": "session:sess-worker",
            "merge_suggestions": [
                {
                    "id": "timer-1",
                    "origin": "scheduled_task",
                    "kind": "timer",
                    "target": "session:sess-worker",
                    "ref": None,
                    "text": "Legacy worker check",
                    "next_fire_at": now_sec + 1200,
                    "proposed_window_at": now_sec + 1800,
                    "nearby_ids": ["rem-1"],
                    "state": "active",
                    "can_merge": True,
                }
            ],
            "other_mergeable": [],
            "non_mergeable": [],
            "excluded_sources": ["flows"],
            "notes": "",
        },
        method="POST",
    )
    browser_contract.json(
        "/v1/me/schedule/merge",
        {
            "merged": [
                {
                    "scheduled_task_id": "timer-1",
                    "kind": "timer",
                    "reminder": {"id": "rem-merged"},
                }
            ],
            "skipped": [],
        },
        method="POST",
    )
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.set_viewport_size({"width": width, "height": height})
    page.goto(appearance_url + "/frame/task-board")

    header = page.locator(".tb-page-header")
    expect(header.get_by_role("button", name="1 Waiting on me", exact=True)).to_be_visible()
    expect(page.get_by_text("+1 watched stalled or overdue")).to_be_visible()
    assert_layout(header, f"task-board-attention-band-{width}", Path(output_path))

    expect(page.get_by_role("button", name=re.compile("^Watching"))).to_be_visible()
    expect(page.get_by_placeholder("Quick add task, press Enter to create")).to_be_visible()

    # Open expanded native create form and verify layout + 20-col key/series counter & block
    page.get_by_role("button", name="New task", exact=True).click()
    create_form = page.locator(".tb-qadd-form")
    expect(create_form).to_be_visible()
    page.get_by_placeholder("Quick add task, press Enter to create").fill("Keyed check")
    key_input = create_form.get_by_label(re.compile(r"^Key \(optional\)"))
    key_input.fill("网站首页改版第二阶段-导航")
    expect(create_form.get_by_test_id("native-create-key-counter")).to_have_text("25 / 20 cols")
    expect(create_form.get_by_role("button", name="Create task", exact=True)).to_be_disabled()
    key_input.fill("WEB-12")
    expect(create_form.get_by_test_id("native-create-key-counter")).to_have_text("6 / 20 cols")
    create_form.get_by_label("Series (optional)").select_option("__new")
    series_input = create_form.get_by_label(re.compile(r"^New series name"))
    series_input.fill("任务看板重设计第四步骤")
    expect(create_form.get_by_test_id("native-create-series-counter")).to_have_text("22 / 20 cols")
    expect(create_form.get_by_role("button", name="Create task", exact=True)).to_be_disabled()
    series_input.fill("网站改版")
    expect(create_form.get_by_test_id("native-create-series-counter")).to_have_text("8 / 20 cols")
    expect(create_form.get_by_role("button", name="Create task", exact=True)).to_be_enabled()
    assert_layout(create_form, f"task-board-attention-create-{width}", Path(output_path))
    page.get_by_role("button", name="Cancel", exact=True).click()

    # Open task detail side panel and verify attention blocks layout
    page.get_by_role("button", name="Verify attention side panel layout").first.click()
    side = page.get_by_role("complementary", name="Selected item details")
    detail = side.get_by_role("region", name="Details: Verify attention side panel layout")
    expect(
        detail.get_by_text("Check zero horizontal overflow on desktop and phone.")
    ).to_be_visible()
    expect(detail.get_by_text("contract ok")).to_be_visible()
    rem_row = detail.locator(".tb-attn-rem-item").first
    expect(rem_row.get_by_text("Follow up on phone layout check")).to_be_visible()
    expect(rem_row.get_by_text("Review & close")).to_be_visible()
    expect(rem_row.get_by_text("Seen", exact=True).first).to_be_visible()
    detail.get_by_role("button", name="Mark reminder done", exact=True).click()
    expect(detail.get_by_role("status")).to_contain_text("Receipt recorded")
    detail.get_by_label("Remind who").select_option("user")
    detail.get_by_label("Reminder action").select_option("check_checklist")
    detail.get_by_label("Reminder schedule type").select_option("every")
    detail.get_by_label("Delivery channel").select_option("inbox")
    detail.get_by_label("Confirmation deadline").select_option("120")
    detail.get_by_label("Reminder message").fill("Verify build before release")
    detail.get_by_role("button", name="Add", exact=True).click()
    expect(detail.get_by_role("status")).to_contain_text("Reminder added")
    assert_layout(detail, f"task-board-attention-detail-{width}", Path(output_path))
    side.get_by_role("button", name="Close details panel", exact=True).click()

    # Open Sessions view -> session detail -> Next up schedule table + clickable schedule control
    page.get_by_role("radio", name="Sessions", exact=True).click()
    page.get_by_role("button", name=re.compile(r"^Online")).click()
    page.get_by_role("button", name=re.compile("Worker session")).first.click()
    next_up = side.get_by_role("region", name="Next up", exact=True)
    expect(next_up.get_by_text("Follow up on phone layout check")).to_be_visible()
    expect(next_up.get_by_text("Review & close")).to_be_visible()
    next_up.get_by_role("button", name="Check mergeable timers", exact=True).click()
    expect(next_up.get_by_text("Merge nearby timers")).to_be_visible()
    assert_layout(next_up, f"task-board-attention-schedule-{width}", Path(output_path))
    next_up.get_by_role("button", name="Merge into window", exact=True).click()
    expect(next_up.get_by_role("status")).to_contain_text("Timers merged")
    side.get_by_role("button", name="Close details panel", exact=True).click()

    # Open Settings view -> Personal reminders & digests -> Morning digest editor
    page.get_by_role("button", name="Settings", exact=True).click()
    personal_sec = page.get_by_role("region", name="Reminders and digests", exact=True)
    expect(personal_sec).to_be_visible()
    personal_sec.get_by_role("button", name="Add morning digest", exact=True).click()
    expect(personal_sec.get_by_label("Digest name")).to_be_visible()
    assert_layout(personal_sec, f"task-board-attention-settings-{width}", Path(output_path))

    # Open Project settings dialog from the app shell sidebar and verify Task attention section
    page.goto(appearance_url)
    if width < 640:
        open_sidebar = page.get_by_role("button", name="Open sidebar")
        expect(open_sidebar).to_be_visible()
        open_sidebar.click()
    actions = page.get_by_role("button", name="Project actions for Example Core", exact=True)
    expect(actions).to_be_visible()
    actions.click()
    page.get_by_test_id("project-settings").click()
    project_dialog = page.get_by_role("dialog", name="Project settings", exact=True)
    expect(project_dialog).to_be_visible()
    proj_attn = project_dialog.get_by_role("region", name="Task follow-through", exact=True)
    expect(proj_attn).to_be_visible()
    proj_attn.scroll_into_view_if_needed()
    assert_layout(proj_attn, f"task-board-attention-project-settings-{width}", Path(output_path))
    proj_attn.get_by_label("Close with unticked checklist").select_option("block")
    expect(proj_attn.get_by_role("status")).to_contain_text("Saved")
    assert not errors


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (390, 844)])
def test_task_board_tree_accordion_caps_and_470_done(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    width: int,
    height: int,
    request: pytest.FixtureRequest,
) -> None:
    """S7 Tasks view: accordion, caps, OMN-470 done pager, in-place children, and folds."""
    from tests.browser_ui.test_task_board_folds import _check_folds

    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    page.clock.set_fixed_time(now)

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
                "task_board": {"defaultView": "routes", "refresh": 0},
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
    browser_contract.json(
        "/v1/me/tasks/sources", {"sources": [{"id": "omn", "name": "Omnigent", "issues": []}]}
    )
    browser_contract.json("/v1/me/tasks/history", {"entries": []})

    parent_task = {
        "uid": "omn-parent",
        "title": "Coordinate task board redesign",
        "progress": "in-process",
        "updated": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "omnigent.ai:source": "omn",
        "omnigent.ai:project": "proj-omn",
        "omnigent.ai:key": "OMN-100",
        "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
        "omnigent.ai:workedBy": [
            {
                "session": "s-1",
                "agent": "codex",
                "host": "workstation",
                "from": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            }
        ],
    }
    child_task = {
        "uid": "omn-child",
        "title": "Build project series tree",
        "progress": "in-process",
        "updated": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "omnigent.ai:source": "omn",
        "omnigent.ai:project": "proj-omn",
        "omnigent.ai:key": "OMN-101",
        "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
        "relatedTo": {"omn-parent": {"relation": {"parent": True}}},
        "omnigent.ai:relatedTargets": {"omn-parent": {"source": "omn", "uid": "omn-parent"}},
    }
    open_omn = [
        {
            "uid": "omn-wait",
            "title": "Approve release candidate",
            "progress": "in-process",
            "updated": (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
            "omnigent.ai:source": "omn",
            "omnigent.ai:project": "proj-omn",
            "omnigent.ai:key": "OMN-W1",
            "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
            "omnigent.ai:waiting": {"on": "user", "note": "Approve batch"},
        },
        parent_task,
        child_task,
        *[
            {
                "uid": f"omn-doing-{i}",
                "title": f"Active implementation task {i}",
                "progress": "in-process",
                "updated": (now - timedelta(hours=2 + i)).isoformat().replace("+00:00", "Z"),
                "omnigent.ai:source": "omn",
                "omnigent.ai:project": "proj-omn",
                "omnigent.ai:key": f"OMN-D{i}",
                "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
            }
            for i in range(4)
        ],
        *[
            {
                "uid": f"omn-future-{i}",
                "title": f"Planned upcoming task {i}",
                "progress": "needs-action",
                "updated": (now - timedelta(hours=2 + i)).isoformat().replace("+00:00", "Z"),
                "omnigent.ai:source": "omn",
                "omnigent.ai:project": "proj-omn",
                "omnigent.ai:key": f"OMN-F{i}",
                "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
            }
            for i in range(4)
        ],
        {
            "uid": "omn-rest-1",
            "title": "Older idle task",
            "progress": "in-process",
            "updated": (now - timedelta(days=5)).isoformat().replace("+00:00", "Z"),
            "omnigent.ai:source": "omn",
            "omnigent.ai:project": "proj-omn",
            "omnigent.ai:key": "OMN-R1",
            "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
        },
        {
            "uid": "omn-shelf-1",
            "title": "Shelved exploration",
            "progress": "in-process",
            "updated": (now - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
            "keywords": {"shelved": True},
            "omnigent.ai:source": "omn",
            "omnigent.ai:project": "proj-omn",
            "omnigent.ai:key": "OMN-S1",
            "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
        },
    ]
    open_beta = [
        {
            "uid": "beta-1",
            "title": "Check gateway health",
            "progress": "in-process",
            "updated": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "omnigent.ai:source": "omn",
            "omnigent.ai:project": "proj-beta",
            "omnigent.ai:key": "BET-1",
            "omnigent.ai:group": {"id": "GW", "name": "Gateway"},
        }
    ]
    done_recent_10 = [
        {
            "uid": f"done-7d-{i}",
            "title": f"Recent finished item {i}",
            "progress": "completed",
            "progressUpdated": (now - timedelta(hours=1 + i)).isoformat().replace("+00:00", "Z"),
            "omnigent.ai:source": "omn",
            "omnigent.ai:project": "proj-omn",
            "omnigent.ai:key": f"OMN-7D{i}",
            "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
        }
        for i in range(10)
    ]
    done_page_1 = [
        {
            "uid": f"done-p1-{i}",
            "title": f"Earlier page1 item {i}",
            "progress": "completed",
            "progressUpdated": (now - timedelta(days=8, hours=i))
            .isoformat()
            .replace("+00:00", "Z"),
            "omnigent.ai:source": "omn",
            "omnigent.ai:project": "proj-omn",
            "omnigent.ai:key": f"OMN-P1{i}",
            "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
        }
        for i in range(10)
    ]
    done_page_2 = [
        {
            "uid": f"done-p2-{i}",
            "title": f"Earlier page2 item {i}",
            "progress": "completed",
            "progressUpdated": (now - timedelta(days=12, hours=i))
            .isoformat()
            .replace("+00:00", "Z"),
            "omnigent.ai:source": "omn",
            "omnigent.ai:project": "proj-omn",
            "omnigent.ai:key": f"OMN-P2{i}",
            "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
        }
        for i in range(10)
    ]

    def tree_response(incoming: Request) -> dict[str, object]:
        q = parse_qs(urlparse(incoming.url).query)
        open_proj = q.get("project", [None])[0]
        open_grp = q.get("group", [None])[0]
        return {
            "asOf": now_iso,
            "openProject": open_proj,
            "openGroup": open_grp,
            "projects": [
                {
                    "key": "proj-omn",
                    "name": "Omnigent",
                    "open": len(open_omn),
                    "activeOpen": len(open_omn) - 1 if open_proj == "proj-omn" else None,
                    "shelved": 1 if open_proj == "proj-omn" else None,
                    "now": len(open_omn) - 2 if open_proj == "proj-omn" else None,
                    "wait": 1 if open_proj == "proj-omn" else None,
                    "run": 1 if open_proj == "proj-omn" else None,
                    "nowComputed": open_proj == "proj-omn",
                    "series": [
                        {
                            "id": "OMN",
                            "name": "Omnigent Core",
                            "open": len(open_omn),
                            "activeOpen": len(open_omn) - 1 if open_proj == "proj-omn" else None,
                            "shelved": 1 if open_proj == "proj-omn" else None,
                            "now": len(open_omn) - 2 if open_proj == "proj-omn" else None,
                            "wait": 1 if open_proj == "proj-omn" else None,
                            "run": 1 if open_proj == "proj-omn" else None,
                        }
                    ],
                },
                {
                    "key": "proj-beta",
                    "name": "Gateway Service",
                    "open": 1,
                    "activeOpen": 1 if open_proj == "proj-beta" else None,
                    "shelved": 0 if open_proj == "proj-beta" else None,
                    "now": 1 if open_proj == "proj-beta" else None,
                    "wait": 0 if open_proj == "proj-beta" else None,
                    "run": 0 if open_proj == "proj-beta" else None,
                    "nowComputed": open_proj == "proj-beta",
                    "series": [
                        {
                            "id": "GW",
                            "name": "Gateway",
                            "open": 1,
                            "activeOpen": 1 if open_proj == "proj-beta" else None,
                            "shelved": 0 if open_proj == "proj-beta" else None,
                            "now": 1 if open_proj == "proj-beta" else None,
                            "wait": 0 if open_proj == "proj-beta" else None,
                            "run": 0 if open_proj == "proj-beta" else None,
                        }
                    ],
                },
            ],
            "seriesDone": (
                {"within7d": 28, "within30d": 186, "hasOlder": True}
                if open_proj == "proj-omn" and open_grp == "OMN"
                else None
            ),
        }

    closed_requests: list[str] = []

    beta_closed = {
        "uid": "beta-done-1",
        "title": "Beta unrelated closed item",
        "progress": "completed",
        "progressUpdated": (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
        "omnigent.ai:source": "omn",
        "omnigent.ai:project": "proj-beta",
        "omnigent.ai:key": "BET-99",
        "omnigent.ai:group": {"id": "GW", "name": "Gateway"},
    }

    def tasks_response(incoming: Request) -> dict[str, object]:
        q = parse_qs(urlparse(incoming.url).query)
        proj = q.get("project", [None])[0]
        state = q.get("state", ["open"])[0]
        if state == "closed":
            closed_requests.append(incoming.url)
            cursor = q.get("cursor", [None])[0]
            if cursor is None:
                return {
                    "entries": done_recent_10,
                    "omnigent.ai:cursor": "cur-p1",
                    "updated": now_iso,
                }
            if cursor == "cur-p1":
                return {"entries": done_page_1, "omnigent.ai:cursor": "cur-p2", "updated": now_iso}
            return {"entries": done_page_2, "updated": now_iso}
        if proj is None:
            return {"entries": [*done_recent_10[:2], beta_closed], "updated": now_iso}
        return {"entries": open_beta if proj == "proj-beta" else open_omn, "updated": now_iso}

    def search_response(incoming: Request) -> dict[str, object]:
        q = parse_qs(urlparse(incoming.url).query)
        proj = q.get("project", [None])[0]
        series = q.get("series", [None])[0]
        pool = [*done_recent_10[:2], beta_closed]
        filtered = [
            item
            for item in pool
            if (proj is None or item.get("omnigent.ai:project") == proj)
            and (series is None or (item.get("omnigent.ai:group") or {}).get("id") == series)
        ]
        return {"entries": filtered, "more": False}

    overview_projects: list[str] = []

    def overview_response(incoming: Request) -> dict[str, object]:
        overview_projects.extend(parse_qs(urlparse(incoming.url).query).get("project", []))
        past_from = (now - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
        future_to = (now + timedelta(hours=12)).isoformat().replace("+00:00", "Z")
        return {
            "asOf": now_iso,
            "project": "proj-omn",
            "tiles": {
                "done24": 2,
                "done24Projects": 1,
                "now": len(open_omn) - 2,
                "otherOpen": 1,
                "shelved": 1,
                "stalled": 0,
                "waitingTasks": 1,
                "runningTasks": 1,
            },
            "waiting": {
                "decide": [],
                "stalled": [],
            },
            "now": {
                "total": 1,
                "items": [
                    {
                        "source": "omn",
                        "uid": "omn-parent",
                        "projectKey": "proj-omn",
                        "groupId": "OMN",
                        "key": "OMN-100",
                        "title": "Coordinate task board redesign",
                        "progress": "in-process",
                        "state": "running",
                        "scheduled": False,
                        "plannedAt": None,
                        "liveSessions": ["s-1"],
                        "workedSessions": ["s-1"],
                        "lastActivity": (now - timedelta(hours=1))
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                ],
            },
            "timeline": {
                "pastFrom": past_from,
                "now": now_iso,
                "futureTo": future_to,
                "done24Total": 1,
                "started24Total": 1,
                "done6h": [],
                "done2h": [],
                "started6h": [],
                "started3h": [],
                "earlier": {"count": 0, "items": []},
                "future12h": {"count": 0, "items": []},
                "later": {"count": 0, "items": []},
                "unplannedTodo": {"count": 0, "items": []},
                "sourcesWithoutPlanned": [],
            },
            "projects": [],
        }

    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json(
        "/v1/me/tasks/search/options", {"hosts": [], "agents": [], "series": ["GW", "OMN"]}
    )
    browser_contract.json("/v1/me/tasks/search", search_response)
    browser_contract.json("/v1/me/tasks/tree", tree_response)
    browser_contract.json("/v1/me/tasks/overview", overview_response)
    browser_contract.json("/v1/me/tasks", tasks_response)
    browser_contract.json("/v1/me/tasks/item", parent_task)

    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.set_viewport_size({"width": width, "height": height})
    page.goto(appearance_url + "/task-board")

    tasks_region = page.get_by_role("region", name="Tasks", exact=True)
    expect(tasks_region).to_be_visible()
    expect(tasks_region.get_by_text("Approve release candidate", exact=True)).to_be_visible()
    # Caps: doing <= 4 (+2 more since 6 doing items total) and future <= 3 (+1 more), plus Other 1.
    expect(tasks_region.get_by_text("Other 1", exact=True)).to_be_visible()
    # In-place parent -> child expansion.
    expect(tasks_region.get_by_text("Build project series tree", exact=True)).to_have_count(0)
    tasks_region.get_by_role("button", name="Expand child tasks", exact=True).click()
    expect(tasks_region.get_by_text("Build project series tree", exact=True)).to_be_visible()
    assert_layout(
        tasks_region,
        f"task-board-tree-project-{width}",
        Path(request.config.getoption("--output")),
    )

    output = Path(request.config.getoption("--output"))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"s7-tree-project-{width}.png"), full_page=True)

    # Relative ages render cleanly via formatAgeChip (never raw i18n keys).
    expect(tasks_region.get_by_text("time.hours")).to_have_count(0)
    # The project timeline is read only when its fold opens.
    assert overview_projects == []

    # Fold check on project view (shelved fold, timeline fold) at both widths.
    failures = _check_folds(page, f"s7-project-{width}", ".tb-tree")
    assert not failures, failures
    assert "proj-omn" in overview_projects

    # Accordion: open Gateway Service -> collapses Omnigent Core.
    nav = tasks_region.get_by_role("navigation", name="Projects and series", exact=True)
    if width <= 860:
        nav.locator(".tb-tree-mobile-toggle").click()
    nav.get_by_role("button", name=re.compile("Gateway Service")).click()
    expect(tasks_region.get_by_text("Check gateway health", exact=True)).to_be_visible()
    if width <= 860:
        nav.locator(".tb-tree-mobile-toggle").click()
    expect(nav.get_by_role("button", name=re.compile("Omnigent Core"))).to_have_count(0)

    # Open Omnigent -> OMN series view -> verify 470 done: 10 / 18 pages / history hand-off.
    nav.get_by_role("button", name=re.compile("^Omnigent")).click()
    if width <= 860:
        nav.locator(".tb-tree-mobile-toggle").click()
    nav.get_by_role("button", name=re.compile("Omnigent Core")).click()

    expect(tasks_region.get_by_text("Recent finished item 0", exact=True)).to_be_visible()
    expect(tasks_region.get_by_text("Recent finished item 9", exact=True)).to_be_visible()
    assert len(closed_requests) == 1

    # Expand lazy 30-day fold -> Page 1 / 18 (1 keyset request of 10).
    earlier_summary = tasks_region.get_by_text("Earlier · 176 more within 30 days (10 per page)")
    expect(earlier_summary).to_be_visible()
    earlier_summary.click()
    expect(tasks_region.get_by_text("Earlier page1 item 0", exact=True)).to_be_visible()
    expect(tasks_region.get_by_text("Page 1 / 18", exact=True)).to_be_visible()
    assert len(closed_requests) == 2

    # Next page -> Page 2 / 18; Previous -> cached Page 1 (no extra request).
    tasks_region.get_by_role("button", name="Next", exact=True).click()
    expect(tasks_region.get_by_text("Earlier page2 item 0", exact=True)).to_be_visible()
    expect(tasks_region.get_by_text("Page 2 / 18", exact=True)).to_be_visible()
    assert len(closed_requests) == 3

    tasks_region.get_by_role("button", name="Previous", exact=True).click()
    expect(tasks_region.get_by_text("Earlier page1 item 0", exact=True)).to_be_visible()
    assert len(closed_requests) == 3

    # Compact density toggle + screenshot of series view with OMN-470 done pager.
    tasks_region.get_by_role("radio", name="Compact", exact=True).click()
    expect(page.locator(".tb-tree.compact")).to_be_visible()
    assert_layout(tasks_region, f"task-board-tree-series-{width}", output)
    page.screenshot(path=str(output / f"s7-tree-series-{width}.png"), full_page=True)
    earlier_summary.scroll_into_view_if_needed()
    page.screenshot(path=str(output / f"s7-tree-done-{width}.png"), full_page=True)

    # History hand-off opens History Query with project & series prefilled and filtered.
    tasks_region.get_by_role("button", name=re.compile("More in History")).click()
    history_region = page.get_by_role("region", name="History", exact=True)
    expect(history_region).to_be_visible()
    assert "project=proj-omn" in page.url and "group=OMN" in page.url
    project_select = history_region.get_by_role("combobox", name="Project", exact=True)
    series_select = history_region.get_by_role("combobox", name="Series", exact=True)
    expect(project_select).to_have_value("proj-omn")
    expect(series_select).to_have_value("OMN")
    expect(history_region.get_by_text("Recent finished item 0", exact=True)).to_be_visible()
    expect(history_region.get_by_text("Beta unrelated closed item")).to_have_count(0)
    # Clear project & series filters -> search shows Beta unrelated closed item too.
    project_select.select_option("")
    series_select.select_option("")
    history_region.get_by_role("button", name="Search", exact=True).click()
    expect(history_region.get_by_text("Beta unrelated closed item", exact=True)).to_be_visible()
    assert not errors


def test_task_board_ws_session_delta_network_log(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
) -> None:
    """A WS session event patches watched rows in place and uses one active delta on discovery."""
    now = datetime(2026, 12, 8, 12, tzinfo=UTC)
    now_sec = int(now.timestamp())
    page.clock.set_fixed_time(now)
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
                "task_board": {"defaultView": "sessions", "refresh": 0},
            },
        },
    }
    browser_contract.json("/v1/me", preferences)
    browser_contract.json("/v1/me/preferences", preferences)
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
    browser_contract.json("/v1/system/status", {"hosts": [], "findings": [], "level": "ok"})
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    browser_contract.json("/v1/me/tasks/sources", {"sources": []})
    browser_contract.json("/v1/me/tasks/overview", empty_task_board_overview(now.isoformat()))
    browser_contract.json("/v1/me/tasks", {"entries": [], "updated": now.isoformat()})

    alpha: dict[str, object] = {
        "id": "alpha",
        "title": "Alpha worker",
        "status": "idle",
        "host_id": "workstation",
        "updated_at": now_sec - 120,
        "labels": {"a": "1", "b": "2"},
        "family": {"root_id": "alpha"},
    }
    beta: dict[str, object] = {
        "id": "beta",
        "title": "Beta worker",
        "status": "idle",
        "host_id": "workstation",
        "updated_at": now_sec - 120,
        "labels": {"x": "9"},
        "family": {"root_id": "beta"},
    }
    gamma: dict[str, object] = {
        "id": "gamma",
        "title": "Gamma discovered",
        "status": "running",
        "host_id": "workstation",
        "updated_at": now_sec + 30,
    }
    sessions_state: list[dict[str, object]] = [alpha, beta]

    def ws_wire_item(row: dict[str, object]) -> dict[str, object]:
        # Mirror server WS dumps: include liveness flags, nested nulls omitted by HTTP,
        # and reversed label key order.
        item = dict(row)
        item["runner_online"] = True
        item["host_online"] = True
        if isinstance(item.get("labels"), dict):
            item["labels"] = dict(reversed(list(item["labels"].items())))
        if isinstance(item.get("family"), dict):
            item["family"] = {**item["family"], "pinned_at": None}
        return item

    def session_list(request: Request) -> dict[str, object]:
        query = parse_qs(urlparse(request.url).query)
        if query.get("kind") != ["any"]:
            return {"data": [], "has_more": False, "last_id": None, "first_id": None}
        if "archived_only" in query:
            rows: list[dict[str, object]] = []
        elif "updated_after" in query:
            since = int(query["updated_after"][0])
            rows = [row for row in sessions_state if int(row["updated_at"]) >= since]
        else:
            rows = list(sessions_state)
        return {"data": rows, "has_more": False, "last_id": None, "first_id": None}

    browser_contract.json("/v1/sessions", session_list)
    for row in (alpha, beta, gamma):
        sid = str(row["id"])
        browser_contract.json(
            f"/v1/sessions/{sid}",
            lambda _req, sid=sid: {
                **next(item for item in sessions_state if item["id"] == sid),
                "pending_elicitations": [],
            },
        )

    board_sockets: list[object] = []
    watch_frames: list[dict[str, object]] = []

    def socket(ws):
        if not urlparse(ws.url).query:
            board_sockets.append(ws)

            def on_watch(body: str) -> None:
                frame = json.loads(body)
                watch_frames.append(frame)
                if frame.get("type") == "watch":
                    watched = set(frame.get("session_ids") or [])
                    ws.send(
                        json.dumps(
                            {
                                "type": "snapshot",
                                "items": [
                                    ws_wire_item(row)
                                    for row in sessions_state
                                    if row["id"] in watched
                                ],
                            }
                        )
                    )

            ws.on_message(on_watch)

    browser_contract.websocket("**/v1/sessions/updates*", socket)

    network_log: list[str] = []
    page.on(
        "request",
        lambda req: (
            network_log.append(f"{urlparse(req.url).path}?{urlparse(req.url).query}")
            if urlparse(req.url).path.startswith("/v1/sessions")
            else None
        ),
    )

    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(appearance_url + "/frame/task-board")
    # Both sessions are idle: the Sessions view lists them under Online, not Running.
    with page.expect_response(lambda res: "/v1/sessions/alpha?" in res.url):
        with page.expect_response(lambda res: "/v1/sessions/beta?" in res.url):
            page.get_by_role("button", name=re.compile(r"^Online")).click()
    expect(page.get_by_role("button", name="Session details: Alpha worker")).to_be_visible()
    expect(page.get_by_role("button", name="Session details: Beta worker")).to_be_visible()
    for _ in range(50):
        if board_sockets and watch_frames:
            break
        page.wait_for_timeout(50)
    assert board_sockets and watch_frames

    network_log.clear()

    # 1. Watched WS event patches in place: 0 /v1/sessions list calls, 1 detail call for alpha.
    alpha["status"] = "running"
    alpha["updated_at"] = now_sec + 10
    with page.expect_response(lambda res: "/v1/sessions/alpha?" in res.url):
        board_sockets[-1].send(json.dumps({"type": "changed", "items": [alpha]}))
    expect(page.locator('[data-session-id="alpha"]')).to_have_class(
        re.compile(r"\bstate-running\b")
    )
    list_after_watched = [url for url in network_log if url.startswith("/v1/sessions?")]
    beta_details = [url for url in network_log if url.startswith("/v1/sessions/beta?")]
    assert list_after_watched == [], (
        f"Unexpected list calls on watched WS change: {list_after_watched}"
    )
    assert beta_details == [], f"Unexpected detail refetch for unchanged session: {beta_details}"

    # 2. Unlisted discovery WS event issues one active-only delta call with updated_after.
    network_log.clear()
    sessions_state.append(gamma)
    with page.expect_response(
        lambda res: (
            urlparse(res.url).path == "/v1/sessions"
            and "updated_after=" in urlparse(res.url).query
        )
    ):
        board_sockets[-1].send(json.dumps({"type": "changed", "items": [gamma]}))
    expect(page.get_by_role("button", name="Session details: Gamma discovered")).to_be_visible()
    list_after_discovery = [url for url in network_log if url.startswith("/v1/sessions?")]
    assert len(list_after_discovery) == 1, (
        f"Expected 1 delta list call, got: {list_after_discovery}"
    )
    delta_query = parse_qs(urlparse("https://example.test" + list_after_discovery[0]).query)
    assert "updated_after" in delta_query
    assert "archived_only" not in delta_query
    unchanged_details = [
        url for url in network_log if url.startswith(("/v1/sessions/alpha?", "/v1/sessions/beta?"))
    ]
    assert unchanged_details == [], (
        f"Unexpected detail refetch for unchanged sessions during discovery: {unchanged_details}"
    )


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (390, 844)])
def test_task_board_s16c_stopped_and_inbox_reminder(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    width: int,
    height: int,
    request: pytest.FixtureRequest,
) -> None:
    """S16c: Stopped tree/card flows, Stalled actions, and Inbox user reminder receipts."""
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    now_sec = int(now.timestamp())
    now_iso = now.isoformat().replace("+00:00", "Z")
    stale_iso = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    page.clock.set_fixed_time(now)

    browser_contract.json(
        "/v1/info",
        {
            "single_user": True,
            "accounts_enabled": False,
            "login_url": None,
            "needs_setup": False,
            "databricks_features": False,
            "managed_sandboxes_enabled": False,
            "sandbox_provider": None,
            "sandbox_providers": [],
            "sandbox_provider_capabilities": {},
            "enabled_connections": [],
            "sharing_mode": "off",
            "public_sharing_enabled": False,
            "server_version": "browser-contract",
            "smart_routing_enabled": False,
            "smart_routing_sources": {"external": False, "oss": False},
            "features": {},
            "harness_install_enabled": False,
            "installable_harnesses": [],
            "dictation_available": False,
            "branding": {
                "app_name": None,
                "heading": None,
                "logos": {"main": None, "loading": None, "favicon": None},
                "powered_by": True,
            },
            "task_board_enabled": True,
            "task_board_native_attention_enabled": True,
            "attention_hub_enabled": True,
        },
    )
    preferences = {
        "user_id": "local",
        "is_admin": True,
        "preferences": {
            "version": 1,
            "settings": {
                "session_navigation": {"showTaskBoard": True},
                "task_board": {"defaultView": "routes", "refresh": 0},
            },
        },
    }
    browser_contract.json("/v1/me", preferences)
    browser_contract.json("/v1/me/preferences", preferences)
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
    browser_contract.json(
        "/v1/system/status",
        {
            "hosts": [{"host_id": "ws-a", "name": "ws-a.example.test", "state": "online"}],
            "findings": [],
            "level": "ok",
        },
    )
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    browser_contract.json("/v1/me/tasks/follows", {"follows": [], "notices": []})
    browser_contract.json("/v1/me/tasks/attention", {"items": []})
    browser_contract.json("/v1/me/tasks/history", {"entries": []})
    browser_contract.json("/v1/me/tasks/closed-counts", {"days": []})
    browser_contract.json(
        "/v1/me/attention/settings",
        {
            "personal": {
                "timezone": "UTC",
                "auto_watch": {"created": True, "dispatched": True, "replied": True},
                "window_minutes": 30,
                "wake_cap_hour": 2,
                "wake_cap_day": 20,
                "quiet_hours": {"enabled": False, "start": "22:00", "end": "08:00"},
                "digests": [],
            },
            "project": {"coordinator_session_id": None, "close_gate": "off"},
        },
    )

    sessions = [
        {
            "id": "sess-stopped",
            "object": "conversation",
            "title": "Stopped upload worker",
            "status": "idle",
            "state": "idle",
            "liveness": "stopped",
            "idle_since": now_sec - 600,
            "host_id": "ws-a",
            "host_online": True,
            "runner_online": True,
            "project_id": "proj-1",
            "labels": {},
            "created_at": now_sec - 600,
            "updated_at": now_sec - 600,
        },
        {
            "id": "sess-arch",
            "object": "conversation",
            "title": "Archived setup worker",
            "status": "archived",
            "archived": True,
            "host_id": "ws-a",
            "project_id": "proj-1",
            "labels": {},
            "created_at": now_sec - 3600,
            "updated_at": now_sec - 3600,
        },
    ]
    browser_contract.json(
        "/v1/sessions",
        {"data": sessions, "has_more": False, "last_id": None, "first_id": None},
    )
    browser_contract.json("/v1/sessions/sess-stopped", {**sessions[0], "pending_elicitations": []})
    browser_contract.json("/v1/sessions/sess-arch", {**sessions[1], "pending_elicitations": []})

    task_stopped = {
        "uid": "stopped-1",
        "title": "Verify stopped retry upload",
        "progress": "in-process",
        "updated": now_iso,
        "omnigent.ai:source": "native",
        "omnigent.ai:project": "proj-1",
        "omnigent.ai:key": "S16-1",
        "omnigent.ai:group": {"id": "ser-1", "name": "Stopped checks"},
        "omnigent.ai:workedBy": [
            {"session": "sess-stopped", "from": stale_iso, "to": now_iso},
            {"session": "sess-arch", "from": stale_iso, "to": stale_iso},
        ],
    }
    task_note = {
        "uid": "note-1",
        "title": "Confirm deploy freeze note",
        "progress": "in-process",
        "updated": now_iso,
        "omnigent.ai:source": "native",
        "omnigent.ai:project": "proj-1",
        "omnigent.ai:key": "S16-2",
        "omnigent.ai:group": {"id": "ser-1", "name": "Stopped checks"},
        "omnigent.ai:waiting": {
            "on": "user",
            "note": "Check canary metrics first",
            "since": now_iso,
        },
        "omnigent.ai:workedBy": [{"session": "sess-arch", "from": stale_iso, "to": stale_iso}],
    }
    task_stalled = {
        "uid": "stall-1",
        "title": "Reported idle cleanup",
        "progress": "in-process",
        "updated": stale_iso,
        "omnigent.ai:source": "tracker",
        "omnigent.ai:project": "proj-1",
        "omnigent.ai:key": "TRK-7",
        "omnigent.ai:group": {"id": "ser-1", "name": "Stopped checks"},
    }
    tasks_list = [task_stopped, task_note, task_stalled]

    browser_contract.json(
        "/v1/me/tasks/sources",
        {
            "sources": [
                {"id": "native", "name": "Omnigent", "source": None, "counts": {"open": 2}},
                {"id": "tracker", "name": "Tracker", "source": None, "counts": {"open": 1}},
            ]
        },
    )
    browser_contract.json(
        "/v1/me/tasks/tree",
        {
            "asOf": now_iso,
            "openProject": "proj-1",
            "openGroup": None,
            "projects": [
                {
                    "key": "proj-1",
                    "name": "Example Project",
                    "open": 3,
                    "activeOpen": 3,
                    "shelved": 0,
                    "now": 1,
                    "stopped": 1,
                    "wait": 0,
                    "run": 0,
                    "nowComputed": True,
                    "series": [
                        {
                            "id": "ser-1",
                            "name": "Stopped checks",
                            "open": 3,
                            "activeOpen": 3,
                            "shelved": 0,
                            "now": 1,
                            "stopped": 1,
                            "wait": 0,
                            "run": 0,
                        }
                    ],
                }
            ],
            "seriesDone": None,
        },
    )
    browser_contract.json("/v1/me/tasks", {"entries": tasks_list, "updated": now_iso})
    browser_contract.json("/v1/me/tasks/item", task_note)
    browser_contract.json("/v1/me/tasks/by-session", {"session": "sess-stopped", "entries": []})

    native_patches: list[dict[str, object]] = []

    def patch_native(req: Request) -> dict[str, object]:
        body = req.post_data_json or {}
        native_patches.append(body)
        return {**task_note, "omnigent.ai:waiting": None}

    attention_patches: list[dict[str, object]] = []

    def patch_attention(req: Request) -> dict[str, object]:
        assert parse_qs(urlparse(req.url).query).get("ref") == ["tracker/stall-1"]
        body = req.post_data_json or {}
        attention_patches.append(body)
        return {
            "ref": "tracker/stall-1",
            "star": 0,
            "watch": False,
            "checklist": [],
            "events": [],
            "board_mark": body.get("board_mark"),
            "board_mark_active": bool(body.get("board_mark")),
            "updated_at": now_sec,
        }

    def get_attention(req: Request) -> dict[str, object]:
        ref = parse_qs(urlparse(req.url).query).get("ref", ["native/note-1"])[0]
        return {
            "ref": ref,
            "star": 0,
            "watch": False,
            "checklist": [],
            "events": [],
            "board_mark": None,
            "board_mark_active": False,
            "updated_at": now_sec,
        }

    browser_contract.json("/v1/me/tasks/native", patch_native, method="PATCH")
    browser_contract.json("/v1/me/tasks/attention/item", get_attention, method="GET")
    browser_contract.json("/v1/me/tasks/attention/item", patch_attention, method="PATCH")
    stalled_task = {
        "source": "tracker",
        "uid": "stall-1",
        "projectKey": "proj-1",
        "groupId": "ser-1",
        "key": "TRK-7",
        "title": "Reported idle cleanup",
        "progress": "in-process",
        "state": "stalled",
        "scheduled": False,
        "plannedAt": None,
        "at": stale_iso,
        "liveSessions": [],
        "workedSessions": [],
    }

    def task_overview(_request: Request) -> dict[str, object]:
        mark = attention_patches[-1]["board_mark"] if attention_patches else None
        return {
            "asOf": now_iso,
            "project": None,
            "tiles": {
                "done24": 0,
                "done24Projects": 0,
                "now": 2,
                "otherOpen": 1,
                "shelved": int(mark == "shelved"),
                "stalled": int(mark is None),
                "waitingTasks": 0,
                "stoppedSessions": 1,
                "runningTasks": 0,
            },
            "waiting": {
                "decide": [],
                "stalled": [] if mark else [stalled_task],
            },
            "stopped": {"total": 1, "items": []},
            "now": {"total": 1, "items": []},
            "timeline": {
                "pastFrom": now_iso,
                "now": now_iso,
                "futureTo": now_iso,
                "done24Total": 0,
                "started24Total": 0,
                "done6h": [],
                "done2h": [],
                "started6h": [],
                "started3h": [],
                "earlier": {"count": 0, "items": []},
                "future12h": {"count": 0, "items": []},
                "later": {"count": 0, "items": []},
                "unplannedTodo": {"count": 0, "items": []},
                "sourcesWithoutPlanned": [],
            },
            "projects": [],
        }

    browser_contract.json("/v1/me/tasks/overview", task_overview)

    receipt_posts: list[dict[str, object]] = []

    def post_receipt(req: Request) -> dict[str, object]:
        body = req.post_data_json or {}
        receipt_posts.append(body)
        return {
            "receipt": {
                "event_id": "rcpt-u1",
                "reminder_id": "rem-u1",
                "delivery_id": "del-u1",
                "status": body.get("status", "seen"),
                "time": now_sec,
            }
        }

    browser_contract.json(
        "/v1/me/schedule",
        {
            "target": "user",
            "reminders": [],
            "deliveries": [],
            "items": [],
            "unconfirmed_deliveries": [
                {
                    "event_id": "miss-u1",
                    "reminder_id": "rem-u1",
                    "delivery_id": "del-u1",
                    "ref": "native/note-1",
                    "status": "unconfirmed",
                    "time": now_sec - 120,
                    "target": "user",
                    "text": "Confirm deploy freeze window",
                }
            ],
            "excluded_sources": [],
            "notes": "",
            "window_minutes": 30,
        },
    )
    browser_contract.json("/v1/me/schedule/reminders/receipt", post_receipt, method="POST")

    output = Path(request.config.getoption("--output"))
    output.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.set_viewport_size({"width": width, "height": height})

    # 1. Tasks tree with Stopped sessions pane + paused count.
    page.goto(appearance_url + "/frame/task-board#tab=routes")
    tasks_region = page.get_by_role("region", name="Tasks", exact=True)
    expect(
        tasks_region.get_by_role("heading", name="Stopped sessions", exact=True)
    ).to_be_visible()
    expect(tasks_region.get_by_text("Verify stopped retry upload")).to_be_visible()
    assert_layout(tasks_region, f"s16c-tasks-stopped-{width}", output)
    page.screenshot(path=str(output / f"s16c-tasks-stopped-{width}.png"), full_page=True)

    # 2. Task card: Recorded pending note + Clear note + archived View transcript.
    tasks_region.get_by_role("button", name=re.compile("Confirm deploy freeze note")).click()
    detail = page.get_by_role("region", name="Details: Confirm deploy freeze note", exact=True)
    expect(detail.get_by_text("Recorded pending note")).to_be_visible()
    expect(detail.get_by_text("Check canary metrics first")).to_be_visible()
    expect(detail.locator(".tb-dc-header .tb-dc-pill")).to_have_text("Waiting on you")
    expect(detail.get_by_role("link", name="View transcript")).to_have_attribute(
        "href", "/c/sess-arch"
    )
    assert_layout(detail, f"s16c-card-pending-note-{width}", output)
    page.screenshot(path=str(output / f"s16c-card-pending-note-{width}.png"), full_page=True)
    with page.expect_response(
        lambda res: "/v1/me/tasks/native" in res.url and res.request.method == "PATCH"
    ):
        detail.get_by_role("button", name="Clear note", exact=True).click()
    assert native_patches == [{"waiting": None}]
    page.get_by_role("button", name="Close details panel", exact=True).click()

    # 3. Overview progress Needs action: Shelve reported task via board_mark.
    page.get_by_role("navigation", name="Board views").get_by_role(
        "radio", name="Overview", exact=True
    ).click()
    overview = page.get_by_role("region", name="Overview", exact=True)
    progress = overview.get_by_test_id("overview-project-progress")
    progress.get_by_role("button", name=re.compile(r"^Needs action · 1\b")).click()
    expect(progress.get_by_text("Reported idle cleanup")).to_be_visible()
    assert_layout(progress, f"s16c-stalled-drawer-{width}", output)
    page.screenshot(path=str(output / f"s16c-stalled-drawer-{width}.png"), full_page=True)

    def is_overview_refresh(response: Response) -> bool:
        return response.ok and urlparse(response.url).path == "/v1/me/tasks/overview"

    def is_attention_patch(response: Response) -> bool:
        return (
            response.ok
            and response.request.method == "PATCH"
            and urlparse(response.url).path == "/v1/me/tasks/attention/item"
        )

    with (
        page.expect_response(is_overview_refresh) as shelved_overview,
        page.expect_response(is_attention_patch),
    ):
        progress.get_by_role("button", name="Shelve", exact=True).click()
    assert attention_patches == [{"board_mark": "shelved"}]
    assert shelved_overview.value.json()["waiting"]["stalled"] == []
    expect(progress.get_by_text("Reported idle cleanup")).to_have_count(0)
    shelved_notice = page.locator("[data-sonner-toast]").filter(has_text="Shelved.")
    with (
        page.expect_response(is_overview_refresh) as restored_overview,
        page.expect_response(is_attention_patch),
    ):
        shelved_notice.get_by_role("button", name="Undo", exact=True).click()
    assert attention_patches == [{"board_mark": "shelved"}, {"board_mark": None}]
    assert restored_overview.value.json()["waiting"]["stalled"] == [stalled_task]
    expect(progress.get_by_text("Reported idle cleanup")).to_be_visible()

    # 4. Inbox: Reminder confirmation card with Confirm receipt.
    page.goto(appearance_url + "/inbox")
    reminder_card = page.get_by_test_id("inbox-reminder-item")
    expect(reminder_card).to_be_visible()
    if width >= 640:
        expect(reminder_card.get_by_text("Reminder confirmation", exact=True)).to_be_visible()
    expect(reminder_card.get_by_text("Confirm deploy freeze window")).to_be_visible()
    assert_layout(page.locator("main"), f"s16c-inbox-reminder-{width}", output)
    page.screenshot(path=str(output / f"s16c-inbox-reminder-{width}.png"), full_page=True)
    with page.expect_response(
        lambda res: "/v1/me/schedule/reminders/receipt" in res.url and res.request.method == "POST"
    ):
        page.get_by_role("button", name="Confirm", exact=True).click()
    assert receipt_posts == [{"delivery_id": "del-u1", "reminder_id": "rem-u1", "status": "seen"}]
    assert not errors
