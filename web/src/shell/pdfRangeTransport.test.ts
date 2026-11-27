import { describe, expect, it, vi } from "vitest";
import { PDF_RANGE_CHUNK_SIZE, parseContentRangeHeader } from "./pdfRangeHelpers";
import { AuthenticatedPdfRangeTransport } from "./pdfRangeTransport";

function makeRangeResponse(
  bytes: Uint8Array,
  start: number,
  total: number,
  { status = 206, contentRange }: { status?: number; contentRange?: string | null } = {},
): Response {
  const headers = new Headers();
  if (contentRange !== null) {
    headers.set(
      "content-range",
      contentRange ?? `bytes ${start}-${start + bytes.byteLength - 1}/${total}`,
    );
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

  it("fetches requested byte ranges with inclusive Range headers and clamps tail end", async () => {
    const totalBytes = 150_000;
    const fetchRange = vi.fn(async (_url: string, init?: RequestInit) => {
      const range = new Headers(init?.headers).get("range");
      expect(range).toBe("bytes=131072-149999");
      const payload = new Uint8Array(totalBytes - 131072).fill(0x42);
      return makeRangeResponse(payload, 131072, totalBytes);
    });
    const transport = new AuthenticatedPdfRangeTransport(
      {
        url: "/v1/sessions/s1/resources/environments/default/filesystem/big.pdf?download=true&wake=false",
        totalBytes,
        initialBytes: new Uint8Array(64),
        chunkSize: PDF_RANGE_CHUNK_SIZE,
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
