import { describe, expect, it } from "vitest";
import { ELEMENT_ANCHOR_PREFIX, clampElementAnchor, encodeElementAnchor } from "./annotationAnchor";
import {
  PDF_ANCHOR_PREFIX,
  commentsMatchOffsets,
  decodePdfAnchor,
  displayAnchorContent,
  encodePdfAnchor,
  highlightRectsForPage,
  isPdfAnchor,
  pdfTextInBox,
} from "./pdfCommentHelpers";
import type { Comment } from "@/hooks/useComments";
import { encodeRenderedTextAnchor } from "./renderedTextAnchor";

function makeComment(overrides: Partial<Comment> = {}): Comment {
  return {
    id: "c1",
    conversation_id: "s1",
    path: "doc.pdf",
    start_index: 0,
    end_index: 5,
    body: "note",
    status: "draft",
    created_at: 0,
    updated_at: 0,
    anchor_content: null,
    created_by: null,
    ...overrides,
  };
}

describe("encodePdfAnchor / decodePdfAnchor", () => {
  const rects = [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }];

  it("round-trips page, rects, and text", () => {
    const sel = encodePdfAnchor(2, rects, "Hello PDF");
    expect(sel.anchor_content.startsWith(PDF_ANCHOR_PREFIX)).toBe(true);
    expect(decodePdfAnchor(sel.anchor_content)).toEqual({
      page: 2,
      rects,
      text: "Hello PDF",
    });
  });

  it("end_index is greater than start_index", () => {
    const sel = encodePdfAnchor(1, rects, "Hi");
    expect(sel.end_index).toBeGreaterThan(sel.start_index);
  });
});

describe("displayAnchorContent", () => {
  it("shows the quote for rendered anchors and a notice for malformed typed data", () => {
    const typed = encodeRenderedTextAnchor({
      v: 1,
      kind: "html",
      text: "Beta Code",
      occ: 1,
      prefix: "Alpha Code ",
      suffix: "",
    })!;
    expect(displayAnchorContent(typed)).toBe("Beta Code");
    expect(displayAnchorContent("__text__invalid")).toBe("Text location unavailable");
  });
  it("returns the selected text for PDF anchors", () => {
    const sel = encodePdfAnchor(1, [{ x: 0, y: 0, w: 1, h: 0.1 }], "Hello");
    expect(displayAnchorContent(sel.anchor_content)).toBe("Hello");
  });

  it("passes through plain-text anchors unchanged", () => {
    expect(displayAnchorContent("plain anchor")).toBe("plain anchor");
  });

  it("returns the target label for element anchors, with a fallback when undecodable", () => {
    const anchor = clampElementAnchor({
      v: 1,
      kind: "element",
      rect: { x: 0, y: 0, w: 1, h: 1 },
      target: { label: "div.filter-menu > button.option" },
    });
    expect(anchor).not.toBeNull();
    expect(displayAnchorContent(encodeElementAnchor(anchor!))).toBe(
      "div.filter-menu > button.option",
    );
    expect(displayAnchorContent(`${ELEMENT_ANCHOR_PREFIX}{`)).toBe("Element annotation");
  });
});

describe("isPdfAnchor", () => {
  it("detects the PDF prefix", () => {
    expect(isPdfAnchor(`${PDF_ANCHOR_PREFIX}{}`)).toBe(true);
    expect(isPdfAnchor("plain")).toBe(false);
    expect(isPdfAnchor(null)).toBe(false);
  });
});

describe("highlightRectsForPage", () => {
  it("returns saved comments and the pending selection on the matching page", () => {
    const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Hello");
    const comment = makeComment({
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });
    const pending = encodePdfAnchor(1, [{ x: 0.5, y: 0.6, w: 0.1, h: 0.02 }], "World");

    const saved = highlightRectsForPage(1, [comment], null);
    expect(saved).toHaveLength(1);
    expect(saved[0]!.comment?.id).toBe("c1");

    const withPending = highlightRectsForPage(1, [comment], pending);
    expect(withPending).toHaveLength(2);
    expect(withPending.some((h) => h.key === "pending")).toBe(true);
  });

  it("marks the active saved comment", () => {
    const anchor = encodePdfAnchor(2, [{ x: 0, y: 0, w: 1, h: 0.1 }], "Hi");
    const comment = makeComment({
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });
    const active = highlightRectsForPage(2, [comment], { ...anchor, comment_id: "c1" });
    expect(active[0]!.active).toBe(true);
  });

  it("does not add a pending overlay for a selected addressed comment", () => {
    const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Hello");
    const addressed = makeComment({
      status: "addressed",
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });

    const highlights = highlightRectsForPage(1, [addressed], {
      ...anchor,
      comment_id: addressed.id,
    });

    expect(highlights).toHaveLength(1);
    expect(highlights[0]).toMatchObject({ key: addressed.id, active: true, comment: addressed });
  });

  it("keeps an addressed anchor clickable while a same-range draft stays pending", () => {
    const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Hello");
    const addressed = makeComment({
      status: "addressed",
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });

    const highlights = highlightRectsForPage(1, [addressed], anchor);

    expect(highlights.find((h) => h.key === "c1")?.active).toBe(false);
    expect(highlights.find((h) => h.key === "pending")?.active).toBe(true);
  });
});

describe("commentsMatchOffsets", () => {
  it("matches on start and end indices", () => {
    expect(
      commentsMatchOffsets({ start_index: 1, end_index: 5 }, { start_index: 1, end_index: 5 }),
    ).toBe(true);
    expect(
      commentsMatchOffsets({ start_index: 1, end_index: 5 }, { start_index: 2, end_index: 5 }),
    ).toBe(false);
  });
});

describe("pdfTextInBox", () => {
  function rect(left: number, top: number, width: number, height: number): DOMRect {
    return {
      left,
      top,
      width,
      height,
      x: left,
      y: top,
      right: left + width,
      bottom: top + height,
      toJSON: () => ({}),
    } as DOMRect;
  }

  it("joins the text of the text-layer spans the box touches", () => {
    const page = document.createElement("div");
    page.innerHTML =
      '<div class="textLayer"><span>Revenue</span><span>grew</span><span>Footer</span></div>';
    const spans = page.querySelectorAll("span");
    spans[0]!.getBoundingClientRect = () => rect(20, 20, 40, 10);
    spans[1]!.getBoundingClientRect = () => rect(70, 20, 30, 10);
    spans[2]!.getBoundingClientRect = () => rect(20, 180, 40, 10);
    const layer = rect(0, 0, 200, 200);
    expect(pdfTextInBox(page, layer, { x: 0, y: 0, w: 0.6, h: 0.5 })).toBe("Revenue grew");
    expect(pdfTextInBox(page, layer, { x: 0.5, y: 0.5, w: 0.1, h: 0.1 })).toBe("");
    // A box over only the start of a span still carries that span.
    expect(pdfTextInBox(page, layer, { x: 0, y: 0, w: 0.15, h: 0.2 })).toBe("Revenue");
  });
});
