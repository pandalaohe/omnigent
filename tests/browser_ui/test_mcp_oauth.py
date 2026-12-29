"""MCP renewal and explicit consent in a local static SPA with no external services."""

from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url


@pytest.mark.parametrize(
    "width",
    [pytest.param(390, marks=pytest.mark.browser_context_args(has_touch=True)), 1280],
)
def test_mcp_oauth_recovery_and_consent(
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
    oauth = {
        "authorize_url": "https://issuer.example.test/authorize",
        "token_url": "https://issuer.example.test/token",
        "client_id": "fixture",
        "scopes": ["read"],
    }
    service = {
        "id": "tracker",
        "title": "Example tracker",
        "description": "",
        "auth": "oauth",
        "tools": [],
        "default": False,
        "source": "settings",
    }
    registry = "/v1/mcp-registry"
    account = {
        **service,
        "connected": False,
        "oauth_status": "reconnect",
        "connect_provider": "mcp-tracker",
    }
    mock(registry + "/services", {"data": [account], "next_cursor": None})
    mock(
        registry + "/admin/services",
        {
            "services": [
                {
                    **service,
                    "oauth": oauth,
                    "status": "available",
                    "editable": True,
                    "url": "https://api.example.test/mcp",
                    "timeout": 60,
                }
            ],
            "capabilities": {
                "cipher_configured": True,
                "cipher_backend": "local",
                "oauth_state_secret_configured": True,
                "public_url_configured": True,
                "max_services": 40,
            },
        },
    )
    mock(
        registry + "/admin/oauth/discover",
        {
            **oauth,
            "supports_dynamic_registration": False,
            "scopes_supported": ["read", "offline_access"],
        },
        method="POST",
    )
    page.set_viewport_size({"width": width, "height": 830})
    mobile = width == 390
    if mobile:
        page.add_init_script("localStorage.setItem('omnigent:ui-language', 'zh-CN')")
    page.goto(appearance_url + "/settings/mcp")
    configured = "服务已配置" if mobile else "Service configured"
    active = "已连接 · 支持自动续期" if mobile else "Connected · Automatic renewal supported"
    expect(page.get_by_text(configured, exact=True)).to_be_visible()
    recovery = "你的账户需要重新连接。" if mobile else "Your account needs to reconnect."
    expect(page.get_by_text(recovery, exact=True)).to_be_visible()
    no_tools = "尚未选择工具。" if mobile else "No tools selected yet."
    expect(page.get_by_text(no_tools, exact=True)).to_be_visible()
    reconnect = page.get_by_role("link", name="重新连接" if mobile else "Reconnect", exact=True)
    expect(reconnect).to_be_visible()
    account.update(connected=True, oauth_status="active", expires_at=1800000000)
    page.reload()
    expect(page.get_by_text(active, exact=True)).to_be_visible()
    expect(reconnect).to_be_visible()
    details = page.get_by_text("令牌详情" if mobile else "Token details", exact=True)
    timing = page.get_by_text("当前访问令牌到期时间" if mobile else "Current access token expires")
    expect(timing).to_be_hidden()
    if mobile:
        details.tap()
    else:
        details.press("Enter")
    expect(timing).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(Path(output_path) / f"mcp-status-{width}.png"))
    page.locator('[data-settings-row-action="edit"]').click()
    dialog = page.get_by_role("dialog")
    discover = dialog.get_by_role("button", name="自动发现 OAuth" if mobile else "Discover OAuth")
    discover.click()
    offline = dialog.get_by_role("checkbox", name="offline_access", exact=True)
    scopes = dialog.get_by_label("权限范围" if mobile else "Scopes", exact=True)
    expect(offline).not_to_be_checked()
    expect(scopes).to_have_value("read")
    recommendation = "推荐用于自动续期。" if mobile else "Recommended for automatic renewal."
    expect(dialog.get_by_text(recommendation)).to_be_visible()
    if mobile:
        offline.tap()
    else:
        offline.press("Space")
    discover.click()
    expect(offline).to_be_checked()
    expect(scopes).to_have_value("read offline_access")
    warning = dialog.get_by_text("保存权限变更后" if mobile else "Saving these scope changes")
    expect(warning).to_be_in_viewport()
    offline.scroll_into_view_if_needed()
    assert dialog.evaluate("(el) => el.scrollWidth <= el.clientWidth")
    page.screenshot(path=str(Path(output_path) / f"mcp-scopes-{width}.png"))
    dialog.get_by_role("button", name="恢复原权限" if mobile else "Restore scopes").click()
    expect(scopes).to_have_value("read")
    expect(offline).not_to_be_checked()
    expect(warning).to_be_hidden()
    assert len(page.context.pages) == 1
