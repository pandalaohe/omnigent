"""Rendered comment creation and reload in the built SPA with a sealed backend."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from omnigent.entities import Comment
from omnigent.server.routes.artifacts import _inject_in_frame_assets
from omnigent.server.routes.comments import AddCommentRequest, _format_message
from tests.browser_ui.files.test_file_line_navigation import (
    BrowserSession,
    _open_monaco,
    _open_viewer,
    _seed_citation_file,
)
from tests.browser_ui.files.test_file_line_navigation import seeded_session as seeded_session
from tests.browser_ui.files.test_preview_box_annotation import (
    _drag,
    _pdf,
    _seed_file,
    _widen_panel,
)


def _show_comments(page: Page, viewer: Locator) -> None:
    """Open the comments panel whether the file toolbar fits inline or has collapsed."""
    panel = viewer.get_by_test_id("comments-panel")
    show = viewer.get_by_role("button", name="Show comments", exact=True)
    more = viewer.get_by_role("button", name="More actions", exact=True)
    expect(show.or_(more).or_(panel).first).to_be_visible()
    if panel.is_visible():
        return
    if show.is_visible():
        show.click()
    else:
        more.click()
        page.get_by_role("menuitem", name="Show comments", exact=True).click()
    expect(panel).to_be_visible()


def test_narrow_comment_card_footer_stays_inside_card(
    page: Page, seeded_session: BrowserSession, tmp_path: Path
) -> None:
    session = seeded_session
    session.comments.append(
        asdict(
            Comment(
                id="narrow-comment",
                conversation_id=session.session_id,
                path="reports/preview.html",
                body="请检查减伤数值",
                start_index=0,
                end_index=0,
                status="draft",
                created_at=1,
                updated_at=1,
                anchor_content=None,
            )
        )
    )
    page.emulate_media(color_scheme="dark")
    viewer, _ = _html_viewer(page, session, "<p>Review this page</p>")
    _show_comments(page, viewer)
    edit = viewer.get_by_role("button", name="Edit this comment", exact=True)
    expect(edit).to_be_visible()
    panel = edit.locator("xpath=ancestor::div[.//span[text()='Comments']][1]")
    panel.evaluate("el => el.style.width = '380px'")
    card = edit.locator("xpath=ancestor::div[contains(@class, 'rounded')][1]")
    page.screenshot(path=tmp_path / "narrow-card.png")
    for width in (380, 320, 240):
        panel.evaluate("(el, width) => el.style.width = width + 'px'", width)
        bounds = card.bounding_box()
        actions = [edit, viewer.get_by_role("button", name="Delete this comment", exact=True)]
        for action in actions:
            box = action.bounding_box()
            assert box and bounds and box["x"] >= bounds["x"]
            assert box["x"] + box["width"] <= bounds["x"] + bounds["width"]
        time = card.get_by_text(re.compile("Jan|1970")).bounding_box()
        box = edit.bounding_box()
        assert time and box
        assert box["y"] >= time["y"] + time["height"] or box["x"] >= time["x"] + time["width"]


@pytest.mark.parametrize("width,height", [(1280, 800), (390, 844)])
def test_annotate_toggle_sits_in_the_toolbar_not_over_the_preview(
    page: Page,
    seeded_session: BrowserSession,
    request: pytest.FixtureRequest,
    width: int,
    height: int,
) -> None:
    """A page's own top-right control stays uncovered; the toggle lives in the panel toolbar."""
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    _html_viewer(
        page,
        seeded_session,
        '<div style="display:flex;justify-content:flex-end">'
        '<button id="page-menu">Menu</button></div><p>Review this page</p>',
    )
    page.set_viewport_size({"width": width, "height": height})
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    preview = viewer.locator('iframe[title="HTML preview"]')
    page_menu = preview.content_frame.locator("#page-menu")
    expect(page_menu).to_be_visible()
    toggle = viewer.get_by_role("button", name="Annotate", exact=True)
    more = viewer.get_by_role("button", name="More actions", exact=True)
    desktop = width >= 1024
    if desktop:
        _widen_panel(page, 560)
    expect(toggle if desktop else more).to_be_visible(timeout=15_000)
    frame_box = preview.bounding_box()
    assert frame_box
    # Nothing the viewer draws may sit over the frame's top-right corner.
    covering = page.evaluate(
        "([x, y]) => document.elementFromPoint(x, y)?.tagName",
        [frame_box["x"] + frame_box["width"] - 12, frame_box["y"] + 12],
    )
    assert covering == "IFRAME"
    page_menu.click()
    if desktop:
        box = toggle.bounding_box()
        assert box and box["y"] + box["height"] <= frame_box["y"]
        expect(toggle).to_have_attribute("aria-pressed", "false")
        toggle.click()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        page.screenshot(path=output / f"annotate-toolbar-{width}-on.png")
        # Keys went to the frame: Escape leaves the mode and keeps the file open.
        page.keyboard.press("Escape")
        expect(toggle).to_have_attribute("aria-pressed", "false")
    else:
        row = page.get_by_role("menuitemcheckbox", name="Annotate", exact=True)
        more.click()
        expect(row).to_have_attribute("aria-checked", "false")
        row.click()
        # Turning the mode on hands keys to the frame, not back to the menu trigger.
        page.wait_for_function("document.activeElement?.tagName === 'IFRAME'")
        more.click()
        expect(row).to_have_attribute("aria-checked", "true")
        page.screenshot(path=output / f"annotate-toolbar-{width}-menu-on.png")
        row.click()
        # Turning it off leaves focus with the menu trigger, as for any other row.
        page.wait_for_function(
            "document.activeElement?.getAttribute('aria-label') === 'More actions'"
        )
        more.click()
        expect(row).to_have_attribute("aria-checked", "false")
        page.keyboard.press("Escape")
        expect(row).to_have_count(0)
    expect(viewer).to_be_visible()
    page.screenshot(path=output / f"annotate-toolbar-{width}.png")


def test_table_multiline_selection_can_be_saved_and_reloaded(
    page: Page, seeded_session: BrowserSession, tmp_path: Path
) -> None:
    page.emulate_media(color_scheme="dark")
    viewer, _ = _html_viewer(
        page,
        seeded_session,
        "<style>body{background:#1d1e27;color:#eee}td{border:1px solid #666;padding:16px}</style>"
        '<table><tr><td id="left">小首领启用强化加成</td>'
        '<td id="right">0：关闭<br>1：减伤40%<br>生命未满时逐秒衰减</td></tr></table>',
    )
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    frame.locator("#left").select_text()
    expect(page.get_by_role("button", name="Add comment", exact=True)).to_be_visible()
    frame.locator("#right").click()
    expect(page.get_by_role("button", name="Add comment", exact=True)).to_have_count(0)
    frame.locator("#right").select_text()
    expect(page.get_by_role("button", name="Add comment", exact=True)).to_be_visible()
    page.screenshot(path=tmp_path / "table-selection.png")
    button = page.get_by_role("button", name="Add comment", exact=True).bounding_box()
    assert button and button["x"] + button["width"] <= page.viewport_size["width"]
    payload = _save(page, viewer, seeded_session)
    assert payload["text"] == "0：关闭\n1：减伤40%\n生命未满时逐秒衰减"
    page.reload()
    frame = page.locator('[data-testid="file-viewer"]:visible').frame_locator(
        'iframe[title="HTML preview"]'
    )
    frame.locator("#right").evaluate("""async el => {
      for (let i=0;i<100;i++) {
        const ranges = Array.from(CSS.highlights.get('omni-comment') || []);
        if (ranges.length === 1 && el.contains(ranges[0].startContainer) &&
            el.contains(ranges[0].endContainer) &&
            ranges[0].toString() === el.textContent) return;
        await new Promise(requestAnimationFrame);
      }
      throw new Error('Saved multiline cell highlight was not restored');
    }""")


@pytest.mark.parametrize(
    "prefix,duplicate,padded_br",
    [
        ("Alpha", False, False),
        ("Alpha ", False, False),
        ("Alpha", True, False),
        ("Alpha ", False, True),
    ],
)
def test_saved_html_anchor_before_and_after_br_index_change(
    page: Page, seeded_session: BrowserSession, prefix: str, duplicate: bool, padded_br: bool
) -> None:
    session = seeded_session
    anchor = {
        "v": 1,
        "kind": "html",
        "text": "Beta",
        "occ": 0,
        "prefix": prefix,
        "suffix": "x" * 32 if padded_br else "",
        "selector": "#second",
    }
    session.comments.append(
        asdict(
            Comment(
                id="saved-before-update",
                conversation_id=session.session_id,
                path="reports/preview.html",
                body="Keep this comment located",
                start_index=0,
                end_index=0,
                status="draft",
                created_at=1,
                updated_at=1,
                anchor_content="__text__" + json.dumps(anchor),
            )
        )
    )
    markup = '<div>Alpha<br><span id="second">Beta</span></div>'
    if padded_br:
        markup = '<div>Alpha <br><span id="second">Beta</span>' + "x" * 40 + "<br>Tail</div>"
    viewer, _ = _html_viewer(page, session, markup + ("<div>AlphaBeta</div>" if duplicate else ""))
    if duplicate:
        _show_comments(page, viewer)
        expect(
            viewer.get_by_text("Original location cannot be confirmed on this page", exact=True)
        ).to_be_visible()
        return
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    frame.locator("#second").evaluate("""async el => {
      for (let i=0;i<100;i++) {
        const ranges = Array.from(CSS.highlights.get('omni-comment') || []);
        if (ranges.length === 1 && ranges[0].toString() === 'Beta') return;
        await new Promise(requestAnimationFrame);
      }
      throw new Error('Saved BR-adjacent quote lost its highlight');
    }""")


def _comments_backend(session: BrowserSession) -> list[str]:
    api = f"/v1/sessions/{session.session_id}"
    sent: list[str] = []

    def save(request):
        data = AddCommentRequest.model_validate(request.post_data_json).model_dump()
        row = asdict(
            Comment(
                id="saved-comment",
                conversation_id=session.session_id,
                status="draft",
                created_at=1,
                updated_at=1,
                **data,
            )
        )
        session.comments.append(row)
        return row

    def send(request):
        ids = request.post_data_json["comment_ids"]
        rows = [Comment(**row) for row in session.comments if row["id"] in ids]
        message = _format_message(rows)
        sent.append(message)
        return {"formatted_message": message, "sent_comment_ids": ids, "attachments": []}

    def mark(request):
        session.comments[0]["status"] = request.post_data_json["status"]
        return session.comments[0]

    session.contract.json(f"{api}/comments", save, method="POST")
    session.contract.json(f"{api}/comments/send", send, method="POST")
    session.contract.json(f"{api}/comments/saved-comment", mark, method="PATCH")
    session.contract.json(
        f"{api}/events",
        {"queued": True, "forwarded": True, "item_id": "review-turn"},
        method="POST",
        status=202,
    )
    return sent


def _file(session: BrowserSession, path: str, content: str, content_type: str) -> None:
    session.contract.json(
        f"/v1/sessions/{session.session_id}/resources/environments/default/filesystem/{path}",
        {
            "object": "session.environment.filesystem.file_content",
            "path": path,
            "content": content,
            "encoding": "utf-8",
            "content_type": content_type,
            "bytes": len(content),
            "truncated": False,
        },
    )


def _save(page: Page, viewer, session: BrowserSession) -> dict:
    page.get_by_role("button", name="Add comment", exact=True).click()
    viewer.locator("textarea[placeholder='Add a comment…']").fill("Change the second selection")
    viewer.get_by_role("button", name="Add Comment", exact=True).click()
    expect(viewer).to_contain_text("Change the second selection")
    assert len(session.comments) == 1
    return json.loads(session.comments[0]["anchor_content"][8:])


def _html_viewer(page: Page, session: BrowserSession, markup: str):
    path, nonce = "reports/preview.html", "browser-location"
    source = (
        '<!doctype html><html><body><main id="root"></main><script>'
        'document.getElementById("root").innerHTML='
        + json.dumps(markup)
        + ";</script></body></html>"
    )
    _file(session, path, source, "text/html")
    sent = _comments_backend(session)
    session.contract.json(
        f"/v1/sessions/{session.session_id}/artifacts",
        {
            "url": "/v1/artifacts/preview/preview.html",
            "nonce": nonce,
            "kind": "bundle",
            "expires_at": None,
        },
        method="POST",
    )

    def artifact(route: Route) -> None:
        body = _inject_in_frame_assets(source.encode(), nonce)
        assert body is not None
        route.fulfill(content_type="text/html", body=body)

    session.contract.route(
        session.contract.base_url + "/v1/artifacts/preview/preview.html", artifact
    )
    viewer = _open_viewer(page, session, path, {})
    return viewer, sent


@pytest.mark.parametrize("width,height", [(1280, 800), (390, 844)])
def test_html_comment_shortcut_focuses_draft(
    page: Page,
    seeded_session: BrowserSession,
    request: pytest.FixtureRequest,
    width: int,
    height: int,
) -> None:
    output = Path(request.config.getoption("output"))
    output.mkdir(parents=True, exist_ok=True)
    _html_viewer(
        page,
        seeded_session,
        "<style>body{font:16px/1.6 system-ui;margin:24px}</style>"
        "<h2>Release notes</h2><p>Select a passage to discuss.</p>"
        '<p id="quote">Review the export format.</p>',
    )
    page.set_viewport_size({"width": width, "height": height})
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    quote = viewer.frame_locator('iframe[title="HTML preview"]').locator("#quote")
    expect(quote).to_be_visible()
    quote.click()
    if width == 1280:
        _widen_panel(page, 560)
        toggle = viewer.get_by_role("button", name="Annotate", exact=True)
        expect(toggle).to_have_attribute("aria-keyshortcuts", "Alt+Shift+V")
        quote.click()
        page.keyboard.press("Alt+Shift+KeyV")
        expect(toggle).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Escape")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        quote.click()
    quote.select_text()
    button = page.get_by_role("button", name="Add comment", exact=True)
    expect(button).to_be_visible()
    expect(button).to_have_attribute("aria-keyshortcuts", "Alt+Shift+C")
    expect(button.locator('[data-slot="shortcut-keys"]')).to_be_visible()
    box = button.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= width
    page.screenshot(path=output / f"comment-shortcut-{width}.png")
    draft = viewer.get_by_placeholder("Add a comment", exact=False)
    page.keyboard.down("Alt")
    page.keyboard.down("Shift")
    page.keyboard.down("KeyC")
    try:
        expect(draft).to_be_focused()
    finally:
        page.keyboard.up("Shift")
        page.keyboard.up("Alt")
    # Repeat the held key without Alt so an unhandled repeat would type into the draft.
    page.keyboard.down("KeyC")
    page.keyboard.up("KeyC")
    expect(draft).to_have_value("")
    expect(button).to_have_count(0)
    page.screenshot(path=output / f"comment-draft-{width}.png")
    page.keyboard.type("Check compatibility")
    viewer.get_by_role("button", name="Add Comment", exact=True).click()
    expect(viewer).to_contain_text("Check compatibility")
    assert len(seeded_session.comments) == 1
    saved = seeded_session.comments[0]
    assert saved["body"] == "Check compatibility"
    assert json.loads(str(saved["anchor_content"])[8:])["text"] == "Review the export format."


def test_markdown_comment_shortcut_preserves_selection(
    page: Page, seeded_session: BrowserSession
) -> None:
    path = "reports/layout.md"
    _file(seeded_session, path, "## Overview\n\nA paragraph to **review**.", "text/markdown")
    viewer = _open_viewer(page, seeded_session, path, {})
    page.set_viewport_size({"width": 390, "height": 844})
    page.add_style_tag(content=".tiptap p { text-align: right; }")
    editor = viewer.locator(".tiptap")
    word = editor.get_by_text("review", exact=True)
    word.dblclick()
    button = page.get_by_role("button", name="Add comment", exact=True)
    expect(button).to_be_visible()
    bounds = button.bounding_box()
    assert bounds and bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 390
    page.keyboard.press("Alt+Shift+KeyC")
    expect(viewer.get_by_placeholder("Add a comment", exact=False)).to_be_focused()
    expect(viewer.get_by_text("Selection: review", exact=True)).to_be_visible()
    expect(editor).to_contain_text("A paragraph to review.")


def test_pdf_comment_shortcut_opens_text_draft(page: Page, seeded_session: BrowserSession) -> None:
    _seed_file(seeded_session, "review.pdf", _pdf(), "application/pdf")
    viewer = _open_viewer(page, seeded_session, "review.pdf", {})
    phrase = viewer.locator(".pdf-viewer .textLayer").get_by_text("Costs held flat")
    expect(phrase).to_be_visible()
    phrase.scroll_into_view_if_needed()
    _drag(page, phrase, (0.01, 0.5), (0.99, 0.5))
    expect(page.get_by_role("button", name="Add comment", exact=True)).to_be_visible()
    page.keyboard.press("Alt+Shift+KeyC")
    expect(viewer.get_by_placeholder("Add a comment", exact=False)).to_be_focused()
    expect(viewer.locator(".pdf-comment-active").first).to_be_visible()


@pytest.mark.parametrize("layout", [None, "split"])
def test_code_comment_shortcut_opens_draft(
    page: Page, seeded_session: BrowserSession, layout: str | None
) -> None:
    _seed_citation_file(page, seeded_session)
    _comments_backend(seeded_session)
    viewer = _open_monaco(page, seeded_session, layout)
    lines = viewer.locator(".modified .view-lines" if layout else ".monaco-editor .view-lines")
    line = lines.locator(".view-line").filter(has_text="inserted").first
    expect(line).to_be_visible()
    line.dblclick(position={"x": 30, "y": 8})
    expect(page.get_by_role("button", name="Add comment", exact=True)).to_be_visible()
    page.keyboard.press("Alt+Shift+KeyC")
    draft = viewer.get_by_placeholder("Add a comment", exact=False)
    expect(draft).to_be_focused()
    page.keyboard.type("Verify this line")
    viewer.get_by_role("button", name="Add Comment", exact=True).click()
    expect(viewer).to_contain_text("Verify this line")
    assert len(seeded_session.comments) == 1
    assert seeded_session.comments[0]["anchor_content"] == "inserted"


@pytest.mark.parametrize(
    "selected,markup",
    [
        ("Code", '<p id="first">Alpha Code</p><p id="second">Beta Code</p>'),
        ("A & B", '<p id="first">Alpha A &amp; B</p><p id="second">Beta A &amp; B</p>'),
        (
            "A bold B",
            '<p id="first">Alpha A <b>bold</b> B</p><p id="second">Beta A <b>bold</b> B</p>',
        ),
    ],
)
def test_dynamic_html_second_selection_survives_reload_and_send(
    page: Page, seeded_session: BrowserSession, selected: str, markup: str
) -> None:
    session = seeded_session
    viewer, sent = _html_viewer(page, session, markup)
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    expect(frame.locator("#second")).to_contain_text(selected)
    frame.locator("#second").evaluate(
        """(el, text) => {
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      const nodes = []; let n, flat = '';
      while ((n = walker.nextNode())) {
        nodes.push({node:n,start:flat.length}); flat += n.nodeValue;
      }
      const at = flat.indexOf(text), end = at + text.length;
      const a = nodes.find(n => n.start + n.node.nodeValue.length > at);
      const b = nodes.find(n => n.start + n.node.nodeValue.length >= end);
      const r = document.createRange();
      r.setStart(a.node, at-a.start); r.setEnd(b.node, end-b.start);
      const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r);
      document.dispatchEvent(new MouseEvent('mouseup', {bubbles:true}));
    }""",
        selected,
    )
    payload = _save(page, viewer, session)
    assert payload["kind"] == "html" and payload["occ"] == 1
    assert payload["text"] == selected and "Beta" in payload["prefix"]
    assert payload["selector"]
    page.reload()
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    expect(frame.locator("#second")).to_contain_text(selected)
    frame.locator("#second").evaluate("""async el => {
      for (let i=0;i<100;i++) {
        const ranges = Array.from(CSS.highlights.get('omni-comment') || []);
        if (ranges.length === 1 && el.contains(ranges[0].startContainer)) return;
        await new Promise(requestAnimationFrame);
      }
      throw new Error('Saved highlight did not resolve exclusively to the second element');
    }""")
    _show_comments(page, viewer)
    with page.expect_response(
        lambda r: r.url.endswith("/comments/send") and r.request.method == "POST"
    ):
        viewer.get_by_role(
            "button", name=re.compile(r"^Address all(?:\s*\d+| \(\d+\))?$", re.IGNORECASE)
        ).click()
    assert sent and "occurrence 2" in sent[0] and "Beta" in sent[0]
    assert "characters 0–0" not in sent[0]


def test_markdown_second_code_survives_reload(page: Page, seeded_session: BrowserSession) -> None:
    session = seeded_session
    path = "reports/layout.md"
    source = "[Intro](https://example.test/" + "a" * 1000 + ")\n\nCode\n\nCode"
    _file(session, path, source, "text/markdown")
    _comments_backend(session)
    viewer = _open_viewer(page, session, path, {})
    editor = viewer.locator(".tiptap")
    expect(editor).to_be_visible()
    editor.locator("p").nth(2).select_text()
    payload = _save(page, viewer, session)
    assert payload["kind"] == "markdown" and payload["occ"] == 1 and payload["text"] == "Code"
    page.reload()
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    editor = viewer.locator(".tiptap")
    expect(editor.locator("p").nth(2).locator(".md-comment")).to_have_text("Code")
    expect(editor.locator("p").nth(1).locator(".md-comment")).to_have_count(0)


def test_html_selection_across_paragraphs_can_be_saved_and_reloaded(
    page: Page, seeded_session: BrowserSession
) -> None:
    viewer, _sent = _html_viewer(page, seeded_session, "<p>Alpha</p><p>Beta</p>")
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    expect(frame.locator("#root p")).to_have_count(2)
    frame.locator("#root").select_text()
    payload = _save(page, viewer, seeded_session)
    assert payload["text"] == "Alpha\n\nBeta" and payload["occ"] == 0
    page.reload()
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    frame.locator("#root").evaluate("""async el => {
      for (let i=0;i<100;i++) {
        const ranges = Array.from(CSS.highlights.get('omni-comment') || []);
        if (ranges.length === 1 && ranges[0].toString() === 'AlphaBeta') return;
        await new Promise(requestAnimationFrame);
      }
      throw new Error('Saved cross-paragraph range was not restored');
    }""")


def test_legacy_unknown_and_whole_page_comments_keep_distinct_orphan_state(
    page: Page, seeded_session: BrowserSession
) -> None:
    session = seeded_session
    for comment_id, anchor, body, author in [
        ("legacy", "Code", "Legacy comment", None),
        ("whole", None, "Whole page comment", "visitor:Reviewer"),
    ]:
        session.comments.append(
            asdict(
                Comment(
                    id=comment_id,
                    conversation_id=session.session_id,
                    path="reports/preview.html",
                    body=body,
                    start_index=0,
                    end_index=0,
                    status="draft",
                    created_at=1,
                    updated_at=1,
                    anchor_content=anchor,
                    created_by=author,
                )
            )
        )
    viewer, _sent = _html_viewer(page, session, "<p>Alpha Code</p><p>Beta Code</p>")
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    expect(frame.locator("#root p")).to_have_count(2)
    _show_comments(page, viewer)
    expect(viewer.get_by_text("Legacy comment", exact=True)).to_be_visible()
    expect(viewer.get_by_text("Whole page comment", exact=True)).to_be_visible()
    expect(
        viewer.get_by_text("Original location cannot be confirmed on this page", exact=True)
    ).to_have_count(1)
    assert (
        frame.locator("body").evaluate(
            "() => Array.from(CSS.highlights.get('omni-comment') || []).length"
        )
        == 0
    )


@pytest.mark.parametrize("hidden", ["hidden", 'style="display:none"', 'style="visibility:hidden"'])
def test_html_hidden_text_stays_out_of_saved_quote_and_reloaded_selection(
    page: Page, seeded_session: BrowserSession, hidden: str
) -> None:
    viewer, _sent = _html_viewer(
        page, seeded_session, f'<div id="selected">Alpha<span {hidden}>UNSEEN</span>Beta</div>'
    )
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    target = frame.locator("#selected")
    expect(target).to_be_visible()
    target.select_text()
    assert target.evaluate("() => getSelection().toString()") == "AlphaBeta"
    payload = _save(page, viewer, seeded_session)
    assert payload["text"] == "AlphaBeta"
    assert "UNSEEN" not in json.dumps(payload)
    page.reload()
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    frame = viewer.frame_locator('iframe[title="HTML preview"]')
    frame.locator("#selected").evaluate("""async el => {
      for (let i=0;i<100;i++) {
        const ranges = Array.from(CSS.highlights.get('omni-comment') || []);
        if (ranges.length === 1) {
          const selection = getSelection();
          selection.removeAllRanges(); selection.addRange(ranges[0]);
          const text = selection.toString(); selection.removeAllRanges();
          if (text === 'AlphaBeta') return;
        }
        await new Promise(requestAnimationFrame);
      }
      throw new Error('Saved visible selection was not restored');
    }""")
