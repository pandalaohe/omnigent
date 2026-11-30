import { describe, expect, it } from "vitest";
import { DEFAULT_FIND_OPTIONS } from "@/components/FindBar";
import {
  buildTextLayerMap,
  compilePdfFindQuery,
  extractPdfPageText,
  findInitialMatchIndex,
  formatPdfFindStatus,
  matchToDomRange,
  measurePageMatchRects,
  stepPdfFindIndex,
} from "./pdfFind";

describe("extractPdfPageText", () => {
  it("concatenates text items, skips marked content, and appends newlines for hasEOL", () => {
    const text = extractPdfPageText({
      items: [
        { str: "Hello " },
        { str: "world", hasEOL: true },
        {},
        { str: "", hasEOL: true },
        { str: "中文测试", hasEOL: false },
      ],
    });
    expect(text).toBe("Hello world\n\n中文测试");
  });
});

describe("compilePdfFindQuery", () => {
  it("matches English case-insensitively and across line wraps", () => {
    const pageText = "PDF preview\nsupports   Find-in-Document\nand Highlight.";
    const compiled = compilePdfFindQuery("preview supports find-in-document", DEFAULT_FIND_OPTIONS);
    expect(compiled.valid).toBe(true);
    const matches = compiled.matchPage(pageText);
    expect(matches).toHaveLength(1);
    expect(pageText.slice(matches[0]!.start, matches[0]!.end)).toBe(
      "preview\nsupports   Find-in-Document",
    );
  });

  it("matches BMP and supplementary CJK text across PDF line wraps without injecting spaces", () => {
    const pageText = "第一章 架构\n设计与实现，架构设计总览，以及 𠀀\n设计。";
    const bmpMatches = compilePdfFindQuery("架构设计", DEFAULT_FIND_OPTIONS).matchPage(pageText);
    expect(bmpMatches).toHaveLength(2);
    expect(pageText.slice(bmpMatches[0]!.start, bmpMatches[0]!.end)).toBe("架构\n设计");
    expect(pageText.slice(bmpMatches[1]!.start, bmpMatches[1]!.end)).toBe("架构设计");

    const suppMatches = compilePdfFindQuery("𠀀设计", DEFAULT_FIND_OPTIONS).matchPage(pageText);
    expect(suppMatches).toHaveLength(1);
    expect(pageText.slice(suppMatches[0]!.start, suppMatches[0]!.end)).toBe("𠀀\n设计");
  });

  it("expands Latin ligatures so fi/fl queries match ligature glyphs", () => {
    const pageText = "PDF \uFB01nd and \uFB02ow";
    const matches = compilePdfFindQuery("find and flow", DEFAULT_FIND_OPTIONS).matchPage(pageText);
    expect(matches).toHaveLength(1);
    expect(pageText.slice(matches[0]!.start, matches[0]!.end)).toBe("\uFB01nd and \uFB02ow");
  });

  it("respects caseSensitive and wholeWord options", () => {
    const pageText = "Find finding FIND find";
    const sensitive = compilePdfFindQuery("Find", {
      caseSensitive: true,
      wholeWord: false,
      regexp: false,
    }).matchPage(pageText);
    expect(sensitive).toHaveLength(1);

    const wholeWord = compilePdfFindQuery("find", {
      caseSensitive: false,
      wholeWord: true,
      regexp: false,
    }).matchPage(pageText);
    expect(wholeWord).toHaveLength(3);
  });

  it("supports regex mode, rejects invalid patterns, and handles zero-width Unicode regex on surrogate pairs without stalling", () => {
    const pageText = "Page 12 and Page 345";
    const valid = compilePdfFindQuery("Page \\d+", {
      caseSensitive: false,
      wholeWord: false,
      regexp: true,
    });
    expect(valid.valid).toBe(true);
    expect(valid.matchPage(pageText)).toHaveLength(2);

    const invalid = compilePdfFindQuery("[unclosed", {
      caseSensitive: false,
      wholeWord: false,
      regexp: true,
    });
    expect(invalid.valid).toBe(false);
    expect(invalid.matchPage(pageText)).toEqual([]);

    const zeroLen = compilePdfFindQuery("a*", {
      caseSensitive: false,
      wholeWord: false,
      regexp: true,
    });
    expect(zeroLen.valid).toBe(true);
    expect(zeroLen.matchPage("𠀀x")).toEqual([]);
    expect(zeroLen.matchPage("𠀀aa𠀀")).toEqual([{ start: 2, end: 4 }]);
  });
});

describe("TextLayer DOM mapping and rect measurement", () => {
  it("aligns buildTextLayerMap with extractPdfPageText and never paints mismatched DOM spans", () => {
    const pageEl = document.createElement("div");
    pageEl.setAttribute("data-page-number", "1");
    pageEl.getBoundingClientRect = () =>
      ({
        left: 100,
        top: 200,
        width: 500,
        height: 1000,
        right: 600,
        bottom: 1200,
        x: 100,
        y: 200,
        toJSON: () => ({}),
      }) as DOMRect;

    const textLayer = document.createElement("div");
    textLayer.className = "react-pdf__Page__textContent textLayer";
    const span1 = document.createElement("span");
    span1.textContent = "中文";
    const br = document.createElement("br");
    const marked = document.createElement("span");
    marked.className = "markedContent";
    const span2 = document.createElement("span");
    span2.textContent = "检索测试";
    marked.appendChild(span2);
    const endOfContent = document.createElement("div");
    endOfContent.className = "endOfContent";
    textLayer.append(span1, br, marked, endOfContent);
    pageEl.appendChild(textLayer);

    const map = buildTextLayerMap(textLayer);
    expect(map.text).toBe("中文\n检索测试");
    expect(map.text).toBe(
      extractPdfPageText({
        items: [
          { str: "中文", hasEOL: true },
          { str: "检索测试", hasEOL: false },
        ],
      }),
    );

    const compiled = compilePdfFindQuery("中文检索", DEFAULT_FIND_OPTIONS);
    const matches = compiled.matchPage(map.text);
    expect(matches).toHaveLength(1);

    const range = matchToDomRange(map, matches[0]!.start, matches[0]!.end);
    expect(range).not.toBeNull();
    expect(range!.startContainer).toBe(span1.firstChild);
    expect(range!.endContainer).toBe(span2.firstChild);
    expect(range!.endOffset).toBe(2);

    const originalGetClientRects = Range.prototype.getClientRects;
    Range.prototype.getClientRects = () =>
      [
        { left: 150, top: 300, width: 100, height: 20 } as DOMRect,
        { left: 150, top: 330, width: 100, height: 20 } as DOMRect,
      ] as unknown as DOMRectList;
    try {
      const measured = measurePageMatchRects(pageEl, compiled);
      expect(measured).toEqual([
        {
          matchIndexInPage: 0,
          rects: [
            { x: 0.1, y: 0.1, w: 0.2, h: 0.02 },
            { x: 0.1, y: 0.13, w: 0.2, h: 0.02 },
          ],
        },
      ]);

      // When rendered TextLayer omits an earlier hit ("x hit" vs extracted "hit x hit"),
      // reconcile the DOM rect to ordinal 1 rather than wrongly assigning it to ordinal 0.
      span1.textContent = "x hit";
      span2.textContent = "";
      const hitQuery = compilePdfFindQuery("hit", DEFAULT_FIND_OPTIONS);
      const extractedHits = hitQuery.matchPage("hit x hit");
      expect(extractedHits).toHaveLength(2);
      const reconciled = measurePageMatchRects(pageEl, hitQuery, extractedHits);
      expect(reconciled).toHaveLength(1);
      expect(reconciled[0]!.matchIndexInPage).toBe(1);
    } finally {
      Range.prototype.getClientRects = originalGetClientRects;
    }
  });
});

describe("status and navigation helpers", () => {
  it("picks the first match on or after the visible page and wraps to 0", () => {
    const matches = [
      { pageNumber: 2, matchIndexInPage: 0, start: 0, end: 3 },
      { pageNumber: 8, matchIndexInPage: 0, start: 0, end: 3 },
      { pageNumber: 8, matchIndexInPage: 1, start: 10, end: 13 },
    ];
    expect(findInitialMatchIndex(matches, 1)).toBe(0);
    expect(findInitialMatchIndex(matches, 5)).toBe(1);
    expect(findInitialMatchIndex(matches, 20)).toBe(0);
    expect(findInitialMatchIndex([], 1)).toBe(-1);
  });

  it("steps forward and backward with wrap-around", () => {
    expect(stepPdfFindIndex(0, 3, 1)).toBe(1);
    expect(stepPdfFindIndex(2, 3, 1)).toBe(0);
    expect(stepPdfFindIndex(0, 3, -1)).toBe(2);
    expect(stepPdfFindIndex(-1, 0, 1)).toBe(-1);
  });

  it("formats FindBar status strings accurately including incomplete scans", () => {
    expect(
      formatPdfFindStatus({
        query: "",
        activeIndex: -1,
        total: 0,
        searching: false,
        invalid: false,
      }),
    ).toBe("");
    expect(
      formatPdfFindStatus({
        query: "[",
        activeIndex: -1,
        total: 0,
        searching: false,
        invalid: true,
      }),
    ).toBe("Invalid pattern");
    expect(
      formatPdfFindStatus({
        query: "abc",
        activeIndex: -1,
        total: 0,
        searching: true,
        invalid: false,
      }),
    ).toBe("Searching…");
    expect(
      formatPdfFindStatus({
        query: "abc",
        activeIndex: 0,
        total: 4,
        searching: true,
        invalid: false,
      }),
    ).toBe("1 of 4+");
    expect(
      formatPdfFindStatus({
        query: "abc",
        activeIndex: 2,
        total: 12,
        searching: false,
        invalid: false,
      }),
    ).toBe("3 of 12");
    expect(
      formatPdfFindStatus({
        query: "abc",
        activeIndex: 0,
        total: 2,
        searching: false,
        invalid: false,
        incomplete: true,
      }),
    ).toBe("1 of 2+");
    expect(
      formatPdfFindStatus({
        query: "abc",
        activeIndex: -1,
        total: 0,
        searching: false,
        invalid: false,
        incomplete: true,
      }),
    ).toBe("Scan incomplete");
    expect(
      formatPdfFindStatus({
        query: "abc",
        activeIndex: -1,
        total: 0,
        searching: false,
        invalid: false,
      }),
    ).toBe("No results");
  });
});
