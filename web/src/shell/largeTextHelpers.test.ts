import { afterEach, describe, expect, it } from "vitest";
import {
  appendChunkLines,
  clearLargeTextFirstScreenCache,
  decodeRangeChunk,
  evictLargeTextFirstScreen,
  getCachedLargeTextFirstScreen,
  isBinaryProbeBytes,
  LARGE_CODE_TEXT_THRESHOLD_BYTES,
  LARGE_TEXT_LRU_LIMIT,
  LARGE_TEXT_THRESHOLD_BYTES,
  largeTextCacheKey,
  largeTextThresholdForPath,
  rememberLargeTextFirstScreen,
  skipLeadingUtf8Continuation,
  splitLinesForViewer,
  trimIncompleteTrailingUtf8,
  type LargeTextFirstScreen,
} from "./largeTextHelpers";

const enc = new TextEncoder();

describe("largeTextHelpers", () => {
  afterEach(() => {
    clearLargeTextFirstScreenCache();
  });

  it("uses 256 KiB threshold for plain text/log and 2 MiB for code and previewable formats", () => {
    expect(largeTextThresholdForPath("logs/server.log")).toBe(LARGE_TEXT_THRESHOLD_BYTES);
    expect(largeTextThresholdForPath("output.txt")).toBe(LARGE_TEXT_THRESHOLD_BYTES);
    expect(largeTextThresholdForPath("notes.md")).toBe(LARGE_CODE_TEXT_THRESHOLD_BYTES);
    expect(largeTextThresholdForPath("data/metrics.csv")).toBe(LARGE_CODE_TEXT_THRESHOLD_BYTES);
    expect(largeTextThresholdForPath("analysis.ipynb")).toBe(LARGE_CODE_TEXT_THRESHOLD_BYTES);
    expect(largeTextThresholdForPath("report.html")).toBe(LARGE_CODE_TEXT_THRESHOLD_BYTES);
    expect(largeTextThresholdForPath("src/app.py")).toBe(LARGE_CODE_TEXT_THRESHOLD_BYTES);
  });

  it("trims incomplete trailing UTF-8 codepoints only when not at EOF", () => {
    const full = enc.encode("hello你好");
    const cut1 = full.subarray(0, full.byteLength - 1);
    const cut2 = full.subarray(0, full.byteLength - 2);

    expect(trimIncompleteTrailingUtf8(cut1, false)).toBe(full.byteLength - 3);
    expect(trimIncompleteTrailingUtf8(cut2, false)).toBe(full.byteLength - 3);
    expect(trimIncompleteTrailingUtf8(cut1, true)).toBe(cut1.byteLength);
    expect(trimIncompleteTrailingUtf8(full, false)).toBe(full.byteLength);
  });

  it("skips leading UTF-8 continuation bytes mid-file but keeps byte 0 intact", () => {
    const emoji = enc.encode("🚀ok");
    const mid = emoji.subarray(1);
    expect(skipLeadingUtf8Continuation(mid, false)).toBe(3);
    expect(skipLeadingUtf8Continuation(mid, true)).toBe(0);
  });

  it("sniffs binary bytes via NUL and invalid UTF-8 while tolerating partial boundary UTF-8", () => {
    expect(isBinaryProbeBytes(enc.encode("plain log line\n"), true)).toBe(false);
    expect(isBinaryProbeBytes(new Uint8Array([0x61, 0x00, 0x62]), true)).toBe(true);
    expect(isBinaryProbeBytes(new Uint8Array([0xff, 0xfe, 0x01]), true)).toBe(true);

    const cjk = enc.encode("日志内容测试");
    const partialEnd = cjk.subarray(0, cjk.byteLength - 1);
    expect(isBinaryProbeBytes(partialEnd, false)).toBe(false);
    expect(isBinaryProbeBytes(partialEnd, true)).toBe(true);
  });

  it("decodes head chunks on line boundaries, preserves mid-file U+FEFF, and strips BOM only at byte 0", () => {
    const bom = new Uint8Array([0xef, 0xbb, 0xbf]);
    const body = enc.encode("line 1\nline 2\npartial");
    const combined = new Uint8Array(bom.byteLength + body.byteLength);
    combined.set(bom, 0);
    combined.set(body, bom.byteLength);

    const head = decodeRangeChunk(combined, {
      isStartOfFile: true,
      isEof: false,
      trimIncompleteLastLine: true,
    });
    expect(head.text).toBe("line 1\nline 2\n");
    expect(head.consumedBytes).toBe(bom.byteLength + enc.encode("line 1\nline 2\n").byteLength);
    expect(head.endsWithNewline).toBe(true);

    // Mid-file slice starting with U+FEFF must keep the character intact.
    const midSlice = new Uint8Array([0xef, 0xbb, 0xbf, 0x78, 0x0a]);
    const mid = decodeRangeChunk(midSlice, { isStartOfFile: false, isEof: true });
    expect(mid.text).toBe("\uFEFFx\n");
    expect(mid.endsWithNewline).toBe(true);
  });

  it("joins a long logical line split across chunk boundaries (including CRLF splits)", () => {
    const chunk1 = decodeRangeChunk(enc.encode("long"), {
      isStartOfFile: true,
      isEof: false,
      trimIncompleteLastLine: true,
    });
    expect(chunk1.endsWithNewline).toBe(false);
    const chunk2 = decodeRangeChunk(enc.encode("line\r\nnext\n"), {
      isStartOfFile: false,
      isEof: true,
    });
    const lines1 = splitLinesForViewer(chunk1.text);
    const joined = appendChunkLines(lines1, chunk1.endsWithNewline, chunk2.text);
    expect(joined).toEqual(["longline", "next"]);

    // Split CRLF across chunk boundary: chunk A ends with '\r', chunk B starts with '\n'.
    const crSplit = appendChunkLines(["alpha\r"], false, "\nbeta\n");
    expect(crSplit).toEqual(["alpha", "beta"]);
  });

  it("skips a broken leading line for mid-file tail windows", () => {
    const tailBytes = enc.encode("broken-prefix\nlast-1\nlast-2\n");
    const tail = decodeRangeChunk(tailBytes, {
      isStartOfFile: false,
      isEof: true,
      skipIncompleteFirstLine: true,
    });
    expect(tail.text).toBe("last-1\nlast-2\n");
    expect(splitLinesForViewer(tail.text)).toEqual(["last-1", "last-2"]);
  });

  it("evicts oldest entries past the 32-entry LRU cap and refreshes recency on get", () => {
    const makeEntry = (idx: number): LargeTextFirstScreen => ({
      url: `/v1/sessions/s1/file-${idx}?download=true&wake=false`,
      totalBytes: 1024 * 1024,
      initialText: `line ${idx}\n`,
      initialEndsWithNewline: true,
      nextByteOffset: 8,
      etag: `"etag-${idx}"`,
    });

    for (let i = 0; i < LARGE_TEXT_LRU_LIMIT; i++) {
      rememberLargeTextFirstScreen(largeTextCacheKey("s1", `f${i}.log`), makeEntry(i));
    }
    expect(getCachedLargeTextFirstScreen(largeTextCacheKey("s1", "f0.log"))).toBeDefined();

    rememberLargeTextFirstScreen(largeTextCacheKey("s1", "f32.log"), makeEntry(32));
    expect(getCachedLargeTextFirstScreen(largeTextCacheKey("s1", "f0.log"))).toBeDefined();
    expect(getCachedLargeTextFirstScreen(largeTextCacheKey("s1", "f1.log"))).toBeUndefined();

    evictLargeTextFirstScreen(largeTextCacheKey("s1", "f0.log"));
    expect(getCachedLargeTextFirstScreen(largeTextCacheKey("s1", "f0.log"))).toBeUndefined();
  });
});
