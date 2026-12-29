"""Real settings UI against the synthetic, account-scoped registry contract."""

from pathlib import Path

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url


@pytest.mark.parametrize(
    "width", [pytest.param(390, marks=pytest.mark.browser_context_args(has_touch=True)), 1280]
)
def test_manage_discovered_tools(
    page: Page,
    appearance_url: str,
    browser_contract: BrowserContract,
    width: int,
    output_path: str,
) -> None:
    mock = browser_contract.json
    mock("/v1/info", {"single_user": True, "enabled_connections": ["mcp"], "features": {}})
    mock("/v1/me/blind-secret-sources", {"sources": []})
    mock("/v1/model-connections", {"connections": [], "can_manage": True})
    mock("/v1/connections/github/status", {"enabled": False, "connected": False})
    service = {
        "id": "docs",
        "title": "Team docs",
        "url": "https://docs.example.test/mcp",
        "description": "",
        "auth": "none",
        "timeout": 60,
        "status": "available",
        "editable": True,
        "source": "settings",
        "tools": [],
        "revision": "first",
        "tool_mode": "automatic",
    }
    root = "/v1/mcp-registry"
    mock(root + "/services", {"data": [{**service, "connected": True}], "next_cursor": None})
    mock(
        root + "/admin/services",
        {
            "services": [service],
            "capabilities": {
                "cipher_configured": True,
                "max_services": 40,
            },
        },
    )
    names = ["write_page", "write_comment", "search"] + [f"read_{i}" for i in range(62)]
    mock(
        root + "/admin/services/test",
        {"tools": names, "catalog_revision": "catalog"},
        method="POST",
    )
    saves = []

    def save(request: Request):
        saves.append(request.post_data_json)
        return {"service": service}

    mock(root + "/admin/services/docs", save, method="PUT")
    mobile = width == 390
    page.set_viewport_size({"width": width, "height": 830})
    if mobile:
        page.add_init_script("localStorage.setItem('omnigent:ui-language', 'zh-CN')")
    page.goto(appearance_url + "/settings/mcp")
    page.locator('[data-settings-row-action="edit"]').click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("button", name="测试连接" if mobile else "Test connection").click()
    search = dialog.get_by_role("searchbox")
    search.fill("write")
    clear = dialog.get_by_role("button", name="取消匹配项" if mobile else "Clear matches")
    if mobile:
        clear.tap()
    else:
        clear.press("Enter")
    expect(dialog.get_by_role("checkbox", name="write_page")).not_to_be_checked()
    search.fill("")
    expect(dialog.get_by_role("checkbox", name="read_61")).to_be_checked()
    dialog.get_by_role("checkbox", name="write_comment").press("Space")
    expect(dialog.get_by_role("checkbox", name="write_comment")).to_be_checked()
    search.evaluate("(el) => el.scrollIntoView({block:'center'})")
    assert dialog.evaluate("(el) => el.scrollWidth <= el.clientWidth")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(Path(output_path) / f"discovery-{width}.png"))
    dialog.locator('[data-settings-dialog-action="Save changes"]').click()
    expect(dialog).to_be_hidden()
    assert len(saves) == 1
    assert saves[0]["exclude_tools"] == ["write_page"]
    assert saves[0]["tool_mode"] == "automatic"
    assert saves[0]["tools"] == []
