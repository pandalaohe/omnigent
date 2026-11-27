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
}

const CONTENT_RANGE_PATTERN = /^bytes\s+(\d+)-(\d+)\/(\d+)$/i;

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
