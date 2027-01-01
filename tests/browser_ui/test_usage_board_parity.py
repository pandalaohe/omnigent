"""Usage composition and navigation through the built SPA boundary."""

import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Route, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url
from tests.browser_ui.test_usage_analysis_selection import analysis_payload
from tests.browser_ui.usage_geometry import assert_usage_geometry


@pytest.fixture
def browser_context_args(browser_context_args):
    return {**browser_context_args, "has_touch": True, "timezone_id": "UTC"}


@pytest.mark.parametrize("width", [1280, 390])
def test_usage_overview_geometry_and_navigation(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    width: int,
    request: pytest.FixtureRequest,
):
    now = time.time()
    window = {
        "id": "week",
        "label": "7d",
        "group": "Pool A",
        "kind": "weekly",
        "percent_used": 90.61,
        "remaining_pct": 9.39,
        "window_minutes": 10080,
        "time_left_s": 86400,
        "resets_at": now + 86400,
        "state": "low",
        "pace_pct": 18.78,
        "ahead_pts": 10,
        "used_value": None,
        "limit_value": None,
        "unit": None,
        "past_reset": False,
    }
    account = {
        "id": "plan",
        "kind": "account",
        "display_name": "Example plan",
        "plan": "Monthly",
        "band": None,
        "product": None,
        "details_url": None,
        "renews_at": now + 86400,
        "state": "low",
        "reason": None,
        "deciding_window": "week",
        "pace_pct": 18.78,
        "read_at": now,
        "age_s": 0,
        "freshness": "fresh",
        "mark": None,
        "period": {"start": now - 86400 * 30, "days": 30, "moved_from": None},
        "windows": [window, {**window, "id": "other", "group": "Pool B", "percent_used": 22.25}],
        "hosts": [],
    }
    # Enough accounts to exercise the one-line account chooser at every width.
    accounts = [
        {
            **account,
            "id": f"plan-{i}",
            "display_name": f"Example plan {i}",
            "windows": [
                window,
                {**window, "id": "day", "label": "1d"},
                {**window, "id": "other", "group": "Pool B", "percent_used": 22.25},
                {**window, "id": "short", "group": "Pool B", "label": "5h"},
            ],
        }
        for i in range(50)
    ]
    accounts[0]["compact_label"] = "EX·A"
    accounts[1]["windows"] = [
        {**window, "id": "short", "group": None, "state": "low", "percent_used": 96},
        {**window, "id": "month", "group": None, "state": "ok", "percent_used": 1.09},
        {**window, "id": "card", "label": None, "group": None, "percent_used": 5},
        {**window, "id": "whole-card", "label": None, "group": None, "percent_used": 3},
    ]
    browser_contract.json(
        "/v1/info",
        {
            "usage_board_enabled": True,
            "single_user": True,
            "push_credentials_required": False,
            "features": {},
        },
    )
    browser_contract.json("/v1/model-connections", [])
    quiet_account = {
        **account,
        "id": "unused-source",
        "display_name": "Unused source",
        "windows": [],
        "read_at": None,
        "state": "unknown",
        "freshness": "none",
    }
    browser_contract.json(
        "/v1/me/usage",
        {
            "generated_at": now,
            "accounts": [
                *accounts,
                quiet_account,
                {**quiet_account, "id": "another-source", "display_name": "Another source"},
            ],
            "attention": [
                {"account_id": "unused-source", "severity": "critical", "reasons": ["rejected"]}
            ],
        },
    )
    browser_contract.json(
        "/v1/me/usage/projects",
        {
            "days": [
                {
                    "day": "2026-12-16",
                    "project_id": "sample-project",
                    "total_tokens": 2400,
                    "sessions": 2,
                    "cost_usd": 0.12,
                }
            ],
            "truncated": False,
        },
    )
    browser_contract.json(
        "/v1/sessions/projects", [{"id": "sample-project", "name": "Sample project"}]
    )
    ranges = []
    totals = {
        "cost_usd": 12.34,
        "counted_cost_usd": 12.34,
        "tokens": 1000000,
        "unpriced": 0,
        "per_million": 12.34,
        "covered_cost_usd": 12.34,
        "covered_tokens": 1000000,
        "cost_coverage_pct": 100,
        "tokens_complete": True,
        "requests": 10,
        "failed": 0,
        "failure_pct": 0,
        "reasons": {},
    }

    def activity(request):
        params = parse_qs(urlparse(request.url).query)
        range_key = params["range"][0]
        ranges.append(range_key)
        account_id = params.get("account", [None])[0]
        bucket = 3600 if range_key == "today" else 86400
        return {
            "range": range_key,
            "generated_at": now,
            "tz": "UTC",
            "accounts": [
                {
                    "account": item["id"],
                    "span": {
                        "requested_from": now - 4 * bucket,
                        "counted_from": now - 4 * bucket,
                        "until": now,
                        "approx": False,
                    },
                    "mark": "~",
                    "totals": totals,
                    **(
                        {
                            "chart": {
                                "bucket_unit": "hour" if params["range"][0] == "today" else "day",
                                "tz": "UTC",
                                "mark": "~",
                                "previous_mark": None,
                                "money": [
                                    {
                                        "at": now - 3600,
                                        "now": 12.34,
                                        "previous": None,
                                        "bucket": 12.34,
                                    }
                                ],
                                "tokens": [
                                    {
                                        "at": now - 3600,
                                        "now": 1_000_000,
                                        "previous": None,
                                        "bucket": 1_000_000,
                                    }
                                ],
                            }
                        }
                        if params.get("chart") == ["true"]
                        else {}
                    ),
                    "previous": None,
                    "series": [{"at": now - bucket, **totals}],
                    "models": [{"model": "Example model", **totals}],
                    "hosts": [{"host_id": "example-host", **totals}],
                }
                for item in accounts
                if account_id is None or item["id"] == account_id
            ],
        }

    browser_contract.json("/v1/me/usage/activity", activity)
    browser_contract.json(
        "/v1/me/usage/activity/spend",
        {
            period: {"state": "exact", "currency": "USD", "formatted": {"low": "0", "high": "0"}}
            for period in ("today", "h24", "d7", "d30")
        },
    )

    hour_start = int(now // 3600) * 3600
    day = datetime.fromtimestamp(hour_start, UTC).date().isoformat()

    def analysis_response(request):
        params = parse_qs(urlparse(request.url).query, keep_blank_values=True)
        is_hours = urlparse(request.url).path.endswith("/hours")
        if "group" in params:
            data = analysis_payload(params, int(now))
            sample_hour = {
                **data["totals"],
                "start": hour_start,
                "label": "14:00",
                "totals": data["totals"],
                "top_host": "example-host",
                "top_agent": "codex",
                "top_model": "Example model",
            }
            if is_hours:
                return {**data, "hours": [sample_hour], "requests_configured": True}
            return {
                **data,
                "days": [
                    {
                        **data["totals"],
                        "day": day,
                        "hours": [sample_hour],
                        "classes": data["classes"],
                    }
                ],
                "requests_configured": True,
            }
        return {
            "generated_at": now,
            "complete": True,
            "classes": {
                "basis": "price_table_estimate",
                "items": [],
                "unpriced_tokens": {"input": 500},
                "unsplit_tokens": 1000,
                "unsplit_cost": {"low": "0.00", "high": None},
            },
            "rows": [],
            "pool_catalog": [],
            "pools": [],
            "span": {"requested_from": now - 86400, "counted_from": now - 86400, "until": now},
        }

    browser_contract.json("/v1/me/usage/analysis", analysis_response)
    browser_contract.json("/v1/me/usage/analysis/hours", analysis_response)
    browser_contract.json(
        "/v1/me/usage/requests",
        {
            "hour": hour_start,
            "tz": "UTC",
            "state": "ok",
            "next_cursor": None,
            "sections": None,
            "retained_from": None,
            "rows": [
                {
                    "id": "sample-request",
                    "source": "example",
                    "at": datetime.fromtimestamp(now, UTC).isoformat(),
                    "host": "example-host",
                    "agent": "codex",
                    "model": "Example model",
                    "tokens": {"input": 120, "output": 80},
                    "total_tokens": 200,
                    "status": "ok",
                    "duration_ms": 480,
                    "ttft_ms": 90,
                }
            ],
        },
    )
    browser_contract.json(
        "/v1/me/usage/pricing-baseline",
        {
            "revision": 0,
            "defaults": {
                "default_discount": "1",
                "display_currency": "USD",
                "fx_to_display": {"USD": "1"},
            },
            "cards": [],
        },
    )
    browser_contract.json("/v1/me/usage/events", {"events": [], "next_before": None})
    browser_contract.json("/v1/me/usage/sources", {"sources": []})
    browser_contract.json(
        "/v1/me/usage/issues", {"failures": [], "unpriced_models": [], "source_reports": []}
    )
    browser_contract.json(
        "/v1/me/usage/price-source",
        {
            "source": "builtin",
            "can_edit": True,
            "model_count": 0,
            "fetched_at": None,
            "version": None,
            "state": "unavailable",
            "error": None,
        },
    )
    preferences = {"version": 1, "settings": {"usage_context": {"version": 6, "board": {}}}}
    saved_bands = [{"id": "existing", "name": "Saved group", "open": False, "accounts": []}]
    band_writes = []

    def save_bands(route: Route) -> None:
        change = route.request.post_data_json["usage_board_bands"]
        band_writes.append(change)
        if len(band_writes) == 1:
            route.fulfill(status=409, json={"detail": {"bands": saved_bands}})
            return
        preferences["settings"]["usage_context"]["board"]["bands"] = change["next"]
        route.fulfill(json=preferences)

    browser_contract.route(f"{appearance_url}/v1/me/preferences/usage_context", save_bands)
    browser_contract.json(
        "/v1/me",
        lambda _: {
            "user_id": "local",
            "is_admin": True,
            "preferences": preferences,
        },
    )
    browser_contract.json("/v1/me/preferences", lambda _: {"preferences": preferences})
    browser_contract.json("/v1/agents", {"data": [], "has_more": False})
    browser_contract.json(
        "/v1/agents/with-sessions", {"agent_ids": [], "template_by_agent_id": {}}
    )
    browser_contract.json("/v1/harnesses", {"data": [], "capabilities_by_harness": {}})
    browser_contract.json("/v1/hosts", {"hosts": []})
    browser_contract.json("/v1/calling-defaults/catalogs", {"rows": []})
    page.set_viewport_size({"width": width, "height": 900})
    overview_url = appearance_url + "/usage/board"
    page.goto(overview_url)
    overview = page.get_by_test_id("usage-overview")
    expect(overview.get_by_test_id("usage-tile")).to_have_count(50)
    expect(overview.get_by_text("$12.34", exact=True).first).to_be_visible()
    assert ranges == ["period"]
    assert_usage_geometry(
        page,
        {".usage-tiles": 1, '[data-testid="usage-tile"]': 50},
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    quiet_sources = page.get_by_text("Other sources · 2", exact=True)
    expect(quiet_sources).to_be_visible()
    source_details = page.get_by_role("button", name="Unused source", exact=True)
    expect(source_details).to_be_hidden()
    quiet_sources.click()
    expect(source_details).to_be_visible()
    quiet_sources.click()
    source_attention = page.get_by_text("Needs attention · 1", exact=True)
    source_attention.click()
    page.get_by_role("button", name=re.compile("Unused source.*Report or quota rejected")).click()
    source_drawer = page.get_by_role("dialog", name="Unused source")
    expect(source_drawer).to_be_visible()
    source_drawer.get_by_role("button", name="Close pool details").click()
    overview.get_by_role("button", name="Arrange pools").click()
    expect(quiet_sources).to_be_visible()
    expect(overview.get_by_role("button", name="Move Example plan 49 forward")).to_be_disabled()
    overview.get_by_role("button", name="Done arranging").click()
    expect(quiet_sources).to_be_visible()

    codex = overview.get_by_role("button", name="Example plan 0", exact=True)
    codex.press("Enter")
    expect(page).to_have_url(overview_url + "?pool=plan-0")
    drawer = page.get_by_role("dialog", name="Example plan 0")
    expect(drawer).to_be_visible()
    expect(drawer.get_by_role("group", name="Cost time range")).to_be_visible()
    expect(drawer.get_by_test_id("usage-chart-now").locator("b")).to_have_text("~$12.34")
    drawer.get_by_role("button", name="Close pool details").click()
    expect(drawer).to_have_count(0)
    expect(page).to_have_url(overview_url)
    expect(codex).to_be_focused()
    page.get_by_role("link", name="Analysis", exact=True).click()
    expect(page).to_have_url(overview_url + "/analysis")
    expect(page.get_by_role("link", name="Analysis", exact=True)).to_have_attribute(
        "aria-current", "page"
    )

    page.goto(overview_url + "/cost?range=d7&extra=keep#summary")
    expect(page).to_have_url(overview_url + "/analysis?range=d7&extra=keep#summary")
    page.goto(overview_url + "?theme=invalid")
    surface = page.locator(".usage-surface")
    expect(surface).to_be_visible()
    expect(page.locator("[data-usage-theme]")).to_have_count(0)
    rendered_themes = {}
    for theme, preference in [("light", "dark"), ("dark", "light")]:
        page.evaluate("theme => localStorage.setItem('web-theme', theme)", preference)
        page.goto(overview_url + f"?theme={theme}")
        scroll_el = page.locator(".usage-scroll")
        expect(scroll_el).to_have_class(re.compile(rf"\b{theme}\b"))
        bg = scroll_el.evaluate("el => getComputedStyle(el).backgroundColor")
        ink = surface.evaluate("el => getComputedStyle(el).color")
        assert bg not in ("", "transparent", "rgba(0, 0, 0, 0)"), bg
        assert ink not in ("", "transparent", "rgba(0, 0, 0, 0)"), ink
        rendered_themes[theme] = (bg, ink)
    assert rendered_themes["light"] != rendered_themes["dark"]

    scroll = page.locator(".usage-scroll")
    clearance = scroll.evaluate(
        """element => element.getBoundingClientRect().top -
            document.querySelector('header.chat-header').getBoundingClientRect().bottom"""
    )
    assert clearance >= 0
    page.get_by_role("link", name="Analysis", exact=True).click()
    page.get_by_text("Analysis tools", exact=True).click()
    page.get_by_role("link", name="Issues", exact=True).click()
    expect(page).to_have_url(overview_url + "/issues?theme=dark")
    expect(page.get_by_role("heading", name="Issues", exact=True)).to_be_visible()
    expect(surface).to_have_css("color", rendered_themes["dark"][1])
    page.get_by_role("link", name="Back to Analysis", exact=True).click()
    expect(page).to_have_url(overview_url + "/analysis?theme=dark")

    # S1a chrome: no Model pools link/pricing top link, gear opens Settings drawer (?settings=1).
    expect(page.get_by_role("link", name=re.compile(r"^Model pools"))).to_have_count(0)
    expect(
        page.locator(".usage-top").get_by_role("link", name="Pricing", exact=True)
    ).to_have_count(0)
    page.get_by_test_id("usage-settings-trigger").click()
    expect(page).to_have_url(overview_url + "/analysis?theme=dark&settings=1")
    drawer = page.get_by_role("dialog", name="Usage settings")
    expect(drawer).to_be_visible()
    expect(drawer.get_by_role("heading", name="Connect", exact=True)).to_be_visible()
    expect(drawer.get_by_text("Server deployment only", exact=True)).to_be_visible()
    expect(drawer.get_by_role("heading", name="Pricing", exact=True)).to_be_visible()
    expect(drawer.get_by_role("heading", name="Display", exact=True)).to_be_visible()
    expect(drawer.get_by_text(re.compile(r"^Last push\b")).first).to_be_visible()
    expect(drawer.get_by_role("heading", name="Quota rules", exact=True)).to_be_visible()
    output = Path(request.config.getoption("--output"))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"s1a-drawer-analysis-{width}.png"), full_page=False)
    drawer.get_by_role("button", name="Close settings").click()
    expect(drawer).to_have_count(0)
    expect(page).to_have_url(overview_url + "/analysis?theme=dark")
    page.goto(overview_url + "?theme=light")
    expect(page.get_by_test_id("usage-overview")).to_be_visible()
    page.screenshot(path=str(output / f"s1a-overview-light-{width}.png"), full_page=False)
    page.goto(overview_url + "?pool=plan-1&poolView=settings&theme=light")
    window_help = page.get_by_role("button", name="About the window", exact=True)
    expect(window_help).to_be_visible()
    window_help.click()
    expect(page.get_by_text("Allowance over the card's full term.", exact=False)).to_be_visible()
    page.keyboard.press("Escape")
    page.goto(overview_url + "/analysis?range=d7&group=model&theme=light")
    page.get_by_role("link", name="Projects", exact=True).click()
    expect(page.get_by_role("row", name=re.compile("Sample project"))).to_contain_text("2,400")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(output / f"usage-projects-{width}.png"), full_page=False)
    with page.expect_request(
        lambda req: urlparse(req.url).path == "/v1/me/usage/analysis"
    ) as request_read:
        page.get_by_role("link", name="Requests", exact=True).click()
    assert "include" not in parse_qs(urlparse(request_read.value.url).query)
    expect(page.get_by_role("link", name="Requests", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    assert parse_qs(urlparse(page.url).query).get("group") == ["model"]
    assert parse_qs(urlparse(page.url).query).get("range") == ["d7"]
    expect(page.get_by_role("region", name="Usage records")).to_be_visible()
    page.get_by_role("button", name=f"Expand {day}").click()
    page.get_by_role("button", name="Per request", exact=True).click()
    request_row = page.locator('[data-request-id="sample-request"]')
    expect(request_row).to_contain_text("Example model")
    request_row.scroll_into_view_if_needed()
    page.screenshot(path=str(output / f"usage-requests-{width}.png"), full_page=False)
    page.goto(overview_url)
    quiet_sources.click()
    page.get_by_role("button", name="Add Unused source to the board").press("Enter")
    selected_source = overview.locator('[data-account="unused-source"]')
    expect(selected_source).to_be_visible()
    assert len(band_writes) == 2
    assert band_writes[1]["expected"] == saved_bands
    assert band_writes[1]["next"] == [
        {**saved_bands[0], "open": True, "accounts": ["unused-source"]}
    ]
    page.reload()
    expect(selected_source).to_be_visible()
    expect(page.get_by_text("Other sources · 1", exact=True)).to_be_visible()
    expect(overview.locator('[data-account="another-source"]')).to_have_count(0)

    preferences["settings"]["usage_context"]["board"]["density"] = "mini"
    page.goto(overview_url + "?pool=plan-0&poolView=settings")
    preview = page.get_by_role("dialog", name="Example plan 0").get_by_test_id("usage-tile")
    title = preview.locator(".usage-mini-name")
    expect(title).to_have_text("EX·A")
    expect(preview).to_have_accessible_name(re.compile(r"^EX·A\. Example plan 0"))
    preview.scroll_into_view_if_needed()
    assert title.evaluate("el => el.clientWidth >= el.scrollWidth")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(output / f"usage-mini-{width}.png"), full_page=False)


@pytest.mark.parametrize("width", [1440, 390])
def test_usage_empty_state_and_drawer_open(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    width: int,
    request: pytest.FixtureRequest,
):
    now = time.time()
    browser_contract.json(
        "/v1/info",
        {
            "usage_board_enabled": True,
            "single_user": True,
            "push_credentials_required": False,
            "features": {},
        },
    )
    browser_contract.json("/v1/me/usage", {"generated_at": now, "accounts": []})
    browser_contract.json(
        "/v1/me/usage/pricing-baseline",
        {
            "revision": 0,
            "defaults": {
                "default_discount": "1",
                "display_currency": "USD",
                "fx_to_display": {"USD": "1"},
            },
            "cards": [],
        },
    )
    browser_contract.json(
        "/v1/me/usage/price-source",
        {
            "source": "builtin",
            "can_edit": True,
            "model_count": 0,
            "fetched_at": None,
            "version": None,
            "state": "unavailable",
            "error": None,
        },
    )
    browser_contract.json(
        "/v1/me/usage/analysis", {"generated_at": now, "pool_catalog": [], "pools": [], "rows": []}
    )
    browser_contract.json(
        "/v1/me",
        {
            "user_id": "local",
            "is_admin": True,
            "preferences": {
                "version": 1,
                "settings": {"usage_context": {"version": 6, "board": {}}},
            },
        },
    )
    browser_contract.json(
        "/v1/me/preferences",
        {
            "preferences": {
                "version": 1,
                "settings": {"usage_context": {"version": 6, "board": {}}},
            }
        },
    )
    browser_contract.json("/v1/agents", {"data": [], "has_more": False})
    browser_contract.json(
        "/v1/agents/with-sessions", {"agent_ids": [], "template_by_agent_id": {}}
    )
    browser_contract.json("/v1/harnesses", {"data": [], "capabilities_by_harness": {}})
    browser_contract.json("/v1/hosts", {"hosts": []})
    browser_contract.json("/v1/calling-defaults/catalogs", {"rows": []})
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{appearance_url}/usage/board")
    empty = page.get_by_test_id("usage-empty-state")
    expect(empty).to_be_visible()
    expect(empty.get_by_text("No usage source connected yet")).to_be_visible()
    output = Path(request.config.getoption("--output"))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / f"s1a-empty-{width}.png"), full_page=False)
    empty.get_by_role("button", name="Connect a source", exact=True).click()
    expect(page).to_have_url(f"{appearance_url}/usage/board?settings=1")
    drawer = page.get_by_role("dialog", name="Usage settings")
    expect(drawer).to_be_visible()
    expect(drawer.get_by_text("Server deployment only", exact=True)).to_be_visible()
    expect(drawer.get_by_text(re.compile(r"No key needed on this machine"))).to_be_visible()
    expect(drawer.get_by_role("link", name="Manage API keys in Settings")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(output / f"s1a-drawer-{width}.png"), full_page=False)
