// Custom pdf.js range transport routing every byte-range fetch through
// `authenticatedFetch` so managed/embedded hosts, replica routing, and auth
// headers work identically to other workspace file reads.
//
// Imported only from lazy-loaded `PdfViewer` so `pdfjs-dist` stays out of the
// main bundle.

import { PDFDataRangeTransport } from "pdfjs-dist";
import { authenticatedFetch } from "@/lib/identity";
import {
  parseContentRangeHeader,
  readBoundedRangeBytes,
  type PdfRangeSource,
} from "./pdfRangeHelpers";

export type PdfRangeFetcher = (url: string, init?: RequestInit) => Promise<Response>;

export interface AuthenticatedPdfRangeTransportOptions {
  /** Override fetch implementation for unit tests. */
  fetchRange?: PdfRangeFetcher;
  /** Invoked once when a mid-stream range fetch fails or sees mismatched bounds. */
  onError?: (error: Error) => void;
  /** Invoked once when `If-Range` / `ETag` detects the file changed mid-read. */
  onStale?: () => void;
}

/**
 * `PDFDataRangeTransport` backed by Omnigent's authenticated `?download=true`
 * endpoint. Clones `source.initialBytes` so pdf.js transferring the underlying
 * `ArrayBuffer` to its worker never detaches the cached buffer.
 */
export class AuthenticatedPdfRangeTransport extends PDFDataRangeTransport {
  private readonly url: string;
  private readonly totalBytes: number;
  private readonly etag?: string;
  private readonly fetchRange: PdfRangeFetcher;
  private readonly onError?: (error: Error) => void;
  private readonly onStale?: () => void;
  private readonly controllers = new Set<AbortController>();
  private aborted = false;
  private settled = false;

  constructor(source: PdfRangeSource, options: AuthenticatedPdfRangeTransportOptions = {}) {
    // Copy initialBytes so pdf.js buffer transfer never detaches React Query's cache.
    super(source.totalBytes, new Uint8Array(source.initialBytes));
    this.url = source.url;
    this.totalBytes = source.totalBytes;
    this.etag = source.etag;
    this.fetchRange = options.fetchRange ?? authenticatedFetch;
    this.onError = options.onError;
    this.onStale = options.onStale;
  }

  override requestDataRange(begin: number, end: number): void {
    if (this.aborted) return;
    const clampedEnd = Math.min(end, this.totalBytes);
    if (begin < 0 || begin >= clampedEnd) return;

    const expectedLength = clampedEnd - begin;
    const controller = new AbortController();
    this.controllers.add(controller);

    void (async () => {
      try {
        const headers: Record<string, string> = {
          Range: `bytes=${begin}-${clampedEnd - 1}`,
        };
        if (this.etag) {
          headers["If-Range"] = this.etag;
        }
        const res = await this.fetchRange(this.url, {
          headers,
          signal: controller.signal,
        });
        if (this.aborted || controller.signal.aborted) {
          void res.body?.cancel().catch(() => {});
          return;
        }
        if (res.status === 200 && this.etag) {
          void res.body?.cancel().catch(() => {});
          this.handleStale();
          return;
        }
        if (res.status !== 206) {
          void res.body?.cancel().catch(() => {});
          this.fail(new Error(`Unexpected PDF range status: ${res.status}`));
          return;
        }
        const responseEtag = res.headers?.get("etag")?.trim();
        if (this.etag && responseEtag && responseEtag !== this.etag) {
          void res.body?.cancel().catch(() => {});
          this.handleStale();
          return;
        }
        const parsed = parseContentRangeHeader(res.headers?.get("content-range"));
        if (
          !parsed ||
          parsed.start !== begin ||
          parsed.end !== clampedEnd - 1 ||
          parsed.total !== this.totalBytes
        ) {
          void res.body?.cancel().catch(() => {});
          if (parsed && parsed.total !== this.totalBytes && this.onStale) {
            this.handleStale();
            return;
          }
          this.fail(new Error("PDF byte range did not match expected document bounds."));
          return;
        }
        const { bytes, exceeded } = await readBoundedRangeBytes(
          res,
          expectedLength,
          controller.signal,
        );
        if (this.aborted || controller.signal.aborted) return;
        if (exceeded || bytes.byteLength !== expectedLength) {
          this.fail(
            new Error(
              exceeded
                ? `PDF range response exceeded requested length (${expectedLength} bytes).`
                : `PDF range response truncated (${bytes.byteLength} of ${expectedLength} bytes).`,
            ),
          );
          return;
        }
        this.onDataRange(begin, bytes);
      } catch (error) {
        if (this.aborted || controller.signal.aborted) return;
        this.fail(error instanceof Error ? error : new Error(String(error)));
      } finally {
        this.controllers.delete(controller);
      }
    })();
  }

  override abort(): void {
    this.aborted = true;
    for (const controller of this.controllers) {
      controller.abort();
    }
    this.controllers.clear();
  }

  private handleStale(): void {
    if (this.aborted || this.settled) return;
    this.settled = true;
    this.abort();
    if (this.onStale) {
      this.onStale();
    } else {
      this.onError?.(new Error("PDF file changed while reading byte ranges."));
    }
  }

  private fail(error: Error): void {
    if (this.aborted || this.settled) return;
    this.settled = true;
    this.abort();
    this.onError?.(error);
  }
}
