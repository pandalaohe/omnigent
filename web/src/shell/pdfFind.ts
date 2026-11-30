// Pure document-wide PDF search helpers: canonical page-text extraction aligned
// with pdf.js's TextLayer DOM, whitespace/ligature/CJK-aware matching, and DOM
// Range -> normalized page-rect measurement for non-mutating highlight overlays.

import type { FindOptions } from "@/components/FindBar";
import { getSelectionNormalizedRects, type PdfNormalizedRect } from "./pdfCommentHelpers";

export interface PdfTextContentItemLike {
  str?: string;
  hasEOL?: boolean;
}

export interface PdfTextContentLike {
  items: readonly PdfTextContentItemLike[];
}

/** One match inside a single page's canonical text (UTF-16 offsets). */
export interface PdfPageTextMatch {
  start: number;
  end: number;
}

/** One match in the document-wide ordered list. */
export interface PdfFindMatch {
  /** 1-based PDF page number. */
  pageNumber: number;
  /** 0-based index of this match within its page. */
  matchIndexInPage: number;
  /** Raw UTF-16 start offset in `extractPdfPageText(textContent)`. */
  start: number;
  /** Raw UTF-16 end offset in `extractPdfPageText(textContent)`. */
  end: number;
}

/** Rendered highlight rects for one match on a mounted PDF page. */
export interface PdfMeasuredPageMatch {
  matchIndexInPage: number;
  rects: PdfNormalizedRect[];
}

interface PdfTextLayerSegment {
  node: Text;
  start: number;
  end: number;
}

interface PdfTextLayerMap {
  text: string;
  segments: PdfTextLayerSegment[];
}

export interface CompiledPdfFindQuery {
  empty: boolean;
  valid: boolean;
  matchPage: (pageText: string) => PdfPageTextMatch[];
}

const LIGATURE_MAP: Record<string, string> = {
  "\uFB00": "ff",
  "\uFB01": "fi",
  "\uFB02": "fl",
  "\uFB03": "ffi",
  "\uFB04": "ffl",
  "\uFB05": "st",
  "\uFB06": "st",
};

const WHITESPACE_RE = /[ \t\r\n\f\v\u00A0]/;
const WORD_CHAR_RE = /[\p{L}\p{N}_]/u;
// BMP + supplementary CJK Unified Ideographs (Extensions A–G), Kana, Hangul, CJK punctuation.
const CJK_CHAR_RE =
  /[\u3000-\u303F\u3040-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF\uFF00-\uFFEF\u{20000}-\u{323AF}]/u;

function codePointAtStart(text: string, utf16Index: number): string | undefined {
  if (utf16Index < 0 || utf16Index >= text.length) return undefined;
  const cp = text.codePointAt(utf16Index);
  return cp === undefined ? undefined : String.fromCodePoint(cp);
}

function codePointBefore(text: string, utf16End: number): string | undefined {
  if (utf16End <= 0 || utf16End > text.length) return undefined;
  const lastUnit = text.charCodeAt(utf16End - 1);
  if (utf16End >= 2 && lastUnit >= 0xdc00 && lastUnit <= 0xdfff) {
    const high = text.charCodeAt(utf16End - 2);
    if (high >= 0xd800 && high <= 0xdbff) {
      return text.slice(utf16End - 2, utf16End);
    }
  }
  return text[utf16End - 1];
}

function isWordChar(ch: string | undefined): boolean {
  return ch !== undefined && WORD_CHAR_RE.test(ch);
}

function isCjkChar(ch: string | undefined): boolean {
  return ch !== undefined && CJK_CHAR_RE.test(ch);
}

/**
 * Extract canonical searchable text from a pdf.js `TextContent` payload.
 * Mirrors `pdfjs.TextLayer` (each non-empty `item.str` plus `"\n"` for `hasEOL`)
 * so offsets match `buildTextLayerMap()` on mounted pages.
 */
export function extractPdfPageText(textContent: PdfTextContentLike): string {
  const parts: string[] = [];
  for (const item of textContent.items) {
    if (typeof item.str !== "string") continue;
    if (item.str.length > 0) parts.push(item.str);
    if (item.hasEOL) parts.push("\n");
  }
  return parts.join("");
}

/**
 * Walk a mounted pdf.js `.textLayer` element in document order and build the
 * same canonical string + Text-node segment table as `extractPdfPageText()`.
 */
export function buildTextLayerMap(textLayerEl: Element): PdfTextLayerMap {
  const segments: PdfTextLayerSegment[] = [];
  const parts: string[] = [];
  let offset = 0;

  const walk = (node: Node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      const value = node.nodeValue ?? "";
      if (value.length > 0) {
        segments.push({ node: node as Text, start: offset, end: offset + value.length });
        parts.push(value);
        offset += value.length;
      }
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const el = node as Element;
    if (el.classList.contains("endOfContent")) return;
    if (el.tagName === "BR") {
      parts.push("\n");
      offset += 1;
      return;
    }
    for (let child = el.firstChild; child; child = child.nextSibling) {
      walk(child);
    }
  };

  walk(textLayerEl);
  return { text: parts.join(""), segments };
}

interface NormalizedText {
  text: string;
  rawStarts: number[];
  rawEnds: number[];
}

function normalizeForSearch(raw: string, caseSensitive: boolean): NormalizedText {
  let out = "";
  const rawStarts: number[] = [];
  const rawEnds: number[] = [];

  let i = 0;
  while (i < raw.length) {
    const ch = raw[i]!;
    if (WHITESPACE_RE.test(ch)) {
      const runStart = i;
      let hasNewline = ch === "\n" || ch === "\r";
      i += 1;
      while (i < raw.length && WHITESPACE_RE.test(raw[i]!)) {
        if (raw[i] === "\n" || raw[i] === "\r") hasNewline = true;
        i += 1;
      }
      // Join CJK text (including supplementary Han code points) wrapped across
      // PDF line breaks without injecting a bogus space.
      const prevChar = codePointBefore(out, out.length);
      const nextChar = codePointAtStart(raw, i);
      if (hasNewline && isCjkChar(prevChar) && isCjkChar(nextChar)) {
        continue;
      }
      out += " ";
      rawStarts.push(runStart);
      rawEnds.push(i);
      continue;
    }

    const cp = raw.codePointAt(i)!;
    const unitLen = cp > 0xffff ? 2 : 1;
    const glyph = raw.slice(i, i + unitLen);
    const expanded = LIGATURE_MAP[glyph] ?? glyph;
    const folded = caseSensitive ? expanded : expanded.toLowerCase();
    for (let k = 0; k < folded.length; k++) {
      out += folded[k]!;
      rawStarts.push(i);
      rawEnds.push(i + unitLen);
    }
    i += unitLen;
  }

  return { text: out, rawStarts, rawEnds };
}

function hasWholeWordBoundaries(text: string, start: number, end: number): boolean {
  if (start >= end) return false;
  const first = codePointAtStart(text, start);
  const last = codePointBefore(text, end);
  const before = codePointBefore(text, start);
  const after = codePointAtStart(text, end);
  if (isWordChar(first) && isWordChar(before)) return false;
  if (isWordChar(last) && isWordChar(after)) return false;
  return true;
}

/** Compile a find query + options once so every page can be matched cheaply. */
export function compilePdfFindQuery(query: string, options: FindOptions): CompiledPdfFindQuery {
  if (!query.trim()) {
    return { empty: true, valid: true, matchPage: () => [] };
  }

  if (options.regexp) {
    const flags = options.caseSensitive ? "gu" : "giu";
    let re: RegExp;
    try {
      re = new RegExp(query, flags);
    } catch {
      return { empty: false, valid: false, matchPage: () => [] };
    }
    return {
      empty: false,
      valid: true,
      matchPage: (pageText: string) => {
        if (!pageText) return [];
        const matches: PdfPageTextMatch[] = [];
        // matchAll uses spec AdvanceStringIndex so zero-width Unicode matches
        // step past full surrogate pairs instead of stalling on supplementary chars.
        for (const m of pageText.matchAll(re)) {
          const matched = m[0];
          if (matched.length === 0) continue;
          const start = m.index;
          const end = start + matched.length;
          if (!options.wholeWord || hasWholeWordBoundaries(pageText, start, end)) {
            matches.push({ start, end });
          }
        }
        return matches;
      },
    };
  }

  const normalizedQuery = normalizeForSearch(query, options.caseSensitive).text.trim();
  if (!normalizedQuery) {
    return { empty: true, valid: true, matchPage: () => [] };
  }

  return {
    empty: false,
    valid: true,
    matchPage: (pageText: string) => {
      if (!pageText) return [];
      const norm = normalizeForSearch(pageText, options.caseSensitive);
      const matches: PdfPageTextMatch[] = [];
      let pos = norm.text.indexOf(normalizedQuery);
      while (pos !== -1) {
        const end = pos + normalizedQuery.length;
        if (!options.wholeWord || hasWholeWordBoundaries(norm.text, pos, end)) {
          const rawStart = norm.rawStarts[pos];
          const rawEnd = norm.rawEnds[end - 1];
          if (rawStart !== undefined && rawEnd !== undefined && rawEnd > rawStart) {
            matches.push({ start: rawStart, end: rawEnd });
          }
        }
        pos = norm.text.indexOf(normalizedQuery, end);
      }
      return matches;
    },
  };
}

/** Map a `[start, end)` offset pair in `map.text` to a live DOM `Range`. */
export function matchToDomRange(map: PdfTextLayerMap, start: number, end: number): Range | null {
  if (end <= start || map.segments.length === 0) return null;

  // Binary search for the first segment with seg.end > start.
  let lo = 0;
  let hi = map.segments.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (map.segments[mid]!.end <= start) lo = mid + 1;
    else hi = mid;
  }
  const startSeg = map.segments[lo];
  if (!startSeg || startSeg.end <= start || startSeg.start >= end) return null;

  // Scan forward for the last segment with seg.start < end.
  let endIdx = lo;
  while (endIdx + 1 < map.segments.length && map.segments[endIdx + 1]!.start < end) {
    endIdx += 1;
  }
  const endSeg = map.segments[endIdx]!;
  const startOffset = Math.max(0, Math.min(startSeg.node.length, start - startSeg.start));
  const endOffset = Math.max(0, Math.min(endSeg.node.length, end - endSeg.start));
  if (startSeg === endSeg && endOffset <= startOffset) return null;

  const range = document.createRange();
  range.setStart(startSeg.node, startOffset);
  range.setEnd(endSeg.node, endOffset);
  return range;
}

/**
 * Measure normalized highlight rects for matches on a mounted PDF page without
 * mutating pdf.js's TextLayer DOM. Always matches against the rendered
 * TextLayer text and reconciles against extracted page matches so mismatched
 * streams never assign a highlight to the wrong result ordinal.
 */
export function measurePageMatchRects(
  pageEl: HTMLElement,
  compiled: CompiledPdfFindQuery,
  extractedMatches?: readonly PdfPageTextMatch[],
): PdfMeasuredPageMatch[] {
  if (!compiled.valid || compiled.empty) return [];
  const textLayer = pageEl.querySelector(".textLayer");
  if (!textLayer) return [];
  const map = buildTextLayerMap(textLayer);
  if (map.segments.length === 0) return [];

  const domMatches = compiled.matchPage(map.text);
  if (domMatches.length === 0) return [];

  // Reconcile each rendered DOM match to its extracted hit index: 1:1 when
  // counts agree, otherwise pair each DOM match with the nearest unused
  // extracted hit (aligned by offset from the end when prefixes were dropped).
  let ordinals: number[];
  if (!extractedMatches || extractedMatches.length === domMatches.length) {
    ordinals = domMatches.map((_, idx) => idx);
  } else {
    const used = new Set<number>();
    const offsetShift =
      extractedMatches.length > 0
        ? Math.max(0, extractedMatches[extractedMatches.length - 1]!.end - map.text.length)
        : 0;
    ordinals = domMatches.map((dm) => {
      let bestIdx = -1;
      let bestDist = Number.POSITIVE_INFINITY;
      for (let j = 0; j < extractedMatches.length; j++) {
        if (used.has(j)) continue;
        const em = extractedMatches[j]!;
        const dist = Math.min(
          Math.abs(em.start - dm.start),
          Math.abs(em.start - (dm.start + offsetShift)),
        );
        if (dist < bestDist) {
          bestDist = dist;
          bestIdx = j;
        }
      }
      if (bestIdx !== -1) used.add(bestIdx);
      return bestIdx;
    });
  }

  const measured: PdfMeasuredPageMatch[] = [];
  for (let i = 0; i < domMatches.length; i++) {
    const ordinal = ordinals[i]!;
    if (ordinal < 0) continue;
    const m = domMatches[i]!;
    const range = matchToDomRange(map, m.start, m.end);
    if (!range) continue;
    const rects = getSelectionNormalizedRects(range, pageEl);
    if (rects.length > 0) {
      measured.push({ matchIndexInPage: ordinal, rects });
    }
  }
  return measured;
}

/** Pick the first match on or after `visiblePageNumber`, wrapping to 0. */
export function findInitialMatchIndex(
  matches: readonly PdfFindMatch[],
  visiblePageNumber: number,
): number {
  if (matches.length === 0) return -1;
  const idx = matches.findIndex((m) => m.pageNumber >= visiblePageNumber);
  return idx !== -1 ? idx : 0;
}

/** Step forward/backward with wrap-around. */
export function stepPdfFindIndex(currentIndex: number, total: number, delta: 1 | -1): number {
  if (total <= 0) return -1;
  const base = currentIndex >= 0 && currentIndex < total ? currentIndex : 0;
  return (((base + delta) % total) + total) % total;
}

/** Format the FindBar status label ("3 of 12", "1 of 4+", "Searching…", "No results"). */
export function formatPdfFindStatus({
  query,
  activeIndex,
  total,
  searching,
  invalid,
  incomplete = false,
}: {
  query: string;
  activeIndex: number;
  total: number;
  searching: boolean;
  invalid: boolean;
  incomplete?: boolean;
}): string {
  if (!query.trim()) return "";
  if (invalid) return "Invalid pattern";
  if (total > 0) {
    const ordinal = activeIndex >= 0 && activeIndex < total ? activeIndex + 1 : 1;
    const suffix = searching || incomplete ? "+" : "";
    return `${ordinal} of ${total}${suffix}`;
  }
  if (searching) return "Searching…";
  if (incomplete) return "Scan incomplete";
  return "No results";
}
