"""Browser-only 390 px tests for auto-advancing after send and its General setting."""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Route, expect

from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    list_payload,
    message_item,
)
from tests.browser_ui.conftest import BrowserContract
from tests.browser_ui.test_sessions_appearance import (
    appearance_features as appearance_features,
)
from tests.browser_ui.test_sessions_appearance import (
    appearance_url as appearance_url,
)


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {
        **browser_context_args,
        "viewport": {"width": 390, "height": 844},
        "has_touch": True,
        "is_mobile": True,
    }


def _add_sidebar_session(
    handle: ChatSessionContract,
    *,
    session_id: str,
    title: str,
    updated_at: int,
    pending_elicitations_count: int = 0,
    items: list[dict] | None = None,
) -> dict:
    row = handle._session()
    row.update(
        id=session_id,
        title=title,
        created_at=updated_at,
        updated_at=updated_at,
        pending_elicitations_count=pending_elicitations_count,
    )
    handle.sidebar_sessions.append(row)
    session_api = f"/v1/sessions/{session_id}"
    contract = handle.contract
    empty = list_payload([])
    contract.json(session_api, row)
    contract.json(f"{session_api}/items", list_payload(items or []))
    contract.json(f"{session_api}/agent", lambda _request: handle._agent())
    contract.json(f"{session_api}/child_sessions", empty)
    contract.json(f"{session_api}/side_chats", empty)
    contract.json(f"{session_api}/resources/terminals", empty)
    contract.response(f"{session_api}/read-state", method="PUT")
    contract.json(f"{session_api}/model-options", lambda _request: {"models": handle.models})
    contract.sse(f"{session_api}/stream")
    for resource in ("environments/default", "github"):
        contract.json(
            f"{session_api}/resources/{resource}",
            {"error": {"message": "No browser-contract environment"}},
            status=404,
        )
    contract.json(
        f"{session_api}/resources/environments/default/filesystem/etc/metric_proxy/labels/default?base=host",
        {"detail": "File not found"},
        status=404,
    )
    return row


def _allow_all_session_skills(handle: ChatSessionContract) -> None:
    def skills(route: Route) -> None:
        request = route.request
        query = parse_qs(urlparse(request.url).query)
        if query.get("host_id") == [handle.host_id] and query.get("path") == ["~"]:
            route.fulfill(json={"skills": []})
            return
        if request.method != "GET":
            route.fallback()
            return
        if query.get("session_id") == [handle.session_id]:
            handle._fulfill_skills(route)
            return
        route.fulfill(json={"skills": []})

    handle.contract.route(
        re.compile(rf"^{re.escape(handle.base_url)}/v1/skills(?:\?.*)?$"),
        skills,
    )


def test_mobile_send_advances_to_next_attention_session_and_supports_back(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    _allow_all_session_skills(chat_session_contract)
    _add_sidebar_session(
        chat_session_contract,
        session_id="browser-next-attention",
        title="Review migration plan",
        updated_at=1_704_067_100,
        pending_elicitations_count=1,
        items=[
            message_item(
                "next-user-1",
                "user",
                "Check migration step",
                response_id="next-resp-1",
            )
        ],
    )
    page.add_init_script(
        "localStorage.setItem('omnigent:session-navigation', "
        "JSON.stringify({advanceAfterSend: 'phone'}));"
    )

    page.goto(chat_session_contract.url)
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible()

    composer.fill("Looks good, proceed")
    page.get_by_role("button", name="Send", exact=True).click()

    expect(page).to_have_url(f"{chat_session_contract.base_url}/c/browser-next-attention")
    assert len(chat_session_contract.event_posts) == 1

    toast_item = page.get_by_test_id("send-advance-toast-item")
    expect(toast_item).to_be_visible()
    expect(toast_item).to_contain_text("Moved to Review migration plan")

    toast_item.get_by_role("button", name="Back", exact=True).click()
    expect(page).to_have_url(chat_session_contract.url)


def _await_settled_send(page: Page, chat_session_contract: ChatSessionContract, text: str) -> None:
    events_path = f"/v1/sessions/{chat_session_contract.session_id}/events"
    with page.expect_response(
        lambda response: (
            urlparse(response.url).path == events_path and response.request.method == "POST"
        )
    ) as response_info:
        page.get_by_role("button", name="Send", exact=True).click()
    assert response_info.value.status == 200
    expect(page.get_by_text(text)).to_be_visible()
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )


def test_mobile_send_stays_put_when_setting_is_off_by_default(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    _allow_all_session_skills(chat_session_contract)
    _add_sidebar_session(
        chat_session_contract,
        session_id="browser-next-attention",
        title="Review migration plan",
        updated_at=1_704_067_100,
        pending_elicitations_count=1,
    )

    page.goto(chat_session_contract.url)
    composer = page.get_by_label("Message the agent")
    composer.fill("Keep me in this thread")
    _await_settled_send(page, chat_session_contract, "Keep me in this thread")

    expect(composer).to_have_value("")
    expect(page).to_have_url(chat_session_contract.url)
    expect(page.get_by_test_id("send-advance-toast-item")).to_have_count(0)
    assert len(chat_session_contract.event_posts) == 1


def test_mobile_send_stays_put_when_no_other_session_needs_attention(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    _allow_all_session_skills(chat_session_contract)
    _add_sidebar_session(
        chat_session_contract,
        session_id="browser-plain-idle",
        title="Plain background chat",
        updated_at=1_704_067_100,
        pending_elicitations_count=0,
    )
    page.add_init_script(
        "localStorage.setItem('omnigent:session-navigation', "
        "JSON.stringify({advanceAfterSend: 'phone'}));"
    )

    page.goto(chat_session_contract.url)
    composer = page.get_by_label("Message the agent")
    composer.fill("Nothing else needs me")
    _await_settled_send(page, chat_session_contract, "Nothing else needs me")

    expect(composer).to_have_value("")
    expect(page).to_have_url(chat_session_contract.url)
    expect(page.get_by_test_id("send-advance-toast-item")).to_have_count(0)
    assert len(chat_session_contract.event_posts) == 1


def test_mobile_settings_general_sessions_select_persists_without_overflow(
    page: Page, appearance_url: str, browser_contract: BrowserContract
) -> None:
    browser_contract.json(
        "/v1/me/preferences/session_navigation",
        lambda request: request.post_data_json,
        method="PATCH",
    )
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{appearance_url}/settings/sessions")

    sessions_group = page.get_by_test_id("settings-group-sessions")
    expect(sessions_group).to_be_visible()
    trigger = sessions_group.get_by_role("combobox", name="Move to next session after sending")
    trigger.scroll_into_view_if_needed()
    expect(trigger).to_be_visible()
    expect(trigger).to_have_text("Off")
    expect(trigger).to_have_attribute(
        "aria-describedby", "settings-advance-after-send-description"
    )

    overflow = page.evaluate(
        "document.documentElement.scrollWidth > document.documentElement.clientWidth"
    )
    assert overflow is False

    trigger.click()
    listbox = page.get_by_role("listbox")
    expect(listbox).to_have_attribute("data-settings-overlay-owner", "advance-after-send:")
    page.get_by_role("option", name="Phone only", exact=True).click()
    expect(trigger).to_have_text("Phone only")

    stored = page.evaluate("localStorage.getItem('omnigent:session-navigation')")
    assert stored is not None
    assert json.loads(stored)["advanceAfterSend"] == "phone"
