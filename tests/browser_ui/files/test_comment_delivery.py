"""Insert a saved HTML comment in the current draft through the built viewer."""

import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui.files.test_comment_locations import _html_viewer
from tests.browser_ui.files.test_file_line_navigation import BrowserSession
from tests.browser_ui.files.test_file_line_navigation import seeded_session as seeded_session


@pytest.mark.parametrize("width,height", [(1280, 800), (390, 844)])
def test_insert_comment_at_cursor(
    page: Page, seeded_session: BrowserSession, output_path: str, width: int, height: int
) -> None:
    viewer, formatted = _html_viewer(
        page,
        seeded_session,
        '<main style="padding:1rem;font:16px system-ui"><h1>Release notes</h1>'
        '<p id="line">The new layout is ready for review.</p></main>',
    )
    composer = page.locator('textarea[aria-label="Message the agent"]')
    composer.fill("Opening paragraph.Closing paragraph.")
    composer.evaluate("el => el.setSelectionRange(8, 18)")
    page.set_viewport_size({"width": width, "height": height})
    if width == 390:
        expect(viewer).to_have_css("position", "fixed")
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    frame.locator("#line").select_text()
    page.get_by_role("button", name="Add comment", exact=True).click()
    choice = viewer.get_by_role("combobox", name="Comment delivery on this device")
    expect(choice).to_have_value("batch")
    choice.select_option("cursor")
    expect(choice).to_have_value("cursor")
    note = viewer.get_by_placeholder("Add a comment…")
    note.fill("Please check the narrow layout.")
    submit = viewer.get_by_role("button", name="Insert comment", exact=True)
    submit.scroll_into_view_if_needed()
    expect(choice).to_be_in_viewport()
    expect(submit).to_be_in_viewport()
    page.screenshot(path=Path(output_path) / f"comment-delivery-{width}.png")
    submit.click()
    expect(composer).to_have_value(
        re.compile(
            r"^Opening paragraph\.\n\n.*Please check the narrow layout\..*Closing paragraph\.$",
            re.DOTALL,
        )
    )
    assert len(formatted) == 1
    assert seeded_session.comments[0]["status"] == "draft"
    if width == 390:
        viewer.get_by_role("button", name="Close file viewer").click()
        expect(viewer).to_be_hidden()
    page.screenshot(path=Path(output_path) / f"comment-inserted-{width}.png")
    if width == 1280:
        with page.expect_response(
            lambda response: (
                response.request.method == "PATCH"
                and response.url.endswith("/comments/saved-comment")
            )
        ):
            composer.press("Enter")
        assert seeded_session.comments[0]["status"] == "addressed"
