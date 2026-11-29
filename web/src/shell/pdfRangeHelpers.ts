// Pure HTTP Range helpers and types for PDF streaming. Kept free of pdfjs-dist
// imports so `useFileContent` can use them without pulling pdf.js into the main
// bundle.

/** Chunk size (64 KiB) for PDF byte-range probing and pdf.js range fetches. */
export const PDF_RANGE_CHUNK_SIZE = 64 * 1024;

export interface ParsedContentRange {
  start: number;
  end: number;
  total: number;
}

export interface PdfRangeSource {
  /** Authenticated API path carrying `?download=true&wake=false`. */
  url: string;
  /** Total PDF file length reported by the initial `206` `Content-Range`. */
  totalBytes: number;
  /** Initial bytes from offset `0` (cloned before handing to pdf.js). */
  initialBytes: Uint8Array<ArrayBuffer>;
  /** Maximum bytes pdf.js requests per range call. */
  chunkSize: number;
  /** Strong entity validator echoed in `If-Range` on follow-up range requests. */
  etag?: string;
}

const CONTENT_RANGE_PATTERN = /^bytes\s+(\d+)-(\d+)\/(\d+)$/i;
const EMPTY_CONTENT_RANGE_PATTERN = /^bytes\s+\*\/0$/i;
const STRONG_ETAG_PATTERN = /^"[^"]+"$/;

/** Return true only for a strong quoted HTTP `ETag` (RFC 9110 §13.1.5). */
export function isStrongEtag(etag: string | null | undefined): etag is string {
  return typeof etag === "string" && STRONG_ETAG_PATTERN.test(etag.trim());
}

/** Parse a `Content-Range: bytes start-end/total` header, or null if invalid. */
export function parseContentRangeHeader(
  header: string | null | undefined,
): ParsedContentRange | null {
  if (!header) return null;
  const match = CONTENT_RANGE_PATTERN.exec(header.trim());
  if (!match) return null;
  const start = Number(match[1]);
  const end = Number(match[2]);
  const total = Number(match[3]);
  if (
    !Number.isSafeInteger(start) ||
    !Number.isSafeInteger(end) ||
    !Number.isSafeInteger(total) ||
    start < 0 ||
    end < start ||
    total <= end
  ) {
    return null;
  }
  return { start, end, total };
}

/** Return true only for a `416` `Content-Range: bytes *\/0` empty-file response. */
export function isEmptyContentRangeHeader(header: string | null | undefined): boolean {
  return !!header && EMPTY_CONTENT_RANGE_PATTERN.test(header.trim());
}

/**
 * Read a response body up to `maxBytes`, cancelling the stream immediately if
 * it exceeds the cap or the signal aborts.
 */
export async function readBoundedRangeBytes(
  res: Response,
  maxBytes: number,
  signal?: AbortSignal,
): Promise<{ bytes: Uint8Array<ArrayBuffer>; exceeded: boolean }> {
  if (signal?.aborted) {
    void res.body?.cancel().catch(() => {});
    throw new DOMException("The PDF range request was cancelled.", "AbortError");
  }
  const reader = typeof res.body?.getReader === "function" ? res.body.getReader() : undefined;
  if (!reader) {
    const buf = new Uint8Array(await res.arrayBuffer());
    if (signal?.aborted) {
      throw new DOMException("The PDF range request was cancelled.", "AbortError");
    }
    if (buf.byteLength > maxBytes) {
      return { bytes: new Uint8Array(0), exceeded: true };
    }
    return { bytes: buf, exceeded: false };
  }
  const onAbort = () => void reader.cancel().catch(() => {});
  signal?.addEventListener("abort", onAbort, { once: true });
  const chunks: Uint8Array<ArrayBuffer>[] = [];
  let received = 0;
  try {
    // Each read advances the same stream reader sequentially.
    /* oxlint-disable no-await-in-loop */
    for (;;) {
      const { done, value } = await reader.read();
      if (signal?.aborted) {
        throw new DOMException("The PDF range request was cancelled.", "AbortError");
      }
      if (done) break;
      received += value.byteLength;
      if (received > maxBytes) {
        void reader.cancel().catch(() => {});
        return { bytes: new Uint8Array(0), exceeded: true };
      }
      chunks.push(value);
    }
    /* oxlint-enable no-await-in-loop */
  } catch (err) {
    void reader.cancel().catch(() => {});
    throw err;
  } finally {
    signal?.removeEventListener("abort", onAbort);
    try {
      reader.releaseLock();
    } catch {
      // Already released or errored.
    }
  }
  if (chunks.length === 0) return { bytes: new Uint8Array(0), exceeded: false };
  if (chunks.length === 1) return { bytes: chunks[0], exceeded: false };
  const merged = new Uint8Array(received);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { bytes: merged, exceeded: false };
}
