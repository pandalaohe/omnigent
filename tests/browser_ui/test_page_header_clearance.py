"""Routed page content must clear the shell's mobile navigation control."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from omnigent.server.child_idle import DEFAULT_CHECKIN_INSTRUCTIONS
from tests.browser_ui.chat.conftest import chat_session_contract as chat_session_contract
from tests.browser_ui.chat.session_contract import ChatSessionContract
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url


@pytest.fixture
def pages_url(appearance_url: str, browser_contract: BrowserContract) -> str:
    browser_contract.json(
        "/v1/info",
        {
            "accounts_enabled": False,
            "single_user": True,
            "task_board_enabled": True,
            "usage_board_enabled": True,
            "features": {
                "usage_page": True,
                "canvas": True,
                "automations_v2": True,
                "workflows": True,
                "spaces": True,
            },
        },
    )
    browser_contract.json("/v1/usage", {"daily_costs": [], "sessions": [], "total_cost_usd": 0})
    browser_contract.json("/v1/me/usage", {"accounts": []})
    browser_contract.json("/v1/scheduled-tasks", {"scheduled_tasks": []})
    browser_contract.json("/v1/workflows", {"data": [], "has_more": False, "last_id": None})
    browser_contract.json("/v1/workflows/shared", {"data": [], "next_cursor": None})
    browser_contract.json(
        "/v1/workflows/layout-example",
        {
            "id": "layout-example",
            "name": "Example workflow",
            "description": "",
            "steps": [],
        },
    )
    browser_contract.json(
        "/v1/workflows/layout-example/runs",
        {"data": [], "next_cursor": None},
    )
    browser_contract.json("/v1/spaces", {"items": [], "next_cursor": None})
    browser_contract.json("/v1/spaces/shared", {"items": [], "next_cursor": None})
    browser_contract.json(
        "/v1/spaces/shelf", {"pinned": [], "has_owned": False, "next_cursor": None}
    )
    browser_contract.json("/v1/spaces/templates", {"items": [], "next_cursor": None})
    browser_contract.json(
        "/v1/spaces/templates/layout-example",
        {
            "template_id": "layout-example",
            "name": "Example template",
            "owner_email": "alice@example.com",
            "revision": {
                "capabilities": [],
                "collections": {},
                "default_records": {},
                "guide": None,
            },
        },
    )
    browser_contract.json(
        "/v1/system/status",
        {
            "revision": 0,
            "level": "ok",
            "findings": [],
            "server": None,
            "hosts": [],
            "monitor_overhead": {
                "server": {"cpu_pct": 0, "mem_estimate_bytes": 0, "estimated": True},
                "hosts": {},
            },
        },
    )
    browser_contract.json(
        "/v1/system/settings",
        {
            "cpu_pct": 90,
            "cpu_sustain_min": 5,
            "mem_pct": 90,
            "disk_pct": 90,
            "server_5xx_pct": 5,
            "health_check": {"project_id": None, "host_id": None, "prompt": None},
            "default_health_check_prompt": "Example health check",
        },
    )
    browser_contract.json(
        "/v1/child-checkin/defaults", {"instructions": DEFAULT_CHECKIN_INSTRUCTIONS}
    )
    browser_contract.json("/v1/policies", {"data": []})
    browser_contract.json("/v1/policy-registry", {"data": []})
    browser_contract.json(
        "/v1/instruction-layers",
        {
            "data": [],
            "agents": [],
            "order": ["shared", "agent", "host"],
            "route_sizes": [],
            "size_reminder_chars": 10000,
        },
    )
    browser_contract.json(
        "/v1/sharing",
        {
            "sharing_mode": "off",
            "editable": False,
            "options": ["off"],
            "public_sharing_enabled": False,
            "public_sharing_editable": False,
            "default_public_sessions": "off",
            "default_public_sessions_editable": False,
            "default_public_sessions_options": ["off"],
        },
    )
    return appearance_url


@pytest.mark.parametrize("native", [False, True])
def test_usage_clears_mobile_sidebar_control(
    page: Page,
    pages_url: str,
    native: bool,
    request: pytest.FixtureRequest,
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{pages_url}/usage")
    title = page.get_by_role("heading", name="Usage", exact=True)
    menu = page.get_by_role("button", name="Open sidebar", exact=True)
    expect(title).to_be_visible()
    expect(menu).to_be_visible()
    expect(page.get_by_text("Total cost", exact=True)).to_be_visible()
    if native:
        page.locator(".app-shell").evaluate(
            """shell => {
                shell.dataset.iosNative = 'true';
                document.documentElement.style.setProperty('--omnigent-safe-top', '47px');
            }"""
        )
    # Bring the first row to the top of its own scroll viewport, as a phone
    # swipe does. Header clearance must survive scrolling the initial padding.
    scroll_top = title.evaluate(
        """title => {
            let scroll = title.parentElement;
            while (scroll && getComputedStyle(scroll).overflowY !== 'auto') {
                scroll = scroll.parentElement;
            }
            if (!scroll) throw new Error('Page scroll viewport not found');
            const titleTop = title.getBoundingClientRect().top;
            scroll.scrollTop = titleTop - scroll.getBoundingClientRect().top;
            return scroll.scrollTop;
        }"""
    )
    assert scroll_top > 0, "Loaded Usage content must actually scroll before checking overlap"
    title_box = title.bounding_box()
    menu_box = menu.bounding_box()
    assert title_box is not None and menu_box is not None
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    geometry = {"title": title_box, "menu": menu_box, "scroll_top": scroll_top}
    suffix = "native" if native else "browser"
    (output / f"usage-geometry-{suffix}.json").write_text(json.dumps(geometry, indent=2))
    page.screenshot(path=str(output / f"usage-mobile-{suffix}.png"))
    assert title_box["y"] >= menu_box["y"] + menu_box["height"], geometry
    menu.click()
    primary = page.get_by_test_id("sidebar-primary-nav")
    more = primary.locator("button[aria-expanded]")
    expect(more).to_have_attribute("aria-expanded", "false")
    # C3 defaults the sidebar to the localized Usage board; the session Usage
    # row stays hidden until its opt-in is turned on.
    expect(primary.get_by_test_id("usage-nav")).to_have_count(0)
    expect(more).not_to_contain_text("Usage")
    more.click()
    board = primary.get_by_role("link", name="Usage board", exact=True)
    expect(board).to_be_visible()
    expect(board).to_have_attribute("href", "/usage/board")
    expect(primary.get_by_test_id("usage-nav")).to_have_count(0)
    # Opt-in restores the session Usage row next to the board row.
    page.evaluate(
        "() => localStorage.setItem('omnigent:usage-context-preferences', "
        "JSON.stringify({version: 6, board: {enabled: true, showSessionUsagePage: true}}))"
    )
    page.reload()
    page.get_by_role("button", name="Open sidebar", exact=True).click()
    primary = page.get_by_test_id("sidebar-primary-nav")
    more = primary.locator("button[aria-expanded]")
    if more.get_attribute("aria-expanded") == "true":
        more.click()
    expect(more).to_have_attribute("aria-expanded", "false")
    expect(more).to_contain_text("Usage")
    more.click()
    usage = primary.get_by_test_id("usage-nav")
    expect(usage).to_be_visible()
    expect(usage).to_have_attribute("href", "/usage")
    board = primary.get_by_role("link", name="Usage board", exact=True)
    expect(board).to_be_visible()
    expect(board).to_have_attribute("href", "/usage/board")


@pytest.mark.parametrize(("width", "height"), [(1280, 800), (390, 844)])
def test_sidebar_primary_menu(
    page: Page, pages_url: str, request: pytest.FixtureRequest, width: int, height: int
) -> None:
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script("localStorage.setItem('omnigent:ui-language', 'zh-CN')")
    page.goto(f"{pages_url}/usage/board")
    expect(page.get_by_test_id("usage-empty-state")).to_be_visible()
    if width == 390:
        page.get_by_role("button", name="Open sidebar", exact=True).click()
    primary = page.get_by_test_id("sidebar-primary-nav")
    more = primary.get_by_role("button", name="更多菜单")
    board = primary.get_by_test_id("usage-settings-nav")
    expect(more).to_have_attribute("aria-expanded", "false" if width == 390 else "true")
    if width != 390:
        more.click()
    # C3 default: the localized Usage board is the only Usage destination; the
    # session Usage row stays hidden until its opt-in is turned on.
    expect(primary.get_by_test_id("usage-nav")).to_have_count(0)
    expect(more).not_to_contain_text("Usage")
    expect(more).to_have_attribute("aria-expanded", "false")
    expect(more).to_contain_text("用量看板")
    expect(board).to_be_hidden()
    expect(primary.get_by_test_id("inbox-button")).to_be_visible()
    expect(primary.get_by_role("link", name="新建会话")).to_be_visible()
    shots = Path(request.config.getoption("output"))
    shots.mkdir(parents=True, exist_ok=True)
    drawer = page.locator("aside.conversations-sidebar").first
    sessions = drawer.locator("nav").first
    collapsed = sessions.evaluate("el => el.clientHeight")
    page.screenshot(path=shots / f"primary-collapsed-{width}.png", animations="disabled")
    more.click()
    expect(board).to_be_visible()
    expect(board).to_have_attribute("href", "/usage/board")
    expect(primary.get_by_role("link", name="用量看板", exact=True)).to_be_visible()
    expect(primary.get_by_test_id("usage-nav")).to_have_count(0)
    assert sessions.evaluate("el => el.clientHeight") < collapsed
    assert primary.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.screenshot(path=shots / f"primary-expanded-{width}.png", animations="disabled")
    primary.get_by_role("button", name="菜单设置").click()
    primary.get_by_role("checkbox", name="用量看板", exact=True).uncheck()
    page.screenshot(path=shots / f"primary-settings-{width}.png", animations="disabled")
    primary.get_by_role("button", name="完成").click()
    more.click()
    expect(more).to_have_attribute("aria-expanded", "false")
    expect(board).to_be_visible()
    expect(primary.get_by_test_id("system-status-nav")).to_be_hidden()
    expect(more).not_to_contain_text("用量看板")
    more.click()
    primary.get_by_test_id("system-status-nav").click()
    expect(page).to_have_url(f"{pages_url}/system")
    if width == 390:
        expect(drawer).to_have_attribute("aria-hidden", "true")


@pytest.mark.parametrize(
    ("route", "heading"),
    [
        ("/tasks", "Automations"),
        ("/inbox", "Inbox"),
        ("/system", "System status"),
        ("/settings/shortcuts", "Keyboard shortcuts"),
        ("/settings/general", "General"),
        ("/settings/appearance", "Appearance"),
        ("/settings/git", "Git"),
        ("/settings/harnesses", "Agents"),
        ("/settings/custom-agents", "Agents"),
        ("/settings/import", "Import sessions"),
        ("/settings/instructions", "Startup prompts"),
        ("/settings/policies", "Global Policies"),
        ("/settings/system-status", "System status"),
    ],
)
def test_sidebar_page_scroll_viewport_clears_mobile_navigation(
    page: Page,
    pages_url: str,
    route: str,
    heading: str,
    request: pytest.FixtureRequest,
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{pages_url}{route}")
    if route == "/tasks":
        page.get_by_role("button", name="Maybe later", exact=True).click()
    if route == "/settings/system-status":
        expect(page).to_have_url(f"{pages_url}/system?monitor=1")
        monitor = page.get_by_role("dialog", name="Monitor settings", exact=True)
        expect(monitor).to_be_visible()
        expect(monitor).to_be_in_viewport()
        monitor.get_by_role("button", name="Close", exact=True).click()
    title = page.get_by_role("heading", name=heading, level=1, exact=True)
    expect(title).to_be_visible()
    if page.locator(".app-shell").get_attribute("data-sidebar-open") == "true":
        page.get_by_role("button", name="Close sidebar", exact=True).click()
    menu = page.locator(".chat-header-sidebar-toggle")
    expect(menu).to_be_visible()
    geometry = page.locator("main[data-shell-header] > div").first.evaluate(
        """scroll => {
            const menu = document.querySelector('.chat-header-sidebar-toggle');
            return {scroll: scroll.getBoundingClientRect().toJSON(),
                    menu: menu.getBoundingClientRect().toJSON()};
        }"""
    )
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    stem = route.strip("/").replace("/", "-")
    (output / f"{stem}-geometry.json").write_text(json.dumps(geometry, indent=2))
    page.screenshot(path=str(output / f"{stem}-mobile.png"))
    assert geometry["scroll"]["top"] >= geometry["menu"]["bottom"], geometry


@pytest.fixture
def extension_url(
    pages_url: str,
    browser_contract: BrowserContract,
    kind: str,
) -> str:
    board_url = (
        "/v1/extensions/example.board/proxy/board/"
        if kind == "proxied"
        else "https://board.example.test/"
    )
    browser_contract.json(
        "/v1/extensions",
        {
            "object": "list",
            "data": [
                {
                    "object": "extension",
                    "id": "example.board",
                    "display_name": "Example board",
                    "distribution": "example-board",
                    "version": "1",
                    "extension_api": 1,
                    "status": "enabled",
                    "permissions": ["pages.external", "pages.proxy"],
                    "pages": [
                        {
                            "id": "board",
                            "title": "Usage board",
                            "route": "board",
                            "kind": kind,
                            "view": None,
                            "url": board_url,
                        }
                    ],
                    "primary_navigation": [
                        {
                            "id": "nav",
                            "label": "Usage board",
                            "page": "board",
                            "icon": None,
                            "order": 0,
                            "when": None,
                        }
                    ],
                    "browser": {
                        "declared": False,
                        "has_styles": False,
                        "digest": None,
                        "script_url": None,
                        "style_url": None,
                    },
                }
            ],
        },
    )
    browser_contract.route(
        f"{pages_url}{board_url}" if kind == "proxied" else board_url,
        lambda route: route.fulfill(content_type="text/html", body="<h1>Example usage data</h1>"),
    )
    return f"{pages_url}/extensions/example.board/board"


@pytest.mark.parametrize("kind", ["external", "proxied"])
@pytest.mark.parametrize("native", [False, True])
def test_extension_page_clears_mobile_navigation(
    page: Page,
    extension_url: str,
    kind: str,
    native: bool,
    request: pytest.FixtureRequest,
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(extension_url)
    title = page.get_by_role("heading", name="Usage board", exact=True)
    menu = page.get_by_role("button", name="Open sidebar", exact=True)
    expect(title).to_be_visible()
    expect(menu).to_be_visible()
    if native:
        page.locator(".app-shell").evaluate(
            """shell => {
                shell.dataset.iosNative = 'true';
                document.documentElement.style.setProperty('--omnigent-safe-top', '47px');
            }"""
        )
    title_box, menu_box = title.bounding_box(), menu.bounding_box()
    assert title_box is not None and menu_box is not None
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    geometry = {"title": title_box, "menu": menu_box}
    suffix = f"{kind}-{'native' if native else 'browser'}"
    (output / f"extension-geometry-{suffix}.json").write_text(json.dumps(geometry, indent=2))
    page.screenshot(path=str(output / f"extension-mobile-{suffix}.png"))
    assert title_box["y"] >= menu_box["y"] + menu_box["height"], geometry
    menu.click()
    expect(page.locator("main[data-shell-header]")).to_have_attribute(
        "data-shell-header", "hidden"
    )
    expect(page.locator('iframe[title="Usage board"]').locator("..")).to_have_css(
        "padding-top", "0px"
    )


def test_system_status_keeps_desktop_scroll_geometry(
    page: Page, pages_url: str, request: pytest.FixtureRequest
) -> None:
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{pages_url}/system")
    expect(page.get_by_text("No hosts connected.", exact=True)).to_be_visible()
    main = page.locator("main[data-shell-header]")
    scroll = main.locator(":scope > div").first
    main_box, scroll_box = main.bounding_box(), scroll.bounding_box()
    assert main_box is not None and scroll_box is not None
    geometry = {
        "main": main_box,
        "scroll": scroll_box,
        "padding_top": scroll.evaluate("element => getComputedStyle(element).paddingTop"),
    }
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    (output / "system-desktop-geometry.json").write_text(json.dumps(geometry, indent=2))
    page.screenshot(path=str(output / "system-desktop.png"))
    assert scroll_box["y"] == main_box["y"], geometry
    assert geometry["padding_top"] == "80px", geometry


@pytest.mark.parametrize("kind", ["external", "proxied"])
def test_extension_page_keeps_desktop_header_padding(
    page: Page, extension_url: str, kind: str, request: pytest.FixtureRequest
) -> None:
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(extension_url)
    title = page.get_by_role("heading", name="Usage board", exact=True)
    expect(title).to_be_visible()
    main = page.locator("main[data-shell-header]")
    expect(main).to_have_attribute("data-shell-header", "hidden")
    frame = page.locator('iframe[title="Usage board"]')
    host = frame.locator("..")
    geometry = {
        "title": title.bounding_box(),
        "frame": frame.bounding_box(),
        "padding_top": host.evaluate("element => getComputedStyle(element).paddingTop"),
    }
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{kind}-desktop-geometry.json").write_text(json.dumps(geometry, indent=2))
    page.screenshot(path=str(output / f"{kind}-desktop.png"))
    assert geometry["padding_top"] == "48px", geometry
    page.get_by_role("button", name="Close sidebar", exact=True).click()
    expect(main).to_have_attribute("data-shell-header", "visible")
    expect(host).to_have_css("padding-top", "48px")


def _settle_closed_sidebar(
    page: Page,
    width: int,
    height: int,
    *,
    menu_label: str = "Open sidebar",
) -> None:
    page.set_viewport_size({"width": width, "height": height})
    if page.locator(".app-shell").get_attribute("data-sidebar-open") == "true":
        page.get_by_role("button", name="Close sidebar", exact=True).click()
    expect(page.get_by_role("button", name=menu_label, exact=True)).to_be_visible()
    expect(page.locator("main[data-shell-header]")).to_have_css("width", f"{width}px")
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )


def _page_header_geometry(
    page: Page,
    heading: str,
    *,
    scroll: bool = False,
    menu_label: str = "Open sidebar",
) -> dict:
    title = page.get_by_role("heading", name=heading, level=1, exact=True)
    viewport = title.evaluate(
        """(title, shouldScroll) => {
            let viewport = title.parentElement;
            while (viewport && getComputedStyle(viewport).overflowY !== 'auto') {
                viewport = viewport.parentElement;
            }
            if (!viewport) throw new Error('Page scroll viewport not found');
            viewport.scrollTop = 0;
            if (shouldScroll) {
                viewport.scrollTop = title.getBoundingClientRect().top
                    - viewport.getBoundingClientRect().top;
            }
            return {rect: viewport.getBoundingClientRect().toJSON(),
                    scroll_top: viewport.scrollTop,
                    padding_top: getComputedStyle(viewport).paddingTop};
        }""",
        scroll,
    )
    menu = page.get_by_role("button", name=menu_label, exact=True)
    menu_box = menu.bounding_box() if menu.count() else None
    title_box = title.bounding_box()
    assert title_box is not None
    horizontal = (
        menu_box is not None
        and title_box["x"] < menu_box["x"] + menu_box["width"]
        and title_box["x"] + title_box["width"] > menu_box["x"]
    )
    overlap = (
        horizontal
        and menu_box is not None
        and (
            title_box["y"] < menu_box["y"] + menu_box["height"]
            and title_box["y"] + title_box["height"] > menu_box["y"]
        )
    )
    return {
        "title": title_box,
        "menu": menu_box,
        "viewport": viewport,
        "horizontal": horizontal,
        "overlap": overlap,
    }


@pytest.mark.parametrize(("width", "height"), [(768, 390), (844, 390), (1024, 768), (1440, 900)])
def test_scrolled_usage_clears_closed_navigation_at_landscape_widths(
    page: Page, pages_url: str, width: int, height: int, request: pytest.FixtureRequest
) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{pages_url}/usage")
    expect(page.get_by_text("Total cost", exact=True)).to_be_visible()
    _settle_closed_sidebar(page, width, height)
    geometry = _page_header_geometry(page, "Usage", scroll=True)
    assert geometry["viewport"]["scroll_top"] > 0, geometry
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"usage-closed-{width}x{height}.png"))
    (output / f"usage-closed-{width}x{height}.json").write_text(json.dumps(geometry, indent=2))
    assert not geometry["overlap"], geometry
    # Fork @custom-variant max-md is width < 1181px with --omnigent-header-height: 44px;
    # opening the side-by-side sidebar hides header clearance (--omnigent-header-height: 0px).
    expected_top, expected_padding = (44, "24px") if width < 1181 else (0, "80px")
    expected_open_top, expected_open_padding = (0, "24px") if width < 1181 else (0, "80px")
    violations = []
    if (
        geometry["viewport"]["rect"]["top"] != expected_top
        or geometry["viewport"]["padding_top"] != expected_padding
    ):
        violations.append(geometry["viewport"])
    page.get_by_role("button", name="Open sidebar", exact=True).click()
    viewport = page.locator("main[data-shell-header] > div").first
    geometry["sidebar_open"] = viewport.evaluate(
        """element => ({rect: element.getBoundingClientRect().toJSON(),
            padding_top: getComputedStyle(element).paddingTop,
            horizontal_overflow: element.scrollWidth > element.clientWidth})"""
    )
    if (
        geometry["sidebar_open"]["rect"]["top"] != expected_open_top
        or geometry["sidebar_open"]["padding_top"] != expected_open_padding
    ):
        violations.append(geometry["sidebar_open"])
    expect(page.get_by_role("heading", name="Usage", level=1, exact=True)).to_be_visible()
    assert not geometry["sidebar_open"]["horizontal_overflow"], geometry
    page.screenshot(path=str(output / f"usage-open-{width}x{height}.png"))
    _settle_closed_sidebar(page, width, height)
    geometry["after_sidebar_cycle"] = _page_header_geometry(page, "Usage", scroll=True)
    (output / f"usage-closed-{width}x{height}.json").write_text(json.dumps(geometry, indent=2))
    assert geometry["after_sidebar_cycle"]["viewport"]["scroll_top"] > 0, geometry
    assert not geometry["after_sidebar_cycle"]["overlap"], geometry
    assert not violations, violations
    assert not errors, errors


_PAGE_SCROLL_CALLERS = [
    ("/usage", "Usage", "UsagePage.tsx"),
    ("/task-board", "Task board is off", "TaskBoardRoute.tsx"),
    ("/tasks", "Automations", "TasksPage.tsx"),
    ("/tasks/layout-example", "Example automation", "TaskDetailPage.tsx"),
    ("/inbox", "Inbox", "InboxPage.tsx"),
    ("/system", "System status", "SystemStatusPage.tsx"),
    ("/settings/general", "General", "SettingsPage.tsx"),
    ("/settings/admin", "Admin settings", "AdminGeneralPage.tsx"),
    ("/settings/cold-archive", "Cold archive", "ColdArchivePage.tsx"),
    ("/settings/system-status", "System status", "SettingsPage.tsx"),
    ("/settings/instructions", "Startup prompts", "InstructionsPage.tsx"),
    ("/settings/policies", "Global Policies", "PoliciesPage.tsx"),
    ("/settings/members", "Members", "MembersPage.tsx"),
    ("/settings/sharing", "Session sharing", "SharingPage.tsx"),
    ("/workflows", "Workflows", "WorkflowsPage.tsx"),
    ("/workflows/layout-example", "Example workflow", "WorkflowDetailPage.tsx"),
    ("/space", "Spaces", "SpaceListPage.tsx"),
    ("/space/new", "New space", "SpaceStart.tsx"),
    ("/space/template/layout-example", "Example template", "SpaceTemplatePage.tsx"),
]


@pytest.mark.parametrize(("route", "heading", "caller"), _PAGE_SCROLL_CALLERS)
def test_page_clearance_uses_shared_threshold(
    page: Page,
    pages_url: str,
    browser_contract: BrowserContract,
    route: str,
    heading: str,
    caller: str,
    request: pytest.FixtureRequest,
) -> None:
    # Keep the browser sweep complete when a new routed caller is introduced.
    # ProjectHomePage renders a fixed overflow-hidden board container (no heading),
    # and SpaceOpenPage only uses PageScroll for its fallback error notice.
    source = Path(__file__).resolve().parents[2] / "web/src"
    callers = {
        path.name
        for path in source.rglob("*.tsx")
        if "<PageScroll" in path.read_text()
        and path.name not in {"PageScroll.tsx", "ProjectHomePage.tsx", "SpaceOpenPage.tsx"}
    }
    swept = {values[2] for values in _PAGE_SCROLL_CALLERS}
    assert callers == swept, "Add every new PageScroll caller to the layout sweep"
    if route == "/task-board":
        page.add_init_script(
            "localStorage.setItem('omnigent:session-navigation', "
            "JSON.stringify({showTaskBoard: false}))"
        )
    if route == "/settings/admin":
        browser_contract.json(
            "/v1/info",
            {
                "accounts_enabled": False,
                "single_user": True,
                "sibling_sessions": True,
                "features": {},
            },
        )
    elif route in ("/settings/members", "/settings/sharing"):
        browser_contract.json(
            "/v1/info",
            {"accounts_enabled": False, "single_user": False, "features": {}},
        )
        browser_contract.json("/auth/users", {"users": []})
    elif route == "/settings/cold-archive":
        browser_contract.json(
            "/v1/info",
            {
                "accounts_enabled": False,
                "single_user": True,
                "features": {},
                "session_archive_available": True,
            },
        )
        browser_contract.json(
            "/v1/session-archive",
            {
                "object": "session_archive",
                "archive_dir": None,
                "retention_days": 180,
                "retention_days_config_default": 180,
                "retention_days_override": None,
                "retention_days_max": 730,
                "dry_run": False,
                "state": "off",
                "folder_ready": False,
                "blocked_reason": None,
                "blocked_detail": None,
                "archive_id": None,
                "free_bytes": None,
                "can_initialize": False,
                "cutoff": None,
                "cutoff_iso": None,
                "last_run": None,
                "months": [],
            },
        )
    elif route == "/tasks/layout-example":
        browser_contract.json(
            "/v1/scheduled-tasks/layout-example",
            {
                "id": "layout-example",
                "name": "Example automation",
                "prompt": "Example task",
                "rrule": "FREQ=DAILY",
                "timezone": "UTC",
                "created_at": 1,
                "updated_at": 1,
                "agent_id": "example-agent",
                "execution_target": "connected_host",
                "state": "active",
                "host_id": None,
                "workspace": None,
                "owner_user_id": None,
                "model_override": None,
                "reasoning_effort": None,
                "permission_mode": None,
                "last_run_at": None,
                "last_run_status": None,
                "last_run_conversation_id": None,
                "next_run_at": None,
            },
        )
        browser_contract.json("/v1/scheduled-tasks/layout-example/runs", {"runs": []})
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 768, "height": 390})
    page.goto(f"{pages_url}{route}")
    if route == "/tasks":
        page.get_by_role("button", name="Maybe later", exact=True).click()
    if route == "/settings/system-status":
        expect(page).to_have_url(f"{pages_url}/system?monitor=1")
        monitor = page.get_by_role("dialog", name="Monitor settings", exact=True)
        expect(monitor).to_be_visible()
        expect(monitor).to_be_in_viewport()
        monitor.get_by_role("button", name="Close", exact=True).click()
    expect(page.get_by_role("heading", name=heading, level=1, exact=True)).to_be_visible()
    if route == "/usage":
        expect(page.get_by_text("Total cost", exact=True)).to_be_visible()
    elif route == "/system":
        expect(page.get_by_text("No hosts connected.", exact=True)).to_be_visible()
    elif route == "/settings/members":
        # Settle the member list fetch; a late refetch would fire after the mocks are gone.
        expect(page.get_by_text("No members yet.", exact=True)).to_be_visible()
    pinned_settings_sidebar = route.startswith("/settings/") and route != "/settings/system-status"
    menu_label = "Open settings menu" if pinned_settings_sidebar else "Open sidebar"
    first_disjoint = 768
    if not pinned_settings_sidebar:
        lower, upper = 768, 1440
        while lower < upper:
            width = (lower + upper) // 2
            _settle_closed_sidebar(page, width, 390, menu_label=menu_label)
            if _page_header_geometry(page, heading, menu_label=menu_label)["horizontal"]:
                lower = width + 1
            else:
                upper = width
        first_disjoint = lower
    measurements = []
    violations = []
    for width in sorted(
        {768, 844, 1024, 1180, 1181, 1440, max(768, first_disjoint - 1), first_disjoint}
    ):
        if pinned_settings_sidebar and width >= 1181:
            page.set_viewport_size({"width": width, "height": 390})
            expect(page.locator(".app-shell")).to_have_attribute("data-sidebar-open", "true")
        else:
            _settle_closed_sidebar(page, width, 390, menu_label=menu_label)
        geometry = _page_header_geometry(page, heading, menu_label=menu_label)
        geometry["width"] = width
        measurements.append(geometry)
        if width < 1181:
            if (
                geometry["viewport"]["rect"]["top"] != 44
                or geometry["viewport"]["padding_top"] != "24px"
            ):
                violations.append(geometry)
        elif (
            geometry["viewport"]["rect"]["top"] != 0
            or geometry["viewport"]["padding_top"] != "80px"
            or geometry["horizontal"]
        ):
            violations.append(geometry)
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{route.strip('/').replace('/', '-')}-horizontal-boundary.json").write_text(
        json.dumps(
            {
                "first_disjoint": None if pinned_settings_sidebar else first_disjoint,
                "sidebar_pinned_open": pinned_settings_sidebar,
                "caller": caller,
                "measurements": measurements,
            },
            indent=2,
        )
    )
    assert not violations, violations
    assert not errors, errors


@pytest.mark.parametrize("surface", ["chat", "canvas", "host-terminals", "archived"])
def test_sidebar_surfaces_with_their_own_headers(
    page: Page,
    chat_session_contract: ChatSessionContract,
    surface: str,
    request: pytest.FixtureRequest,
) -> None:
    chat = chat_session_contract
    contract = chat.contract
    page.set_viewport_size({"width": 390, "height": 844})
    if surface == "canvas":
        contract.json(
            "/v1/info",
            {"accounts_enabled": False, "single_user": True, "features": {"canvas": True}},
        )
        page.goto(f"{chat.contract.base_url}/canvas")
        first_row = page.get_by_role("tab", name="Main", exact=True)
    elif surface == "host-terminals":
        contract.json(
            "/v1/hosts",
            {
                "hosts": [
                    {
                        "host_id": chat.host_id,
                        "name": "Example host",
                        "owner": "local",
                        "status": "online",
                        "capabilities": ["host_terminals_v1"],
                    }
                ]
            },
        )
        contract.json(f"/v1/hosts/{chat.host_id}/terminals", {"terminals": []})
        page.goto(f"{chat.contract.base_url}/hosts/{chat.host_id}/terminals")
        first_row = page.get_by_role("heading", name="Example host · Terminals")
    elif surface == "archived":
        contract.json("/v1/sessions/archived-facets", {"hosts": [], "agents": [], "projects": []})
        page.goto(f"{chat.contract.base_url}/settings/archived")
        first_row = page.get_by_role("heading", name="Archived sessions", exact=True)
    else:
        page.goto(chat.url)
        first_row = page.get_by_test_id("mobile-header-controls-slot")
    expect(first_row).to_be_visible()
    menu = (
        page.get_by_role("button", name="Back", exact=True)
        if surface == "host-terminals"
        else page.get_by_role(
            "button",
            name="Open settings menu" if surface == "archived" else "Open sidebar",
            exact=True,
        )
    )
    expect(menu).to_be_visible()
    row_box, menu_box = first_row.bounding_box(), menu.bounding_box()
    assert row_box is not None and menu_box is not None
    assert (
        row_box["x"] >= menu_box["x"] + menu_box["width"]
        or row_box["y"] >= menu_box["y"] + menu_box["height"]
    ), (row_box, menu_box)
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"{surface}-mobile.png"))


@pytest.mark.parametrize(
    ("width", "height"),
    [
        pytest.param(
            768,
            390,
            marks=pytest.mark.browser_context_args(
                has_touch=True,
                is_mobile=True,
                viewport={"width": 768, "height": 390},
                screen={"width": 768, "height": 390},
            ),
        ),
        pytest.param(
            844,
            390,
            marks=pytest.mark.browser_context_args(
                has_touch=True,
                is_mobile=True,
                viewport={"width": 844, "height": 390},
                screen={"width": 844, "height": 390},
            ),
        ),
    ],
)
@pytest.mark.parametrize("surface", ["chat", "host-terminals"])
def test_touch_landscape_chat_and_host_terminals_clear_header_and_controls(
    page: Page,
    chat_session_contract: ChatSessionContract,
    width: int,
    height: int,
    surface: str,
    request: pytest.FixtureRequest,
) -> None:
    chat = chat_session_contract
    contract = chat.contract
    assert page.evaluate("window.matchMedia('(pointer: coarse)').matches") is True
    if surface == "host-terminals":
        contract.json(
            "/v1/hosts",
            {
                "hosts": [
                    {
                        "host_id": chat.host_id,
                        "name": "Example host",
                        "owner": "local",
                        "status": "online",
                        "capabilities": ["host_terminals_v1"],
                    }
                ]
            },
        )
        contract.json(
            f"/v1/hosts/{chat.host_id}/terminals",
            {"terminals": [{"terminal_id": "term_host_1", "elevated": False}]},
        )
        contract.websocket(
            f"**/v1/hosts/{chat.host_id}/terminals/term_host_1/attach*",
            lambda ws: None,
        )
        page.goto(f"{contract.base_url}/hosts/{chat.host_id}/terminals")
        first_row = page.get_by_role("heading", name="Example host · Terminals")
        menu = page.get_by_role("button", name="Back", exact=True)
        expect(first_row).to_be_visible()
        expect(menu).to_be_visible()
        key_row = page.get_by_test_id("terminal-key-row")
        expect(key_row).to_be_visible()
        expect(page.get_by_test_id("mobile-floating-assistant")).to_have_count(0)
        key_box = key_row.bounding_box()
        assert key_box is not None
        assert 63 <= key_box["height"] <= 76, key_box
    else:
        page.goto(chat.url)
        if page.locator(".app-shell").get_attribute("data-sidebar-open") == "true":
            page.get_by_role("button", name="Close sidebar", exact=True).click()
        # Mobile ChatHeader hides ConversationBreadcrumb; check title + controls slot.
        first_row = page.get_by_test_id("mobile-header-controls-slot")
        menu = page.get_by_role("button", name="Open sidebar", exact=True)
        expect(first_row).to_be_visible()
        expect(page.get_by_test_id("mobile-header-title")).to_be_visible()
        expect(menu).to_be_visible()
        expect(page.get_by_test_id("mobile-floating-assistant")).to_have_count(0)
    row_box, menu_box = first_row.bounding_box(), menu.bounding_box()
    assert row_box is not None and menu_box is not None
    assert (
        row_box["x"] >= menu_box["x"] + menu_box["width"]
        or row_box["y"] >= menu_box["y"] + menu_box["height"]
    ), (row_box, menu_box)
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"{surface}-touch-landscape-{width}x{height}.png"))
