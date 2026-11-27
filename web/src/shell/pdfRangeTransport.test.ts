import { describe, expect, it, vi } from "vitest";
import {
  PDF_RANGE_CHUNK_SIZE,
  isEmptyContentRangeHeader,
  parseContentRangeHeader,
} from "./pdfRangeHelpers";
import { AuthenticatedPdfRangeTransport } from "./pdfRangeTransport";

function makeRangeResponse(
  bytes: Uint8Array,
  start: number,
  total: number,
  {
    status = 206,
    contentRange,
    etag,
  }: { status?: number; contentRange?: string | null; etag?: string } = {},
): Response {
  const headers = new Headers();
  if (contentRange !== null) {
    headers.set(
      "content-range",
      contentRange ?? `bytes ${start}-${start + bytes.byteLength - 1}/${total}`,
    );
  }
  if (etag) {
    headers.set("etag", etag);
  }
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 206 ? "Partial Content" : "Error",
    headers,
    arrayBuffer: async () =>
      bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
    body: { cancel: vi.fn(async () => {}) },
  } as unknown as Response;
}

describe("parseContentRangeHeader", () => {
  it("parses valid byte ranges case-insensitively", () => {
    expect(parseContentRangeHeader("bytes 0-65535/500000")).toEqual({
      start: 0,
      end: 65535,
      total: 500000,
    });
    expect(parseContentRangeHeader("  Bytes 1024-2047/2048  ")).toEqual({
      start: 1024,
      end: 2047,
      total: 2048,
    });
  });

  it.each([
    null,
    undefined,
    "",
    "bytes */1024",
    "bytes 0-10/*",
    "items 0-10/100",
    "bytes 10-5/100",
    "bytes 0-100/100",
    "bytes 0-101/100",
  ])("rejects malformed or out-of-bounds header %j", (header) => {
    expect(parseContentRangeHeader(header)).toBeNull();
  });

  it("recognizes empty-file 416 Content-Range only for bytes */0", () => {
    expect(isEmptyContentRangeHeader("bytes */0")).toBe(true);
    expect(isEmptyContentRangeHeader("  Bytes */0 ")).toBe(true);
    expect(isEmptyContentRangeHeader("bytes */1024")).toBe(false);
    expect(isEmptyContentRangeHeader(null)).toBe(false);
  });
});

describe("AuthenticatedPdfRangeTransport", () => {
  it("clones initialBytes so worker transfer cannot mutate the cached source", () => {
    const cached = new Uint8Array([1, 2, 3, 4]);
    const transport = new AuthenticatedPdfRangeTransport({
      url: "/v1/sessions/s1/resources/environments/default/filesystem/doc.pdf?download=true&wake=false",
      totalBytes: 1024,
      initialBytes: cached,
      chunkSize: PDF_RANGE_CHUNK_SIZE,
    });
    expect(transport.initialData).not.toBe(cached);
    expect(transport.initialData?.buffer).not.toBe(cached.buffer);
    expect(Array.from(transport.initialData ?? [])).toEqual([1, 2, 3, 4]);
  });

  it("fetches requested byte ranges with inclusive Range and If-Range headers and clamps tail end", async () => {
    const totalBytes = 150_000;
    const fetchRange = vi.fn(async (_url: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      expect(headers.get("range")).toBe("bytes=131072-149999");
      expect(headers.get("if-range")).toBe('"v1"');
      const payload = new Uint8Array(totalBytes - 131072).fill(0x42);
      return makeRangeResponse(payload, 131072, totalBytes, { etag: '"v1"' });
    });
    const transport = new AuthenticatedPdfRangeTransport(
      {
        url: "/v1/sessions/s1/resources/environments/default/filesystem/big.pdf?download=true&wake=false",
        totalBytes,
        initialBytes: new Uint8Array(64),
        chunkSize: PDF_RANGE_CHUNK_SIZE,
        etag: '"v1"',
      },
      { fetchRange },
    );

    const received = new Promise<{ begin: number; chunk: Uint8Array }>((resolve) => {
      transport.addRangeListener((begin: number, chunk: Uint8Array) => resolve({ begin, chunk }));
    });
    transport.requestDataRange(131072, 196608);

    const result = await received;
    expect(fetchRange).toHaveBeenCalledTimes(1);
    expect(result.begin).toBe(131072);
    expect(result.chunk.byteLength).toBe(totalBytes - 131072);
    expect(result.chunk[0]).toBe(0x42);
  });

  it("invokes onStale and aborts siblings when If-Range mismatches (200) or ETag changes", async () => {
    const onStale = vi.fn();
    const onError = vi.fn();
    const fetchRange = vi.fn(async () =>
      makeRangeResponse(new Uint8Array(100), 100, 2000, { status: 200, etag: '"v2"' }),
    );
    const transport = new AuthenticatedPdfRangeTransport(
      {
        url: "/v1/sessions/s1/resources/environments/default/filesystem/big.pdf?download=true&wake=false",
        totalBytes: 2000,
        initialBytes: new Uint8Array(100),
        chunkSize: PDF_RANGE_CHUNK_SIZE,
        etag: '"v1"',
      },
      { fetchRange, onStale, onError },
    );

    transport.requestDataRange(100, 200);
    await vi.waitFor(() => expect(onStale).toHaveBeenCalledTimes(1));
    expect(onError).not.toHaveBeenCalled();

    const onStale2 = vi.fn();
    const transport2 = new AuthenticatedPdfRangeTransport(
      {
        url: "/v1/sessions/s1/resources/environments/default/filesystem/big.pdf?download=true&wake=false",
        totalBytes: 2000,
        initialBytes: new Uint8Array(100),
        chunkSize: PDF_RANGE_CHUNK_SIZE,
        etag: '"v1"',
      },
      {
        fetchRange: vi.fn(async () =>
          makeRangeResponse(new Uint8Array(100), 100, 2000, { status: 206, etag: '"v2"' }),
        ),
        onStale: onStale2,
      },
    );
    transport2.requestDataRange(100, 200);
    await vi.waitFor(() => expect(onStale2).toHaveBeenCalledTimes(1));
  });

  it("cancels and fails an oversized streamed 206 body without reading past the requested length", async () => {
    const cancelSpy = vi.fn();
    let pulled = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        pulled += 1;
        controller.enqueue(new Uint8Array(64));
      },
      cancel() {
        cancelSpy();
      },
    });
    const response = new Response(stream, {
      status: 206,
      headers: { "content-range": "bytes 100-199/2000" },
    });
    const onError = vi.fn();
    const transport = new AuthenticatedPdfRangeTransport(
      {
        url: "/v1/sessions/s1/resources/environments/default/filesystem/big.pdf?download=true&wake=false",
        totalBytes: 2000,
        initialBytes: new Uint8Array(100),
        chunkSize: PDF_RANGE_CHUNK_SIZE,
      },
      { fetchRange: vi.fn(async () => response), onError },
    );

    transport.requestDataRange(100, 200);
    await vi.waitFor(() => expect(onError).toHaveBeenCalledTimes(1));
    expect(cancelSpy).toHaveBeenCalledTimes(1);
    // Stopped immediately on the chunk that crossed 100 bytes (2 x 64 = 128).
    expect(pulled).toBeLessThanOrEqual(3);
  });

  it("reports an error once and aborts sibling fetches on non-206 or mismatched file size", async () => {
    let secondSignal: AbortSignal | undefined;
    let callCount = 0;
    const fetchRange = vi.fn(async (_url: string, init?: RequestInit) => {
      callCount += 1;
      if (callCount === 1) {
        return makeRangeResponse(new Uint8Array(100), 100, 9999, { status: 206 });
      }
      secondSignal = init?.signal ?? undefined;
      return new Promise<Response>(() => {});
    });
    const onError = vi.fn();
    const transport = new AuthenticatedPdfRangeTransport(
      {
        url: "/v1/sessions/s1/resources/environments/default/filesystem/big.pdf?download=true&wake=false",
        totalBytes: 2000,
        initialBytes: new Uint8Array(100),
        chunkSize: PDF_RANGE_CHUNK_SIZE,
      },
      { fetchRange, onError },
    );

    transport.requestDataRange(100, 200);
    transport.requestDataRange(200, 300);

    await vi.waitFor(() => expect(onError).toHaveBeenCalledTimes(1));
    expect(secondSignal?.aborted).toBe(true);
  });

  it("aborts in-flight range fetches silently on abort()", async () => {
    let capturedSignal: AbortSignal | undefined;
    const fetchRange = vi.fn(
      (_url: string, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          capturedSignal = init?.signal ?? undefined;
          capturedSignal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        }),
    );
    const onError = vi.fn();
    const transport = new AuthenticatedPdfRangeTransport(
      {
        url: "/v1/sessions/s1/resources/environments/default/filesystem/big.pdf?download=true&wake=false",
        totalBytes: 2000,
        initialBytes: new Uint8Array(100),
        chunkSize: PDF_RANGE_CHUNK_SIZE,
      },
      { fetchRange, onError },
    );

    transport.requestDataRange(100, 200);
    expect(capturedSignal?.aborted).toBe(false);
    transport.abort();
    expect(capturedSignal?.aborted).toBe(true);
    await Promise.resolve();
    expect(onError).not.toHaveBeenCalled();
  });
});
