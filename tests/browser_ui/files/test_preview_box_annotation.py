"""Box annotations on image and PDF previews in real Chromium with a sealed backend."""

from __future__ import annotations

import json
import re
import struct
import zlib
from pathlib import Path

from playwright.sync_api import Locator, Page, Request, expect

from tests.browser_ui._layout_helpers import assert_layout
from tests.browser_ui.files import test_file_line_navigation as session_contract
from tests.browser_ui.files.test_file_line_navigation import BrowserSession, _open_viewer

seeded_session = session_contract.seeded_session

_ELEMENT_PREFIX = "__element__"
_STACK_BUTTON = re.compile(r"^Stack(?: |$)")


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(kind + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)


def _png(width: int = 480, height: int = 320) -> bytes:
    """A gradient with a dark block, so a crop of it is visibly not blank."""
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            block = 160 <= x < 320 and 100 <= y < 220
            rows += bytes((30, 40, 60) if block else (x * 255 // width, 120, y * 255 // height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows)))
        + _png_chunk(b"IEND", b"")
    )


def _pdf() -> bytes:
    """One Letter page with two text lines in a standard font."""
    stream = (
        b"BT /F1 24 Tf 72 700 Td (Quarterly revenue grew by twelve) Tj ET\n"
        b"BT /F1 24 Tf 72 520 Td (Costs held flat) Tj ET\n"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def _seed_file(session: BrowserSession, path: str, body: bytes, content_type: str) -> list[dict]:
    """Serve one workspace file, accept screenshot uploads and record saved comments."""
    sid = session.session_id
    api = f"/v1/sessions/{sid}"
    env = f"{api}/resources/environments/default"
    listing = {
        "object": "list",
        "has_more": False,
        "data": [{"path": path, "name": path, "type": "file", "bytes": len(body)}],
    }
    session.contract.json(f"{env}/filesystem", listing)
    session.contract.json(
        api,
        {
            "id": sid,
            "object": "conversation",
            "title": "Box annotation contract",
            "agent_id": "file-line-agent",
            "agent_name": "hello_world",
            "status": "idle",
            "created_at": 1,
            "updated_at": 1,
            "labels": {},
            "permission_level": 4,
        },
    )
    session.contract.route(
        f"{session.contract.base_url}{env}/filesystem/{path}?*",
        lambda route: route.fulfill(status=200, content_type=content_type, body=body),
    )
    session.contract.json(
        f"{api}/resources/files",
        {"id": "shot-1", "name": "annotation.jpg", "metadata": {"filename": "annotation.jpg"}},
        method="POST",
    )
    saved: list[dict] = []

    def save(request: Request) -> dict:
        payload = request.post_data_json
        comment = {
            "id": f"box-{len(saved) + 1}",
            "conversation_id": sid,
            "path": payload["path"],
            "start_index": payload["start_index"],
            "end_index": payload["end_index"],
            "body": payload["body"],
            "status": "draft",
            "anchor_content": payload["anchor_content"],
            "created_at": 1,
            "updated_at": 1,
            "created_by": None,
        }
        saved.append(payload)
        session.comments.append(comment)
        return comment

    session.contract.json(f"{api}/comments", save, method="POST")
    return saved


def _toggle_annotate(page: Page) -> None:
    """Use the toolbar toggle, or its row in the overflow menu when the toolbar is collapsed."""
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    toggle = viewer.get_by_role("button", name="Annotate", exact=True)
    more = viewer.get_by_role("button", name="More actions", exact=True)
    expect(toggle.or_(more)).to_be_visible(timeout=15_000)
    if toggle.is_visible():
        toggle.click()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        return
    more.click()
    # The row appears once the preview has published its toggle.
    row = page.get_by_role("menuitemcheckbox", name="Annotate", exact=True)
    expect(row).to_be_visible(timeout=15_000)
    row.click()
    # The closing menu holds pointer events; draw only once it is gone.
    expect(page.get_by_role("menu")).to_have_count(0)


def _widen_panel(page: Page, left_edge: float) -> None:
    """Drag the workspace panel's resize handle so the preview is desktop-wide."""
    handle = page.get_by_role("separator", name="Resize panel", exact=True)
    box = handle.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(left_edge, box["y"] + box["height"] / 2, steps=6)
    page.mouse.up()


def _drag(
    page: Page, target: Locator, start: tuple[float, float], end: tuple[float, float]
) -> None:
    box = target.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] * start[0], box["y"] + box["height"] * start[1])
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * end[0], box["y"] + box["height"] * end[1], steps=8)
    page.mouse.up()


def _touch_drag(layer: Locator, start: tuple[float, float], end: tuple[float, float]) -> None:
    box = layer.bounding_box()
    assert box is not None

    def point(fraction: tuple[float, float]) -> dict[str, float]:
        return {
            "clientX": box["x"] + box["width"] * fraction[0],
            "clientY": box["y"] + box["height"] * fraction[1],
        }

    touch = {"pointerId": 7, "pointerType": "touch", "isPrimary": True, "button": 0}
    layer.dispatch_event("pointerdown", {**touch, **point(start)})
    mid = (start[0] + (end[0] - start[0]) / 2, start[1] + (end[1] - start[1]) / 2)
    layer.dispatch_event("pointermove", {**touch, **point(mid)})
    layer.dispatch_event("pointermove", {**touch, **point(end)})
    layer.dispatch_event("pointerup", {**touch, **point(end)})


def _saved_anchor(saved: list[dict]) -> dict:
    assert len(saved) == 1, saved
    content = saved[0]["anchor_content"]
    assert content.startswith(_ELEMENT_PREFIX)
    return json.loads(content[len(_ELEMENT_PREFIX) :])


def test_image_box_stacks_and_opens_comments(
    page: Page, seeded_session: BrowserSession, output_path: str
) -> None:
    """Desktop: drag a box on an image, note it, Stack; the comments list opens."""
    saved = _seed_file(seeded_session, "photo.png", _png(), "image/png")
    viewer = _open_viewer(page, seeded_session, "photo.png", {})
    page.set_viewport_size({"width": 1280, "height": 900})
    image = viewer.locator('img[alt="photo.png"]')
    expect(image).to_be_visible(timeout=30_000)
    _widen_panel(page, 560)

    _toggle_annotate(page)
    expect(viewer.get_by_test_id("region-select-layer")).to_have_attribute("data-active", "true")
    _drag(page, image, (0.3, 0.28), (0.7, 0.72))
    composer = viewer.get_by_test_id("annotation-composer")
    expect(composer).to_be_visible()
    expect(composer).not_to_have_attribute("data-docked", "true")
    expect(composer).to_contain_text("image region")
    draft = viewer.get_by_test_id("region-draft")
    expect(draft).to_be_visible()
    draft_box = draft.bounding_box()
    composer_box = composer.bounding_box()
    assert draft_box is not None and composer_box is not None
    # The floating box sits below the drawn box and leaves it visible.
    assert composer_box["y"] >= draft_box["y"] + draft_box["height"]
    composer.get_by_placeholder("What should change?").fill("Lighten the dark block")
    page.screenshot(path=str(Path(output_path) / "image-box-1280.png"))

    composer.get_by_role("button", name=_STACK_BUTTON).click()
    expect(viewer.get_by_text("Address All")).to_be_visible()
    expect(viewer.get_by_text("image region").first).to_be_visible()
    anchor = _saved_anchor(saved)
    assert saved[0]["path"] == "photo.png"
    assert saved[0]["body"] == "Lighten the dark block"
    assert anchor["kind"] == "region"
    assert anchor["surface"] == {"type": "image"}
    assert anchor["screenshot"]["file_id"] == "shot-1"
    assert 0.25 < anchor["region"]["x"] < 0.35 and 0.35 < anchor["region"]["w"] < 0.45
    expect(viewer.get_by_role("button", name="Annotation 1")).to_be_visible()
    page.screenshot(path=str(Path(output_path) / "image-stacked-1280.png"))

    # With the mode off, a click inside the saved box still reaches the image (zoom).
    viewer.get_by_role("button", name="Annotate", exact=True).click()
    expect(viewer.get_by_test_id("region-select-layer")).not_to_have_attribute(
        "data-active", "true"
    )
    image_box = image.bounding_box()
    assert image_box is not None
    image.click(position={"x": image_box["width"] / 2, "y": image_box["height"] / 2})
    expect(page.get_by_role("dialog")).to_be_visible()


def test_pdf_box_keeps_page_and_text(
    page: Page, seeded_session: BrowserSession, output_path: str
) -> None:
    """Desktop: a box over PDF text saves the page, the box and the text inside it."""
    saved = _seed_file(seeded_session, "report.pdf", _pdf(), "application/pdf")
    viewer = _open_viewer(page, seeded_session, "report.pdf", {})
    page.set_viewport_size({"width": 1280, "height": 900})
    _widen_panel(page, 560)
    pdf_page = viewer.locator('[data-page-number="1"]')
    expect(pdf_page.locator("canvas")).to_be_visible(timeout=30_000)
    expect(pdf_page.locator(".textLayer span").first).to_be_attached(timeout=30_000)

    _toggle_annotate(page)
    expect(pdf_page.get_by_test_id("region-select-layer")).to_have_attribute("data-active", "true")
    _drag(page, pdf_page, (0.08, 0.07), (0.9, 0.16))
    composer = viewer.get_by_test_id("annotation-composer")
    expect(composer).to_contain_text("PDF page 1 region")
    expect(composer).not_to_have_attribute("data-docked", "true")
    composer.get_by_placeholder("What should change?").fill("Say which quarter")
    page.screenshot(path=str(Path(output_path) / "pdf-box-1280.png"))

    composer.get_by_role("button", name=_STACK_BUTTON).click()
    expect(viewer.get_by_text("Address All")).to_be_visible()
    anchor = _saved_anchor(saved)
    assert anchor["surface"] == {"type": "pdf", "page": 1}
    assert "revenue" in anchor["selectedText"]
    assert "Costs" not in anchor["selectedText"]
    assert anchor["screenshot"]["file_id"] == "shot-1"
    page.screenshot(path=str(Path(output_path) / "pdf-stacked-1280.png"))


def test_phone_touch_box_docks_the_note_bar(
    page: Page, seeded_session: BrowserSession, output_path: str
) -> None:
    """390 px: a one-finger drag draws the box and the note box docks as a bottom bar."""
    saved = _seed_file(seeded_session, "photo.png", _png(), "image/png")
    viewer = _open_viewer(page, seeded_session, "photo.png", {})
    page.set_viewport_size({"width": 390, "height": 844})
    image = viewer.locator('img[alt="photo.png"]')
    expect(image).to_be_visible(timeout=30_000)

    _toggle_annotate(page)
    layer = viewer.get_by_test_id("region-select-layer")
    expect(layer).to_have_attribute("data-active", "true")
    assert layer.evaluate("element => getComputedStyle(element).touchAction") == "none"
    _touch_drag(layer, (0.2, 0.2), (0.8, 0.75))
    composer = viewer.get_by_test_id("annotation-composer")
    expect(composer).to_have_attribute("data-docked", "true")
    viewer_box = viewer.bounding_box()
    composer_box = composer.bounding_box()
    assert viewer_box is not None and composer_box is not None
    assert composer_box["width"] >= viewer_box["width"] - 2
    # Docked against the bottom of the panel, not the bottom of the image.
    viewer_bottom = viewer_box["y"] + viewer_box["height"]
    assert abs(composer_box["y"] + composer_box["height"] - viewer_bottom) <= 2
    for name in (_STACK_BUTTON, "Send ↵"):
        button_box = composer.get_by_role("button", name=name).bounding_box()
        assert button_box is not None and button_box["height"] >= 36
    assert_layout(composer, "box-note-bar-390", Path(output_path))
    page.screenshot(path=str(Path(output_path) / "image-box-390.png"))

    composer.get_by_placeholder("What should change?").fill("Crop to the block")
    composer.get_by_role("button", name=_STACK_BUTTON).click()
    expect(viewer.get_by_text("Address All")).to_be_visible()
    assert _saved_anchor(saved)["surface"] == {"type": "image"}
    page.screenshot(path=str(Path(output_path) / "image-stacked-390.png"))
