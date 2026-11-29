// Pure HTTP Range decoding, UTF-8 boundary alignment, binary sniffing, and
// 32-file first-screen LRU helpers for large text and log previews.
// Kept free of React, Monaco, Shiki, and pdf.js imports so `useFileContent`
// and `LargeTextViewer` stay lightweight and unit-testable in isolation.

import type { FileContentResponse } from "@/hooks/useFileContent";
import { detectLang, isNotebookPath } from "./codeViewerHelpers";
import { isDataTablePath } from "./dataTable";

/** Initial byte range probed on open (32 KiB) for instant first-screen paint. */
export const LARGE_TEXT_FIRST_SCREEN_BYTES = 32 * 1024;

/**
 * Threshold above which plain text and log files (`.log`, `.txt`, `.out`,
 * `.jsonl`, etc.) open in the fast read-only virtualized viewer first (256 KiB).
 * Matches `FILE_CONTENT_POLL_MAX_BYTES` and `MAX_RICH_MARKDOWN_BYTES`.
 */
export const LARGE_TEXT_THRESHOLD_BYTES = 256 * 1024;

/**
 * Threshold for recognized source code and previewable text formats (`.py`,
 * `.ts`, `.json`, `.md`, `.csv`, `.ipynb`, `.html`) so routine large source
 * files (e.g. 50k-line Python modules) and 256 KiB–1 MiB Markdown previews
 * keep their direct editor/preview path while multi-MB files open via the
 * fast read-only first screen (2 MiB).
 */
export const LARGE_CODE_TEXT_THRESHOLD_BYTES = 2 * 1024 * 1024;

/** Byte range fetched per progressive scroll / "Load more" chunk (256 KiB). */
export const LARGE_TEXT_CHUNK_BYTES = 256 * 1024;

/** Byte window fetched when jumping to the tail (end) of a large file (64 KiB). */
export const LARGE_TEXT_TAIL_BYTES = 64 * 1024;

/**
 * Hard retained-byte ceiling for head prefix loading in the virtualized viewer
 * (4 MiB). Enforced on both scroll-triggered and manual chunk loads so browser
 * memory stays bounded on huge files; users can jump O(1) to Tail, open in the
 * editor, or download the full file.
 */
export const LARGE_TEXT_MAX_RETAINED_BYTES = 4 * 1024 * 1024;

/**
 * Matches the runner's `_MAX_READ_BYTES` (10 MiB) JSON read cap. Files up to
 * this size can be edited in full on demand; larger files open read-only in
 * the editor with `TruncatedBanner`.
 */
export const LARGE_TEXT_EDIT_MAX_BYTES = 10 * 1024 * 1024;

/** Maximum number of recent file first screens retained in memory. */
export const LARGE_TEXT_LRU_LIMIT = 32;

// Bytes inspected for NUL/UTF-8 sniffing (matches `omnigent/inner/os_env.py`).
const BINARY_SNIFF_BYTES = 8 * 1024;

export interface LargeTextFirstScreen {
  /** Authenticated API path carrying `?download=true&wake=false`. */
  url: string;
  /** Total file length in bytes reported by `Content-Range`. */
  totalBytes: number;
  /** Decoded UTF-8 text of the initial chunk (line/UTF-8 aligned when partial). */
  initialText: string;
  /** Whether the initial chunk ended on a newline (false for a >32 KiB line). */
  initialEndsWithNewline: boolean;
  /** Exact byte offset where the next progressive chunk begins. */
  nextByteOffset: number;
  /** Required strong quoted ETag echoed in `If-Range` / `If-None-Match` requests. */
  etag: string;
}

export type TextRangeProbeResult =
  | { kind: "large-text"; source: LargeTextFirstScreen }
  | { kind: "large-binary" }
  | { kind: "small"; fileContent?: FileContentResponse }
  | { kind: "fallback" };

/** Return the large-text fast-first-screen byte threshold for `path`. */
export function largeTextThresholdForPath(path: string): number {
  const lang = detectLang(path);
  if (lang === "text" && !isNotebookPath(path) && !isDataTablePath(path)) {
    return LARGE_TEXT_THRESHOLD_BYTES;
  }
  return LARGE_CODE_TEXT_THRESHOLD_BYTES;
}

/**
 * Return the safe byte length `<= bytes.byteLength` that avoids splitting a
 * multi-byte UTF-8 codepoint at the end of a non-EOF byte range.
 */
export function trimIncompleteTrailingUtf8(bytes: Uint8Array, isEof: boolean): number {
  const len = bytes.byteLength;
  if (isEof || len === 0) return len;

  // Walk back at most 3 bytes to locate the start of the final codepoint.
  const minCheck = Math.max(0, len - 3);
  let i = len - 1;
  while (i >= minCheck && (bytes[i] & 0xc0) === 0x80) {
    i--;
  }
  if (i < 0) return len;
  const lead = bytes[i];
  if ((lead & 0xc0) === 0x80) {
    // 4+ stray continuation bytes in a row — leave untouched for decoder.
    return len;
  }
  let expectedLen: number;
  if ((lead & 0x80) === 0) expectedLen = 1;
  else if ((lead & 0xe0) === 0xc0) expectedLen = 2;
  else if ((lead & 0xf0) === 0xe0) expectedLen = 3;
  else if ((lead & 0xf8) === 0xf0) expectedLen = 4;
  else return len;

  const available = len - i;
  return available < expectedLen ? i : len;
}

/**
 * Return the byte offset `>= 0` skipping up to 3 leading UTF-8 continuation
 * bytes when a range starts mid-file (e.g. a tail jump).
 */
export function skipLeadingUtf8Continuation(bytes: Uint8Array, isStartOfFile: boolean): number {
  if (isStartOfFile || bytes.byteLength === 0) return 0;
  let offset = 0;
  const limit = Math.min(3, bytes.byteLength);
  while (offset < limit && (bytes[offset] & 0xc0) === 0x80) {
    offset++;
  }
  return offset;
}

/**
 * Classify a probed prefix as binary using the same rule as
 * `omnigent/inner/os_env.py::_is_binary_file`: any NUL byte or invalid UTF-8
 * sequence (excluding a partial multi-byte character at the chunk boundary)
 * marks the file binary.
 */
export function isBinaryProbeBytes(bytes: Uint8Array, isEof: boolean): boolean {
  if (bytes.byteLength === 0) return false;
  if (bytes.includes(0)) return true;

  const sampleEnd = trimIncompleteTrailingUtf8(
    bytes.subarray(0, Math.min(bytes.byteLength, BINARY_SNIFF_BYTES)),
    isEof && bytes.byteLength <= BINARY_SNIFF_BYTES,
  );
  if (sampleEnd === 0) return false;
  try {
    new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes.subarray(0, sampleEnd));
    return false;
  } catch {
    return true;
  }
}

export interface DecodedRangeChunk {
  /** Decoded UTF-8 text aligned to codepoint (and optionally line) boundaries. */
  text: string;
  /** Number of leading bytes skipped before the decoded slice starts. */
  startSkipBytes: number;
  /** Number of bytes consumed from byte 0 of `bytes` (next chunk starts here). */
  consumedBytes: number;
  /** True when the decoded slice ended with a `\n` byte. */
  endsWithNewline: boolean;
}

/**
 * Decode a raw byte slice from an HTTP `206` range into displayable UTF-8 text
 * while tracking exact byte offsets for seamless chunk chaining.
 */
export function decodeRangeChunk(
  bytes: Uint8Array,
  {
    isStartOfFile,
    isEof,
    trimIncompleteLastLine = false,
    skipIncompleteFirstLine = false,
  }: {
    isStartOfFile: boolean;
    isEof: boolean;
    trimIncompleteLastLine?: boolean;
    skipIncompleteFirstLine?: boolean;
  },
): DecodedRangeChunk {
  if (bytes.byteLength === 0) {
    return { text: "", startSkipBytes: 0, consumedBytes: 0, endsWithNewline: false };
  }

  let startSkip = skipLeadingUtf8Continuation(bytes, isStartOfFile);
  if (skipIncompleteFirstLine && !isStartOfFile) {
    const firstLf = bytes.indexOf(0x0a, startSkip);
    if (firstLf !== -1 && firstLf + 1 < bytes.byteLength) {
      startSkip = firstLf + 1;
    }
  }

  let endOffset = trimIncompleteTrailingUtf8(bytes, isEof);
  if (endOffset < startSkip) endOffset = startSkip;

  if (trimIncompleteLastLine && !isEof && endOffset > startSkip) {
    const lastLf = bytes.lastIndexOf(0x0a, endOffset - 1);
    if (lastLf >= startSkip) {
      endOffset = lastLf + 1;
    }
  }

  const slice = bytes.subarray(startSkip, endOffset);
  // Strip UTF-8 BOM only at byte 0 of the file while preserving mid-file U+FEFF.
  const bomOffset =
    isStartOfFile &&
    startSkip === 0 &&
    slice.byteLength >= 3 &&
    slice[0] === 0xef &&
    slice[1] === 0xbb &&
    slice[2] === 0xbf
      ? 3
      : 0;
  const text = new TextDecoder("utf-8", { fatal: false, ignoreBOM: true }).decode(
    bomOffset > 0 ? slice.subarray(bomOffset) : slice,
  );
  return {
    text,
    startSkipBytes: startSkip,
    consumedBytes: endOffset,
    endsWithNewline: slice.byteLength > 0 && slice[slice.byteLength - 1] === 0x0a,
  };
}

/**
 * Split decoded chunk text into display lines. Drops a single trailing empty
 * entry when `text` ends with `\n` so sequentially appended `\n`-terminated
 * chunks join cleanly without inserting spurious blank lines.
 */
export function splitLinesForViewer(text: string): string[] {
  if (!text) return [];
  const normalized = text.endsWith("\r\n")
    ? text.slice(0, -2)
    : text.endsWith("\n")
      ? text.slice(0, -1)
      : text;
  return normalized.split(/\r\n|\n/);
}

/**
 * Append a decoded follow-up chunk's text to existing head lines without
 * breaking a logical line that spanned a chunk boundary (including a `\r`/`\n`
 * split across adjacent chunks).
 */
export function appendChunkLines(
  prevLines: string[],
  prevEndsWithNewline: boolean,
  nextText: string,
): string[] {
  if (!nextText) return prevLines;
  if (prevLines.length === 0 || prevEndsWithNewline) {
    return [...prevLines, ...splitLinesForViewer(nextText)];
  }
  let headPrefix = prevLines[prevLines.length - 1];
  let remainder = nextText;
  // Rejoin a CRLF pair that landed across the chunk boundary.
  if (headPrefix.endsWith("\r") && remainder.startsWith("\n")) {
    headPrefix = headPrefix.slice(0, -1);
    remainder = remainder.slice(1);
    const updated = [...prevLines.slice(0, -1), headPrefix];
    return remainder ? [...updated, ...splitLinesForViewer(remainder)] : updated;
  }
  const nextLines = splitLinesForViewer(remainder);
  if (nextLines.length === 0) return prevLines;
  const joined = headPrefix + nextLines[0];
  return [...prevLines.slice(0, -1), joined, ...nextLines.slice(1)];
}

// ---------------------------------------------------------------------------
// 32-entry first-screen LRU cache
// ---------------------------------------------------------------------------

const firstScreenLru = new Map<string, LargeTextFirstScreen>();

/** Build a stable cache key for one session file. */
export function largeTextCacheKey(conversationId: string, path: string): string {
  return JSON.stringify([conversationId, path]);
}

/** Read a cached first screen and refresh its LRU recency, or undefined. */
export function getCachedLargeTextFirstScreen(key: string): LargeTextFirstScreen | undefined {
  const entry = firstScreenLru.get(key);
  if (!entry) return undefined;
  firstScreenLru.delete(key);
  firstScreenLru.set(key, entry);
  return entry;
}

/** Remember a large file's 32 KiB first screen in the 32-entry LRU cache. */
export function rememberLargeTextFirstScreen(key: string, entry: LargeTextFirstScreen): void {
  firstScreenLru.delete(key);
  firstScreenLru.set(key, entry);
  while (firstScreenLru.size > LARGE_TEXT_LRU_LIMIT) {
    const oldest = firstScreenLru.keys().next().value;
    if (oldest === undefined) break;
    firstScreenLru.delete(oldest);
  }
}

/** Remove one file's cached first screen (e.g. after a save or deletion). */
export function evictLargeTextFirstScreen(key: string): void {
  firstScreenLru.delete(key);
}

/** Clear all cached first screens (for tests). */
export function clearLargeTextFirstScreenCache(): void {
  firstScreenLru.clear();
}
