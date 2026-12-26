"""MCP renewal and explicit consent in a local static SPA with no external services."""

from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import appearance_features as appearance_features
from tests.browser_ui.test_sessions_appearance import appearance_url as appearance_url


@pytest.mark.parametrize("width", [390, 1280])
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
    mock(
        registry + "/services",
        {
            "data": [
                {
                    **service,
                    "connected": False,
                    "oauth_status": "reconnect",
                    "connect_provider": "mcp-tracker",
                }
            ],
            "next_cursor": None,
        },
    )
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
    page.goto(appearance_url + "/settings/mcp")
    expect(page.get_by_text("Service configured", exact=True)).to_be_visible()
    expect(page.get_by_text("Your account needs to reconnect.", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="Reconnect", exact=True)).to_be_visible()
    expect(page.get_by_text("No tools selected yet.", exact=True)).to_be_visible()
    page.screenshot(path=str(Path(output_path) / f"mcp-status-{width}.png"))
    page.locator('[data-settings-row-action="edit"]').click()
    dialog = page.get_by_role("dialog")
    discover = dialog.get_by_role("button", name="Discover OAuth")
    discover.click()
    offline = dialog.get_by_role("checkbox", name="offline_access", exact=True)
    expect(offline).not_to_be_checked()
    expect(dialog.get_by_label("Scopes", exact=True)).to_have_value("read")
    offline.check()
    discover.click()
    expect(offline).to_be_checked()
    expect(dialog.get_by_label("Scopes", exact=True)).to_have_value("read offline_access")
    offline.scroll_into_view_if_needed()
    assert dialog.evaluate("(el) => el.scrollWidth <= el.clientWidth")
    page.screenshot(path=str(Path(output_path) / f"mcp-scopes-{width}.png"))
    assert len(page.context.pages) == 1
